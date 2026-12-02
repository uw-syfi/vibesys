"""The one seam between the evaluator and the HLS tools.

Public API: ``Stage``, ``FLOW_ORDER``, ``HlsJob``, ``StageExited``, ``StageTimedOut``,
``StageNotStarted``, ``StageRun``, ``HlsToolchain``.

``HlsToolchain.run`` runs one stage and reports what happened, without judging it:
the exit status, the log, and the solution directory holding the stage's reports.
Classifying a failure and reading the reports belong to the pure core. Stages run in
flow order against one project, so a toolchain keeps its project between calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from pathlib import Path


class Stage(StrEnum):
    """One Vitis flow step, in flow order."""

    CSIM = "csim"
    CSYNTH = "csynth"
    COSIM = "cosim"
    IMPL = "impl"


FLOW_ORDER = (Stage.CSIM, Stage.CSYNTH, Stage.COSIM, Stage.IMPL)


@dataclass(frozen=True)
class HlsJob:
    """What one evaluation synthesizes.

    The task, never the candidate, supplies every field; the candidate supplies only
    the contents of ``kernel_sources``.
    """

    top: str
    kernel_sources: tuple[Path, ...]
    testbench_sources: tuple[Path, ...]
    part: str
    clock_period_ns: float

    def __post_init__(self) -> None:
        """Refuse a job the tools could not run as given."""
        if not self.top.isidentifier():
            message = f"top function must be a C identifier, got {self.top!r}"
            raise ValueError(message)
        if not self.kernel_sources:
            message = "an HLS job needs at least one kernel source"
            raise ValueError(message)
        if not self.testbench_sources:
            message = "an HLS job needs at least one testbench source"
            raise ValueError(message)
        if not self.clock_period_ns > 0:
            message = f"clock period must be positive, got {self.clock_period_ns}"
            raise ValueError(message)


@dataclass(frozen=True)
class StageExited:
    """The stage's tool process exited on its own."""

    stage: Stage
    exit_code: int
    log: str
    solution: Path


@dataclass(frozen=True)
class StageTimedOut:
    """The stage overran its time limit and was stopped."""

    stage: Stage
    log: str
    limit_seconds: float


@dataclass(frozen=True)
class StageNotStarted:
    """The tool could not be started at all (for example, it is not installed)."""

    stage: Stage
    reason: str


StageRun = StageExited | StageTimedOut | StageNotStarted


class HlsToolchain(Protocol):
    """Runs HLS flow stages for one job against one project."""

    def run(self, stage: Stage) -> StageRun:
        """Run ``stage``; the stages before it in flow order have already run."""
        ...
