"""The stage machine: which stage runs next, and why the flow stopped.

Public API: ``FailureKind``, ``StageFailure``, ``Plan``, ``CheckPassed``, ``Outcome``,
``Stop``, ``RunStage``, ``StageResult``, ``classify``, ``observe``, ``next_step``,
``evaluate``.

``classify`` and ``next_step`` are pure. ``observe`` reads the reports a finished stage
left behind; ``evaluate`` is the thin loop that alternates ``next_step`` with the
toolchain. No stage runs after an earlier one fails, and every stop records its
reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from fpga_hls.reports import (
    CosimReport,
    CosimStatus,
    ImplementationReport,
    ReportError,
    SynthesisReport,
    parse_cosim,
    parse_implementation,
    parse_synthesis,
)
from fpga_hls.toolchain import FLOW_ORDER, Stage, StageExited, StageNotStarted, StageTimedOut
from fpga_hls.verdict import (
    CorrectnessFailed,
    Feasible,
    Infeasible,
    hard_block_overflow,
    judge,
    latency_mismatch,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fpga_hls.devices import Device
    from fpga_hls.toolchain import HlsToolchain, StageRun


class FailureKind(StrEnum):
    """Whose fault a failed stage is; the values match VibeSys's ``EvidenceFailureKind``."""

    WORKLOAD = "workload"
    INFRASTRUCTURE = "infrastructure"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class StageFailure:
    """A stage that failed for a reason other than wrong results or a limit."""

    stage: Stage
    kind: FailureKind
    reason: str


@dataclass(frozen=True)
class CsimPassed:
    """C simulation ran the testbench and it passed."""


@dataclass(frozen=True)
class CosimDone:
    """Co-simulation ran; its report says whether the RTL matched."""

    report: CosimReport


StageResult = CsimPassed | SynthesisReport | CosimDone | ImplementationReport | StageFailure


@dataclass(frozen=True)
class Plan:
    """The stages one entrypoint runs, a prefix of the flow order."""

    stages: tuple[Stage, ...]
    judges: bool
    """Whether the plan ends in a feasibility verdict (measure) or only a pass (check)."""

    def __post_init__(self) -> None:
        """Refuse a plan that skips a stage or judges without a measured latency."""
        if self.stages != FLOW_ORDER[: len(self.stages)] or not self.stages:
            message = f"a plan is a non-empty prefix of the flow order, got {self.stages}"
            raise ValueError(message)
        if self.judges and Stage.COSIM not in self.stages:
            message = "a judging plan needs co-simulation, the only measured latency"
            raise ValueError(message)

    @classmethod
    def check(cls, *, cosim: bool) -> Plan:
        """C simulation, plus synthesis and co-simulation when ``cosim``."""
        stages = FLOW_ORDER[:3] if cosim else FLOW_ORDER[:1]
        return cls(stages=stages, judges=False)

    @classmethod
    def measure(cls, *, implement: bool = True) -> Plan:
        """Every stage, or every stage but implementation."""
        return cls(stages=FLOW_ORDER if implement else FLOW_ORDER[:3], judges=True)


@dataclass(frozen=True)
class CheckPassed:
    """Every stage of a check plan passed."""


Outcome = CheckPassed | Feasible | Infeasible | CorrectnessFailed | StageFailure


@dataclass(frozen=True)
class Stop:
    """The flow is over: the outcome, the reason it stopped, and any notes."""

    outcome: Outcome
    reason: str
    notes: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class RunStage:
    """Run this stage next."""

    stage: Stage


