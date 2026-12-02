"""The fpga-hls evaluator against real Vitis: level 4 of its verification ladder.

Runs each known-outcome design through ``VitisHlsToolchain`` and checks that the real
tools reach the design's known outcome, and that replaying its committed recording
reaches the same one, so the deterministic tests replay what the tools really do.
One test runs the ``measure`` entrypoint as a subprocess to prove the wiring.

Opt in with ``VIBESYS_REAL_VITIS=1`` on a host with a licensed Vitis on PATH. A full
pass takes about half an hour (implementation runs Vivado place and route).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from fpga_hls import (
    CorrectnessFailed,
    Feasible,
    Infeasible,
    RecordedHlsToolchain,
    Stop,
    VitisHlsToolchain,
    device,
    evaluate,
)
from tests.evaluators.fpga_hls.catalog import designs

from vs_evaluator_protocol.api import parse_records, read_measurement

if TYPE_CHECKING:
    from pathlib import Path

    from tests.evaluators.fpga_hls.catalog import Design

pytestmark = pytest.mark.skipif(
    os.environ.get("VIBESYS_REAL_VITIS") != "1" or shutil.which("vitis-run") is None,
    reason="needs VIBESYS_REAL_VITIS=1 and a licensed vitis-run on PATH",
)

_ENTRY = "resources/evaluators/fpga-hls/fpga_hls_eval.py"


def _shape(stop: Stop) -> tuple[str, str | None]:
    """What must agree between the real tools and the replay: the outcome and its limit."""
    outcome = stop.outcome
    if isinstance(outcome, Infeasible):
        return ("infeasible", outcome.binding.name)
    if isinstance(outcome, CorrectnessFailed):
        return ("correctness_failed", str(outcome.stage))
    return (type(outcome).__name__, None)


@pytest.mark.parametrize("design", designs(), ids=lambda d: d.name)
def test_real_vitis_reaches_the_known_outcome_and_the_recording_agrees(
    design: Design, tmp_path: Path
) -> None:
    target = device(design.part)
    real = evaluate(
        design.plan(), target, VitisHlsToolchain(design.job(), tmp_path / "work"), design.top
    )
    replay = RecordedHlsToolchain(design.recording, tmp_path / "replay", design.top)
    recorded = evaluate(design.plan(), target, replay, design.top)
    assert _shape(real) == _shape(recorded), (real.reason, recorded.reason)
    expect = design.expect
    if expect.outcome == "feasible":
        assert isinstance(real.outcome, Feasible), real.reason
    else:
        assert _shape(real) == (expect.outcome, expect.binding or expect.stage), real.reason


def test_the_measure_entrypoint_writes_a_result_row(tmp_path: Path) -> None:
    design = next(d for d in designs() if d.name == "vadd_fits")
    output = tmp_path / "result.jsonl"
    argv = [sys.executable, _ENTRY, "measure", "--top", design.top]
    argv += ["--kernel", str(design.kernel), "--testbench", str(design.testbench)]
    argv += ["--part", design.part, "--clock-ns", str(design.clock_period_ns)]
    argv += ["--work-dir", str(tmp_path / "work"), "--vs-output", str(output)]
    # Bounded by the evaluator's own per-stage limits; this only guards against a hang.
    completed = subprocess.run(  # noqa: S603  # lint-waiver: LW-464006 [S603]; the real tier runs the entrypoint as VibeSys would, with a fixed argv and no shell.
        argv, capture_output=True, text=True, check=False, timeout=7200
    )
    assert completed.returncode == 0, completed.stderr
    measurement = read_measurement(parse_records(output.read_text(encoding="utf-8")))
    assert measurement.values is not None
    assert measurement.values["latency_cycles"] > 0
