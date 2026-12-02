"""The fpga-hls evaluator's known-outcome designs and their recordings.

Each design under ``designs/`` has a kernel, a ``design.json`` naming its top function,
testbench (under ``shared/``), part, clock, plan and expected outcome. ``recorded/``
holds what the real tools did with each, captured by ``record_fixtures.py``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from fpga_hls import HlsJob, Plan

HERE = Path(__file__).parent
DESIGNS = HERE / "designs"
SHARED = HERE / "shared"
RECORDED = HERE / "recorded"


@dataclass(frozen=True)
class Expectation:
    outcome: str
    binding: str | None = None
    stage: str | None = None


@dataclass(frozen=True)
class Design:
    name: str
    top: str
    kernel: Path
    testbench: Path
    part: str
    clock_period_ns: float
    plan_name: str
    expect: Expectation

    @property
    def recording(self) -> Path:
        return RECORDED / self.name

    def plan(self) -> Plan:
        return Plan.measure() if self.plan_name == "measure" else Plan.check(cosim=False)

    def job(self) -> HlsJob:
        return HlsJob(
            top=self.top,
            kernel_sources=(self.kernel,),
            testbench_sources=(self.testbench,),
            part=self.part,
            clock_period_ns=self.clock_period_ns,
        )


def designs() -> tuple[Design, ...]:
    """Every known-outcome design, sorted by name."""
    found = []
    for directory in sorted(p for p in DESIGNS.iterdir() if p.is_dir()):
        spec = json.loads((directory / "design.json").read_text(encoding="utf-8"))
        found.append(
            Design(
                name=directory.name,
                top=spec["top"],
                kernel=directory / "kernel.cpp",
                testbench=SHARED / spec["testbench"],
                part=spec["part"],
                clock_period_ns=float(spec["clock_period_ns"]),
                plan_name=spec["plan"],
                expect=Expectation(**spec["expect"]),
            )
        )
    return tuple(found)
