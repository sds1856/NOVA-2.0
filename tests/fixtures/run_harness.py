"""Subprocess harness: ``python -m tests.fixtures.run_harness <scenario> <marker-file>``.

Runs the real ``nova --run`` code path (``run_headless``) with test modules. An ``atexit``
hook writes the marker file: it exists after a normal interpreter exit and is missing
after ``os._exit`` (which skips atexit). Run from the repository root.
"""

from __future__ import annotations

import atexit
import sys
from pathlib import Path

from nova.app import run_headless
from tests.fixtures.modules import HARNESS_SCENARIOS


def _write_marker(path: Path) -> None:
    path.write_text("normal interpreter exit", encoding="utf-8")


def main() -> int:
    scenario, marker = sys.argv[1], Path(sys.argv[2])
    atexit.register(_write_marker, marker)
    return run_headless(modules=HARNESS_SCENARIOS[scenario])


if __name__ == "__main__":
    sys.exit(main())
