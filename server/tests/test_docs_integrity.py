"""Rebuildability & documentation integrity checks for AGENTS.md and design/."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path

import yaml

from financial_planner.main import SERVER_API_VERSION, create_server
from financial_planner.secrets import MemorySecretStore

REPO_ROOT = Path(__file__).resolve().parents[2]
DESIGN_DIR = REPO_ROOT / "design"
SCHEMA_PATH = REPO_ROOT / "server" / "src" / "financial_planner" / "db" / "schema.sql"


def test_agents_md_files_respect_antigravity_24kb_limit() -> None:
    root_agents = REPO_ROOT / "AGENTS.md"
    plugin_rules = REPO_ROOT / "rules" / "AGENTS.md"

    assert root_agents.is_file()
    assert plugin_rules.is_file()
    assert root_agents.stat().st_size < 24_000, "Root AGENTS.md exceeds Antigravity 24 KB rule cap"
    assert plugin_rules.stat().st_size < 6_000, "Runtime rules/AGENTS.md should stay lean (< 6 KB)"


def test_all_relative_links_in_root_agents_md_resolve() -> None:
    content = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(\./([^)#]+)", content)
    assert links, "Root AGENTS.md should link to design/ documents"
    missing = [rel for rel in links if not (REPO_ROOT / rel).exists()]
    assert not missing, f"Broken links in AGENTS.md: {missing}"


def test_every_sql_table_is_documented_in_design_02() -> None:
    ddl = SCHEMA_PATH.read_text(encoding="utf-8")
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+([a-zA-Z0-9_]+)", ddl))
    design_02 = (DESIGN_DIR / "02-data-model.md").read_text(encoding="utf-8")
    missing = sorted(t for t in tables if t not in design_02)
    assert not missing, f"Undocumented SQLite tables in design/02-data-model.md: {missing}"


def test_every_registered_mcp_tool_is_documented_in_design_05(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = asyncio.run(mcp.list_tools())
    tool_names = {t.name for t in tools}
    design_05 = (DESIGN_DIR / "05-mcp-contracts-and-ui.md").read_text(encoding="utf-8")
    missing = sorted(name for name in tool_names if f"`{name}`" not in design_05 and f"`{name}(" not in design_05)
    assert not missing, f"Undocumented MCP tools in design/05-mcp-contracts-and-ui.md: {missing}"


def test_ui_server_api_version_and_required_app_tools_match_server(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = asyncio.run(mcp.list_tools())
    registered_app_tools = sorted(t.name for t in tools if t.name.startswith("app_"))

    contract_ts = (REPO_ROOT / "ui" / "src" / "lib" / "dashboardContract.ts").read_text(encoding="utf-8")
    ver_match = re.search(r"export const EXPECTED_SERVER_API_VERSION\s*=\s*(\d+)\s*;", contract_ts)
    assert ver_match is not None, "EXPECTED_SERVER_API_VERSION missing from ui/src/lib/dashboardContract.ts"
    assert int(ver_match.group(1)) == SERVER_API_VERSION

    tools_block = re.search(
        r"export const REQUIRED_APP_TOOLS\s*:\s*readonly string\[\]\s*=\s*\[([^\]]+)\];",
        contract_ts,
        re.DOTALL,
    )
    assert tools_block is not None, "REQUIRED_APP_TOOLS missing from ui/src/lib/dashboardContract.ts"
    ui_tools = sorted(re.findall(r"['\"](app_[a-z0-9_]+)['\"]", tools_block.group(1)))
    assert ui_tools == registered_app_tools

    # Also verify KNOWN_LOCAL_TOOL_RE stays synchronized with every non-app_* MCP tool
    local_re_match = re.search(r"const KNOWN_LOCAL_TOOL_RE\s*=\s*/([^/]+)/;", contract_ts)
    assert local_re_match is not None, "KNOWN_LOCAL_TOOL_RE missing from ui/src/lib/dashboardContract.ts"
    local_re = re.compile(local_re_match.group(1))
    unmatched = sorted(t.name for t in tools if not local_re.match(t.name))
    assert not unmatched, f"MCP tools missing from KNOWN_LOCAL_TOOL_RE in ui/src/lib/dashboardContract.ts: {unmatched}"


def test_readonly_guard_local_safe_tools_matches_server(tmp_path: Path) -> None:
    guard_path = REPO_ROOT / "hooks" / "readonly_guard.py"
    spec = importlib.util.spec_from_file_location("readonly_guard_integrity_check", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    local_safe = set(mod.LOCAL_SAFE_TOOLS)
    local_force_ask = set(mod.LOCAL_FORCE_ASK_TOOLS)
    assert local_safe.isdisjoint(local_force_ask), (
        f"LOCAL_SAFE_TOOLS and LOCAL_FORCE_ASK_TOOLS overlap: {sorted(local_safe & local_force_ask)}"
    )
    local_known = local_safe | local_force_ask

    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = asyncio.run(mcp.list_tools())
    registered = {t.name for t in tools}

    missing = sorted(registered - local_known)
    extra = sorted(local_known - registered)
    assert not missing, f"Registered MCP tools missing from hooks/readonly_guard.py allow/gate sets: {missing}"
    assert not extra, f"Stale entries in hooks/readonly_guard.py allow/gate sets not registered by server: {extra}"
    assert local_known == registered


def test_dependabot_config_covers_all_repo_ecosystems_on_weekend_schedule() -> None:
    config_path = REPO_ROOT / ".github" / "dependabot.yml"
    assert config_path.is_file(), "Missing .github/dependabot.yml"
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert data.get("version") == 2

    updates = data.get("updates")
    assert isinstance(updates, list) and updates

    by_key: dict[tuple[str, str], dict[str, object]] = {}
    for entry in updates:
        assert isinstance(entry, dict)
        eco = entry.get("package-ecosystem")
        directory = entry.get("directory")
        assert isinstance(eco, str) and isinstance(directory, str)
        key = (eco, directory)
        assert key not in by_key, f"Duplicate Dependabot entry: {key}"
        by_key[key] = entry

    expected_manifests: dict[tuple[str, str], tuple[str, ...]] = {
        ("uv", "/server"): ("pyproject.toml", "uv.lock"),
        ("npm", "/ui"): ("package.json", "package-lock.json"),
        ("github-actions", "/"): (".github/workflows/ci.yml",),
    }
    assert set(by_key) == set(expected_manifests)

    for (eco, directory), manifests in expected_manifests.items():
        entry = by_key[(eco, directory)]
        rel_dir = directory.lstrip("/")
        base_dir = REPO_ROOT / rel_dir if rel_dir else REPO_ROOT
        assert base_dir.is_dir(), f"Dependabot directory does not exist: {directory}"
        for manifest in manifests:
            assert (base_dir / manifest).is_file(), f"Missing manifest {manifest} in {directory}"

        schedule = entry.get("schedule")
        assert isinstance(schedule, dict)
        assert schedule.get("interval") == "weekly"
        assert schedule.get("day") == "saturday"
        assert schedule.get("time") == "03:00"
        assert schedule.get("timezone") == "UTC"

        cooldown = entry.get("cooldown")
        assert isinstance(cooldown, dict)
        default_days = cooldown.get("default-days")
        assert isinstance(default_days, int) and not isinstance(default_days, bool) and default_days >= 1
        if eco == "github-actions":
            # GitHub rejects semver-*-days cooldown keys on non-SemVer ecosystems like github-actions.
            forbidden_keys = {"semver-major-days", "semver-minor-days", "semver-patch-days"}
            assert forbidden_keys.isdisjoint(cooldown.keys())
        else:
            for key_name in ("semver-major-days", "semver-minor-days", "semver-patch-days"):
                val = cooldown.get(key_name)
                assert isinstance(val, int) and not isinstance(val, bool) and val >= 1, (
                    f"{eco} missing positive {key_name}"
                )

        limit = entry.get("open-pull-requests-limit")
        assert isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1

        commit_msg = entry.get("commit-message")
        assert isinstance(commit_msg, dict)
        assert isinstance(commit_msg.get("prefix"), str) and commit_msg["prefix"].strip()
        assert commit_msg.get("include") == "scope"

        groups = entry.get("groups")
        assert isinstance(groups, dict) and groups
        seen_wildcard_dep_types: set[str] = set()
        for group_name, group_cfg in groups.items():
            assert isinstance(group_name, str) and group_name.strip()
            assert isinstance(group_cfg, dict)
            assert group_cfg.get("applies-to") == "version-updates"
            patterns = group_cfg.get("patterns")
            assert isinstance(patterns, list) and patterns
            update_types = group_cfg.get("update-types")
            assert isinstance(update_types, list) and update_types
            is_wildcard = "*" in patterns
            if is_wildcard:
                assert set(update_types) == {"minor", "patch"}, (
                    f"{eco}.{group_name} wildcard group must only cover minor/patch"
                )
            else:
                assert set(update_types) <= {"major", "minor", "patch"}
                assert {"minor", "patch"} <= set(update_types)
            dep_type = group_cfg.get("dependency-type")
            if eco == "github-actions":
                assert dep_type is None, "github-actions does not support dependency-type grouping"
            elif dep_type is not None:
                assert dep_type in {"production", "development"}
                if is_wildcard:
                    seen_wildcard_dep_types.add(dep_type)
        if eco == "npm":
            assert seen_wildcard_dep_types == {"production", "development"}

            react_group = groups.get("react")
            assert isinstance(react_group, dict)
            assert react_group.get("dependency-type") is None, (
                "react group must span both production (react/react-dom) and dev (@types/react*)"
            )
            assert {"react", "react-dom", "react-is", "@types/react", "@types/react-dom"} <= set(react_group["patterns"])
            assert set(react_group["update-types"]) == {"major", "minor", "patch"}

            vite_group = groups.get("vite")
            assert isinstance(vite_group, dict)
            assert vite_group.get("dependency-type") == "development"
            assert {"vite", "@vitejs/plugin-react", "vite-plugin-singlefile"} <= set(vite_group["patterns"])
            assert set(vite_group["update-types"]) == {"major", "minor", "patch"}

            vitest_group = groups.get("vitest-and-jest-dom")
            assert isinstance(vitest_group, dict)
            assert vitest_group.get("dependency-type") == "development"
            assert {"vitest", "@testing-library/jest-dom"} <= set(vitest_group["patterns"])
            assert set(vitest_group["update-types"]) == {"major", "minor", "patch"}

            prod_wildcard = groups["ui-production-minor-and-patch"]
            dev_wildcard = groups["ui-development-minor-and-patch"]
            assert {"react", "react-dom", "react-is"} <= set(prod_wildcard.get("exclude-patterns") or [])
            assert {
                "@types/react",
                "@types/react-dom",
                "vite",
                "@vitejs/plugin-react",
                "vite-plugin-singlefile",
                "vitest",
                "@testing-library/jest-dom",
            } <= set(dev_wildcard.get("exclude-patterns") or [])


def test_claude_code_review_workflow_skips_dependabot_prs() -> None:
    workflow_path = REPO_ROOT / ".github" / "workflows" / "claude-code-review.yml"
    assert workflow_path.is_file()
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    review_job = data["jobs"]["review"]
    condition = review_job.get("if", "")
    assert isinstance(condition, str)
    assert "||" not in condition
    clauses = {part.strip() for part in condition.split("&&")}
    assert {
        "github.event.pull_request.draft == false",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "github.actor != 'dependabot[bot]'",
        "github.event.pull_request.user.login != 'dependabot[bot]'",
    } <= clauses
