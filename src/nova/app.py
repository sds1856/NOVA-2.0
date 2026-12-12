"""Application bootstrap.

M1 scope: parse command-line arguments and report startup. Later milestones extend
``run`` with config -> logging -> kernel -> UI, in that order.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from nova import __version__

APP_NAME = "NOVA 2.0"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nova",
        description=f"{APP_NAME}: personal AI desktop assistant.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    return parser


def run() -> int:
    """Start NOVA and return a process exit code."""
    print(f"{APP_NAME} {__version__} - foundation scaffold (M1).")
    print("Desktop UI, AI providers and modules arrive in later milestones.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point: ``nova`` or ``python -m nova``."""
    build_parser().parse_args(argv)
    return run()
