"""Module layout and unit invariants for the Phase 5 `main.py` split leaf modules.

`constants.py` (stdlib-only) and `tool_args.py` (stdlib + `.constants`) are leaf modules shared by
`main.py`, `backup.py`, and (later) `runtime.py` and `tools/*.py`. They must never import
third-party packages or other `financial_planner` modules, or the split reintroduces import cycles.
`main.py` keeps re-exporting every moved name (parsers under their old `_parse_*` /
`_resolve_spending_window` names), and `backup.py` re-exports `MAX_UPLOAD_ARCHIVE_BYTES`.
`runtime.py` (`AppRuntime` and the data-dir helpers) may import connectors and storage layers but never
`main`, `tools` or `harness`; `main.py` re-exports its public names. `pending_auth.py` (the generic
`PendingAuthStore` behind `runtime.py`'s Enable Banking/Robinhood/Plaid sessions) is stdlib-only.
`connections_payload.py` (the connections status builder shared via `ToolContext`) and
`dashboard_tabs.py` (the per-tab dashboard payloads) sit at the same layer as `runtime.py`: importing
them never loads `main`, `tools` or `harness`.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from financial_planner import backup, connections_payload, constants, main, runtime, tool_args

PKG_DIR = Path(main.__file__).resolve().parent
ALLOWED_STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__"}

SHARED_CONSTANTS: tuple[str, ...] = (
    "APP_URI",
    "SERVER_API_VERSION",
    "DASHBOARD_META",
    "APP_ONLY_META",
    "HOST_MODES",
    "HOST_PROFILES",
    "FALLBACK_HTML",
    "MAX_UPLOAD_ARCHIVE_BYTES",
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
    "SPENDING_WINDOW_DAYS",
    "SQLITE_MAX_INT64",
    "RESERVED_ANALYST_SERIES_KEYS",
    "MAX_ANALYST_BENCHMARKS",
    "MAX_ANALYST_CUSTOM_COMPONENTS",
    "MAX_ANALYST_SYMBOL_LEN",
)

TOOL_ARG_ALIASES: tuple[tuple[str, str], ...] = (
    ("_parse_non_negative_float", "parse_non_negative_float"),
    ("_parse_signed_float", "parse_signed_float"),
    ("_parse_optional_tax_year", "parse_optional_tax_year"),
    ("_parse_finite_float", "parse_finite_float"),
    ("_parse_int_range", "parse_int_range"),
    ("_parse_strict_bool", "parse_strict_bool"),
    ("_resolve_spending_window", "resolve_spending_window"),
    ("_parse_analyst_benchmarks", "parse_analyst_benchmarks"),
    ("_parse_analyst_primary_benchmark", "parse_analyst_primary_benchmark"),
    ("_parse_analyst_custom_benchmark", "parse_analyst_custom_benchmark"),
)


def _find_forbidden_leaf_imports(
    source: str,
    *,
    allowed_relative_modules: frozenset[str] = frozenset(),
) -> list[str]:
    """Return any non-stdlib or disallowed relative imports anywhere in `source` (including local scopes)."""
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".", 1)[0]
                if top_level not in ALLOWED_STDLIB_MODULES:
                    violations.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported_names = [alias.name for alias in node.names]
            imported = ", ".join(imported_names)
            if node.level > 0:
                if node.level == 1 and node.module in allowed_relative_modules:
                    continue
                if (
                    node.level == 1
                    and node.module is None
                    and imported_names
                    and all(name in allowed_relative_modules for name in imported_names)
                ):
                    continue
                dots = "." * node.level
                violations.append(f"from {dots}{mod} import {imported}")
                continue
            top_level = mod.split(".", 1)[0]
            if top_level not in ALLOWED_STDLIB_MODULES:
                violations.append(f"from {mod} import {imported}")
    return violations


def _top_level_uppercase_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id.isupper() and not target.id.startswith("_"):
                    names.add(target.id)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id.isupper()
            and not stmt.target.id.startswith("_")
        ):
            names.add(stmt.target.id)
    return names


def _top_level_public_functions(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        stmt.name
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not stmt.name.startswith("_")
    }


@pytest.mark.parametrize(
    ("module_file", "allowed_relative"),
    [
        pytest.param("constants.py", frozenset(), id="constants-stdlib-only"),
        pytest.param("tool_args.py", frozenset({"constants"}), id="tool-args-stdlib-and-constants"),
        pytest.param("pending_auth.py", frozenset(), id="pending-auth-stdlib-only"),
        pytest.param("_data_dir.py", frozenset(), id="data-dir-stdlib-only"),
        pytest.param("_release_common.py", frozenset(), id="release-common-stdlib-only"),
        pytest.param("util/atomic.py", frozenset(), id="util-atomic-stdlib-only"),
        pytest.param("util/ledger_lock.py", frozenset(), id="util-ledger-lock-stdlib-only"),
    ],
)
def test_leaf_modules_only_import_allowed_dependencies(
    module_file: str,
    allowed_relative: frozenset[str],
) -> None:
    violations = _find_forbidden_leaf_imports(
        (PKG_DIR / module_file).read_text(encoding="utf-8"),
        allowed_relative_modules=allowed_relative,
    )
    assert violations == [], f"{module_file} must stay a leaf module, found forbidden imports: {violations}"


@pytest.mark.parametrize(
    ("bad_source", "allowed_relative"),
    [
        pytest.param("from . import main\n", frozenset(), id="bare-dot-main"),
        pytest.param("from . import runtime, tools\n", frozenset({"constants"}), id="bare-dot-runtime-tools"),
        pytest.param("from . import constants, main\n", frozenset({"constants"}), id="bare-dot-mixed-with-allowed"),
        pytest.param("from . import constants\n", frozenset(), id="bare-dot-constants-disallowed-in-constants"),
        pytest.param("from . import *\n", frozenset({"constants"}), id="bare-dot-star"),
        pytest.param("from .main import create_server\n", frozenset({"constants"}), id="relative-main"),
        pytest.param("from .backup import MAX_UPLOAD_ARCHIVE_BYTES\n", frozenset(), id="relative-backup"),
        pytest.param("from .harness import cli\n", frozenset({"constants"}), id="relative-harness"),
        pytest.param("from .constants.sub import x\n", frozenset({"constants"}), id="relative-constants-submodule"),
        pytest.param("from ..financial_planner.main import create_server\n", frozenset({"constants"}), id="parent-relative"),
        pytest.param("from financial_planner import main\n", frozenset({"constants"}), id="absolute-package-from"),
        pytest.param("from financial_planner.runtime import AppRuntime\n", frozenset({"constants"}), id="absolute-submodule-from"),
        pytest.param("import financial_planner.main\n", frozenset({"constants"}), id="absolute-import"),
        pytest.param("import pydantic\n", frozenset({"constants"}), id="third-party-import"),
        pytest.param("from fastmcp import FastMCP\n", frozenset({"constants"}), id="third-party-from"),
        pytest.param("def lazy():\n    from . import main\n    return main\n", frozenset({"constants"}), id="local-scope-bare-dot"),
        pytest.param("def lazy():\n    import httpx\n    return httpx\n", frozenset(), id="local-scope-third-party"),
    ],
)
def test_leaf_ast_guard_catches_forbidden_imports(
    bad_source: str,
    allowed_relative: frozenset[str],
) -> None:
    """Anti-tautology guard: every forbidden import shape is caught by `_find_forbidden_leaf_imports`."""
    assert _find_forbidden_leaf_imports(bad_source, allowed_relative_modules=allowed_relative), (
        f"Guard missed forbidden import: {bad_source!r}"
    )


def test_leaf_modules_have_no_transitive_non_leaf_imports() -> None:
    """Fresh isolated interpreter check: importing the leaf modules pulls no heavy or sibling layers."""
    probe = (
        "import json, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "import financial_planner._data_dir, financial_planner.constants, financial_planner.pending_auth, financial_planner.tool_args; "
        "fp = sorted(m for m in sys.modules if m == 'financial_planner' or m.startswith('financial_planner.')); "
        "heavy = sorted(m for m in ('fastmcp', 'pydantic', 'cryptography', 'yaml', 'httpx', 'keyring', 'numpy') if m in sys.modules); "
        "print(json.dumps({'fp': fp, 'heavy': heavy}))"
    )
    res = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(PKG_DIR.parent)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, f"Isolated import probe failed: {res.stderr}"
    payload = json.loads(res.stdout)
    assert payload["fp"] == [
        "financial_planner",
        "financial_planner._data_dir",
        "financial_planner.constants",
        "financial_planner.pending_auth",
        "financial_planner.tool_args",
    ]
    assert payload["heavy"] == []


def test_shared_constants_inventory_matches_constants_module() -> None:
    assert _top_level_uppercase_names(PKG_DIR / "constants.py") == set(SHARED_CONSTANTS)


@pytest.mark.parametrize("name", SHARED_CONSTANTS)
def test_main_reexports_shared_constants(name: str) -> None:
    assert getattr(main, name) is getattr(constants, name)


def test_backup_reexports_max_upload_archive_bytes() -> None:
    assert backup.MAX_UPLOAD_ARCHIVE_BYTES is constants.MAX_UPLOAD_ARCHIVE_BYTES


def test_tool_arg_alias_inventory_matches_tool_args_module() -> None:
    assert _top_level_public_functions(PKG_DIR / "tool_args.py") == {new_name for _, new_name in TOOL_ARG_ALIASES}


@pytest.mark.parametrize(("old_name", "new_name"), TOOL_ARG_ALIASES)
def test_main_keeps_private_aliases_for_tool_args(old_name: str, new_name: str) -> None:
    assert getattr(main, old_name) is getattr(tool_args, new_name)


RUNTIME_FORBIDDEN_MODULES = frozenset({"main", "tools", "harness"})


def _forbidden_runtime_imports(source: str) -> list[str]:
    """Imports of `main`/`tools`/`harness` (or escaping/star relative imports) anywhere in `source`."""
    violations: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported_names = [alias.name for alias in node.names]
            imported = ", ".join(imported_names)
            if node.level >= 2:
                violations.append(f"from {'.' * node.level}{mod} import {imported}")
                continue
            if node.level == 1 and node.module is None:
                if "*" in imported_names or any(name in RUNTIME_FORBIDDEN_MODULES for name in imported_names):
                    violations.append(f"from . import {imported}")
                continue
            if node.level == 1:
                if mod.split(".", 1)[0] in RUNTIME_FORBIDDEN_MODULES:
                    violations.append(f"from .{mod} import {imported}")
                continue
            if mod == "financial_planner":
                if "*" in imported_names or any(name in RUNTIME_FORBIDDEN_MODULES for name in imported_names):
                    violations.append(f"from {mod} import {imported}")
            elif mod.startswith("financial_planner."):
                rest = mod.removeprefix("financial_planner.")
                if rest.split(".", 1)[0] in RUNTIME_FORBIDDEN_MODULES:
                    violations.append(f"from {mod} import {imported}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "financial_planner" and len(parts) > 1 and parts[1] in RUNTIME_FORBIDDEN_MODULES:
                    violations.append(f"import {alias.name}")
    return violations


@pytest.mark.parametrize("module_name", ["runtime", "connections_payload", "dashboard_tabs"])
def test_runtime_never_imports_main_tools_or_harness(module_name: str) -> None:
    assert _forbidden_runtime_imports((PKG_DIR / f"{module_name}.py").read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "bad_source",
    [
        pytest.param("from .main import create_server\n", id="relative-main"),
        pytest.param("from . import tools\n", id="bare-dot-tools"),
        pytest.param("from . import *\n", id="bare-dot-star"),
        pytest.param("from .tools.sync import register\n", id="relative-tools-submodule"),
        pytest.param("from ..financial_planner.main import create_server\n", id="parent-relative"),
        pytest.param("from financial_planner.harness import cli\n", id="absolute-harness"),
        pytest.param("from financial_planner import main\n", id="absolute-package-from"),
        pytest.param("from financial_planner import *\n", id="absolute-package-star"),
        pytest.param("import financial_planner.main\n", id="absolute-import"),
        pytest.param("def lazy():\n    from . import main\n    return main\n", id="local-scope"),
    ],
)
def test_runtime_import_guard_catches_forbidden_imports(bad_source: str) -> None:
    assert _forbidden_runtime_imports(bad_source), f"Guard missed forbidden import: {bad_source!r}"


@pytest.mark.parametrize("module_name", ["runtime", "connections_payload", "dashboard_tabs"])
def test_runtime_has_no_transitive_main_tools_or_harness_import(module_name: str) -> None:
    """Fresh isolated interpreter check: importing `runtime` / `connections_payload` / `dashboard_tabs` never loads `main`, `tools`, or `harness`."""
    probe = (
        "import json, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        f"import financial_planner.{module_name}; "
        "forbidden = {'main', 'tools', 'harness'}; "
        "found = sorted(m for m in sys.modules if m.startswith('financial_planner.') and m.split('.')[1] in forbidden); "
        "print(json.dumps(found))"
    )
    res = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(PKG_DIR.parent)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, f"Isolated runtime import probe failed: {res.stderr}"
    assert json.loads(res.stdout) == []


TOOLS_DIR = PKG_DIR / "tools"
TOOL_GROUP_MODULES = frozenset(p.stem for p in TOOLS_DIR.glob("*.py") if p.stem != "__init__")
TOOLS_FORBIDDEN_MODULES = frozenset({"main", "harness"})


def _forbidden_tool_imports(source: str, module_name: str, tool_modules: frozenset[str] = TOOL_GROUP_MODULES) -> list[str]:
    """Imports in `financial_planner.tools.<module_name>` of `main`/`harness`, a sibling tool group, or `*`.

    Relative imports are resolved against `financial_planner.tools`; `from . import ToolContext` is allowed.
    """
    package = ["financial_planner", "tools"]
    violations: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            shown = f"from {'.' * node.level}{node.module or ''} import {', '.join(names)}"
            if node.level > len(package):
                violations.append(shown)
                continue
            base = package[: len(package) - node.level + 1] if node.level else []
            mod = ".".join(base + ([node.module] if node.module else []))
            targets = [mod, *(f"{mod}.{name}" for name in names)]
            if "*" in names and (mod == "financial_planner" or mod.startswith("financial_planner.")):
                violations.append(shown)
                continue
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
            shown = f"import {', '.join(names)}"
            targets = names
        else:
            continue
        for target in targets:
            parts = target.split(".")
            if parts[0] != "financial_planner" or len(parts) < 2:
                continue
            sibling = parts[1] == "tools" and len(parts) > 2 and parts[2] in tool_modules and parts[2] != module_name
            if parts[1] in TOOLS_FORBIDDEN_MODULES or sibling:
                violations.append(shown)
                break
    return violations


def test_tools_package_has_tool_groups() -> None:
    assert {
        "analytics",
        "auth_flows",
        "backup",
        "categories",
        "dashboard",
        "institutions",
        "real_estate",
        "sync",
    } <= TOOL_GROUP_MODULES
    subdirs = [p.name for p in TOOLS_DIR.iterdir() if p.is_dir() and p.name != "__pycache__"]
    assert subdirs == [], f"Unexpected subpackages under tools/: {subdirs}"


@pytest.mark.parametrize("module_name", sorted(TOOL_GROUP_MODULES | {"__init__"}))
def test_tool_modules_never_import_main_harness_or_sibling_groups(module_name: str) -> None:
    source = (TOOLS_DIR / f"{module_name}.py").read_text(encoding="utf-8")
    assert _forbidden_tool_imports(source, module_name) == []


@pytest.mark.parametrize(
    "bad_source",
    [
        pytest.param("from ..main import create_server\n", id="parent-main"),
        pytest.param("from .. import main\n", id="parent-bare-main"),
        pytest.param("from ..harness import cli\n", id="parent-harness"),
        pytest.param("from ...financial_planner.main import create_server\n", id="escaping-relative"),
        pytest.param("from .sync import register\n", id="sibling-group"),
        pytest.param("from . import sync\n", id="sibling-group-bare-dot"),
        pytest.param("from .backup import register\n", id="sibling-group-same-stem-as-top-level"),
        pytest.param("from financial_planner.tools import sync\n", id="absolute-sibling"),
        pytest.param("from financial_planner import main\n", id="absolute-package-from"),
        pytest.param("import financial_planner.main\n", id="absolute-import"),
        pytest.param("from .. import *\n", id="parent-star"),
        pytest.param("def lazy():\n    from ..main import create_server\n    return create_server\n", id="local-scope"),
    ],
)
def test_tool_import_guard_catches_forbidden_imports(bad_source: str) -> None:
    assert _forbidden_tool_imports(bad_source, "real_estate", frozenset({"real_estate", "backup", "sync"})), (
        f"Guard missed forbidden import: {bad_source!r}"
    )


@pytest.mark.parametrize(
    "ok_source",
    [
        pytest.param("from . import ToolContext\n", id="tool-context"),
        pytest.param("from ..runtime import AppRuntime\n", id="runtime"),
        pytest.param("from ..backup import create_backup_archive\n", id="top-level-module-matching-tool-group-stem"),
        pytest.param("from ..engines.real_estate import get_real_estate_summary\n", id="engine"),
        pytest.param("from .real_estate import register\n", id="own-module"),
        pytest.param("from financial_planner_extra import *\n", id="non-package-prefix-star"),
    ],
)
def test_tool_import_guard_allows_shared_layers(ok_source: str) -> None:
    assert _forbidden_tool_imports(ok_source, "real_estate", frozenset({"real_estate", "backup", "sync"})) == []


def _unresolvable_tool_imports(source: str) -> list[str]:
    """Relative imports in a `financial_planner.tools.*` module (including function-local ones) that fail to resolve.

    Code moved out of `main.py` keeps `from .x import y` lines; inside `tools/` they must become `from ..x import y`.
    Checks both the target module spec and every imported name (submodule or module attribute).
    """
    package = ["financial_planner", "tools"]
    missing: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ImportFrom) or not node.level:
            continue
        shown = f"from {'.' * node.level}{node.module or ''} import {', '.join(a.name for a in node.names)}"
        if node.level > len(package):
            missing.append(shown)
            continue
        mod = ".".join(package[: len(package) - node.level + 1] + ([node.module] if node.module else []))
        try:
            spec = importlib.util.find_spec(mod)
        except (ModuleNotFoundError, ValueError):
            spec = None
        if spec is None:
            missing.append(shown)
            continue
        imported_mod: Any | None = None
        for alias in node.names:
            if alias.name == "*":
                continue
            try:
                sub_spec = importlib.util.find_spec(f"{mod}.{alias.name}")
            except (ModuleNotFoundError, ValueError):
                sub_spec = None
            if sub_spec is not None:
                continue
            if imported_mod is None:
                try:
                    imported_mod = importlib.import_module(mod)
                except Exception:  # noqa: BLE001
                    missing.append(shown)
                    break
            if not hasattr(imported_mod, alias.name):
                missing.append(shown)
                break
    return missing


@pytest.mark.parametrize("module_name", sorted(TOOL_GROUP_MODULES | {"__init__"}))
def test_tool_module_relative_imports_resolve(module_name: str) -> None:
    source = (TOOLS_DIR / f"{module_name}.py").read_text(encoding="utf-8")
    assert _unresolvable_tool_imports(source) == []


@pytest.mark.parametrize(
    ("source", "expect_missing"),
    [
        pytest.param("def lazy():\n    from .connectors.base import BaseConnector\n", True, id="local-single-dot"),
        pytest.param("from .runtime import AppRuntime\n", True, id="module-single-dot"),
        pytest.param("def lazy():\n    from . import runtime\n", True, id="local-single-dot-bare-name"),
        pytest.param("from . import NotAName\n", True, id="unknown-package-attr"),
        pytest.param("from ..constants import NO_SUCH_CONSTANT\n", True, id="unknown-module-attr"),
        pytest.param("def lazy():\n    from ..connectors.base import BaseConnector\n", False, id="local-double-dot"),
        pytest.param("from . import ToolContext\n", False, id="tool-context"),
        pytest.param("from .. import runtime\n", False, id="parent-bare-submodule"),
    ],
)
def test_unresolvable_tool_import_guard(source: str, expect_missing: bool) -> None:
    assert bool(_unresolvable_tool_imports(source)) is expect_missing


def test_main_registers_every_tool_group() -> None:
    """`main.create_server` imports each `tools/<group>.py` (as `<group>_tools`) and calls its `register` once."""
    tree = ast.parse((PKG_DIR / "main.py").read_text(encoding="utf-8"))
    imported = {
        alias.name: alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "tools"
        for alias in node.names
        if alias.name != "ToolContext"
    }
    assert set(imported) == TOOL_GROUP_MODULES
    create_server_fn = next(
        (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "create_server"),
        None,
    )
    assert create_server_fn is not None, "main.py must define create_server"
    register_counts = Counter(
        node.func.value.id
        for node in ast.walk(create_server_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "register"
        and isinstance(node.func.value, ast.Name)
    )
    for group_name, alias_name in sorted(imported.items()):
        assert register_counts[alias_name] == 1, (
            f"create_server must call {alias_name}.register(...) exactly once for tools/{group_name}.py "
            f"(found {register_counts[alias_name]})"
        )


@pytest.mark.parametrize("module_name", sorted(TOOL_GROUP_MODULES))
def test_tool_groups_have_no_transitive_main_harness_or_sibling_import(module_name: str) -> None:
    """Fresh isolated interpreter check: importing one tool group never loads `main`, `harness`, or a sibling group."""
    probe = (
        "import importlib, json, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "target = sys.argv[2]; "
        "groups = set(json.loads(sys.argv[3])); "
        "importlib.import_module('financial_planner.tools.' + target); "
        "forbidden = {'main', 'harness'}; "
        "found = sorted("
        "m for m in sys.modules "
        "if m.startswith('financial_planner.') and ("
        "(len(m.split('.')) >= 2 and m.split('.')[1] in forbidden) or "
        "(len(m.split('.')) >= 3 and m.split('.')[1] == 'tools' "
        "and m.split('.')[2] in groups and m.split('.')[2] != target)"
        ")"
        "); "
        "print(json.dumps(found))"
    )
    res = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(PKG_DIR.parent), module_name, json.dumps(sorted(TOOL_GROUP_MODULES))],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res.returncode == 0, f"Isolated tools.{module_name} import probe failed: {res.stderr}"
    assert json.loads(res.stdout) == []


@pytest.mark.parametrize("name", ["AppRuntime", "default_data_dir", "resolve_data_dir_arg"])
def test_main_reexports_runtime_names(name: str) -> None:
    assert getattr(main, name) is getattr(runtime, name)


def test_main_reexports_credentials_present() -> None:
    assert main._credentials_present is connections_payload._credentials_present


def test_resolve_data_dir_arg_still_rejects_the_plugin_checkout(tmp_path: Path) -> None:
    plugin_root = PKG_DIR.parents[2]
    assert (plugin_root / "AGENTS.md").is_file()
    expected_default = runtime.default_data_dir()
    for inside in (plugin_root, plugin_root / "server", plugin_root / "ui", plugin_root / "hooks"):
        assert runtime.resolve_data_dir_arg(inside) == expected_default
    assert runtime.resolve_data_dir_arg(tmp_path) == tmp_path.resolve()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, 2.5, id="none-uses-default"),
        pytest.param(0, 0.0, id="zero"),
        pytest.param("3.75", 3.75, id="numeric-string"),
        pytest.param(10.0, 10.0, id="max-boundary"),
    ],
)
def test_parse_non_negative_float_accepts_valid_values(raw: Any, expected: float) -> None:
    assert tool_args.parse_non_negative_float(raw, field="rate", default=2.5, max_value=10.0) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        pytest.param(True, "rate must be a finite number, not a boolean.", id="bool-true"),
        pytest.param(False, "rate must be a finite number, not a boolean.", id="bool-false"),
        pytest.param("abc", "rate must be a valid number.", id="non-numeric-string"),
        pytest.param(float("nan"), "rate must be a finite number >= 0.", id="nan"),
        pytest.param(float("inf"), "rate must be a finite number >= 0.", id="inf"),
        pytest.param(-1.0, "rate must be a finite number >= 0.", id="negative"),
        pytest.param(11.0, "rate must be <= 10.0.", id="above-max"),
    ],
)
def test_parse_non_negative_float_rejects_bad_values(raw: Any, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_non_negative_float(raw, field="rate", default=0.0, max_value=10.0)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(-10.0, -10.0, id="min-boundary"),
        pytest.param(0, 0.0, id="zero"),
        pytest.param("4.5", 4.5, id="numeric-string"),
        pytest.param(10.0, 10.0, id="max-boundary"),
    ],
)
def test_parse_signed_float_accepts_valid_values(raw: Any, expected: float) -> None:
    assert tool_args.parse_signed_float(raw, field="escrow", min_value=-10.0, max_value=10.0) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        pytest.param(True, "escrow must be a finite number, not a boolean.", id="bool"),
        pytest.param(None, "escrow must be a valid number.", id="none"),
        pytest.param("abc", "escrow must be a valid number.", id="non-numeric"),
        pytest.param(float("nan"), "escrow must be a finite number between -10.0 and 10.0.", id="nan"),
        pytest.param(float("-inf"), "escrow must be a finite number between -10.0 and 10.0.", id="neg-inf"),
        pytest.param(-10.5, "escrow must be a finite number between -10.0 and 10.0.", id="below-min"),
        pytest.param(10.5, "escrow must be a finite number between -10.0 and 10.0.", id="above-max"),
    ],
)
def test_parse_signed_float_rejects_bad_values(raw: Any, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_signed_float(raw, field="escrow", min_value=-10.0, max_value=10.0)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, None, id="none"),
        pytest.param("", None, id="empty-string"),
        pytest.param("   ", None, id="blank-string"),
        pytest.param(1900, 1900, id="min-year"),
        pytest.param(2026.0, 2026, id="integral-float"),
        pytest.param("2100", 2100, id="max-year-string"),
    ],
)
def test_parse_optional_tax_year_accepts_valid_values(raw: Any, expected: int | None) -> None:
    assert tool_args.parse_optional_tax_year(raw) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        pytest.param(True, "tax_year must be an integer between 1900 and 2100.", id="bool"),
        pytest.param(2026.5, "tax_year must be an integer between 1900 and 2100.", id="fractional-float"),
        pytest.param(float("nan"), "tax_year must be an integer between 1900 and 2100.", id="nan"),
        pytest.param(float("inf"), "tax_year must be an integer between 1900 and 2100.", id="inf"),
        pytest.param("abc", "tax_year must be an integer between 1900 and 2100.", id="non-numeric"),
        pytest.param(1899, "tax_year must be between 1900 and 2100.", id="below-min"),
        pytest.param(2101, "tax_year must be between 1900 and 2100.", id="above-max"),
    ],
)
def test_parse_optional_tax_year_rejects_bad_values(raw: Any, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_optional_tax_year(raw)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, 1.5, id="none-uses-default"),
        pytest.param(-5.0, -5.0, id="min-boundary"),
        pytest.param("2.25", 2.25, id="numeric-string"),
        pytest.param(5.0, 5.0, id="max-boundary"),
    ],
)
def test_parse_finite_float_accepts_valid_values(raw: Any, expected: float) -> None:
    assert tool_args.parse_finite_float(raw, field="stress", default=1.5, min_val=-5.0, max_val=5.0) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        pytest.param(True, "stress must be a finite number, not a boolean.", id="bool"),
        pytest.param("abc", "stress must be a valid number.", id="non-numeric"),
        pytest.param(float("nan"), "stress must be a finite number.", id="nan"),
        pytest.param(float("-inf"), "stress must be a finite number.", id="neg-inf"),
        pytest.param(-5.1, "stress must be >= -5.0.", id="below-min"),
        pytest.param(5.1, "stress must be <= 5.0.", id="above-max"),
    ],
)
def test_parse_finite_float_rejects_bad_values(raw: Any, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_finite_float(raw, field="stress", default=0.0, min_val=-5.0, max_val=5.0)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, 1, id="none-uses-default"),
        pytest.param("", 1, id="empty-string-uses-default"),
        pytest.param("  ", 1, id="blank-string-uses-default"),
        pytest.param(0, 0, id="min-boundary"),
        pytest.param(3.0, 3, id="integral-float"),
        pytest.param("5", 5, id="max-boundary-string"),
    ],
)
def test_parse_int_range_accepts_valid_values(raw: Any, expected: int) -> None:
    assert tool_args.parse_int_range(raw, field="years", default=1, min_val=0, max_val=5) == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        pytest.param(True, "years must be an integer between 0 and 5.", id="bool"),
        pytest.param(2.5, "years must be an integer between 0 and 5.", id="fractional-float"),
        pytest.param(float("nan"), "years must be an integer between 0 and 5.", id="nan"),
        pytest.param(float("inf"), "years must be an integer between 0 and 5.", id="inf"),
        pytest.param("abc", "years must be an integer between 0 and 5.", id="non-numeric"),
        pytest.param(-1, "years must be between 0 and 5.", id="below-min"),
        pytest.param(6, "years must be between 0 and 5.", id="above-max"),
    ],
)
def test_parse_int_range_rejects_bad_values(raw: Any, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_int_range(raw, field="years", default=1, min_val=0, max_val=5)
    assert str(excinfo.value) == message


@pytest.mark.parametrize("raw", [pytest.param(True, id="true"), pytest.param(False, id="false")])
def test_parse_strict_bool_accepts_booleans(raw: bool) -> None:
    assert tool_args.parse_strict_bool(raw, field="enabled") is raw


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(None, id="none"),
        pytest.param(0, id="int-zero"),
        pytest.param(1, id="int-one"),
        pytest.param("true", id="str-true"),
        pytest.param("false", id="str-false"),
    ],
)
def test_parse_strict_bool_rejects_non_booleans(raw: Any) -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.parse_strict_bool(raw, field="enabled")
    assert str(excinfo.value) == "enabled must be a boolean (true or false)."


@pytest.mark.parametrize(
    ("window", "start_date", "end_date", "expected"),
    [
        pytest.param("30D", " 2026-01-01 ", None, ("2026-01-01", None), id="explicit-start-only"),
        pytest.param("30D", None, " 2026-06-30 ", (None, "2026-06-30"), id="explicit-end-only"),
        pytest.param("30D", "2026-01-01", "2026-06-30", ("2026-01-01", "2026-06-30"), id="explicit-both"),
        pytest.param("ALL", None, None, (None, None), id="all-window"),
        pytest.param(" all ", "  ", "", (None, None), id="all-window-case-insensitive-blank-dates"),
    ],
)
def test_resolve_spending_window_explicit_and_all(
    window: str | None,
    start_date: str | None,
    end_date: str | None,
    expected: tuple[str | None, str | None],
) -> None:
    assert tool_args.resolve_spending_window(window, start_date=start_date, end_date=end_date) == expected


@pytest.mark.parametrize(
    ("window", "expected_start"),
    [
        pytest.param(None, "2026-03-17", id="default-none-90d"),
        pytest.param("  ", "2026-03-17", id="default-blank-90d"),
        pytest.param("30d", "2026-05-16", id="30d-lowercase"),
        pytest.param("90D", "2026-03-17", id="90d"),
        pytest.param("6M", "2025-12-14", id="6m"),
        pytest.param("12M", "2025-06-15", id="12m"),
    ],
)
def test_resolve_spending_window_relative_date_math(
    monkeypatch: pytest.MonkeyPatch,
    window: str | None,
    expected_start: str,
) -> None:
    class _FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 6, 15)

    monkeypatch.setattr(tool_args, "date", _FixedDate)
    assert tool_args.resolve_spending_window(window) == (expected_start, "2026-06-15")


def test_resolve_spending_window_rejects_unknown_window() -> None:
    with pytest.raises(ValueError) as excinfo:
        tool_args.resolve_spending_window("7d")
    assert str(excinfo.value) == (
        "Unsupported spending window '7D'. Expected one of ['30D', '90D', '6M', '12M', 'ALL']."
    )