_ERROR_LINE = re.compile(r"^ERROR:.*$", re.MULTILINE)
_LICENSE = re.compile(r"licen[cs]e|HLS 200-1023", re.IGNORECASE)
_TOOL_CRASH = re.compile(
    r"Abnormal program termination|EXCEPTION_ACCESS_VIOLATION|core dumped|"
    r"Segmentation fault|Unexpected exception|Out of memory",
    re.IGNORECASE,
)
# The testbench's own failure (a wrong result or a crash of the compiled candidate)
# and the candidate's compile errors, as C simulation reports them.
_CSIM_CANDIDATE = re.compile(r"SIM 211-100|SIM 211-14|error: |CSim failed", re.IGNORECASE)
_COSIM_FAIL = re.compile(r"C/RTL co-simulation finished: FAIL")
# The simulator could not build its model of the RTL: the generated C failed to compile
# (a toolchain or system-header problem) or the snapshot it should have built is
# missing. Co-simulation then reports FAIL without having run the candidate.
_SIMULATOR_BUILD = re.compile(
    r'XSIM 43-3409|XSIM 43-3915|snapshot name "[^"]*" does not exist', re.IGNORECASE
)
# C simulation's own proof that the testbench ran to completion; it writes no report,
# so this line stands in for one. A tool that failed to start can still exit 0.
_CSIM_DONE = re.compile(r"CSim done with 0 errors")


def _first_errors(log: str, limit: int = 3) -> str:
    lines = _ERROR_LINE.findall(log)
    return " | ".join(line.strip() for line in lines[:limit])


def classify(run: StageRun) -> StageFailure | None:
    """Decide whether a stage failed and whose fault it was; ``None`` means it passed.

    Tool, license and timeout failures are infrastructure and never the candidate's.
    The candidate's errors are workload. A failure that names neither is ambiguous.
    """
    match run:
        case StageNotStarted():
            return StageFailure(run.stage, FailureKind.INFRASTRUCTURE, run.reason)
        case StageTimedOut():
            reason = f"{run.stage} exceeded its {run.limit_seconds:g} s limit"
            return StageFailure(run.stage, FailureKind.INFRASTRUCTURE, reason)
        case StageExited():
            return _exit_failure(run)


def _exit_failure(run: StageExited) -> StageFailure | None:
    errors = _ERROR_LINE.findall(run.log)
    if any(_LICENSE.search(line) for line in errors):
        reason = f"license or part unavailable: {_first_errors(run.log)}"
        return StageFailure(run.stage, FailureKind.INFRASTRUCTURE, reason)
    if run.exit_code == 0:
        return None
    kind, reason = _exit_cause(run, has_errors=bool(errors))
    return StageFailure(run.stage, kind, reason)


def _exit_cause(run: StageExited, *, has_errors: bool) -> tuple[FailureKind, str]:
    """Whose fault a nonzero exit is, checked from the most specific evidence down."""
    if run.stage is Stage.COSIM and (simulator := _SIMULATOR_BUILD.search(run.log)):
        return (
            FailureKind.INFRASTRUCTURE,
            f"{run.stage} simulator could not build the RTL model ({simulator.group(0)}):"
            f" {_first_errors(run.log)}",
        )
    wrong_csim = run.stage is Stage.CSIM and _CSIM_CANDIDATE.search(run.log)
    wrong_cosim = run.stage is Stage.COSIM and _COSIM_FAIL.search(run.log)
    crash = _TOOL_CRASH.search(run.log)
    if wrong_csim or wrong_cosim:
        detail = _first_errors(run.log) or "results differ"
        return FailureKind.WORKLOAD, f"{run.stage} failed: {detail}"
    if crash is not None:
        return (
            FailureKind.INFRASTRUCTURE,
            f"{run.stage} tool crashed ({crash.group(0)}), exit {run.exit_code}",
        )
    if has_errors:
        return FailureKind.WORKLOAD, f"{run.stage} failed: {_first_errors(run.log)}"
    return FailureKind.AMBIGUOUS, f"{run.stage} exited {run.exit_code} without naming an error"


def _csim_result(log: str) -> CsimPassed | StageFailure:
    if _CSIM_DONE.search(log) is None:
        reason = "csim exited cleanly without reporting a finished simulation"
        return StageFailure(Stage.CSIM, FailureKind.INFRASTRUCTURE, reason)
    return CsimPassed()


