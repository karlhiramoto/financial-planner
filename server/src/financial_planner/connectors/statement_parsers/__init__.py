"""Deterministic financial statement parser registry (OFX/QFX, CSV, and PDFs)."""

from .registry import dispatch_statement_parser

__all__ = ["dispatch_statement_parser"]
