"""``VitisHlsToolchain``: the real tools, run as subprocesses.

Public API: ``VitisHlsToolchain``, ``StageLimits``, ``stage_script``.

This is the only module that knows Vitis commands, Tcl and paths. Each stage is one
``vitis-run --mode hls --tcl`` process against a project in the toolchain's work
directory; the first stage creates the project and later stages reopen it.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

from fpga_hls.toolchain import Stage, StageExited, StageNotStarted, StageTimedOut

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from fpga_hls.toolchain import HlsJob, StageRun

PROJECT = "proj"
SOLUTION = "sol"

_DEFAULT_LIMITS = MappingProxyType(
    {Stage.CSIM: 600.0, Stage.CSYNTH: 1800.0, Stage.COSIM: 1800.0, Stage.IMPL: 7200.0}
)


@dataclass(frozen=True)
class StageLimits:
    """Seconds each stage may run before it is stopped as an infrastructure failure."""

    seconds: Mapping[Stage, float] = field(default_factory=lambda: _DEFAULT_LIMITS)

    def __post_init__(self) -> None:
        """Refuse a missing stage or a limit that is not positive."""
        missing = set(Stage) - set(self.seconds)
        if missing or any(v <= 0 for v in self.seconds.values()):
            message = f"every stage needs a positive limit; missing {sorted(missing)}"
            raise ValueError(message)


def _tcl_path(path: Path) -> str:
    text = path.resolve().as_posix()
    if any(c in text for c in "{}\\"):
        message = f"path {text!r} cannot be quoted for Tcl"
        raise ValueError(message)
    return "{" + text + "}"


_STAGE_COMMAND = MappingProxyType(
    {
        Stage.CSYNTH: "csynth_design",
        Stage.COSIM: "cosim_design -rtl verilog",
        Stage.IMPL: "export_design -flow impl -rtl verilog",
    }
)


def stage_script(job: HlsJob, stage: Stage) -> str:
    """The Tcl script for one stage. Only the evaluator writes it, never the candidate."""
    if stage is not Stage.CSIM:
        return f"open_project {PROJECT}\nopen_solution {SOLUTION}\n{_STAGE_COMMAND[stage]}\nexit\n"
    lines = [f"open_project -reset {PROJECT}", f"set_top {job.top}"]
    lines += [f"add_files {_tcl_path(p)}" for p in job.kernel_sources]
    lines += [f"add_files -tb {_tcl_path(p)}" for p in job.testbench_sources]
    lines += [
        f"open_solution -reset {SOLUTION}",
        f"set_part {job.part}",
        f"create_clock -period {job.clock_period_ns:g}",
        "csim_design",
        "exit",
    ]
    return "\n".join(lines) + "\n"


def _stop_tree(process: subprocess.Popen[bytes]) -> None:
    """Stop the tool and every process it started (Vivado runs as a grandchild)."""
    if sys.platform == "win32":
        taskkill = shutil.which("taskkill") or "taskkill.exe"
        # lint-waiver: LW-464003 [S603]; a fixed argv naming our own child's pid: no shell, and
        # > nothing from the candidate. Windows has no process-group kill in the standard library.
        subprocess.run(  # noqa: S603
            [taskkill, "/T", "/F", "/PID", str(process.pid)],
            check=False,
            capture_output=True,
        )
    else:
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


class VitisHlsToolchain:
    """Runs each stage with ``vitis-run`` in ``work_dir``, bounded by ``limits``."""

    def __init__(
        self,
        job: HlsJob,
        work_dir: Path,
        *,
        vitis_run: str | None = None,
        limits: StageLimits | None = None,
    ) -> None:
        """Prepare to run ``job``; nothing runs until the first ``run``."""
        self._job = job
        self._work_dir = work_dir
        self._vitis_run = vitis_run or shutil.which("vitis-run")
        self._limits = limits or StageLimits()

    @property
    def solution(self) -> Path:
        """The solution directory every stage writes its reports under."""
        return self._work_dir / PROJECT / SOLUTION

    def run(self, stage: Stage) -> StageRun:
        """Run ``stage`` as one ``vitis-run`` process, stopping it at its limit."""
        if self._vitis_run is None:
            return StageNotStarted(stage, "vitis-run is not on PATH; source the Vitis settings")
        self._work_dir.mkdir(parents=True, exist_ok=True)
        script = self._work_dir / f"{stage}.tcl"
        script.write_text(stage_script(self._job, stage), encoding="utf-8")
        log_path = self._work_dir / f"{stage}.log"
        limit = self._limits.seconds[stage]
        argv = [self._vitis_run, "--mode", "hls", "--tcl", script.name]
        with log_path.open("wb") as log:
            try:
                # lint-waiver: LW-464004 [S603]; argv is the operator's vitis-run and a Tcl script
                # > the evaluator wrote itself, run without a shell. Running the tool is this
                # > module's whole job, so there is no lint-compliant alternative.
                process = subprocess.Popen(  # noqa: S603
                    argv,
                    cwd=self._work_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    # Its own process group, so a timeout stops Vivado's grandchildren too.
                    start_new_session=sys.platform != "win32",
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            except OSError as error:
                return StageNotStarted(stage, f"could not start {self._vitis_run}: {error}")
            try:
                process.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                _stop_tree(process)
                return StageTimedOut(stage, _read(log_path), limit)
        return StageExited(stage, process.returncode, _read(log_path), self.solution)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")
