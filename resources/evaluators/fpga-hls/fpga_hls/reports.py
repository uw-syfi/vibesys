"""Raw Vitis report files to typed numbers.

Public API: ``SynthesisReport``, ``CosimReport``, ``ImplementationReport``,
``ReportError``, ``parse_synthesis``, ``parse_cosim``, ``parse_implementation``,
``REPORT_FILES``.

Every parser takes the solution directory a stage left behind. A missing file, a
missing field or a field that is not a number raises ``ReportError`` naming the file
and the field; nothing is ever read as a silent zero.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

from fpga_hls.devices import ResourceClass

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


class ReportError(Exception):
    """A report file or one of its fields is missing or malformed."""

    def __init__(self, path: str, field: str, problem: str) -> None:
        """Name the report ``path``, its ``field``, and what is wrong with it."""
        self.path = path
        self.field = field
        super().__init__(f"{path}: field {field!r} {problem}")


# Paths relative to the solution directory. Implementation reports are named after
# the RTL language the evaluator exports; it always exports Verilog.
SYNTHESIS_XML = "syn/report/csynth.xml"
IMPLEMENTATION_XML = "impl/report/verilog/export_impl.xml"


def cosim_report(top: str) -> str:
    """The co-simulation report path for top function ``top``."""
    return f"sim/report/{top}_cosim.rpt"


def report_files(top: str) -> tuple[str, ...]:
    """Every report path a parser reads, relative to the solution directory."""
    return (SYNTHESIS_XML, cosim_report(top), IMPLEMENTATION_XML)


@dataclass(frozen=True)
class SynthesisReport:
    """C synthesis estimates.

    Latency bounds are ``None`` when the tool could not bound them (a loop whose trip
    count depends on data); the measured latency then comes only from co-simulation.
    """

    target_period_ns: float
    estimated_period_ns: float
    latency_best: int | None
    latency_worst: int | None
    resources: Mapping[ResourceClass, int]


class CosimStatus(StrEnum):
    """Whether the generated RTL reproduced the C testbench's results."""

    PASSED = "pass"
    FAILED = "fail"


@dataclass(frozen=True)
class CosimReport:
    """Co-simulation of the generated RTL against the testbench."""

    status: CosimStatus
    latency_cycles: int | None


@dataclass(frozen=True)
class ImplementationReport:
    """Placed-and-routed resource use and timing."""

    resources: Mapping[ResourceClass, int]
    worst_slack_ns: float
    achieved_period_ns: float


_SYNTH_RESOURCE_TAGS = {
    ResourceClass.LUT: "LUT",
    ResourceClass.FF: "FF",
    ResourceClass.DSP: "DSP",
    ResourceClass.BRAM_18K: "BRAM_18K",
    ResourceClass.URAM: "URAM",
}

_IMPL_RESOURCE_TAGS = {
    ResourceClass.LUT: "LUT",
    ResourceClass.FF: "FF",
    ResourceClass.DSP: "DSP",
    ResourceClass.BRAM_18K: "BRAM",
    ResourceClass.URAM: "URAM",
}


def _load_xml(solution: Path, relative: str) -> ET.Element:
    path = solution / relative
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise ReportError(relative, "<file>", "is missing: the file does not exist") from None
    try:
        # lint-waiver: LW-464002 [S314]; reports are written by the operator's Vitis install,
        # > which the candidate cannot reach. defusedxml would be the evaluator's only
        # > third-party dependency, and it must run with the bare python3 a Vitis host has.
        return ET.fromstring(text)  # noqa: S314
    except ET.ParseError as error:
        raise ReportError(relative, "<file>", f"is not well-formed XML ({error})") from None


def _text(root: ET.Element, relative: str, xpath: str) -> str:
    node = root.find(xpath)
    if node is None or node.text is None or not node.text.strip():
        raise ReportError(relative, xpath, "is missing")
    return node.text.strip()


