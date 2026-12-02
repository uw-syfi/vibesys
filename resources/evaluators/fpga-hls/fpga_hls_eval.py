# lint-waiver: LW-464005 [INP001]; the evaluator directory name contains a hyphen, so this
# > entry script runs as a standalone file and cannot sit in a Python package.
# ruff: noqa: INP001
"""Entrypoint script for the fpga-hls evaluator; see ``fpga_hls.cli`` and DESIGN.md."""

import sys

from fpga_hls.cli import main

if __name__ == "__main__":
    sys.exit(main())
