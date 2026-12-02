"""The fpga-hls evaluator's pure core: device table, report parsers and verdict.

Levels 1 and 2 of the evaluator's verification ladder (resources/evaluators/fpga-hls/
DESIGN.md): typed values that refuse what they do not list, and parser and verdict
properties over recorded reports and generated numbers. No Vitis runs here.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

import pytest
from fpga_hls import (
    DEVICES,
    Device,
    Evidence,
    Feasible,
    ImplementationReport,
    Infeasible,
    ReportError,
    ResourceClass,
    SynthesisReport,
    UnknownDeviceError,
    device,
    hard_block_overflow,
    judge,
    latency_mismatch,
    parse_implementation,
    parse_synthesis,
)
from hypothesis import given
from hypothesis import strategies as st
from tests.evaluators.fpga_hls.catalog import RECORDED

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

# Every recorded stage directory that holds a given report file.
_SYNTH = sorted(p.parent for p in RECORDED.glob("*/csynth/solution"))
_COSIM = sorted(p.parent for p in RECORDED.glob("*/cosim/solution"))
_IMPL = sorted(p.parent for p in RECORDED.glob("*/impl/solution"))
_SYNTH_XML = "syn/report/csynth.xml"
_IMPL_XML = "impl/report/verilog/export_impl.xml"


def _design_of(stage_dir: Path) -> str:
    return stage_dir.parent.name


# --- devices -----------------------------------------------------------------------


@given(st.text())
def test_the_device_table_refuses_every_part_it_does_not_list(part: str) -> None:
    if part in DEVICES:
        assert device(part).part == part
    else:
        with pytest.raises(UnknownDeviceError, match="not in the device table"):
            device(part)


def test_the_basys3_part_is_listed_with_its_90_dsps() -> None:
    artix = device("xc7a35tcpg236-1")
    assert artix.capacity[ResourceClass.DSP] == 90
    assert set(artix.capacity) == set(ResourceClass)


def test_a_device_without_a_capacity_for_every_class_is_refused() -> None:
    with pytest.raises(ValueError, match="no capacity for"):
        Device(part="p", description="d", capacity={ResourceClass.LUT: 1})


# --- parsers -----------------------------------------------------------------------


def test_recordings_cover_every_report_parser() -> None:
    assert _SYNTH, "no recorded synthesis reports"
    assert _COSIM, "no recorded co-simulation reports"
    assert _IMPL, "no recorded implementation reports"


@pytest.mark.parametrize("stage_dir", _SYNTH, ids=_design_of)
def test_recorded_synthesis_reports_parse_to_positive_numbers(stage_dir: Path) -> None:
    report = parse_synthesis(stage_dir / "solution")
    assert report.target_period_ns > 0
    assert report.estimated_period_ns > 0
    assert set(report.resources) == set(ResourceClass)


@pytest.mark.parametrize("stage_dir", _IMPL, ids=_design_of)
def test_recorded_implementation_reports_parse_with_slack_from_the_period(
    stage_dir: Path,
) -> None:
    report = parse_implementation(stage_dir / "solution")
    assert set(report.resources) == set(ResourceClass)
    assert math.isfinite(report.worst_slack_ns)
    assert report.achieved_period_ns > 0


_XML_PARSERS: list[tuple[Callable[[Path], object], str, list[Path]]] = [
    (parse_synthesis, _SYNTH_XML, _SYNTH),
    (parse_implementation, _IMPL_XML, _IMPL),
]


@pytest.mark.parametrize(
    ("parse", "relative", "stage_dirs"),
    [pytest.param(*entry, id=entry[1].split("/")[0]) for entry in _XML_PARSERS],
)
@given(data=st.data())
def test_a_truncated_xml_report_fails_naming_its_file(
    parse: Callable[[Path], object],
    relative: str,
    stage_dirs: list[Path],
    data: st.DataObject,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    stage_dir = data.draw(st.sampled_from(stage_dirs))
    content = (stage_dir / "solution" / relative).read_bytes()
    # Cut inside the document: dropping only trailing whitespace leaves it complete.
    cut = data.draw(st.integers(min_value=0, max_value=len(content.rstrip()) - 1))
    solution = tmp_path_factory.mktemp("truncated")
    target = solution / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(content[:cut])
    with pytest.raises(ReportError) as raised:
        parse(solution)
    assert raised.value.path == relative


_SYNTH_FIELDS = (
    "TargetClockPeriod",
    "EstimatedClockPeriod",
    "Best-caseLatency",
    "Worst-caseLatency",
    "DSP",
    "FF",
    "LUT",
    "BRAM_18K",
    "URAM",
)


def _with_synthesis_text(text: str, root: Path) -> Path:
    report = root / _SYNTH_XML
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize("tag", _SYNTH_FIELDS)
def test_a_synthesis_report_missing_a_field_names_that_field(tag: str, tmp_path: Path) -> None:
    text = (_SYNTH[0] / "solution" / _SYNTH_XML).read_text(encoding="utf-8")
    # Drop the first occurrence, which is the one the parser reads for each tag.
    stripped, count = re.subn(rf"<{tag}>[^<]*</{tag}>", "", text, count=1)
    assert count == 1
    with pytest.raises(ReportError, match=re.escape(tag)):
        parse_synthesis(_with_synthesis_text(stripped, tmp_path))


@given(raw=st.sampled_from(["", "abc", "-3", "1.5", "nan", "0x10"]))
def test_a_non_numeric_resource_count_is_never_read_as_zero(
    raw: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    text = (_SYNTH[0] / "solution" / _SYNTH_XML).read_text(encoding="utf-8")
    broken = re.sub(r"<DSP>[^<]*</DSP>", f"<DSP>{raw}</DSP>", text, count=1)
    root = tmp_path_factory.mktemp("synth")
    with pytest.raises(ReportError, match="DSP"):
        parse_synthesis(_with_synthesis_text(broken, root))


# --- verdict -----------------------------------------------------------------------

_DEVICES = st.sampled_from(sorted(DEVICES.values(), key=lambda d: d.part))


def _usage(target: Device) -> st.SearchStrategy[Mapping[ResourceClass, int]]:
    """Use per class from zero to twice capacity, so both sides of every limit appear."""
    return st.fixed_dictionaries(
        {cls: st.integers(0, 2 * max(cap, 1)) for cls, cap in target.capacity.items()}
    )


Reports = tuple[Device, SynthesisReport, ImplementationReport | None]


@st.composite
def _reports(draw: st.DrawFn) -> Reports:
    target = draw(_DEVICES)
    period = draw(st.floats(1.0, 20.0))
    synth = SynthesisReport(
        target_period_ns=period,
        estimated_period_ns=draw(st.floats(0.5, 40.0)),
        latency_best=None,
        latency_worst=None,
        resources=draw(_usage(target)),
    )
    implementation = None
    if draw(st.booleans()):
        slack = draw(st.floats(-period, period))
        implementation = ImplementationReport(
            resources=draw(_usage(target)),
            worst_slack_ns=slack,
            achieved_period_ns=period - slack,
        )
    return target, synth, implementation


@given(_reports(), st.integers(1, 10**6))
def test_feasible_exactly_when_every_class_fits_and_slack_is_non_negative(
    reports: Reports, cycles: int
) -> None:
    target, synth, implementation = reports
    verdict = judge(target, synth, cycles, implementation)
    used = implementation.resources if implementation else synth.resources
    period = implementation.achieved_period_ns if implementation else synth.estimated_period_ns
    fits = all(used[cls] <= target.capacity[cls] for cls in ResourceClass)
    meets = period <= synth.target_period_ns
    assert isinstance(verdict, Feasible) == (fits and meets)


@given(_reports(), st.integers(1, 10**6))
def test_an_infeasible_verdict_names_only_limits_the_numbers_exceed(
    reports: Reports, cycles: int
) -> None:
    target, synth, implementation = reports
    verdict = judge(target, synth, cycles, implementation)
    if isinstance(verdict, Infeasible):
        assert all(limit.used > limit.capacity for limit in verdict.exceeded)
        assert verdict.binding.ratio == max(limit.ratio for limit in verdict.exceeded)
        expected = Evidence.IMPLEMENTATION if implementation else Evidence.ESTIMATE
        assert verdict.evidence is expected


def _limits_of(verdict: Feasible | Infeasible) -> tuple[str, tuple[object, ...]]:
    if isinstance(verdict, Infeasible):
        return ("infeasible", verdict.exceeded)
    return ("feasible", verdict.limits)


@given(_reports(), st.integers(1, 10**6))
def test_implementation_numbers_override_synthesis_estimates(reports: Reports, cycles: int) -> None:
    """With both, the verdict is the one the implementation numbers alone would give."""
    target, synth, implementation = reports
    if implementation is None:
        return
    with_both = judge(target, synth, cycles, implementation)
    implementation_as_estimate = SynthesisReport(
        target_period_ns=synth.target_period_ns,
        estimated_period_ns=implementation.achieved_period_ns,
        latency_best=None,
        latency_worst=None,
        resources=implementation.resources,
    )
    alone = judge(target, implementation_as_estimate, cycles, None)
    assert _limits_of(with_both) == _limits_of(alone)


@given(_DEVICES, st.data())
def test_an_early_verdict_rests_on_hard_blocks_alone(target: Device, data: st.DataObject) -> None:
    usage = data.draw(_usage(target))
    synth = SynthesisReport(10.0, 5.0, None, None, usage)
    early = hard_block_overflow(target, synth)
    hard = {ResourceClass.DSP, ResourceClass.BRAM_18K, ResourceClass.URAM}
    over = {cls for cls in hard if usage[cls] > target.capacity[cls]}
    if not over:
        assert early is None
    else:
        assert early is not None
        assert {limit.name for limit in early.exceeded} == {cls.value for cls in over}


@given(st.integers(0, 10**5), st.integers(0, 10**5), st.integers(0, 10**6))
def test_latency_is_flagged_only_outside_the_estimate_with_tolerance(
    best: int, span: int, measured: int
) -> None:
    worst = best + span
    synth = SynthesisReport(10.0, 5.0, best, worst, {})
    note = latency_mismatch(synth, measured)
    tolerance = max(8, 0.05 * worst)
    inside = best - tolerance <= measured <= worst + tolerance
    assert (note is None) == inside


def test_an_unused_zero_capacity_class_is_not_a_limit() -> None:
    """The Artix-7 has no UltraRAM; a design that uses none still fits."""
    artix = device("xc7a35tcpg236-1")
    usage = dict.fromkeys(ResourceClass, 0)
    verdict = judge(artix, SynthesisReport(10.0, 5.0, None, None, usage), 100, None)
    assert isinstance(verdict, Feasible)
