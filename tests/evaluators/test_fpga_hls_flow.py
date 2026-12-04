"""The fpga-hls evaluator's stage machine, fault classification and result protocol.

Levels 2 and 3 of the verification ladder (resources/evaluators/fpga-hls/DESIGN.md):
every known-outcome design replayed from its recording reaches its known outcome,
and every injected tool fault, at every stage, is infrastructure and never a verdict
about the candidate. No Vitis runs here.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from fpga_hls import (
    FLOW_ORDER,
    CheckExit,
    CorrectnessFailed,
    Evidence,
    FailureKind,
    Fault,
    Feasible,
    Infeasible,
    RecordedHlsToolchain,
    Stage,
    StageExited,
    StageFailure,
    Stop,
    classify,
    device,
    evaluate,
    main,
    records,
)
from hypothesis import assume, given
from hypothesis import strategies as st
from tests.evaluators.fpga_hls.catalog import designs

from vs_evaluator_protocol.api import ErrorKind, parse_records, read_measurement

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from fpga_hls import HlsToolchain, StageRun
    from tests.evaluators.fpga_hls.catalog import Design

DESIGNS = designs()
_RECORDED = tuple(d for d in DESIGNS if d.recording.is_dir())
_REPORT_FAULTS = frozenset({Fault.PARTIAL_REPORTS, Fault.MISSING_REPORTS})


class _Counting:
    """Passes stages through to a toolchain and remembers which ones ran."""

    def __init__(self, inner: HlsToolchain) -> None:
        self.inner = inner
        self.ran: list[Stage] = []

    def run(self, stage: Stage) -> StageRun:
        self.ran.append(stage)
        return self.inner.run(stage)


def _replay(
    design: Design, scratch: Path, faults: Mapping[Stage, Fault] | None = None
) -> tuple[Stop, list[Stage]]:
    toolchain = _Counting(RecordedHlsToolchain(design.recording, scratch, design.top, faults))
    stop = evaluate(design.plan(), device(design.part), toolchain, design.top)
    return stop, toolchain.ran


def _stream(stop: Stop) -> str:
    return "".join(json.dumps(record) + "\n" for record in records(stop))


def _assume_the_fault_has_something_to_damage(stage: Stage, fault: Fault) -> None:
    """C simulation writes no reports, so a damaged-report fault there changes nothing."""
    assume(not (stage is Stage.CSIM and fault in _REPORT_FAULTS))


def test_every_known_outcome_design_has_a_recording() -> None:
    missing = [d.name for d in DESIGNS if not d.recording.is_dir()]
    assert not missing, f"record them with tests/evaluators/fpga_hls/record_fixtures.py: {missing}"


@pytest.mark.parametrize("design", _RECORDED, ids=lambda d: d.name)
def test_a_replayed_design_reaches_its_known_outcome(design: Design, tmp_path: Path) -> None:
    stop, _ = _replay(design, tmp_path)
    outcome, expect = stop.outcome, design.expect
    match expect.outcome:
        case "feasible":
            assert isinstance(outcome, Feasible), stop.reason
            assert outcome.evidence is Evidence.IMPLEMENTATION
        case "infeasible":
            assert isinstance(outcome, Infeasible), stop.reason
            assert outcome.binding.name == expect.binding
        case "correctness_failed":
            assert isinstance(outcome, CorrectnessFailed), stop.reason
            assert outcome.stage == expect.stage
        case other:
            pytest.fail(f"unknown expected outcome {other!r}")


def test_a_dsp_overflow_stops_after_synthesis_without_running_the_slow_stages(
    tmp_path: Path,
) -> None:
    design = next(d for d in _RECORDED if d.expect.binding == "dsp")
    stop, ran = _replay(design, tmp_path)
    assert ran == [Stage.CSIM, Stage.CSYNTH]
    assert stop.reason.startswith("stopped after csynth: DSP ")


@given(
    design=st.sampled_from(_RECORDED),
    stage=st.sampled_from(FLOW_ORDER),
    fault=st.sampled_from(Fault),
)
def test_a_tool_fault_at_any_stage_is_infrastructure_never_a_verdict(
    design: Design, stage: Stage, fault: Fault, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _assume_the_fault_has_something_to_damage(stage, fault)
    scratch = tmp_path_factory.mktemp("faults")
    clean, clean_ran = _replay(design, scratch)
    stop, ran = _replay(design, scratch, {stage: fault})
    if stage not in clean_ran:
        assert stop.outcome == clean.outcome
        return
    assert isinstance(stop.outcome, StageFailure)
    assert stop.outcome.kind is FailureKind.INFRASTRUCTURE
    assert stop.outcome.stage is stage
    assert ran == clean_ran[: clean_ran.index(stage) + 1]
    assert stop.reason.startswith(f"stopped after {stage}: infrastructure: ")


# --- classification ---------------------------------------------------------------

_LOG_LINES = st.lists(
    st.sampled_from(
        [
            "INFO: [HLS 200-10] Running",
            "WARNING: [HLS 200-2182] project note",
            "ERROR: [SIM 211-100] 'csim_design' failed: nonzero return value.",
            "ERROR: [HLS 207-3776] use of undeclared identifier 'x'",
            "INFO: [Common 17-349] Got license for feature 'Synthesis'",
            "*** C/RTL co-simulation finished: FAIL ***",
            "Abnormal program termination (11)",
        ]
    ),
    max_size=6,
)


@given(
    stage=st.sampled_from(FLOW_ORDER),
    before=_LOG_LINES,
    after=_LOG_LINES,
    exit_code=st.integers(-20, 255),
)
def test_a_license_error_is_infrastructure_whatever_else_the_log_says(
    stage: Stage,
    before: list[str],
    after: list[str],
    exit_code: int,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    license_line = "ERROR: [HLS 200-1023] Part 'x' does not have an appropriate license."
    log = "\n".join([*before, license_line, *after])
    run = StageExited(stage, exit_code, log, tmp_path_factory.mktemp("sol"))
    failure = classify(run)
    assert failure is not None
    assert failure.kind is FailureKind.INFRASTRUCTURE


@given(stage=st.sampled_from(FLOW_ORDER), lines=_LOG_LINES)
def test_a_clean_exit_without_a_license_error_passes(
    stage: Stage, lines: list[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    run = StageExited(stage, 0, "\n".join(lines), tmp_path_factory.mktemp("sol"))
    assert classify(run) is None


@given(stage=st.sampled_from(FLOW_ORDER), lines=_LOG_LINES)
def test_an_informational_license_line_is_not_a_license_failure(
    stage: Stage, lines: list[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    log = "\n".join([*lines, "INFO: [Common 17-349] Got license for feature 'Implementation'"])
    run = StageExited(stage, 1, log, tmp_path_factory.mktemp("sol"))
    failure = classify(run)
    assert failure is not None
    assert not failure.reason.startswith("license")


# Real logs from a host whose Vitis could not start its Tcl interpreter (a missing
# libncurses.so.5): vitis-run printed this and exited 0 without running anything.
_TOOL_DID_NOT_START = """\
****** vitis-run v2026.1 (64-bit)
application-specific initialization failed: couldn't load file "libxv_commontasks.so": \
libncurses.so.5: cannot open shared object file: No such file or directory
  **** HLS Build v2026.1 6493734
