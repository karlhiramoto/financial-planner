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

    def _apply_host_update_policy(status: dict[str, Any]) -> dict[str, Any]:
        if not ctx.host.allow_self_update:
            status["install_mode"] = "marketplace_readonly"
            status["can_self_update"] = False
        return status

    def _do_check_updates(*, force: bool, suppress_demo_auto_check: bool = False) -> dict[str, Any]:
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
        _apply_host_update_policy(status)
        if suppress_demo_auto_check and runtime.demo:
            status["should_auto_check"] = False
        return status

    def _clean_target_version(target_version: str | None) -> str | None:
        if target_version is not None and not isinstance(target_version, str):
            raise ValueError("target_version must be a semver string or null.")
        return target_version.strip() if isinstance(target_version, str) and target_version.strip() else None

    def _managed_readonly_result(cached: dict[str, Any]) -> dict[str, Any]:
        cur = cached["current_version"]
        return {
            "status": "managed_by_marketplace",
            "install_mode": "marketplace_readonly",
            "previous_version": cur,
            "new_version": cur,
            "ui_updated": False,
            "venv_prewarmed": False,
            "restart_required": False,
            "message": f"No update was installed. {ctx.host.managed_update_hint}",
        }

    def _do_install_update(clean_target: str | None) -> dict[str, Any]:
        with runtime.plugin_update_lease():
            if not ctx.host.allow_self_update:
                cached = _apply_host_update_policy(
                    get_cached_update_status(
                        runtime.data_dir,
                        auto_check_updates=runtime.live_profile.auto_check_updates,
                    )
                )
                return {**_managed_readonly_result(cached), "plugin_update": cached}
            try:
                result = apply_plugin_update(
                    runtime.data_dir,
                    auto_check_updates=runtime.live_profile.auto_check_updates,
                    target_version=clean_target,
                    restart_hint=ctx.host.restart_hint,
                )
            except PluginUpdateError as exc:
                raise ValueError(str(exc)) from exc
            if result.get("status") == "managed_by_marketplace":
                result = {**result, "message": f"No update was installed. {ctx.host.managed_update_hint}"}
            if result.get("restart_required"):
                runtime.mark_restart_required(str(result.get("new_version") or "updated"))

        updated_status = _apply_host_update_policy(
            get_cached_update_status(
                runtime.data_dir,
                auto_check_updates=runtime.live_profile.auto_check_updates,
            )
        )
        return {**result, "plugin_update": updated_status}

    @mcp.tool()
    def check_plugin_updates(force: StrictBool = False) -> ToolResult:
        """Check GitHub Releases for a newer Financial Planner plugin version (24h cached unless force=True)."""
        status = _do_check_updates(force=force)

        cur = status["current_version"]
        latest = status.get("latest_version")
        mode = status["install_mode"]
        if status.get("pending_restart_version"):
            summary = (
                f"Financial Planner v{status['pending_restart_version']} is installed on disk "
                f"(running v{status['running_version']}). {ctx.host.restart_hint}"
            )
        elif status["update_available"] and latest:
            if mode == "marketplace_readonly":
                summary = (
                    f"Update available: v{latest} (installed v{cur}). {ctx.host.managed_update_hint}"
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
        clean_target = _clean_target_version(target_version)

        runtime.reload_live_profile_if_changed()
        if runtime.demo:
            raise ValueError(
                "Cannot install plugin updates while in isolated Demo Mode. "
                "Switch to Live Mode first."
            )
        if not confirm:
            cached = _apply_host_update_policy(
                get_cached_update_status(
                    runtime.data_dir,
                    auto_check_updates=runtime.live_profile.auto_check_updates,
                )
            )
            if cached["install_mode"] == "marketplace_readonly":
                payload = {**_managed_readonly_result(cached), "plugin_update": cached}
                return ToolResult(
                    content=[TextContent(type="text", text=str(payload["message"]))],
                    structured_content=payload,
                )
            msg = (
                "Plugin update dry-check: pass confirm=True after explicit user confirmation to "
                f"download and install updates (current v{cached['current_version']}, mode={cached['install_mode']})."
            )
            return ToolResult(
                content=[TextContent(type="text", text=msg)],
                structured_content={"status": "confirmation_required", **cached},
            )

        payload = _do_install_update(clean_target)
        return ToolResult(
            content=[TextContent(type="text", text=str(payload.get("message") or "Plugin update completed."))],
            structured_content=payload,
        )

    @_app_tool("app_check_plugin_updates")
    def app_check_plugin_updates(force: StrictBool = False) -> dict[str, Any]:
        """App-only: check GitHub Releases for plugin updates (24h cached unless force=True)."""
        status = _do_check_updates(force=force, suppress_demo_auto_check=True)
        return {"status": "ok", "plugin_update": status}

    @_app_tool("app_install_plugin_update")
    def app_install_plugin_update(target_version: str | None = None) -> dict[str, Any]:
        """App-only: download, SHA-256-verify, and apply a plugin update from the Connections UI."""
        clean_target = _clean_target_version(target_version)
        runtime.reload_live_profile_if_changed()
        if runtime.demo:
            raise ValueError(
                "Cannot install plugin updates while in isolated Demo Mode. "
                "Switch to Live Mode first."
            )
        return _do_install_update(clean_target)
