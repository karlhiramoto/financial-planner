"""MCP tool groups registered by `main.create_server`.

Each `tools/<group>.py` exposes `register(ctx: ToolContext) -> None` and defines its tools as
closures over `ctx` exactly as they were inside `create_server`. Tool modules may import
`runtime`, `constants`, `tool_args`, engines, connectors and storage, but never `main` or
`harness`, and never each other (shared helpers travel through `ToolContext`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP

from ..runtime import AppRuntime


@dataclass(frozen=True)
class ToolContext:
    """What every tool group needs from `create_server`."""

    mcp: FastMCP
    runtime: AppRuntime
    # Decorator factory for MCP App-only `app_*` tools (a no-op when `register_app_tools` is False).
    app_tool: Callable[[str], Any]
    register_app_tools: bool
    build_connections_payload: Callable[..., dict[str, Any]]
