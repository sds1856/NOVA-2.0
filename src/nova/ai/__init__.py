"""AI layer: provider interface, router and fallback chain (M5, see ADR-0007).

Independent of any specific provider: adapters live in ``nova.ai.providers`` (from M6).
This package never imports Qt, the UI or feature modules.
"""
