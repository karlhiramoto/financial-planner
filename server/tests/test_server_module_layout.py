"""Module layout of the MCP server after the Phase 5 `main.py` split.

`constants.py` and `tool_args.py` are leaf modules shared by `main.py` and (later) `runtime.py` and
`tools/*.py`: they must never import those, or the split reintroduces import cycles. `main.py` keeps
re-exporting the moved names (some under their old private `_parse_*` names) for existing importers.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from financial_planner import constants, main, tool_args

PKG_DIR = Path(main.__file__).parent
FORBIDDEN_IMPORT_PREFIXES = ("main", "runtime", "tools", "harness")


def _relative_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module:
                found.add(node.module)
            elif node.level == 0 and node.module and node.module.startswith("financial_planner."):
                found.add(node.module.removeprefix("financial_planner."))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("financial_planner."):
                    found.add(alias.name.removeprefix("financial_planner."))
    return found


@pytest.mark.parametrize("module_file", ["constants.py", "tool_args.py"])
def test_leaf_modules_never_import_server_composition_modules(module_file: str) -> None:
    imported = _relative_imports(PKG_DIR / module_file)
    offending = sorted(m for m in imported if m.split(".")[0] in FORBIDDEN_IMPORT_PREFIXES)
    assert not offending, f"{module_file} must stay a leaf module but imports {offending}"


@pytest.mark.parametrize(
    "name",
    [
        "APP_URI",
        "SERVER_API_VERSION",
        "DASHBOARD_META",
        "APP_ONLY_META",
        "HOST_MODES",
        "FALLBACK_HTML",
        "MAX_UPLOAD_ARCHIVE_B64_CHARS",
        "MAX_TICKER_CATEGORY_IMPORT_ROWS",
        "MAX_TICKER_CATEGORY_TEXT_BYTES",
        "PENDING_EB_AUTH_TTL_SECONDS",
        "MAX_PENDING_EB_AUTH_ENTRIES",
        "PENDING_RH_AUTH_TTL_SECONDS",
        "MAX_PENDING_RH_AUTH_ENTRIES",
        "PENDING_PLAID_AUTH_TTL_SECONDS",
        "MAX_PENDING_PLAID_AUTH_ENTRIES",
        "NON_ASPSP_COUNTRY_GROUPS",
        "MODEL_PUBLIC_CONFIG_KEYS",
        "UI_EDITABLE_CONFIG_KEYS",
        "KNOWN_INSTITUTION_SECRET_FIELDS",
    ],
)
def test_main_reexports_shared_constants(name: str) -> None:
    assert getattr(main, name) is getattr(constants, name)


@pytest.mark.parametrize(
    ("old_name", "new_name"),
    [
        ("_parse_non_negative_float", "parse_non_negative_float"),
        ("_parse_signed_float", "parse_signed_float"),
        ("_parse_optional_tax_year", "parse_optional_tax_year"),
        ("_parse_finite_float", "parse_finite_float"),
        ("_parse_int_range", "parse_int_range"),
        ("_parse_strict_bool", "parse_strict_bool"),
        ("_resolve_spending_window", "resolve_spending_window"),
    ],
)
def test_main_keeps_private_aliases_for_tool_args(old_name: str, new_name: str) -> None:
    assert getattr(main, old_name) is getattr(tool_args, new_name)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (True, "rate must be a finite number, not a boolean."),
        ("abc", "rate must be a valid number."),
        (float("nan"), "rate must be a finite number >= 0."),
        (-1.0, "rate must be a finite number >= 0."),
        (11.0, "rate must be <= 10.0."),
    ],
)
def test_parse_non_negative_float_rejects_bad_values(raw: object, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_non_negative_float(raw, field="rate", default=0.0, max_value=10.0)
    assert str(excinfo.value) == message


def test_parse_int_range_accepts_integral_floats_and_blank_strings() -> None:
    assert tool_args.parse_int_range(3.0, field="years", default=1, min_val=0, max_val=5) == 3
    assert tool_args.parse_int_range("  ", field="years", default=1, min_val=0, max_val=5) == 1
    with pytest.raises(ValueError, match="years must be an integer between 0 and 5."):
        tool_args.parse_int_range(2.5, field="years", default=1, min_val=0, max_val=5)


def test_resolve_spending_window_prefers_explicit_dates_and_rejects_unknown_windows() -> None:
    assert tool_args.resolve_spending_window("30D", start_date="2026-01-01", end_date=None) == ("2026-01-01", None)
    assert tool_args.resolve_spending_window("ALL") == (None, None)
    with pytest.raises(ValueError, match="Unsupported spending window '7D'"):
        tool_args.resolve_spending_window("7d")
