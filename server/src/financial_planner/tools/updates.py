"""Plugin update MCP tools: `check_plugin_updates`, `update_plugin`, and app-only counterparts.

Follows the `tools/<group>.py` `register(ctx: ToolContext)` pattern. Never imports `main`,
`harness`, or sibling tool groups.
"""

from __future__ import annotations

from typing import Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic import StrictBool

from ..updater import (
    PluginUpdateError,
    apply_plugin_update,
    check_for_updates,
    get_cached_update_status,
)
from . import ToolContext


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime
    _app_tool = ctx.app_tool

    @mcp.tool()
    def check_plugin_updates(force: StrictBool = False) -> ToolResult:
        """Check GitHub Releases for a newer Financial Planner plugin version (24h cached unless force=True)."""
        if not isinstance(force, bool):
            raise ValueError("force must be a boolean.")
        runtime.reload_live_profile_if_changed()
        try:
            status = check_for_updates(
                runtime.data_dir,
                auto_check_updates=runtime.live_profile.auto_check_updates,
                force=force,
            )
        except PluginUpdateError as exc:
            raise ValueError(str(exc)) from exc

        cur = status["current_version"]
        latest = status.get("latest_version")
        mode = status["install_mode"]
        if status.get("pending_restart_version"):
            summary = (
                f"Financial Planner v{status['pending_restart_version']} is installed on disk "
                f"(running v{status['running_version']}). Restart 'financial-planner_planner' in "
                "Antigravity MCP Servers settings to activate it."
            )
        elif status["update_available"] and latest:
            if mode == "marketplace_readonly":
                summary = (
                    f"Update available: v{latest} (installed v{cur}). This installation is managed by "
                    "Antigravity Marketplace, which updates automatically."
                )
            else:
                summary = (
                    f"Update available: v{latest} (installed v{cur}, install_mode={mode}). "
                    "Use the Connections tab 'Install Update' button or call update_plugin(confirm=True) to install."
                )
        elif latest:
            summary = f"Financial Planner is up to date (v{cur}, latest release v{latest}, install_mode={mode})."
        else:
            summary = status.get("message") or f"Financial Planner v{cur} (no published GitHub Releases found yet)."

        return ToolResult(
            content=[TextContent(type="text", text=summary)],
            structured_content=status,
        )

    @mcp.tool()
    def update_plugin(
        confirm: StrictBool = False,
        target_version: str | None = None,
    ) -> ToolResult:
        """Download, SHA-256-verify, and install a Financial Planner plugin update (requires explicit confirmation)."""
        if not isinstance(confirm, bool):
            raise ValueError("confirm must be a boolean.")
        if target_version is not None and not isinstance(target_version, str):
            raise ValueError("target_version must be a semver string or null.")
        clean_target = target_version.strip() if isinstance(target_version, str) and target_version.strip() else None

        runtime.reload_live_profile_if_changed()
        if runtime.demo:
            raise ValueError(
                "Cannot install plugin updates while in isolated Demo Mode. "
                "Switch to Live Mode first."
            )
        if not confirm:
            cached = get_cached_update_status(
                runtime.data_dir,
                auto_check_updates=runtime.live_profile.auto_check_updates,
            )
            msg = (
                "Plugin update dry-check: pass confirm=True after explicit user confirmation to "
                f"download and install updates (current v{cached['current_version']}, mode={cached['install_mode']})."
            )
            return ToolResult(
                content=[TextContent(type="text", text=msg)],
                structured_content={"status": "confirmation_required", **cached},
            )

        with runtime.plugin_update_lease():
            try:
                result = apply_plugin_update(
                    runtime.data_dir,
                    auto_check_updates=runtime.live_profile.auto_check_updates,
                    target_version=clean_target,
                )
            except PluginUpdateError as exc:
                raise ValueError(str(exc)) from exc
            if result.get("restart_required"):
                runtime.mark_restart_required(str(result.get("new_version") or "updated"))

        updated_status = get_cached_update_status(
            runtime.data_dir,
            auto_check_updates=runtime.live_profile.auto_check_updates,
        )
        payload = {**result, "plugin_update": updated_status}
        return ToolResult(
            content=[TextContent(type="text", text=str(result.get("message") or "Plugin update completed."))],
            structured_content=payload,
        )

    @_app_tool("app_check_plugin_updates")
    def app_check_plugin_updates(force: StrictBool = False) -> dict[str, Any]:
        """App-only: check GitHub Releases for plugin updates (24h cached unless force=True)."""
        if not isinstance(force, bool):
            raise ValueError("force must be a boolean.")
        runtime.reload_live_profile_if_changed()
        try:
            status = check_for_updates(
                runtime.data_dir,
                auto_check_updates=runtime.live_profile.auto_check_updates,
                force=force,
            )
        except PluginUpdateError as exc:
            raise ValueError(str(exc)) from exc
        if runtime.demo:
            status["should_auto_check"] = False
        return {"status": "ok", "plugin_update": status}

    @_app_tool("app_install_plugin_update")
    def app_install_plugin_update(target_version: str | None = None) -> dict[str, Any]:
        """App-only: download, SHA-256-verify, and apply a plugin update from the Connections UI."""
        if target_version is not None and not isinstance(target_version, str):
            raise ValueError("target_version must be a semver string or null.")
        clean_target = target_version.strip() if isinstance(target_version, str) and target_version.strip() else None

        runtime.reload_live_profile_if_changed()
        if runtime.demo:
            raise ValueError(
                "Cannot install plugin updates while in isolated Demo Mode. "
                "Switch to Live Mode first."
            )
        with runtime.plugin_update_lease():
            try:
                result = apply_plugin_update(
                    runtime.data_dir,
                    auto_check_updates=runtime.live_profile.auto_check_updates,
                    target_version=clean_target,
                )
            except PluginUpdateError as exc:
                raise ValueError(str(exc)) from exc
            if result.get("restart_required"):
                runtime.mark_restart_required(str(result.get("new_version") or "updated"))

        updated_status = get_cached_update_status(
            runtime.data_dir,
            auto_check_updates=runtime.live_profile.auto_check_updates,
        )
        if runtime.demo:
            updated_status["should_auto_check"] = False
        return {**result, "plugin_update": updated_status}
