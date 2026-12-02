"""Run the known-outcome designs through real Vitis and record every stage.

Run from the repository root on a host with a licensed Vitis on PATH:

    uv run python -m tests.evaluators.fpga_hls.record_fixtures --work-root <short dir>

with ``resources/evaluators/fpga-hls`` on ``PYTHONPATH``. Keep ``--work-root`` short:
co-simulation warns and can fail on long Windows paths. Each design's recording
replaces the one under ``recorded/``. Machine-local paths are replaced by placeholders
before anything is written.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from fpga_hls import RecordedHlsToolchain, VitisHlsToolchain, device, evaluate, record_stage
from tests.evaluators.fpga_hls.catalog import designs

if TYPE_CHECKING:
    from collections.abc import Callable

    from fpga_hls import HlsToolchain, Stage, StageRun, Stop
    from tests.evaluators.fpga_hls.catalog import Design

_REPO = Path(__file__).resolve().parents[3]


def scrubber(work_root: Path) -> Callable[[str], str]:
    """Replace the work root, the repository and the home directory with placeholders.

    Placeholders avoid angle brackets so recorded XML stays well formed.
    """
    # Most specific first: the work root and the repository may both sit under home.
    roots = [(work_root.resolve(), "@WORK@"), (_REPO, "@REPO@"), (Path.home().resolve(), "@HOME@")]
    patterns = [
        (re.compile(re.escape(form), re.IGNORECASE), placeholder)
        for path, placeholder in roots
        for form in sorted({str(path), path.as_posix()})
    ]

    def scrub(text: str) -> str:
        for pattern, placeholder in patterns:
            text = pattern.sub(placeholder, text)
        return text

    return scrub


class _Recording:
    """Runs each stage on the real toolchain and records it before handing it on."""

    def __init__(self, real: HlsToolchain, design: Design, scrub: Callable[[str], str]) -> None:
        self._real = real
        self._design = design
        self._scrub = scrub

    def run(self, stage: Stage) -> StageRun:
        result = self._real.run(stage)
        record_stage(result, self._design.top, self._design.recording / stage, self._scrub)
        _say(f"  {stage}: {type(result).__name__}")
        return result


def _say(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def record(design: Design, work_root: Path) -> Stop:
    """Evaluate ``design`` with real Vitis, recording each stage as it finishes."""
    real = VitisHlsToolchain(design.job(), work_root / design.name)
    toolchain = _Recording(real, design, scrubber(work_root))
    return evaluate(design.plan(), device(design.part), toolchain, design.top)


def replay(design: Design, scratch: Path) -> Stop:
    """Evaluate ``design`` from its recording."""
    toolchain = RecordedHlsToolchain(design.recording, scratch, design.top)
    return evaluate(design.plan(), device(design.part), toolchain, design.top)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--only", action="append", default=[])
    args = parser.parse_args()
    for design in designs():
        if args.only and design.name not in args.only:
            continue
        _say(f"{design.name}:")
        stop = record(design, args.work_root)
        _say(f"  -> {type(stop.outcome).__name__}: {stop.reason}")
        for note in stop.notes:
            _say(f"     note: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
