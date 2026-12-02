"""Typed reports plus a device to a verdict.

Public API: ``Limit``, ``Feasible``, ``Infeasible``, ``CorrectnessFailed``,
``Verdict``, ``Evidence``, ``judge``, ``hard_block_overflow``, ``latency_mismatch``.

A design is feasible exactly when every resource class is at or under the device's
capacity and the worst slack is at least zero. Implementation numbers replace
synthesis estimates whenever both exist. An infeasible verdict names the limit it
exceeds by the largest ratio, with the numbers that show it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from fpga_hls.devices import HARD_BLOCKS, ResourceClass

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fpga_hls.devices import Device
    from fpga_hls.reports import ImplementationReport, SynthesisReport

TIMING = "timing"
"""The name of the clock-period limit, beside the resource class names."""


class Evidence(StrEnum):
    """Which numbers a verdict rests on."""

    ESTIMATE = "synthesis estimate"
    IMPLEMENTATION = "implementation"


@dataclass(frozen=True)
class Limit:
    """One bounded quantity: a resource class or the clock period.

    For timing, ``used`` is the achieved clock period and ``capacity`` the target.
    """

    name: str
    used: float
    capacity: float
    unit: str

    @property
    def ratio(self) -> float:
        """Use over capacity; a zero-capacity class is infinitely over when used at all."""
        if self.capacity > 0:
            return self.used / self.capacity
        return math.inf if self.used > 0 else 0.0

    @property
    def exceeded(self) -> bool:
        """Whether use is over capacity; exactly at capacity still fits."""
        return self.used > self.capacity

    def describe(self) -> str:
        """The limit and its numbers, as a stop reason states them."""
        used = _show(self.used)
        capacity = _show(self.capacity)
        if self.name == TIMING:
            return f"timing: achieved period {used} ns, target {capacity} ns"
        return f"{self.name.upper()} {used} of {capacity}"


def _show(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.3f}"


@dataclass(frozen=True)
class Feasible:
    """The design fits the device at the target clock."""

    latency_cycles: int
    target_period_ns: float
    achieved_period_ns: float
    limits: tuple[Limit, ...]
    evidence: Evidence

    @property
    def closest(self) -> Limit:
        """The limit the design is nearest to: the one a faster design would hit first."""
        return max(self.limits, key=lambda limit: limit.ratio)

    @property
    def latency_ns(self) -> float:
        """Measured latency at the task's clock, which the task fixes."""
        return self.latency_cycles * self.target_period_ns


@dataclass(frozen=True)
class Infeasible:
    """The design exceeds at least one limit; ``exceeded`` is ordered worst first."""

    exceeded: tuple[Limit, ...]
    evidence: Evidence

    def __post_init__(self) -> None:
        """Refuse a verdict that names no exceeded limit, or one that is not exceeded."""
        if not self.exceeded or not all(limit.exceeded for limit in self.exceeded):
            message = "an infeasible verdict needs at least one exceeded limit, and only those"
            raise ValueError(message)

    @property
    def binding(self) -> Limit:
        """The limit exceeded by the largest ratio."""
        return self.exceeded[0]

    def describe(self) -> str:
        """Every exceeded limit, worst first."""
        return "; ".join(limit.describe() for limit in self.exceeded)


@dataclass(frozen=True)
class CorrectnessFailed:
    """The design computed wrong results, in C simulation or co-simulation."""

    stage: str
    message: str


Verdict = Feasible | Infeasible | CorrectnessFailed


def _resource_limits(
    device: Device, used: Mapping[ResourceClass, int], classes: frozenset[ResourceClass]
) -> list[Limit]:
    return [
        Limit(name=cls.value, used=used[cls], capacity=device.capacity[cls], unit="count")
        for cls in ResourceClass
        if cls in classes
    ]


def _worst_first(limits: list[Limit]) -> tuple[Limit, ...]:
    return tuple(sorted((x for x in limits if x.exceeded), key=lambda x: x.ratio, reverse=True))


def hard_block_overflow(device: Device, synthesis: SynthesisReport) -> Infeasible | None:
    """An early verdict from synthesis estimates of hard blocks (DSP, BRAM, URAM) alone.

    Synthesis binds hard blocks exactly, so an overflow here is final and the slow
    stages need not run. Fabric estimates (LUT, FF) are often pessimistic, so they wait
    for implementation.
    """
    exceeded = _worst_first(_resource_limits(device, synthesis.resources, HARD_BLOCKS))
    if not exceeded:
        return None
    return Infeasible(exceeded=exceeded, evidence=Evidence.ESTIMATE)


def judge(
    device: Device,
    synthesis: SynthesisReport,
    latency_cycles: int,
    implementation: ImplementationReport | None,
) -> Feasible | Infeasible:
    """Decide feasibility, preferring implementation numbers to synthesis estimates."""
    target = synthesis.target_period_ns
    if implementation is not None:
        used, period, evidence = (
            implementation.resources,
            implementation.achieved_period_ns,
            Evidence.IMPLEMENTATION,
        )
    else:
        used, period, evidence = (
            synthesis.resources,
            synthesis.estimated_period_ns,
            Evidence.ESTIMATE,
        )
    limits = [
        *_resource_limits(device, used, frozenset(ResourceClass)),
        Limit(name=TIMING, used=period, capacity=target, unit="ns"),
    ]
    exceeded = _worst_first(limits)
    if exceeded:
        return Infeasible(exceeded=exceeded, evidence=evidence)
    return Feasible(
        latency_cycles=latency_cycles,
        target_period_ns=target,
        achieved_period_ns=period,
        limits=tuple(limits),
        evidence=evidence,
    )


# Co-simulation counts from start to done, synthesis from the first state, so the
# two differ by a few cycles on every design; beyond this they disagree for real.
MISMATCH_CYCLES = 8
MISMATCH_FRACTION = 0.05


def latency_mismatch(synthesis: SynthesisReport, measured_cycles: int) -> str | None:
    """Explain why measured latency falls outside the synthesis bounds, if it does.

    A mismatch usually means a trip-count hint disagrees with the real loop bounds.
    The measured number is what counts either way; this only flags the disagreement.
    """
    best, worst = synthesis.latency_best, synthesis.latency_worst
    if best is None or worst is None:
        return None
    slack = max(MISMATCH_CYCLES, MISMATCH_FRACTION * worst)
    if best - slack <= measured_cycles <= worst + slack:
        return None
    return (
        f"co-simulation measured {measured_cycles} cycles, outside the synthesis "
        f"estimate {best}..{worst}; check trip-count hints against the real loop bounds"
    )
