"""Local isolated MCP App Host Harness for Financial Planner Demo-Data E2E testing.

Runs the real FastMCP server against an ephemeral temporary directory, an
in-memory SecretStore (never touching OS Keyring), and deterministic offline
connector / VPN stubs (zero outbound network requests). Serves an
Antigravity-faithful SEP-1865 JSON-RPC 2.0 host shell around the real built
single-file MCP App bundle (`ui://financial-planner/dashboard.html`) with strict
CSP headers and an opaque-origin sandboxed iframe.

Strictly loopback-only (`127.0.0.1` / `localhost` / `::1`) and strictly read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import json
import os
import re
import shutil
import tempfile
import threading
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import uvicorn
from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .connectors.base import HealthStatus, IpCountryChecker, SyncResult
from .db.repository import LedgerRepository
from .demo_seed import DEMO_FX_USD_PER_EUR
from .main import APP_URI, AppRuntime, create_server
from .secrets import MemorySecretStore
from .util.dates import utc_today

FALLBACK_SENTINEL = "Financial Planner UI Not Built Yet"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DASHBOARD_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src data: blob:; "
    "font-src data: blob:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'self';"
)

OFFLINE_STUB_CONNECTOR_TYPES: tuple[str, ...] = (
    "market_data",
    "ibkr_flex",
    "ibkr_mcp",
    "schwab_api",
    "schwab_mcp",
    "robinhood_mcp",
    "simplefin",
    "plaid",
    "enable_banking",
    "teller",
)


def _validate_loopback_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing non-loopback host '{host}'. "
            f"financial-planner-harness only binds to loopback addresses: {sorted(LOOPBACK_HOSTS)}."
        )
    return cleaned


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid port {port!r}. --port must be an integer between 1 and 65535.")
    return port


def _format_host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _format_harness_url(host: str, port: int) -> str:
    url_host = _format_host_for_url(host)
    return f"http://{url_host}:{port}/"


def _validate_request_host(
    raw_host: str,
    *,
    bound_host: str | None = None,
    bound_port: int | None = None,
) -> str | None:
    """Validate an HTTP Host header against bound loopback host/port; return normalized host or None."""
    if not raw_host or any(ch.isspace() for ch in raw_host):
        return None
    normalized = raw_host.lower()

    if bound_port is not None:
        hosts = (bound_host,) if bound_host is not None else tuple(LOOPBACK_HOSTS)
        allowed = {f"{_format_host_for_url(h)}:{bound_port}" for h in hosts}
        if bound_port == 80:
            allowed.update(_format_host_for_url(h) for h in hosts)
        return normalized if normalized in allowed else None

    allowed_names = (
        {_format_host_for_url(bound_host)}
        if bound_host is not None
        else {_format_host_for_url(h) for h in LOOPBACK_HOSTS}
    )

    if normalized.startswith("["):
        end_idx = normalized.find("]")
        if end_idx == -1:
            return None
        host_part = normalized[: end_idx + 1]
        rest = normalized[end_idx + 1 :]
        if host_part not in allowed_names:
            return None
        if not rest:
            return normalized
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
    else:
        if ":" in normalized:
            host_part, _, port_str = normalized.partition(":")
            if ":" in port_str:
                return None
        else:
            host_part, port_str = normalized, ""
        if host_part not in allowed_names:
            return None
        if not port_str:
            return normalized

    if not port_str.isascii() or not port_str.isdigit() or port_str.startswith("0"):
        return None
    port_num = int(port_str)
    if not (1 <= port_num <= 65535):
        return None
    return normalized


class _LoopbackSecurityMiddleware:
    """Enforce loopback Host pinning (anti-DNS-rebinding) and JSON/Origin CSRF defenses."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        bound_host: str | None = None,
        bound_port: int | None = None,
    ) -> None:
        self.app = app
        self.bound_host = bound_host
        self.bound_port = bound_port

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        path = request.url.path

        def _reject(message: str, status_code: int) -> JSONResponse:
            payload: dict[str, Any] = {"error": message}
            if path == "/api/mcp/call-tool":
                payload["isError"] = True
                payload["content"] = [{"type": "text", "text": message}]
            return JSONResponse(
                payload,
                status_code=status_code,
                headers={"Cache-Control": "no-store"},
            )

        host_headers = request.headers.getlist("host")
        if len(host_headers) != 1:
            response = _reject("Invalid or missing Host header.", 403)
            await response(scope, receive, send)
            return

        validated_host = _validate_request_host(
            host_headers[0],
            bound_host=self.bound_host,
            bound_port=self.bound_port,
        )
        if validated_host is None:
            response = _reject(
                f"Rejected non-loopback or mismatched Host header '{host_headers[0]}'.",
                403,
            )
            await response(scope, receive, send)
            return

        if request.method.upper() == "POST" and path.startswith("/api/"):
            sec_fetch_values = request.headers.getlist("sec-fetch-site")
            if len(sec_fetch_values) > 1 or (
                len(sec_fetch_values) == 1
                and sec_fetch_values[0].strip().lower() not in {"same-origin", "none"}
            ):
                response = _reject("Cross-site POST request rejected (Sec-Fetch-Site).", 403)
                await response(scope, receive, send)
                return

            origin_values = request.headers.getlist("origin")
            if len(origin_values) > 1:
                response = _reject("Multiple Origin headers rejected.", 403)
                await response(scope, receive, send)
                return
            if len(origin_values) == 1:
                expected_origin = f"http://{validated_host}"
                if origin_values[0].strip().lower() != expected_origin:
                    response = _reject(
                        f"Cross-origin POST rejected: Origin '{origin_values[0]}' does not match '{expected_origin}'.",
                        403,
                    )
                    await response(scope, receive, send)
                    return

            content_types = request.headers.getlist("content-type")
            if len(content_types) != 1:
                response = _reject("Content-Type must be application/json.", 415)
                await response(scope, receive, send)
                return
            media_type = content_types[0].split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                response = _reject(
                    f"Unsupported Content-Type '{media_type}'. Expected application/json.",
                    415,
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


def _normalize_ip_country(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("ip_country must be a 2-letter country string or null.")
    cleaned = raw.strip().upper()
    return cleaned if cleaned else None


class _StubIpCountryChecker(IpCountryChecker):
    """Mutable offline IP country detector for deterministic VPN pre-flight testing."""

    def __init__(self, country: str | None = "US") -> None:
        super().__init__()
        self.country: str | None = _normalize_ip_country(country)

    async def detect_country(self) -> str | None:
        return self.country


class _HarnessStubConnector:
    """Deterministic offline connector override (zero outbound network requests)."""

    def __init__(self, connector_type: str) -> None:
        self.connector_type = connector_type

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        return HealthStatus(
            institution_id=str(institution["id"]),
            ok=True,
            has_credentials=True,
            message=f"Offline demo harness stub ready ({self.connector_type}).",
        )

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        is_broker = self.connector_type in {
            "ibkr_flex",
            "ibkr_mcp",
            "schwab_api",
            "schwab_mcp",
            "robinhood_mcp",
        }
        return SyncResult(
            institution_id=str(institution["id"]),
            status="ok",
            accounts_updated=1,
            holdings_updated=1 if is_broker else 0,
            transactions_added=0,
            documents_ingested=0,
            warnings=[
                f"Offline demo harness stub sync ({self.connector_type}); zero outbound network requests."
            ],
        )


def _make_minimal_pdf_bytes(lines: list[str]) -> bytes:
    """Build a valid single-page PDF 1.4 document with Helvetica text for offline ingestion."""
    stream_lines = ["BT", "/F1 11 Tf", "50 760 Td", "15 TL"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_lines.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
    stream_lines.append("ET")
    stream_bytes = "\n".join(stream_lines).encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


async def _read_dashboard_html_from_mcp(mcp: FastMCP) -> str:
    """Read `ui://financial-planner/dashboard.html` via FastMCP's resource API."""
    res = await mcp.read_resource(APP_URI)
    items = getattr(res, "contents", res)
    if isinstance(items, (list, tuple)) and items:
        first = items[0]
        raw = getattr(first, "content", None)
        if raw is None:
            raw = getattr(first, "text", None)
        if raw is None:
            raw = getattr(first, "blob", None)
        if isinstance(raw, bytes):
            return raw.decode("utf-8")
        if isinstance(raw, str):
            return raw
    if isinstance(res, str):
        return res
    raise RuntimeError(f"Unexpected MCP read_resource result for {APP_URI}: {type(res)!r}")


def _is_tool_visible_to_app(tool: Any) -> bool:
    """Return True when tool metadata omits visibility (None) or explicitly includes 'app'."""
    meta = getattr(tool, "meta", None)
    if meta is None:
        meta = getattr(tool, "_meta", None)
    if not isinstance(meta, dict):
        return True
    ui_meta = meta.get("ui")
    if not isinstance(ui_meta, dict):
        return True
    visibility = ui_meta.get("visibility")
    if visibility is None:
        return True
    if isinstance(visibility, str):
        return visibility == "app"
    if isinstance(visibility, (list, tuple, set)):
        return "app" in visibility
    return False


@dataclass
class HarnessState:
    """Encapsulates isolated MCP server, ephemeral storage, and offline stubs."""

    mcp: FastMCP
    runtime: AppRuntime
    secrets: MemorySecretStore
    ip_checker: _StubIpCountryChecker
    temp_dir: tempfile.TemporaryDirectory[str]
    allow_fallback: bool = False
    state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = field(default=False, init=False)

    @property
    def data_dir(self) -> Path:
        return Path(self.temp_dir.name)

    def close(self) -> None:
        """Idempotently clean up ephemeral temporary storage and secrets."""
        if self.closed:
            return
        self.closed = True
        atexit.unregister(self.close)
        self.secrets._data.clear()
        try:
            self.temp_dir.cleanup()
        except OSError:
            pass

    def __enter__(self) -> HarnessState:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


HOST_SHELL_HTML = Path(__file__).with_name("harness_shell.html").read_text(encoding="utf-8")

def _clear_imports_dir(imports_dir: Path) -> None:
    if not imports_dir.exists():
        imports_dir.mkdir(parents=True, exist_ok=True)
        return
    for child in imports_dir.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            try:
                child.unlink()
            except OSError:
                pass


def _reset_live_state(state: HarnessState) -> None:
    """Clear ephemeral live SQLite ledger, profile.yaml, and secrets cleanly."""
    state.runtime.reset_live_state()


async def _seed_demo_extras(state: HarnessState) -> None:
    """Seed optional sparse-state demo items (1099-DIV PDF + category rule) via real MCP tools."""
    tax_pdf = state.runtime.imports_dir / "2026_Demo_1099-DIV.pdf"
    tax_pdf.write_bytes(
        _make_minimal_pdf_bytes(
            [
                "Form 1099-DIV Dividends and Distributions",
                "Tax Year: 2026",
                "Payer Name: Synthetic Clearing Corp",
                "Box 1a Total ordinary dividends: $1,250.00",
                "Box 1b Qualified dividends: $1,050.00",
            ]
        )
    )
    ingest_res = await state.mcp.call_tool(
        "ingest_documents",
        {
            "source": "gdrive",
            "manifest": [
                {
                    "external_id": "DEMO_DRIVE_1099_DIV",
                    "source_url": "https://drive.google.com/file/d/DEMO_DRIVE_1099_DIV/view",
                    "filename": tax_pdf.name,
                    "mime_type": "application/pdf",
                    "local_path": str(tax_pdf),
                    "parser_hint": "auto",
                }
            ],
        },
    )
    parsed = int((ingest_res.structured_content or {}).get("parsed", 0))
    if parsed != 1:
        raise RuntimeError(f"Failed to ingest synthetic 1099-DIV fixture: {ingest_res.structured_content}")

    await state.mcp.call_tool(
        "app_update_category_rule",
        {
            "pattern": "Demo Supermarket",
            "category": "Groceries",
            "tx_type": "spend",
        },
    )

    today = utc_today()
    uncat_rows = [
        (
            "demo_extras_uncat_1",
            (today - timedelta(days=4)).isoformat(),
            -65.0,
            "COMPRA TARJ. 4921 Demo Artisan Workshop #412",
            "COMPRA TARJ. 4921 Demo Artisan Workshop #412 MADRID",
        ),
        (
            "demo_extras_uncat_2",
            (today - timedelta(days=12)).isoformat(),
            -55.0,
            "COMPRA TARJ. 4921 Demo Artisan Workshop #419",
            "COMPRA TARJ. 4921 Demo Artisan Workshop #419 MADRID",
        ),
        (
            "demo_extras_uncat_3",
            (today - timedelta(days=8)).isoformat(),
            -45.0,
            "Demo Bizum Friend Split",
            "BIZUM ENVIADO A DEMO FRIEND",
        ),
    ]
    for ext_id, dt_str, amt_eur, merchant, desc in uncat_rows:
        state.runtime.repo.upsert_transaction(
            {
                "account_id": "demo_eu_checking",
                "external_tx_id": ext_id,
                "booking_date": dt_str,
                "amount_local": amt_eur,
                "currency": "EUR",
                "amount_usd": round(amt_eur * DEMO_FX_USD_PER_EUR, 2),
                "amount_eur": amt_eur,
                "merchant": merchant,
                "description": desc,
                "category": "Uncategorized",
                "tx_type": "spend",
                "source": "demo_extras",
            }
        )


def create_harness_app(
    *,
    allow_fallback: bool = False,
    host: str | None = None,
    port: int | None = None,
) -> tuple[Starlette, HarnessState]:
    """Build an isolated Starlette MCP App host harness and its runtime state."""
    validated_host = _validate_loopback_host(host) if host is not None else None
    validated_port = _validate_port(port) if port is not None else None

    temp_dir = tempfile.TemporaryDirectory(prefix="fp-demo-harness-")
    secrets = MemorySecretStore()
    ip_checker = _StubIpCountryChecker(country="US")
    stub_connectors = [_HarnessStubConnector(ctype) for ctype in OFFLINE_STUB_CONNECTOR_TYPES]
    expected_data_dir = Path(temp_dir.name).resolve()

    try:
        mcp, runtime = create_server(
            data_dir=expected_data_dir,
            demo=True,
            secret_store=secrets,
            ip_checker=ip_checker,
            connector_overrides=stub_connectors,
        )
        if runtime.data_dir.resolve() != expected_data_dir:
            raise RuntimeError(
                f"Harness isolation violation: expected ephemeral data_dir '{expected_data_dir}', "
                f"got '{runtime.data_dir.resolve()}'."
            )
    except Exception:
        secrets._data.clear()
        try:
            temp_dir.cleanup()
        except OSError:
            pass
        raise

    state = HarnessState(
        mcp=mcp,
        runtime=runtime,
        secrets=secrets,
        ip_checker=ip_checker,
        temp_dir=temp_dir,
        allow_fallback=allow_fallback,
    )
    atexit.register(state.close)

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(
            content=HOST_SHELL_HTML,
            headers={"Cache-Control": "no-store"},
        )

    async def health(_request: Request) -> JSONResponse:
        html = await _read_dashboard_html_from_mcp(state.mcp)
        tools = await state.mcp.list_tools()
        ui_built = FALLBACK_SENTINEL not in html
        payload: dict[str, Any] = {
            "status": "ok",
            "data_mode": "demo" if state.runtime.demo else "live",
            "ui_built": ui_built,
            "ui_bytes": len(html.encode("utf-8")),
            "tools_count": len(tools),
        }
        instance_id = os.environ.get("FP_HARNESS_INSTANCE_ID", "").strip()
        if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", instance_id):
            payload["instance_id"] = instance_id
        return JSONResponse(payload)

    async def dashboard_html(_request: Request) -> Response:
        html = await _read_dashboard_html_from_mcp(state.mcp)
        if FALLBACK_SENTINEL in html and not state.allow_fallback:
            return PlainTextResponse(
                "Financial Planner UI bundle is not built yet. Run: cd ui && npm run build",
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return Response(
            content=html,
            status_code=200,
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Security-Policy": DASHBOARD_CSP,
                "Cache-Control": "no-store",
            },
        )

    async def reset_harness(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if raw_body.strip():
            try:
                body = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                return JSONResponse({"error": f"Invalid JSON body: {exc}"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": "Request body must be a JSON object."}, status_code=400)
        else:
            body = {}

        mode = str(body.get("mode") or "demo").strip().lower()
        if mode not in {"demo", "empty_live"}:
            return JSONResponse(
                {"error": f"Unsupported mode '{mode}'. Expected 'demo' or 'empty_live'."},
                status_code=400,
            )

        raw_seed_extras = body.get("seed_extras", False)
        if not isinstance(raw_seed_extras, bool):
            return JSONResponse(
                {"error": "seed_extras must be a JSON boolean."},
                status_code=400,
            )
        seed_extras = raw_seed_extras
        ip_raw = body.get("ip_country", "US")
        try:
            ip_country = _normalize_ip_country(ip_raw)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        async with state.state_lock:
            state.secrets._data.clear()
            _clear_imports_dir(state.runtime.imports_dir)
            _reset_live_state(state)
            state.ip_checker.country = ip_country

            applied_extras = False
            if mode == "demo":
                await state.mcp.call_tool("load_demo_data", {"reset": True})
                if seed_extras:
                    await _seed_demo_extras(state)
                    applied_extras = True
            else:
                await state.mcp.call_tool("switch_data_mode", {"mode": "live"})

            return JSONResponse(
                {
                    "status": "reset",
                    "data_mode": "demo" if state.runtime.demo else "live",
                    "seed_extras": applied_extras,
                    "ip_country": state.ip_checker.country,
                }
            )

    async def update_config(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": f"Invalid JSON body: {exc}"}, status_code=400)
        if not isinstance(body, dict) or "ip_country" not in body:
            return JSONResponse({"error": "JSON body must contain 'ip_country'."}, status_code=400)
        try:
            normalized = _normalize_ip_country(body["ip_country"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        async with state.state_lock:
            state.ip_checker.country = normalized
            return JSONResponse(
                {
                    "status": "updated",
                    "ip_country": state.ip_checker.country,
                }
            )

    async def call_tool(request: Request) -> Response:
        def _json_response(payload: dict[str, Any], *, status_code: int = 200) -> Response:
            encoded = json.dumps(payload, allow_nan=False).encode("utf-8")
            return Response(
                content=encoded,
                status_code=status_code,
                media_type="application/json",
                headers={
                    "X-FP-Payload-Bytes": str(len(encoded)),
                    "Cache-Control": "no-store",
                },
            )

        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return _json_response(
                {"isError": True, "content": [{"type": "text", "text": f"Invalid JSON body: {exc}"}]},
                status_code=400,
            )

        if not isinstance(body, dict):
            return _json_response(
                {"isError": True, "content": [{"type": "text", "text": "Request body must be a JSON object."}]},
                status_code=400,
            )

        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return _json_response(
                {"isError": True, "content": [{"type": "text", "text": "Tool 'name' must be a non-empty string."}]},
                status_code=400,
            )
        name = name.strip()

        raw_args = body.get("arguments")
        if raw_args is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            arguments = raw_args
        else:
            return _json_response(
                {"isError": True, "content": [{"type": "text", "text": "Tool 'arguments' must be a JSON object."}]},
                status_code=400,
            )

        caller = body.get("caller", "app")
        if caller not in {"app", "host"}:
            return _json_response(
                {"isError": True, "content": [{"type": "text", "text": "Tool 'caller' must be 'app' or 'host'."}]},
                status_code=400,
            )

        async with state.state_lock:
            tools = await state.mcp.list_tools()
            tool_by_name = {t.name: t for t in tools}
            tool = tool_by_name.get(name)
            if tool is None:
                return _json_response(
                    {"isError": True, "content": [{"type": "text", "text": f"Unknown MCP tool: '{name}'."}]},
                    status_code=404,
                )

            if caller == "app" and not _is_tool_visible_to_app(tool):
                return _json_response(
                    {
                        "isError": True,
                        "content": [{"type": "text", "text": f"Tool '{name}' is not permitted for MCP App caller."}],
                    },
                    status_code=403,
                )

            try:
                result = await state.mcp.call_tool(name, arguments)
                content_blocks = [
                    block.model_dump(by_alias=True, exclude_none=True)
                    if hasattr(block, "model_dump")
                    else block
                    for block in (result.content or [])
                ]
                wire: dict[str, Any] = {
                    "content": content_blocks,
                    "isError": bool(getattr(result, "is_error", False)),
                }
                if result.structured_content is not None:
                    wire["structuredContent"] = result.structured_content
                return _json_response(wire, status_code=200)
            except Exception as exc:  # noqa: BLE001
                return _json_response(
                    {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                    status_code=200,
                )

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            state.close()

    app = Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/harness/health", health, methods=["GET"]),
            Route("/api/harness/reset", reset_harness, methods=["POST"]),
            Route("/api/harness/config", update_config, methods=["POST"]),
            Route("/app/dashboard.html", dashboard_html, methods=["GET"]),
            Route("/api/mcp/call-tool", call_tool, methods=["POST"]),
        ],
        middleware=[
            Middleware(
                _LoopbackSecurityMiddleware,
                bound_host=validated_host,
                bound_port=validated_port,
            )
        ],
        lifespan=lifespan,
    )
    return app, state


def cli(argv: list[str] | None = None) -> None:
    """Run the local isolated Financial Planner MCP App Host Harness."""
    parser = argparse.ArgumentParser(
        description="Local isolated Financial Planner MCP App Host Harness (Demo Mode, loopback only)"
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1; non-loopback addresses are rejected)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="TCP port to bind on loopback (1-65535, default: 8765)",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not automatically open the harness URL in a browser",
    )
    parser.add_argument(
        "--allow-fallback",
        action="store_true",
        help="Serve the unbuilt placeholder HTML instead of returning HTTP 503",
    )
    args = parser.parse_args(argv)

    try:
        host = _validate_loopback_host(args.host)
        port = _validate_port(args.port)
    except ValueError as exc:
        parser.error(str(exc))

    app, state = create_harness_app(
        allow_fallback=args.allow_fallback,
        host=host,
        port=port,
    )
    url = _format_harness_url(host, port)

    if not args.no_open:
        timer = threading.Timer(0.8, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()

    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        state.close()


if __name__ == "__main__":
    cli()