def observe(run: StageRun, top: str) -> StageResult:
    """Turn a finished stage into its typed result, reading its reports if it passed.

    A stage that exits cleanly but leaves a missing or malformed report is the
    machinery's failure: the report error names the file and the field. C
    simulation writes no report; its log line that the simulation finished
    stands in for one, so a clean exit without it is the machinery's failure too.
    """
    failure = classify(run)
    if failure is not None or not isinstance(run, StageExited):
        return failure or StageFailure(run.stage, FailureKind.AMBIGUOUS, "no exit observed")
    try:
        match run.stage:
            case Stage.CSIM:
                return _csim_result(run.log)
            case Stage.CSYNTH:
                return parse_synthesis(run.solution)
            case Stage.COSIM:
                return CosimDone(parse_cosim(run.solution, top))
            case Stage.IMPL:
                return parse_implementation(run.solution)
    except ReportError as error:
        return StageFailure(run.stage, FailureKind.INFRASTRUCTURE, f"report unusable: {error}")


# Stages that run the testbench: the candidate failing one computed wrong results (or
# did not compile, which also means no correct results).
_CORRECTNESS_STAGES = frozenset({Stage.CSIM, Stage.COSIM})


def _stopped(stage: Stage, why: str) -> str:
    return f"stopped after {stage}: {why}"


def next_step(plan: Plan, device: Device, history: Sequence[StageResult]) -> RunStage | Stop:
    """The next stage to run, or why the flow is over, given the results so far."""
    if history:
        early = _stop_after(plan, device, history[-1])
        if early is not None:
            return early
    if len(history) < len(plan.stages):
        return RunStage(plan.stages[len(history)])
    if not plan.judges:
        return Stop(CheckPassed(), f"passed {', '.join(plan.stages)}")
    return _final_verdict(device, history)


def _stop_after(plan: Plan, device: Device, last: StageResult) -> Stop | None:
    """Why the flow stops right after ``last``, or ``None`` when it goes on."""
    match last:
        case StageFailure(kind=FailureKind.WORKLOAD, stage=stage) if stage in _CORRECTNESS_STAGES:
            failed = CorrectnessFailed(stage=stage, message=last.reason)
            return Stop(failed, _stopped(stage, last.reason))
        case StageFailure():
            return Stop(last, _stopped(last.stage, f"{last.kind}: {last.reason}"))
        case CosimDone(report=CosimReport(status=CosimStatus.FAILED)):
            failed = CorrectnessFailed(stage=Stage.COSIM, message="RTL results differ from C")
            return Stop(failed, _stopped(Stage.COSIM, failed.message))
        case SynthesisReport() if plan.judges:
            overflow = hard_block_overflow(device, last)
            if overflow is not None:
                return Stop(overflow, _stopped(Stage.CSYNTH, overflow.describe()))
    return None


def _final_verdict(device: Device, history: Sequence[StageResult]) -> Stop:
    synthesis = next(r for r in history if isinstance(r, SynthesisReport))
    cosim = next(r for r in history if isinstance(r, CosimDone)).report
    implementation = next((r for r in history if isinstance(r, ImplementationReport)), None)
    if cosim.latency_cycles is None:
        failure = StageFailure(
            Stage.COSIM, FailureKind.INFRASTRUCTURE, "co-simulation passed but measured no latency"
        )
        return Stop(failure, _stopped(Stage.COSIM, failure.reason))
    verdict = judge(device, synthesis, cosim.latency_cycles, implementation)
    mismatch = latency_mismatch(synthesis, cosim.latency_cycles)
    notes = (mismatch,) if mismatch else ()
    if isinstance(verdict, Infeasible):
        return Stop(verdict, f"infeasible by {verdict.evidence}: {verdict.describe()}", notes)
    closest = verdict.closest.describe()
    reason = (
        f"feasible by {verdict.evidence}, {verdict.latency_cycles} cycles; closest limit {closest}"
    )
    return Stop(verdict, reason, notes)


def evaluate(plan: Plan, device: Device, toolchain: HlsToolchain, top: str) -> Stop:
    """Run the plan's stages through ``toolchain`` until the stage machine stops."""
    history: list[StageResult] = []
    while True:
        step = next_step(plan, device, history)
        if isinstance(step, Stop):
            return step
        history.append(observe(toolchain.run(step.stage), top))
