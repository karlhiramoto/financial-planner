"""Fail-closed gate for MCP App-only tools and UI resources on hosts serving UI and text-only clients.

Defence in depth: `_meta.ui.visibility: ["app"]` asks the host to hide `app_*` tools from the model.
This middleware also withholds app-only tools and UI resources from any client that never declared the
MCP Apps extension. It cannot tell a UI-originated call from a model-originated one on a client that
did declare it.
"""

from __future__ import annotations

from collections.abc import Container, Sequence
from typing import Any

from fastmcp.apps.config import UI_EXTENSION_ID
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.resources import Resource, ResourceResult
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool


def _client_renders_apps(context: MiddlewareContext[Any]) -> bool:
    ctx = context.fastmcp_context
    return ctx is not None and ctx.client_supports_extension(UI_EXTENSION_ID)


class AppCapabilityGate(Middleware):
    def __init__(self, app_tool_names: Container[str], app_resource_uris: Container[str] = ()) -> None:
        # Live view: tool groups keep registering names after this middleware is installed.
        self._app_tool_names = app_tool_names
        self._app_resource_uris = app_resource_uris

    async def on_list_tools(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Sequence[Tool]]
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if _client_renders_apps(context):
            return tools
        return [t for t in tools if t.name not in self._app_tool_names]

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        name = context.message.name
        if name in self._app_tool_names and not _client_renders_apps(context):
            raise ToolError(f"Tool '{name}' is only available to clients that render MCP Apps.")
        return await call_next(context)

    async def on_list_resources(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Sequence[Resource]]
    ) -> Sequence[Resource]:
        resources = await call_next(context)
        if _client_renders_apps(context):
            return resources
        return [r for r in resources if str(r.uri) not in self._app_resource_uris]

    async def on_read_resource(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, ResourceResult]
    ) -> ResourceResult:
        uri = str(context.message.uri)
        if uri in self._app_resource_uris and not _client_renders_apps(context):
            raise ResourceError(f"Resource '{uri}' is only available to clients that render MCP Apps.")
        return await call_next(context)
