"""``RecordedHlsToolchain``: replays stages captured from real runs, with injected faults.

Public API: ``RecordedHlsToolchain``, ``Fault``, ``record_stage``.

A recording is one directory per stage holding ``outcome.json`` (how the process
ended), ``log.txt`` (the lines classification reads) and ``solution/`` (only the
report files the parsers read). ``record_stage`` writes that layout from a real
``StageRun``, so the writer and the replayer share one definition of it.
"""

from __future__ import annotations

import json
import re
import shutil
from enum import StrEnum
from typing import TYPE_CHECKING

from fpga_hls.reports import report_files
from fpga_hls.toolchain import Stage, StageExited, StageNotStarted, StageTimedOut

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from fpga_hls.toolchain import StageRun

OUTCOME = "outcome.json"
LOG = "log.txt"
SOLUTION = "solution"


class Fault(StrEnum):
    """A failure of the machinery, injected in place of a recorded stage."""

    CRASH = "crash"
    TIMEOUT = "timeout"
    LICENSE = "license"
    NOT_INSTALLED = "not_installed"
    PARTIAL_REPORTS = "partial_reports"
    MISSING_REPORTS = "missing_reports"


_CRASH_LOG = "INFO: [HLS 200-10] Running vitis_hls\nAbnormal program termination (11)\n"
_LICENSE_LOG = (
    "ERROR: [HLS 200-1023] Part 'xc7a35tcpg236-1' is not supported. It is either unknown, "
    "not installed or does not have an appropriate license.\n"
)
_FAULT_LIMIT_SECONDS = 60.0


class RecordedHlsToolchain:
    """Replays the recording under ``root``; ``scratch`` holds any report it alters."""

    def __init__(
        self, root: Path, scratch: Path, top: str, faults: Mapping[Stage, Fault] | None = None
    ) -> None:
        """Replay ``root`` for top function ``top``, injecting ``faults`` per stage."""
        self._root = root
        self._scratch = scratch
        self._top = top
        self._faults = dict(faults or {})

    def run(self, stage: Stage) -> StageRun:
        """Replay ``stage``, or its injected fault."""
        fault = self._faults.get(stage)
        if fault is not None:
            return self._inject(stage, fault)
        return self._replay(stage)

    def _replay(self, stage: Stage) -> StageRun:
        directory = self._root / stage
        if not directory.is_dir():
            message = f"no recording of stage {stage} under {self._root}"
            raise LookupError(message)
        outcome = json.loads((directory / OUTCOME).read_text(encoding="utf-8"))
        log = (directory / LOG).read_text(encoding="utf-8")
        match outcome["kind"]:
            case "exited":
                return StageExited(stage, int(outcome["exit_code"]), log, directory / SOLUTION)
            case "timed_out":
                return StageTimedOut(stage, log, float(outcome["limit_seconds"]))
            case "not_started":
                return StageNotStarted(stage, str(outcome["reason"]))
        message = f"{directory / OUTCOME}: unknown outcome kind {outcome['kind']!r}"
        raise ValueError(message)

    def _inject(self, stage: Stage, fault: Fault) -> StageRun:
        empty = self._scratch / f"{stage}-empty"
        match fault:
            case Fault.CRASH:
                return StageExited(stage, 139, _CRASH_LOG, empty)
            case Fault.TIMEOUT:
                return StageTimedOut(stage, "", _FAULT_LIMIT_SECONDS)
            case Fault.LICENSE:
                return StageExited(stage, 1, _LICENSE_LOG, empty)
            case Fault.NOT_INSTALLED:
                return StageNotStarted(stage, "vitis-run is not on PATH")
            case Fault.MISSING_REPORTS:
                return StageExited(stage, 0, "", empty)
            case Fault.PARTIAL_REPORTS:
                return self._truncated(stage)

    def _truncated(self, stage: Stage) -> StageRun:
        recorded = self._replay(stage)
        if not isinstance(recorded, StageExited):
            return recorded
        solution = self._scratch / f"{stage}-partial"
        if solution.exists():
            shutil.rmtree(solution)
        shutil.copytree(recorded.solution, solution)
        for path in solution.rglob("*"):
            if path.is_file():
                content = path.read_bytes()
                path.write_bytes(content[: len(content) // 2])
        return StageExited(stage, 0, recorded.log, solution)


# Lines classification and a reader of the recording need; the rest of a Vivado log is
# thousands of lines of progress.
_KEPT = re.compile(
    r"^(ERROR|CRITICAL WARNING|WARNING: \[HLS|INFO: \[(HLS|SIM|COSIM|vitis-run) )"
    r"|co-simulation finished|CSim done|Abnormal program termination|Timing (met|not met)",
)


def record_stage(run: StageRun, top: str, dest: Path, scrub: Callable[[str], str]) -> None:
    """Write ``run`` to ``dest`` in the recording layout, passing every text through ``scrub``.

    ``scrub`` replaces machine-local paths and names; the caller knows which ones.
    """
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    match run:
        case StageExited():
            outcome: dict[str, object] = {"kind": "exited", "exit_code": run.exit_code}
            log = run.log
            for relative in report_files(top):
                source = run.solution / relative
                if source.is_file():
                    target = dest / SOLUTION / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    text = source.read_text(encoding="utf-8", errors="replace")
                    target.write_text(scrub(text), encoding="utf-8")
        case StageTimedOut():
            outcome, log = {"kind": "timed_out", "limit_seconds": run.limit_seconds}, run.log
        case StageNotStarted():
            outcome, log = {"kind": "not_started", "reason": scrub(run.reason)}, ""
    kept = [line for line in log.splitlines() if _KEPT.search(line)]
    (dest / LOG).write_text(scrub("\n".join(kept) + "\n"), encoding="utf-8")
    (dest / OUTCOME).write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")
