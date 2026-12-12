"""The explicit list of NOVA's built-in modules.

NOVA loads only the modules listed here: there is no plugin discovery, no dynamic import
and no third-party module loading (see ADR-0005). Later milestones add entries.
"""

from __future__ import annotations

from nova.core.module import Module

BUILTIN_MODULES: tuple[type[Module], ...] = ()