def _number(root: ET.Element, relative: str, xpath: str) -> float:
    raw = _text(root, relative, xpath)
    try:
        value = float(raw)
    except ValueError:
        raise ReportError(relative, xpath, f"is not a number: {raw!r}") from None
    if not math.isfinite(value):
        raise ReportError(relative, xpath, f"is not finite: {raw!r}")
    return value


def _count(root: ET.Element, relative: str, xpath: str) -> int:
    raw = _text(root, relative, xpath)
    if not raw.isdigit():
        raise ReportError(relative, xpath, f"is not a non-negative integer: {raw!r}")
    return int(raw)


def _bound(root: ET.Element, relative: str, xpath: str) -> int | None:
    raw = _text(root, relative, xpath)
    if raw == "undef":
        return None
    if not raw.isdigit():
        raise ReportError(relative, xpath, f"is neither a cycle count nor 'undef': {raw!r}")
    return int(raw)


def parse_synthesis(solution: Path) -> SynthesisReport:
    """Read the C synthesis summary of the top function."""
    rel = SYNTHESIS_XML
    root = _load_xml(solution, rel)
    latency = "PerformanceEstimates/SummaryOfOverallLatency"
    return SynthesisReport(
        target_period_ns=_number(root, rel, "UserAssignments/TargetClockPeriod"),
        estimated_period_ns=_number(
            root, rel, "PerformanceEstimates/SummaryOfTimingAnalysis/EstimatedClockPeriod"
        ),
        latency_best=_bound(root, rel, f"{latency}/Best-caseLatency"),
        latency_worst=_bound(root, rel, f"{latency}/Worst-caseLatency"),
        resources=MappingProxyType(
            {
                cls: _count(root, rel, f"AreaEstimates/Resources/{tag}")
                for cls, tag in _SYNTH_RESOURCE_TAGS.items()
            }
        ),
    )


# The Verilog row of the co-simulation table: RTL, status, then latency min/avg/max.
_COSIM_ROW = re.compile(
    r"^\|\s*Verilog\s*\|\s*(?P<status>\w+)\s*\|\s*(?P<min>\w+)\s*\|\s*(?P<avg>\w+)\s*\|\s*(?P<max>\w+)\s*\|",
    re.MULTILINE,
)


def parse_cosim(solution: Path, top: str) -> CosimReport:
    """Read the Verilog row of the co-simulation report.

    The latency is the worst case over the testbench's calls, so a design cannot look
    faster by being fast on only some inputs.
    """
    rel = cosim_report(top)
    try:
        text = (solution / rel).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise ReportError(rel, "<file>", "is missing: the file does not exist") from None
    match = _COSIM_ROW.search(text)
    if match is None:
        raise ReportError(rel, "Verilog row", "is missing")
    status_text = match["status"].lower()
    if status_text not in {s.value for s in CosimStatus}:
        raise ReportError(rel, "Verilog status", f"is neither Pass nor Fail: {match['status']!r}")
    status = CosimStatus(status_text)
    worst = match["max"]
    if worst == "NA":
        if status is CosimStatus.PASSED:
            raise ReportError(rel, "Verilog latency max", "is NA on a passing run")
        return CosimReport(status=status, latency_cycles=None)
    if not worst.isdigit():
        raise ReportError(rel, "Verilog latency max", f"is not a cycle count: {worst!r}")
    return CosimReport(status=status, latency_cycles=int(worst))


def parse_implementation(solution: Path) -> ImplementationReport:
    """Read post-route resource use and timing of the exported design."""
    rel = IMPLEMENTATION_XML
    root = _load_xml(solution, rel)
    resources = MappingProxyType(
        {
            cls: _count(root, rel, f"AreaReport/Resources/{tag}")
            for cls, tag in _IMPL_RESOURCE_TAGS.items()
        }
    )
    target = _number(root, rel, "TimingReport/TargetClockPeriod")
    slack = _number(root, rel, "TimingReport/WNS_FINAL")
    return ImplementationReport(
        resources=resources,
        worst_slack_ns=slack,
        achieved_period_ns=target - slack,
    )
