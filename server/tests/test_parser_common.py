"""Structural and re-export invariants for `statement_parsers._common`.

Verifies via AST and runtime object identity that:
- `statement_parsers/_common.py` stays a leaf module (no sibling parser or connector imports).
- `broker_csv_ofx.py` explicitly re-exports its shared `_common` helpers (`X as X`) with identical objects.
- Sibling parsers (`guideline`, `mortgage_tax_pdf`, `property_statements`, `clicktrade_xlsx`)
  import shared helpers directly from `._common` rather than through `broker_csv_ofx` or local copies.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import ModuleType

import pytest

from financial_planner.connectors.statement_parsers import (
    _common,
    broker_csv_ofx,
    clicktrade_xlsx,
    guideline,
    mortgage_tax_pdf,
    property_statements,
)

PARSERS_DIR = Path(_common.__file__).resolve().parent


def _find_forbidden_common_imports(source: str) -> list[str]:
    """Return any sibling-parser or `connectors.*` imports found anywhere in `source` (including local scopes)."""
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if "statement_parsers" in parts or "connectors" in parts:
                    violations.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            mod_parts = mod.split(".") if mod else []
            imported_names = [alias.name for alias in node.names]
            if node.level == 1:
                violations.append(f"from .{mod} import {', '.join(imported_names)}")
            elif node.level == 2:
                violations.append(f"from ..{mod} import {', '.join(imported_names)}")
            elif node.level >= 3:
                if (mod_parts and mod_parts[0] == "connectors") or (
                    not mod and "connectors" in imported_names
                ):
                    dots = "." * node.level
                    violations.append(f"from {dots}{mod} import {', '.join(imported_names)}")
            else:
                if (
                    "statement_parsers" in mod_parts
                    or "connectors" in mod_parts
                    or (mod == "financial_planner" and "connectors" in imported_names)
                ):
                    violations.append(f"from {mod} import {', '.join(imported_names)}")
    return violations


def _relative_level1_imports(path: Path) -> dict[str, list[ast.alias]]:
    """Map level-1 relative module names (e.g. `_common`, `broker_csv_ofx`) to imported `ast.alias` nodes."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    by_mod: dict[str, list[ast.alias]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                by_mod.setdefault(node.module, []).extend(node.names)
            else:
                for alias in node.names:
                    by_mod.setdefault(alias.name, []).append(alias)
    return by_mod


def _has_any_broker_csv_ofx_import(path: Path) -> bool:
    """Return True if `path` imports `broker_csv_ofx` by any relative or absolute import form."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any("broker_csv_ofx" in alias.name.split(".") for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            mod_parts = (node.module or "").split(".") if node.module else []
            if "broker_csv_ofx" in mod_parts or any(alias.name == "broker_csv_ofx" for alias in node.names):
                return True
    return False


def _top_level_assigned_names(path: Path) -> set[str]:
    """Return all module-level names bound by `Assign` or `AnnAssign` in `path`."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def test_common_is_a_leaf_module_with_no_parser_or_connector_imports() -> None:
    for leaf_name in ("_common.py", "_pdf_common.py"):
        leaf_path = PARSERS_DIR / leaf_name
        violations = _find_forbidden_common_imports(leaf_path.read_text(encoding="utf-8"))
        assert violations == [], f"{leaf_name} must stay a leaf module, found: {violations}"


@pytest.mark.parametrize(
    "bad_source",
    [
        "from .broker_csv_ofx import parse_number\n",
        "from . import guideline\n",
        "from ..market_data import normalize_ticker_for_yahoo\n",
        "from .. import asset_classification\n",
        "from ...connectors.market_data import normalize_ticker_for_yahoo\n",
        "from ... import connectors\n",
        "import financial_planner.connectors.statement_parsers.broker_csv_ofx\n",
        "from financial_planner.connectors.statement_parsers import guideline\n",
        "from financial_planner.connectors import simplefin\n",
        "from financial_planner import connectors\n",
        "def helper():\n    from .clicktrade_xlsx import parse_clicktrade_xlsx\n    return parse_clicktrade_xlsx\n",
    ],
)
def test_leaf_module_ast_guard_catches_forbidden_imports(bad_source: str) -> None:
    assert _find_forbidden_common_imports(bad_source), f"Guard missed forbidden import: {bad_source!r}"


