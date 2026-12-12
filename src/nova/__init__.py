"""NOVA 2.0: a modular, privacy-first personal AI desktop assistant for Windows."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("nova")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
