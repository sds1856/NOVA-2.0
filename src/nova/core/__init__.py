"""Core kernel: config, logging, event bus, registry, module lifecycle (M2-M3).

Rule: the core must never import the AI layer, a provider or the UI.
"""