def test_broker_csv_ofx_explicitly_reexports_common_helpers_with_identical_objects() -> None:
    expected_reexports = (
        "parse_number",
        "mask_account_identifier",
        "normalize_date_str",
        "ISO_DATE_RE",
        "read_bounded_text",
        "_MONTH_ABBR_TO_NUM",
        "_PLACEHOLDER_CELL_VALUES",
    )

    for name in expected_reexports:
        assert getattr(broker_csv_ofx, name) is getattr(_common, name), (
            f"broker_csv_ofx.{name} must be identical to _common.{name}"
        )

    rel_imports = _relative_level1_imports(PARSERS_DIR / "broker_csv_ofx.py")
    common_aliases = {alias.name: alias.asname for alias in rel_imports.get("_common", [])}
    for name in expected_reexports:
        assert name in common_aliases, f"broker_csv_ofx.py must import {name} from ._common"
        assert common_aliases[name] == name, (
            f"broker_csv_ofx.py must mark compatibility re-export explicitly as `{name} as {name}`"
        )


@pytest.mark.parametrize(
    ("module", "filename", "expected_common_names", "forbid_broker_import"),
    [
        (
            guideline,
            "guideline.py",
            ("read_bounded_text", "normalize_date_str", "parse_number"),
            False,
        ),
        (
            mortgage_tax_pdf,
            "mortgage_tax_pdf.py",
            ("normalize_date_str", "parse_number"),
            True,
        ),
        (
            property_statements,
            "property_statements.py",
            ("ISO_DATE_RE", "normalize_date_str", "parse_number", "read_bounded_text"),
            True,
        ),
        (
            clicktrade_xlsx,
            "clicktrade_xlsx.py",
            (
                "ISO_DATE_RE",
                "normalize_date_str",
                "_MONTH_ABBR_TO_NUM",
                "_PLACEHOLDER_CELL_VALUES",
                "_strip_bounded_edge_currency",
                "EU_THOUSANDS_DECIMAL_RE",
                "US_THOUSANDS_RE",
                "SHORT_EU_COMMA_RE",
            ),
            False,
        ),
    ],
)
def test_sibling_parsers_import_shared_helpers_directly_from_common(
    module: ModuleType,
    filename: str,
    expected_common_names: tuple[str, ...],
    forbid_broker_import: bool,
) -> None:
    source_path = PARSERS_DIR / filename
    rel_imports = _relative_level1_imports(source_path)
    common_imported = {alias.name for alias in rel_imports.get("_common", [])}
    broker_imported = {alias.name for alias in rel_imports.get("broker_csv_ofx", [])}

    for name in expected_common_names:
        assert getattr(module, name) is getattr(_common, name), (
            f"{filename}: {name} must be identical to _common.{name}"
        )
        assert name in common_imported, f"{filename} must import {name} directly from ._common"
        assert name not in broker_imported, f"{filename} must not import {name} via .broker_csv_ofx"

    if forbid_broker_import:
        assert not _has_any_broker_csv_ofx_import(source_path), (
            f"{filename} should have no broker_csv_ofx import"
        )


def test_sibling_parsers_do_not_duplicate_common_constants() -> None:
    assert "ISO_DATE_RE" not in _top_level_assigned_names(PARSERS_DIR / "property_statements.py")
    clicktrade_assigned = _top_level_assigned_names(PARSERS_DIR / "clicktrade_xlsx.py")
    assert "ISO_DATE_RE" not in clicktrade_assigned
    assert "_ISO_DATE_RE" not in clicktrade_assigned
    assert "_PLACEHOLDER_CELL_VALUES" not in clicktrade_assigned
