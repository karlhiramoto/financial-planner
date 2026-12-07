"""Shared leaf helpers used across engines, connectors, parsers and tools.

Modules here are dependency-free leaves: they import only the standard library, so any
layer (``db``, ``engines``, ``connectors``, ``main``) can use them without import cycles.
Each helper preserves the exact behaviour of the copy it replaces; that source is named
in the helper's docstring so callers can move over without behaviour changes.
"""
