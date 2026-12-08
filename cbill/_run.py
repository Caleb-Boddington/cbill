"""Entry point that works by file path, from a source checkout or an installed package.

Hooks and the /bill skill run `python <this file> ...`, so they never depend on PATH.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cbill.cli import main  # noqa: E402

main()
