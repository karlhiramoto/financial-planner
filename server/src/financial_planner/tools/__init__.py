"""MCP tool groups registered by `main.create_server`.

Each `tools/<group>.py` exposes `register(ctx: ToolContext) -> None` and defines its tools as
closures over `ctx` exactly as they were inside `create_server`. Tool modules may import any
non-composition layer (`runtime`, `constants`, `tool_args`, `connector_config`, `util/*`, engines,
connectors, storage), but never `main` or `harness`, and never each other (shared helpers travel
through `ToolContext`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from fastmcp import FastMCP

from ..runtime import AppRuntime


class ConnectionsPayloadBuilder(Protocol):
    def __call__(
        self,
        country: str | None = None,
        *,
        include_ui_config: bool = False,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, eq=False, slots=True)
class ToolContext:
    """What every tool group needs from `create_server`."""

    mcp: FastMCP
    runtime: AppRuntime
    # Decorator factory for MCP App-only `app_*` tools (a no-op when `register_app_tools` is False).
    app_tool: Callable[[str], Any]
    register_app_tools: bool
    build_connections_payload: ConnectionsPayloadBuilder
    # Live, read-only view of the `app_*` tool names `app_tool` has registered so far. It keeps growing
    # while later groups register, so read it at call time (as `app_get_dashboard_state` does).
    registered_app_tools: Sequence[str]
