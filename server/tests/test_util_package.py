"""Structural AST invariants for the ``financial_planner.util`` leaf package.

Verifies that every module inside ``financial_planner/util/`` stays a dependency-free leaf
that imports only the Python standard library (plus ``__future__`` or intra-``util``
relative imports), never third-party packages or other ``financial_planner`` layers.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from financial_planner import util

UTIL_DIR = Path(util.__file__).resolve().parent
ALLOWED_TOP_LEVEL_MODULES = frozenset(sys.stdlib_module_names) | {"__future__"}


def _find_non_stdlib_imports(source: str, *, max_relative_level: int = 1) -> list[str]:
    """Return any non-stdlib or package-escaping imports anywhere in ``source`` (including local scopes)."""
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".", 1)[0]
                if top_level not in ALLOWED_TOP_LEVEL_MODULES:
                    violations.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported = ", ".join(alias.name for alias in node.names)
            if 1 <= node.level <= max_relative_level:
                # Intra-util relative imports (e.g. `from .numbers import ...`) remain inside `util/`.
                continue
            if node.level > max_relative_level:
                dots = "." * node.level
                violations.append(f"from {dots}{mod} import {imported}")
                continue
            top_level = mod.split(".", 1)[0]
            if top_level not in ALLOWED_TOP_LEVEL_MODULES:
                violations.append(f"from {mod} import {imported}")
    return violations


def test_util_modules_only_import_stdlib() -> None:
    """Every module in ``financial_planner/util/`` imports only Python stdlib modules."""
    py_files = sorted(p for p in UTIL_DIR.rglob("*.py") if "__pycache__" not in p.parts)
    assert len(py_files) >= 5, f"Expected util package modules under {UTIL_DIR}"
    for path in py_files:
        rel_parts = path.relative_to(UTIL_DIR).parts
        violations = _find_non_stdlib_imports(
            path.read_text(encoding="utf-8"),
            max_relative_level=len(rel_parts),
        )
        assert violations == [], f"{path.relative_to(UTIL_DIR)} must stay a stdlib-only leaf module, found: {violations}"


@pytest.mark.parametrize(
    "bad_source",
    [
        "import httpx\n",
        "import numpy as np\n",
        "import financial_planner.db.repository\n",
        "from financial_planner.engines import net_worth\n",
        "from financial_planner import util\n",
        "from ..db import repository\n",
        "from .. import profile\n",
        "from ... import financial_planner\n",
        "def lazy():\n    from pydantic import BaseModel\n    return BaseModel\n",
        "def lazy_parent():\n    from ..connectors import plaid\n    return plaid\n",
    ],
)
def test_stdlib_leaf_ast_guard_catches_forbidden_imports(bad_source: str) -> None:
    """Anti-tautology guard: every forbidden import shape is caught by the AST check."""
    assert _find_non_stdlib_imports(bad_source), f"Guard missed forbidden import: {bad_source!r}"
