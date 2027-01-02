"""On-Demand Strictly Read-Only MCP Client for official remote broker MCP servers.

Security invariants (`design/01-security-and-readonly.md` & `design/03-connectors-and-sync.md#3.1`):
1. Connects strictly on demand during an explicit sync — never at MCP server startup.
2. Closes the remote Streamable HTTP MCP session immediately when sync completes.
3. Enforces a **Double Read-Only Gate** on every remote tool call:
   - Gate 1: Tool name MUST appear in the broker's explicit read-only `allowed_tools` allowlist.
   - Gate 2: Tool name MUST pass `is_strictly_readonly_tool_name(...)` (blocks any order, trade,
     draft, cancel, modify, transfer, payment, or PIS verb/noun even if misconfigured).
   - Gate 3: Tool arguments MUST NOT contain forbidden trading/payment action fields.
4. OAuth 2.1 PKCE tokens live exclusively in OS Keyring (`SecretStore`) and are never logged.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol

import httpx

from ..secrets import SecretStore
from .base import allow_local_api_base, redact_secrets, validate_secure_endpoint_url

# Mirrors `hooks/readonly_guard.py` patterns so the MCP client independently enforces read-only safety.
READONLY_PREFIX_RE = re.compile(
    r"^(?:get|list|read|fetch|describe|search|view|inspect|show|check)(?:_|$)",
    re.IGNORECASE,
)
# Excludes `open` alone so legitimate read queries like `get_open_positions` / `get_open_orders` are not blocked.
UNAMBIGUOUS_WRITE_RE = re.compile(
    r"(?:^|_)(?:place|submit|execute|confirm|modify|update|replace|cancel|draft|stage|preview|review|exercise|approve|decline|initiate|delete|remove|authorize|disable|create|send|close|buy|sell|short|cover|withdraw)"
    r"(?:_[a-z0-9]+){0,2}_"
    r"(?:order|orders|trade|trades|approval|approvals|execution|instruction|option|position|positions|stock|stocks|share|shares|etf|funds|transfer|wire|ach|sepa|payment|payments|withdrawal|deposit|pis|account|item|wallet|transaction|transactions)(?:_|$)",
    re.IGNORECASE,
)
CHAINED_WRITE_VERB_RE = re.compile(
    r"(?:^|_)(?:and|then)_(?:buy|sell|short|cover|trade|order|transfer|wire|withdraw|deposit|pay|open|close|create|send|place|submit|execute|exercise|review|approve|decline|initiate|update|delete|remove|authorize|disable|invalidate|cancel|modify|replace|confirm|draft|stage|preview)(?:_|$)",
    re.IGNORECASE,
)
NOUN_VERB_MUTATION_RE = re.compile(
    r"(?:^|_)(?:order|orders|trade|trades|transfer|wire|ach|sepa|payment|payments|payment_initiation|bank_transfer|wallet|item|account|withdrawal|deposit|position|positions|stock|stocks|share|shares|etf|funds)"
    r"(?:_[a-z0-9]+){0,3}_"
    r"(?:create|execute|submit|place|send|initiate|authorize|confirm|cancel|modify|update|replace|remove|delete|close|approve|decline|exercise|disable|invalidate|buy|sell|short|cover|withdraw|deposit|pay)(?:_|$)",
    re.IGNORECASE,
)
START_WRITE_VERB_RE = re.compile(
    r"^(?:buy|sell|short|cover|trade|order|transfer|wire|withdraw|deposit|pay|initiate_pis|pis|place|submit|cancel|modify|update|draft|execute|exercise|approve|decline)(?:_|$)",
    re.IGNORECASE,
)
PIS_MARKER_RE = re.compile(r"(^|[_-])pis([_-]|$)", re.IGNORECASE)

FORBIDDEN_ACTION_VALUES = {
    "buy",
    "sell",
    "short",
    "cover",
    "place_order",
    "submit_order",
    "draft_order",
    "cancel_order",
    "modify_order",
    "transfer",
    "wire",
    "withdraw",
    "initiate_payment",
    "initiate_pis",
}


class ReadOnlyViolationError(RuntimeError):
    """Raised whenever an attempt is made to invoke a non-allowlisted or mutating remote MCP tool."""


def _to_snake(name: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name.strip())
    return re.sub(r"[\s._-]+", "_", s).strip("_").lower()


def is_strictly_readonly_tool_name(tool_name: str) -> bool:
    """Return True iff `tool_name` is unequivocally read-only (no write/order/transfer/PIS semantics)."""
    cleaned = tool_name.strip()
    if not cleaned:
        return False
    segments = [_to_snake(seg) for seg in cleaned.split(":") if seg.strip()]
    if not segments:
        return False
    for seg in segments:
        if PIS_MARKER_RE.search(seg):
            return False
        if START_WRITE_VERB_RE.search(seg):
            return False
        if CHAINED_WRITE_VERB_RE.search(seg):
            return False
        if NOUN_VERB_MUTATION_RE.search(seg):
            return False
        if UNAMBIGUOUS_WRITE_RE.search(seg):
            return False
    if PIS_MARKER_RE.search(cleaned):
        return False
    return bool(READONLY_PREFIX_RE.search(segments[-1]))


FORBIDDEN_ACTION_PREFIXES = (
    "buy_",
    "sell_",
    "short_",
    "cover_",
    "place_",
    "submit_",
    "cancel_",
    "modify_",
    "update_",
    "draft_",
    "initiate_",
    "transfer_",
    "execute_",
)


def _find_forbidden_arg_action(args: Any) -> str | None:
    if isinstance(args, dict):
        for k, v in args.items():
            if str(k).lower() in {"action", "side", "order_action", "order_type", "operation", "intent"}:
                if isinstance(v, str):
                    norm_v = _to_snake(v)
                    if norm_v in FORBIDDEN_ACTION_VALUES or norm_v.startswith(FORBIDDEN_ACTION_PREFIXES):
                        return f"{k}={v}"
            found = _find_forbidden_arg_action(v)
            if found:
                return found
    elif isinstance(args, list):
        for item in args:
            found = _find_forbidden_arg_action(item)
            if found:
                return found
    return None


def extract_mcp_result_payload(result: Any) -> Any:
    """Extract structured JSON data from an MCP `CallToolResult` or raw dict/list."""
    if isinstance(result, (dict, list)):
        if isinstance(result, dict) and result.get("isError"):
            raise RuntimeError(redact_secrets(str(result.get("content") or "Remote MCP tool error")) or "MCP error")
        if isinstance(result, dict) and "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"]
        return result

    if getattr(result, "isError", False):
        content = getattr(result, "content", None)
        raise RuntimeError(redact_secrets(f"Remote MCP tool returned error: {content}") or "Remote MCP tool error")

    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured

    content = getattr(result, "content", None) or []
    first_text: str | None = None
    for block in content:
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        if not text:
            continue
        if first_text is None:
            first_text = text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            continue
    return {"raw_text": first_text} if first_text is not None else {}


class McpSessionProtocol(Protocol):
    """Minimal async MCP session interface (supports live Streamable HTTP and offline mocks)."""

    async def list_tools(self) -> list[str]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


SessionFactory = Callable[[str, dict[str, str]], AsyncIterator[McpSessionProtocol]]


class _LiveStreamableHttpSession:
    """Adapts `mcp.ClientSession` to `McpSessionProtocol`."""

    def __init__(self, session: Any) -> None:
        self._session = session

    async def list_tools(self) -> list[str]:
        resp = await self._session.list_tools()
        tools = getattr(resp, "tools", resp) or []
        return [str(getattr(t, "name", t)) for t in tools]

    async def list_tool_definitions(self) -> list[tuple[str, dict[str, Any]]]:
        resp = await self._session.list_tools()
        tools = getattr(resp, "tools", resp) or []
        out: list[tuple[str, dict[str, Any]]] = []
        for t in tools:
            name = str(getattr(t, "name", t))
            raw_schema = getattr(t, "inputSchema", None)
            if raw_schema is None and isinstance(t, dict):
                raw_schema = t.get("inputSchema")
            schema = dict(raw_schema) if isinstance(raw_schema, dict) else {}
            out.append((name, schema))
        return out

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return await self._session.call_tool(name, arguments or {})


def _build_mcp_http_client(headers: dict[str, str]) -> Any:
    """Create an MCP-compatible HTTP client using the exact timeout type expected by installed `mcp`."""
    from mcp.client.streamable_http import create_mcp_http_client  # noqa: PLC0415

    try:
        import httpx2  # noqa: PLC0415

        timeout: Any = httpx2.Timeout(20.0, read=60.0)
    except ImportError:
        timeout = httpx.Timeout(20.0, read=60.0)
    return create_mcp_http_client(headers=headers, timeout=timeout)


@asynccontextmanager
async def default_streamable_http_session(
    url: str,
    headers: dict[str, str],
) -> AsyncIterator[McpSessionProtocol]:
    """Open an on-demand Streamable HTTP MCP session and close it immediately on exit."""
    from mcp import ClientSession  # noqa: PLC0415
    from mcp.client.streamable_http import streamable_http_client  # noqa: PLC0415

    http_client = _build_mcp_http_client(headers)
    async with http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield _LiveStreamableHttpSession(session)


def load_oauth_token_json(secrets: SecretStore, institution_id: str, field: str = "oauth_token_json") -> dict[str, Any] | None:
    """Read OAuth token JSON from OS Keyring safely."""
    raw = secrets.get_secret(institution_id, field)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"access_token": raw}
    except json.JSONDecodeError:
        return {"access_token": raw.strip()}


class ReadOnlyMcpClient:
    """Double-gated strictly read-only MCP client for official broker MCP servers."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        allowed_tools: frozenset[str],
        access_token: str,
        session_factory: SessionFactory | None = None,
        extra_headers: dict[str, str] | None = None,
        allowed_host_suffixes: tuple[str, ...] | None = None,
        allow_localhost: bool | None = None,
    ) -> None:
        effective_allow_local = allow_local_api_base() if allow_localhost is None else allow_localhost
        effective_hosts = (
            allowed_host_suffixes + ("127.0.0.1", "localhost", "::1")
            if allowed_host_suffixes is not None and effective_allow_local
            else allowed_host_suffixes
        )
        self.endpoint_url = validate_secure_endpoint_url(
            endpoint_url,
            allow_localhost=effective_allow_local,
            allowed_host_suffixes=effective_hosts,
        )
        # Pre-filter allowlist through the strict read-only predicate so even a misconfigured
        # allowlist can NEVER permit a mutating tool.
        self.allowed_tools = frozenset(
            _to_snake(name) for name in allowed_tools if is_strictly_readonly_tool_name(name)
        )
        self._headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            **(extra_headers or {}),
        }
        self._session_factory = session_factory or default_streamable_http_session
        self._session: McpSessionProtocol | None = None
        self._cm: Any = None
        self._discovered_name_map: dict[str, str] = {}
        self._discovered_schemas: dict[str, dict[str, Any]] = {}

    async def __aenter__(self) -> ReadOnlyMcpClient:
        self._cm = self._session_factory(self.endpoint_url, dict(self._headers))
        self._session = await self._cm.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._cm is not None:
            await self._cm.__aexit__(exc_type, exc, tb)
        self._session = None
        self._cm = None

    def _validate_tool_call(self, tool_name: str, arguments: dict[str, Any] | None) -> None:
        norm = _to_snake(tool_name.split(":")[-1])
        if not is_strictly_readonly_tool_name(tool_name):
            raise ReadOnlyViolationError(
                f"Blocked remote MCP tool '{tool_name}': failed strict read-only safety check."
            )
        if norm not in self.allowed_tools:
            raise ReadOnlyViolationError(
                f"Blocked remote MCP tool '{tool_name}': not present in broker read-only allowlist."
            )
        forbidden = _find_forbidden_arg_action(arguments or {})
        if forbidden:
            raise ReadOnlyViolationError(
                f"Blocked remote MCP tool '{tool_name}': forbidden trading/payment argument ({forbidden})."
            )

    async def discover_readonly_tools(self) -> list[str]:
        """List remote tools and return ONLY the strictly read-only allowlisted subset."""
        if self._session is None:
            raise RuntimeError("ReadOnlyMcpClient must be used inside an `async with` context.")
        if hasattr(self._session, "list_tool_definitions"):
            raw_defs = await self._session.list_tool_definitions()
        else:
            raw_defs = [(name, {}) for name in await self._session.list_tools()]
        self._discovered_name_map = {}
        self._discovered_schemas = {}
        permitted: list[str] = []
        for raw_name, schema in raw_defs:
            norm = _to_snake(raw_name.split(":")[-1])
            if is_strictly_readonly_tool_name(raw_name) and norm in self.allowed_tools:
                self._discovered_name_map[norm] = raw_name
                self._discovered_schemas[norm] = dict(schema) if isinstance(schema, dict) else {}
                permitted.append(raw_name)
        return permitted

    @property
    def discovered_normalized_tools(self) -> set[str]:
        """Normalized snake_case names of discovered allowlisted read-only tools."""
        return set(self._discovered_name_map.keys())

    def tool_required_params(self, tool_name: str) -> set[str]:
        """Return required parameter names declared by the remote tool's inputSchema (if known)."""
        norm = _to_snake(tool_name.split(":")[-1])
        schema = self._discovered_schemas.get(norm) or {}
        req = schema.get("required")
        if isinstance(req, list):
            return {str(p) for p in req if isinstance(p, str)}
        return set()

    def tool_property_params(self, tool_name: str) -> set[str]:
        """Return all parameter names declared in the remote tool's inputSchema `properties` (if known)."""
        norm = _to_snake(tool_name.split(":")[-1])
        schema = self._discovered_schemas.get(norm) or {}
        props = schema.get("properties")
        if isinstance(props, dict):
            return {str(p) for p in props if isinstance(p, str)}
        return set()

    async def call_readonly_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        """Invoke an allowlisted read-only remote MCP tool and parse its structured payload."""
        if self._session is None:
            raise RuntimeError("ReadOnlyMcpClient must be used inside an `async with` context.")
        self._validate_tool_call(tool_name, arguments)
        norm = _to_snake(tool_name.split(":")[-1])
        remote_name = self._discovered_name_map.get(norm, tool_name)
        raw_result = await self._session.call_tool(remote_name, arguments or {})
        return extract_mcp_result_payload(raw_result)