INFO: [vitis-run 60-791] Total elapsed time: 0h 0m 0s
"""

# Real co-simulation log from a host whose bundled gcc could not find the system C
# headers: the simulator never built the RTL model, and the flow then reports FAIL.
_SIMULATOR_NOT_BUILT = """\
Compiling module xil_defaultlib.apatb_matmul_top
ERROR: [XSIM 43-3409] Failed to compile generated C file xsim.dir/matmul/obj/xsim_20.c.
ERROR: [XSIM 43-3915] Encountered a fatal error. Cannot continue. Exiting...
ERROR: Please check the snapshot name which is created during 'xelab',the current \
snapshot name "xsim.dir/matmul/xsimk" does not exist
ERROR: [COSIM 212-4] *** C/RTL co-simulation finished: FAIL ***
command 'ap_source' returned error code
"""


class _Replacing:
    """Replays a recorded design, except that *stage* exits with *exit_code* and *log*."""

    def __init__(
        self, inner: HlsToolchain, stage: Stage, exit_code: int, log: str, scratch: Path
    ) -> None:
        self.inner = inner
        self.stage = stage
        self.exit_code = exit_code
        self.log = log
        self.scratch = scratch
        self.ran: list[Stage] = []

    def run(self, stage: Stage) -> StageRun:
        self.ran.append(stage)
        if stage is self.stage:
            return StageExited(stage, self.exit_code, self.log, self.scratch)
        return self.inner.run(stage)


def _replay_replacing(
    stage: Stage, exit_code: int, log: str, scratch: Path
) -> tuple[Stop, list[Stage]]:
    design = next(d for d in _RECORDED if d.expect.outcome == "feasible")
    recorded = RecordedHlsToolchain(design.recording, scratch, design.top)
    toolchain = _Replacing(recorded, stage, exit_code, log, scratch)
    stop = evaluate(design.plan(), device(design.part), toolchain, design.top)
    return stop, toolchain.ran


def test_a_csim_that_exits_cleanly_without_running_the_testbench_is_infrastructure(
    tmp_path: Path,
) -> None:
    stop, ran = _replay_replacing(Stage.CSIM, 0, _TOOL_DID_NOT_START, tmp_path)

    assert ran == [Stage.CSIM]
    assert isinstance(stop.outcome, StageFailure)
    assert stop.outcome.kind is FailureKind.INFRASTRUCTURE
    measurement = read_measurement(parse_records(_stream(stop)))
    assert measurement.error_kind is ErrorKind.TRANSIENT


@given(lines=_LOG_LINES)
def test_a_clean_csim_passes_only_with_its_finished_simulation_line(
    lines: list[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    assume(not any("ERROR" in line or "Abnormal" in line for line in lines))
    scratch = tmp_path_factory.mktemp("csim")
    done = "INFO: [SIM 211-1] CSim done with 0 errors."

    _, ran_with_line = _replay_replacing(Stage.CSIM, 0, "\n".join([*lines, done]), scratch)
    without_line, ran_without_line = _replay_replacing(Stage.CSIM, 0, "\n".join(lines), scratch)

    assert ran_with_line[:2] == [Stage.CSIM, Stage.CSYNTH]
    assert ran_without_line == [Stage.CSIM]
    assert isinstance(without_line.outcome, StageFailure)
    assert without_line.outcome.kind is FailureKind.INFRASTRUCTURE


def test_a_cosim_whose_simulator_was_never_built_is_infrastructure_not_wrong_results(
    tmp_path: Path,
) -> None:
    stop, ran = _replay_replacing(Stage.COSIM, 1, _SIMULATOR_NOT_BUILT, tmp_path)

    assert ran == [Stage.CSIM, Stage.CSYNTH, Stage.COSIM]
    assert isinstance(stop.outcome, StageFailure)
    assert stop.outcome.kind is FailureKind.INFRASTRUCTURE
    assert "XSIM 43-3409" in stop.reason
    measurement = read_measurement(parse_records(_stream(stop)))
    assert measurement.error_kind is ErrorKind.TRANSIENT


# --- protocol ---------------------------------------------------------------------


@pytest.mark.parametrize("design", _RECORDED, ids=lambda d: d.name)
def test_a_measure_stream_is_valid_protocol_and_classifies_the_failure(
    design: Design, tmp_path: Path
) -> None:
    stop, _ = _replay(design, tmp_path)
    measurement = read_measurement(parse_records(_stream(stop)))
    if isinstance(stop.outcome, Feasible):
        assert measurement.values is not None
        assert measurement.values["latency_cycles"] == stop.outcome.latency_cycles
    else:
        assert measurement.error_kind is ErrorKind.REQUIREMENT_NOT_MET
        assert measurement.failure is not None
        assert measurement.failure.startswith(stop.reason)


@given(
    design=st.sampled_from(_RECORDED),
    stage=st.sampled_from(FLOW_ORDER),
    fault=st.sampled_from(Fault),
)
def test_a_tool_fault_reaches_the_protocol_as_transient(
    design: Design, stage: Stage, fault: Fault, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _assume_the_fault_has_something_to_damage(stage, fault)
    stop, ran = _replay(design, tmp_path_factory.mktemp("faults"), {stage: fault})
    if stage not in ran:
        return
    measurement = read_measurement(parse_records(_stream(stop)))
    assert measurement.error_kind is ErrorKind.TRANSIENT


def test_an_unknown_part_is_a_usage_error_before_any_tool_runs(tmp_path: Path) -> None:
    kernel = tmp_path / "k.cpp"
    kernel.write_text("void k() {}\n", encoding="utf-8")
    argv = ["check", "--top", "k", "--kernel", str(kernel), "--testbench", str(kernel)]
    argv += ["--part", "xc7z020clg400-1", "--clock-ns", "10"]
    argv += ["--vitis-run", str(tmp_path / "never-run")]
    assert main(argv) == CheckExit.USAGE


@given(
    files=st.lists(st.sampled_from(["k.h", "notes.md", "k.hpp", "build.tcl"]), unique=True),
)
def test_a_candidate_directory_without_sources_is_the_candidate_failure(
    files: list[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Headers and other files are not kernel sources; with none, no tool runs."""
    workspace = tmp_path_factory.mktemp("workspace")
    (workspace / "src").mkdir()
    for name in files:
        (workspace / "src" / name).write_text("// not a source\n", encoding="utf-8")
    output = workspace / "result.jsonl"
    argv = ["measure", "--top", "k", "--workspace", str(workspace), "--kernel-dir", "src"]
    argv += ["--testbench", str(workspace / "tb.cpp"), "--part", "xc7a35tcpg236-1"]
    argv += ["--clock-ns", "10", "--vitis-run", str(workspace / "never-run")]
    argv += ["--vs-output", str(output)]
    assert main(argv) == 1
    measurement = read_measurement(parse_records(output.read_text(encoding="utf-8")))
    assert measurement.error_kind is ErrorKind.REQUIREMENT_NOT_MET
    assert measurement.requirement == "correct-results"


def test_a_kernel_directory_needs_a_workspace(tmp_path: Path) -> None:
    argv = ["check", "--top", "k", "--kernel-dir", "src", "--testbench", str(tmp_path)]
    argv += ["--part", "xc7a35tcpg236-1", "--clock-ns", "10"]
    assert main(argv) == CheckExit.USAGE
