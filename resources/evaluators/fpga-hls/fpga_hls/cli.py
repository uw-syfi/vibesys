"""The ``check`` and ``measure`` entrypoints, and the stop-to-protocol translation.

Public API: ``main``, ``records``, ``METRICS``, ``CheckExit``.

``check`` runs C simulation (and, with ``--cosim``, synthesis and co-simulation) and
exits 0 only when every stage passed. ``measure`` runs the full flow and writes an
evaluator result protocol 2 stream to ``--vs-output``: ``hello``, then one ``result``
for a feasible design or one ``error``. A candidate's failure is an error of kind
``requirement_not_met``, so it is never measured again; a tool's failure is
``transient``, so it may be.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from contextlib import contextmanager
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fpga_hls.devices import ResourceClass, UnknownDeviceError, device
from fpga_hls.flow import CheckPassed, FailureKind, Plan, StageFailure, Stop, evaluate
from fpga_hls.toolchain import HlsJob, Stage
from fpga_hls.verdict import TIMING, CorrectnessFailed, Feasible, Infeasible
from fpga_hls.vitis import VitisHlsToolchain

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

PROTOCOL = 2

METRICS: dict[str, dict[str, str]] = {
    "latency_cycles": {"unit": "cycles", "direction": "min"},
    "latency_ns": {"unit": "ns", "direction": "min"},
    "achieved_period_ns": {"unit": "ns", "direction": "min"},
    **{cls.value: {"unit": "count", "direction": "min"} for cls in ResourceClass},
}


class CheckExit(IntEnum):
    """``check`` exit statuses; anything but ``PASSED`` fails the check stage."""

    PASSED = 0
    WORKLOAD = 1
    INFRASTRUCTURE = 3
    AMBIGUOUS = 4
    USAGE = 2


def records(stop: Stop) -> list[dict[str, Any]]:
    """The protocol 2 record stream for a measure that stopped with ``stop``."""
    hello = {"kind": "hello", "protocol": PROTOCOL, "metrics": METRICS}
    outcome = stop.outcome
    if isinstance(outcome, Feasible):
        used = {limit.name: limit.used for limit in outcome.limits if limit.name != TIMING}
        values = {
            "latency_cycles": outcome.latency_cycles,
            "latency_ns": outcome.latency_ns,
            "achieved_period_ns": outcome.achieved_period_ns,
            **{cls.value: used[cls.value] for cls in ResourceClass},
        }
        return [hello, {"kind": "result", "label": "", "values": values}]
    return [hello, _error(stop)]


def _error(stop: Stop) -> dict[str, Any]:
    outcome = stop.outcome
    message = "; ".join((stop.reason, *stop.notes))
    match outcome:
        case Infeasible():
            binding = outcome.binding
            requirement = "meets-timing" if binding.name == TIMING else f"fits-{binding.name}"
            partial = {
                "name": f"{binding.name}_used",
                "value": binding.used,
                "direction": "min",
                "unit": binding.unit,
                "target": binding.capacity,
            }
            return _not_met(message, requirement) | {"partial": partial}
        case CorrectnessFailed():
            return _not_met(message, "correct-results")
        case StageFailure(kind=FailureKind.WORKLOAD):
            return _not_met(message, f"passes-{outcome.stage}")
        case _:
            return {"kind": "error", "message": message, "error_kind": "transient"}


def _not_met(message: str, requirement: str) -> dict[str, Any]:
    return {
        "kind": "error",
        "message": message,
        "error_kind": "requirement_not_met",
        "requirement": requirement,
    }


def _check_exit(stop: Stop) -> CheckExit:
    match stop.outcome:
        case CheckPassed():
            return CheckExit.PASSED
        case StageFailure(kind=FailureKind.INFRASTRUCTURE):
            return CheckExit.INFRASTRUCTURE
        case StageFailure(kind=FailureKind.AMBIGUOUS):
            return CheckExit.AMBIGUOUS
        case _:
            return CheckExit.WORKLOAD


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fpga-hls", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "measure"):
        sub = commands.add_parser(name)
        sub.add_argument("--top", required=True, help="the kernel's top function")
        kernel = sub.add_mutually_exclusive_group(required=True)
        kernel.add_argument("--kernel", action="append", type=Path, help="one kernel source")
        kernel.add_argument(
            "--kernel-dir",
            type=Path,
            help="every C/C++ source in this directory, relative to --workspace",
        )
        sub.add_argument("--workspace", type=Path, help="the candidate's checkout")
        sub.add_argument("--testbench", action="append", required=True, type=Path)
        sub.add_argument("--part", required=True)
        sub.add_argument("--clock-ns", required=True, type=float)
        sub.add_argument("--work-dir", type=Path, help="keep the Vitis project here")
        sub.add_argument("--vitis-run", help="the vitis-run executable (default: from PATH)")
        if name == "check":
            sub.add_argument("--cosim", action="store_true", help="also co-simulate the RTL")
        else:
            sub.add_argument("--vs-output", type=Path, help="protocol 2 record stream")
            sub.add_argument(
                "--no-implement",
                action="store_true",
                help="judge on synthesis estimates, skipping place and route",
            )
    return parser


@contextmanager
def _work_dir(requested: Path | None) -> Iterator[Path]:
    if requested is not None:
        requested.mkdir(parents=True, exist_ok=True)
        yield requested
        return
    scratch = Path(tempfile.mkdtemp(prefix="fpga-hls-"))
    try:
        yield scratch
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


_KERNEL_SUFFIXES = frozenset({".c", ".cc", ".cpp", ".cxx"})


def _kernel_sources(args: argparse.Namespace) -> tuple[Path, ...]:
    """The kernel sources: named one by one, or every source in the candidate's directory.

    A task names the candidate's directory rather than its files, so the files the
    candidate edits are found inside its workspace, never listed as task inputs.
    Symbolic links are skipped, so a candidate cannot point the flow at a task file.
    """
    if args.kernel:
        return tuple(args.kernel)
    if args.workspace is None:
        message = "--kernel-dir needs --workspace"
        raise ValueError(message)
    directory = args.workspace / args.kernel_dir
    if not directory.is_dir():
        return ()
    return tuple(
        sorted(
            p
            for p in directory.iterdir()
            if p.suffix in _KERNEL_SUFFIXES and p.is_file() and not p.is_symlink()
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``check`` or ``measure``; the return value is the process exit status."""
    args = _parser().parse_args(argv)
    try:
        target = device(args.part)
        kernels = _kernel_sources(args)
    except (UnknownDeviceError, ValueError) as error:
        sys.stderr.write(f"fpga-hls: {error}\n")
        return CheckExit.USAGE
    if not kernels:
        failed = CorrectnessFailed(stage=Stage.CSIM, message="no kernel sources")
        stop = Stop(failed, f"stopped before csim: no C/C++ sources in {args.kernel_dir}")
        return _finish(args, stop)
    try:
        job = HlsJob(
            top=args.top,
            kernel_sources=kernels,
            testbench_sources=tuple(args.testbench),
            part=args.part,
            clock_period_ns=args.clock_ns,
        )
    except ValueError as error:
        sys.stderr.write(f"fpga-hls: {error}\n")
        return CheckExit.USAGE
    if args.command == "check":
        plan = Plan.check(cosim=args.cosim)
    else:
        plan = Plan.measure(implement=not args.no_implement)
    with _work_dir(args.work_dir) as work:
        toolchain = VitisHlsToolchain(job, work, vitis_run=args.vitis_run)
        stop = evaluate(plan, target, toolchain, job.top)
    return _finish(args, stop)


def _finish(args: argparse.Namespace, stop: Stop) -> int:
    """Report ``stop`` on stderr and as the command's exit status or record stream."""
    sys.stderr.write(f"fpga-hls {args.command}: {stop.reason}\n")
    for note in stop.notes:
        sys.stderr.write(f"fpga-hls note: {note}\n")
    if args.command == "check":
        return _check_exit(stop)
    stream = records(stop)
    if args.vs_output is not None:
        lines = "".join(json.dumps(r, allow_nan=False) + "\n" for r in stream)
        args.vs_output.write_text(lines, encoding="utf-8")
    return 0 if isinstance(stop.outcome, Feasible) else 1
