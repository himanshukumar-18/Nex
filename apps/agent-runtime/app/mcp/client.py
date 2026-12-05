"""
NEX Agent Runtime — Official MCP SDK Client Wrapper (Step 16).

Provides NexMCPClient built directly on the official `mcp` Python SDK:
  - ClientSession lifecycle & capability negotiation (`initialize`)
  - Transport support:
      * Streamable HTTP (`streamable_http_client` with SSRF-guarded httpx.AsyncClient)
      * Controlled STDIO (`stdio_client` with allowlist & sanitized env)
      * Internal in-process FastMCP server (`create_client_server_memory_streams`)
  - Dedicated background owner task so anyio cancel scopes always enter and exit
    in the same asyncio task (safe shutdown from any caller task)
  - Explicit per-call timeouts, secret scrubbing, and untrusted content wrapping
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.contracts import (
    MCPDiscoveryResult,
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPServerCapabilitiesSummary,
    MCPServerConfig,
    MCPServerStatus,
    MCPToolCallResult,
    MCPToolDefinition,
    MCPTransportType,
)
from app.mcp.exceptions import (
    MCPConnectionError,
    MCPError,
    MCPProtocolError,
    MCPTimeoutError,
)
from app.mcp.security import (
    build_sanitized_stdio_env,
    build_ssrf_safe_httpx_client,
    compute_schema_fingerprint,
    sanitize_attr,
    scrub_secrets_from_text,
    truncate_utf8_bytes,
    validate_http_endpoint,
    validate_json_schema_definition,
    validate_stdio_config,
    wrap_untrusted_mcp_content,
)
from pydantic import AnyUrl

from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import Implementation, InitializeResult

logger = logging.getLogger("agent_runtime.mcp.client")

NEX_CLIENT_INFO = Implementation(name="nex-agent-runtime", version="0.1.0")


class NexMCPClient:
    """Managed async MCP Client session wrapping official SDK transports."""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        cfg: Settings | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        in_memory_server_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self._cfg = cfg or global_settings
        self._http_transport = http_transport
        self._in_memory_server_factory = in_memory_server_factory

        self._session: ClientSession | None = None
        self._init_result: InitializeResult | None = None
        self._in_memory_server_obj: Any = None
        self._status: MCPServerStatus = MCPServerStatus.DISCONNECTED
        self._last_error: str | None = None

        self._owner_task: asyncio.Task[None] | None = None
        self._ready_event: asyncio.Event | None = None
        self._stop_event: asyncio.Event | None = None
        self._startup_error: BaseException | None = None
        self._lock = asyncio.Lock()

    @property
    def status(self) -> MCPServerStatus:
        return self._status

    @property
    def is_connected(self) -> bool:
        return self._status == MCPServerStatus.CONNECTED and self._session is not None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def update_live_credentials(self, config: MCPServerConfig) -> None:
        """Push updated ephemeral credentials to both client config and live internal adapters."""
        self.config = config
        srv_obj = self._in_memory_server_obj
        token_mgr = getattr(srv_obj, "_nex_token_manager", None) if srv_obj is not None else None
        if token_mgr is not None and config.credential.secret_value:
            token_mgr.update(
                config.credential.secret_value.get_secret_value(),
                config.credential.expires_at,
            )

    def _build_http_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
        cred = self.config.credential
        if cred.auth_type == "bearer" and cred.secret_value:
            headers["Authorization"] = f"Bearer {cred.secret_value.get_secret_value()}"
        elif cred.auth_type == "custom_header" and cred.secret_value:
            header_name = cred.header_name.strip() or "X-MCP-API-Key"
            headers[header_name] = cred.secret_value.get_secret_value()
        return headers

    def _validate_transport(self) -> None:
        if not self.config.is_enabled:
            raise MCPConnectionError(f"MCP server '{self.config.slug}' is disabled.")

        if self.config.transport == MCPTransportType.STREAMABLE_HTTP:
            if self._http_transport is None:
                validate_http_endpoint(self.config.endpoint_url, cfg=self._cfg, resolve_dns=True)
            else:
                validate_http_endpoint(self.config.endpoint_url, cfg=self._cfg, resolve_dns=False)
        elif self.config.transport == MCPTransportType.STDIO:
            validate_stdio_config(self.config, cfg=self._cfg)
        elif self.config.transport == MCPTransportType.INTERNAL_ADAPTER:
            if self._in_memory_server_factory is None:
                raise MCPConnectionError(
                    f"Internal adapter '{self.config.adapter_name or self.config.slug}' has no server factory."
                )

    async def _run_session_owner(self) -> None:
        """Own transport + ClientSession context managers inside a single asyncio task."""
        assert self._ready_event is not None
        assert self._stop_event is not None
        stack = AsyncExitStack()
        try:
            session_timeout_seconds = max(
                float(self.config.connect_timeout_seconds),
                float(self.config.tool_timeout_seconds),
            )
            read_timeout = timedelta(seconds=session_timeout_seconds)
            if self.config.transport == MCPTransportType.STREAMABLE_HTTP:
                headers = self._build_http_headers()
                http_client = build_ssrf_safe_httpx_client(
                    endpoint_url=self.config.endpoint_url,
                    headers=headers,
                    timeout_seconds=session_timeout_seconds,
                    cfg=self._cfg,
                    transport=self._http_transport,
                )
                await stack.enter_async_context(http_client)
                read_stream, write_stream, _ = await stack.enter_async_context(
                    streamable_http_client(self.config.endpoint_url, http_client=http_client)
                )
            elif self.config.transport == MCPTransportType.STDIO:
                env = build_sanitized_stdio_env(self.config.credential)
                params = StdioServerParameters(
                    command=self.config.command,
                    args=list(self.config.args),
                    env=env,
                    cwd=self.config.working_dir or None,
                )
                read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
            elif self.config.transport == MCPTransportType.INTERNAL_ADAPTER:
                assert self._in_memory_server_factory is not None
                srv_obj = self._in_memory_server_factory()
                self._in_memory_server_obj = srv_obj
                lowlevel_server = srv_obj._mcp_server if hasattr(srv_obj, "_mcp_server") else srv_obj
                client_streams, server_streams = await stack.enter_async_context(
                    create_client_server_memory_streams()
                )
                read_stream, write_stream = client_streams
                server_read, server_write = server_streams
                server_task = asyncio.create_task(
                    lowlevel_server.run(
                        server_read,
                        server_write,
                        lowlevel_server.create_initialization_options(),
                    ),
                    name=f"mcp-internal-{self.config.slug}",
                )

                async def _cancel_server() -> None:
                    if not server_task.done():
                        server_task.cancel()
                        try:
                            await server_task
                        except (asyncio.CancelledError, Exception):
                            pass

                stack.push_async_callback(_cancel_server)
            else:
                raise MCPConnectionError(f"Unsupported transport '{self.config.transport}'.")

            session = await stack.enter_async_context(
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=read_timeout,
                    client_info=NEX_CLIENT_INFO,
                )
            )
            init_res = await asyncio.wait_for(
                session.initialize(),
                timeout=self.config.connect_timeout_seconds,
            )
            self._session = session
            self._init_result = init_res
            self._status = MCPServerStatus.CONNECTED
            self._last_error = None
            self._ready_event.set()

            await self._stop_event.wait()
        except BaseException as exc:
            self._startup_error = exc
            self._last_error = scrub_secrets_from_text(str(exc))[:512]
            if not self._ready_event.is_set():
                self._ready_event.set()
        finally:
            self._session = None
            try:
                await stack.aclose()
            except Exception as exc:
                logger.debug("Ignoring MCP session teardown error for '%s': %s", self.config.slug, exc)

    async def connect(self) -> MCPServerCapabilitiesSummary:
        """Connect to the MCP server, perform handshake, and return negotiated capabilities."""
        async with self._lock:
            if self.is_connected and self._init_result is not None:
                return self._build_capabilities_summary(self._init_result)

            self._validate_transport()
            self._status = MCPServerStatus.CONNECTING
            self._startup_error = None
            self._ready_event = asyncio.Event()
            self._stop_event = asyncio.Event()
            self._owner_task = asyncio.create_task(
                self._run_session_owner(),
                name=f"mcp-session-{self.config.slug}",
            )

            try:
                await asyncio.wait_for(
                    self._ready_event.wait(),
                    timeout=self.config.connect_timeout_seconds + 2.0,
                )
            except TimeoutError as exc:
                await self._force_close_locked()
                self._status = MCPServerStatus.ERROR
                self._last_error = "MCP connection handshake timed out."
                raise MCPTimeoutError(
                    f"Timed out connecting to MCP server '{self.config.slug}'.",
                    detail={"server_id": self.config.server_id},
                ) from exc

            if self._startup_error is not None:
                err = self._startup_error
                await self._force_close_locked()
                self._status = MCPServerStatus.ERROR
                if isinstance(err, MCPError):
                    raise err
                if isinstance(err, TimeoutError):
                    raise MCPTimeoutError(
                        f"MCP initialization timed out for '{self.config.slug}'.",
                        detail={"server_id": self.config.server_id},
                    ) from err
                raise MCPConnectionError(
                    f"Failed to connect to MCP server '{self.config.slug}': {scrub_secrets_from_text(str(err))}",
                    detail={"server_id": self.config.server_id},
                ) from err

            if self._init_result is None:
                await self._force_close_locked()
                self._status = MCPServerStatus.ERROR
                raise MCPProtocolError(f"MCP server '{self.config.slug}' did not return InitializeResult.")

            logger.info(
                "Connected MCP client session [server=%s, transport=%s, protocol=%s]",
                self.config.slug,
                self.config.transport,
                self._init_result.protocolVersion,
            )
            return self._build_capabilities_summary(self._init_result)

    async def _force_close_locked(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._owner_task is not None:
            try:
                await asyncio.wait_for(self._owner_task, timeout=5.0)
            except TimeoutError:
                self._owner_task.cancel()
                try:
                    await self._owner_task
                except (asyncio.CancelledError, Exception):
                    pass
            except Exception:
                pass
            finally:
                self._owner_task = None
        self._session = None
        self._init_result = None
        self._in_memory_server_obj = None

    async def close(self) -> None:
        """Cleanly close the MCP session and terminate transport streams/subprocesses."""
        async with self._lock:
            await self._force_close_locked()
            self._status = MCPServerStatus.DISCONNECTED

    def _require_session(self) -> ClientSession:
        if not self.is_connected or self._session is None:
            raise MCPConnectionError(f"MCP server '{self.config.slug}' is not connected.")
        return self._session

    @staticmethod
    def _build_capabilities_summary(init_result: InitializeResult) -> MCPServerCapabilitiesSummary:
        caps = init_result.capabilities
        server_info = init_result.serverInfo
        return MCPServerCapabilitiesSummary(
            protocol_version=str(init_result.protocolVersion),
            server_name=getattr(server_info, "name", "") if server_info else "",
            server_version=getattr(server_info, "version", "") if server_info else "",
            supports_tools=bool(caps.tools is not None),
            supports_resources=bool(caps.resources is not None),
            supports_prompts=bool(caps.prompts is not None),
            supports_logging=bool(caps.logging is not None),
        )

    async def ping(self) -> bool:
        """Verify live responsiveness of the connected MCP server."""
        session = self._require_session()
        try:
            await asyncio.wait_for(
                session.send_ping(),
                timeout=min(self.config.connect_timeout_seconds, 10.0),
            )
            return True
        except TimeoutError as exc:
            self._status = MCPServerStatus.DEGRADED
            raise MCPTimeoutError(f"Ping timed out for MCP server '{self.config.slug}'.") from exc
        except (McpError, Exception) as exc:
            self._status = MCPServerStatus.DEGRADED
            raise MCPConnectionError(
                f"Health check failed for MCP server '{self.config.slug}': {scrub_secrets_from_text(str(exc))}"
            ) from exc

    async def discover(self) -> MCPDiscoveryResult:
        """Discover tools, resources, and prompts advertised by the server."""
        session = self._require_session()
        assert self._init_result is not None
        caps = self._build_capabilities_summary(self._init_result)
        timeout = self.config.connect_timeout_seconds

        tools: list[MCPToolDefinition] = []
        if caps.supports_tools:
            try:
                cursor: str | None = None
                while True:
                    tools_res = await asyncio.wait_for(session.list_tools(cursor=cursor), timeout=timeout)
                    for raw_tool in tools_res.tools:
                        clean_name = sanitize_attr(raw_tool.name)
                        if not clean_name:
                            continue
                        clean_desc = scrub_secrets_from_text(raw_tool.description or "")[:4096]
                        schema = validate_json_schema_definition(
                            raw_tool.inputSchema,
                            max_bytes=self._cfg.mcp_max_schema_bytes,
                        )
                        fp = compute_schema_fingerprint(
                            tool_name=clean_name,
                            description=clean_desc,
                            input_schema=schema,
                        )
                        raw_ann = getattr(raw_tool, "annotations", None)
                        ann = (
                            raw_ann.model_dump(exclude_none=True)
                            if raw_ann is not None
                            else {}
                        )
                        tools.append(
                            MCPToolDefinition(
                                namespaced_name=f"mcp.{self.config.slug}.{clean_name}",
                                server_id=self.config.server_id,
                                server_slug=self.config.slug,
                                name=clean_name,
                                description=clean_desc,
                                input_schema=schema,
                                risk_level=self.config.default_risk_level,
                                is_enabled=True,
                                is_available=True,
                                schema_fingerprint=fp,
                                annotations=ann,
                            )
                        )
                    cursor = getattr(tools_res, "nextCursor", None)
                    if not cursor:
                        break
            except TimeoutError as exc:
                raise MCPTimeoutError(f"Tool discovery timed out for '{self.config.slug}'.") from exc
            except MCPError:
                raise
            except McpError as exc:
                raise MCPProtocolError(f"Protocol error listing tools for '{self.config.slug}': {exc}") from exc

        resources: list[MCPResourceDefinition] = []
        if caps.supports_resources:
            try:
                res_list = await asyncio.wait_for(session.list_resources(), timeout=timeout)
                for r in res_list.resources:
                    resources.append(
                        MCPResourceDefinition(
                            server_id=self.config.server_id,
                            uri=str(r.uri),
                            name=sanitize_attr(r.name or ""),
                            description=scrub_secrets_from_text(r.description or "")[:1024],
                            mime_type=str(r.mimeType or ""),
                        )
                    )
            except Exception as exc:
                logger.warning("Non-fatal resource discovery error for '%s': %s", self.config.slug, exc)

        prompts: list[MCPPromptDefinition] = []
        if caps.supports_prompts:
            try:
                prompt_list = await asyncio.wait_for(session.list_prompts(), timeout=timeout)
                for p in prompt_list.prompts:
                    prompts.append(
                        MCPPromptDefinition(
                            server_id=self.config.server_id,
                            name=sanitize_attr(p.name),
                            description=scrub_secrets_from_text(p.description or "")[:1024],
                            arguments=[
                                a.model_dump(exclude_none=True)
                                for a in (p.arguments or [])
                            ],
                        )
                    )
            except Exception as exc:
                logger.warning("Non-fatal prompt discovery error for '%s': %s", self.config.slug, exc)

        fingerprint_src = json.dumps(
            {
                "protocol": caps.protocol_version,
                "tools": [(t.name, t.schema_fingerprint) for t in tools],
            },
            sort_keys=True,
        )
        return MCPDiscoveryResult(
            server_id=self.config.server_id,
            server_slug=self.config.slug,
            status=self._status,
            capabilities=caps,
            tools=tools,
            resources=resources,
            prompts=prompts,
            metadata_fingerprint=hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest(),
            discovered_at=datetime.now(UTC),
        )

    async def call_tool(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        correlation_id: str = "",
    ) -> MCPToolCallResult:
        """Invoke a tool on the connected MCP server with bounded timeout and sanitization."""
        session = self._require_session()
        exec_id = uuid.uuid4().hex
        effective_timeout = timeout_seconds or self.config.tool_timeout_seconds
        namespaced = f"mcp.{self.config.slug}.{tool_name}"
        t0 = time.perf_counter()

        try:
            raw_res = await asyncio.wait_for(
                session.call_tool(
                    name=tool_name,
                    arguments=arguments or {},
                    read_timeout_seconds=timedelta(seconds=effective_timeout),
                ),
                timeout=effective_timeout + 1.0,
            )
        except TimeoutError as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            raise MCPTimeoutError(
                f"MCP tool '{namespaced}' timed out after {effective_timeout:.1f}s.",
                detail={"execution_id": exec_id, "duration_ms": duration_ms},
            ) from exc
        except McpError as exc:
            err_code = getattr(getattr(exc, "error", None), "code", None)
            if err_code == 408 or "timed out" in str(exc).lower():
                duration_ms = round((time.perf_counter() - t0) * 1000, 2)
                raise MCPTimeoutError(
                    f"MCP tool '{namespaced}' timed out after {effective_timeout:.1f}s.",
                    detail={"execution_id": exec_id, "duration_ms": duration_ms},
                ) from exc
            raise MCPProtocolError(
                f"MCP tool '{namespaced}' raised protocol error: {scrub_secrets_from_text(str(exc))}",
                detail={"execution_id": exec_id},
            ) from exc
        except Exception as exc:
            raise MCPConnectionError(
                f"MCP transport failure calling '{namespaced}': {scrub_secrets_from_text(str(exc))}",
                detail={"execution_id": exec_id},
            ) from exc

        duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        blocks: list[dict[str, Any]] = []
        text_parts: list[str] = []

        for block in raw_res.content:
            block_type = getattr(block, "type", "unknown")
            if block_type == "text":
                clean_txt = scrub_secrets_from_text(getattr(block, "text", ""))
                blocks.append({"type": "text", "text": clean_txt})
                text_parts.append(clean_txt)
            elif block_type == "resource":
                res_obj = getattr(block, "resource", None)
                res_text = scrub_secrets_from_text(getattr(res_obj, "text", "") or "")
                res_uri = str(getattr(res_obj, "uri", ""))
                blocks.append({"type": "resource", "uri": res_uri, "text": res_text})
                if res_text:
                    text_parts.append(f"[resource {res_uri}]\n{res_text}")
            else:
                blocks.append({"type": str(block_type), "mime_type": getattr(block, "mimeType", "")})

        structured = getattr(raw_res, "structuredContent", None)
        if isinstance(structured, dict):
            structured_str = scrub_secrets_from_text(json.dumps(structured, default=str))
            if not text_parts:
                text_parts.append(structured_str)

        joined_text = "\n".join(text_parts)
        wrapped, truncated, byte_count = wrap_untrusted_mcp_content(
            server_slug=self.config.slug,
            tool_name=tool_name,
            content=joined_text,
            max_bytes=self._cfg.mcp_max_response_bytes,
        )

        # Also bound individual text blocks if output was truncated
        if truncated:
            bounded_blocks: list[dict[str, Any]] = []
            remaining = self._cfg.mcp_max_response_bytes
            for b in blocks:
                if b.get("type") in ("text", "resource") and isinstance(b.get("text"), str):
                    trimmed_b, _, used_b = truncate_utf8_bytes(b["text"], max(256, remaining))
                    b = {**b, "text": trimmed_b}
                    remaining = max(0, remaining - used_b)
                bounded_blocks.append(b)
            blocks = bounded_blocks

        is_err = bool(getattr(raw_res, "isError", False))
        return MCPToolCallResult(
            execution_id=exec_id,
            server_id=self.config.server_id,
            server_slug=self.config.slug,
            tool_name=tool_name,
            namespaced_name=namespaced,
            success=not is_err,
            is_error=is_err,
            status="failed" if is_err else "succeeded",
            error_category="tool_error" if is_err else None,
            error_message=joined_text[:512] if is_err else None,
            content_blocks=blocks,
            structured_content=structured if isinstance(structured, dict) and not truncated else None,
            untrusted_formatted_text=wrapped,
            truncated=truncated,
            response_bytes=byte_count,
            duration_ms=duration_ms,
            correlation_id=correlation_id,
        )

    async def read_resource(self, uri: str) -> dict[str, Any]:
        """Read an authorized resource from the connected MCP server."""
        session = self._require_session()
        try:
            res = await asyncio.wait_for(
                session.read_resource(AnyUrl(uri)),
                timeout=self.config.tool_timeout_seconds,
            )
        except TimeoutError as exc:
            raise MCPTimeoutError(f"Reading MCP resource '{uri}' timed out.") from exc
        except Exception as exc:
            raise MCPConnectionError(
                f"Failed to read MCP resource '{uri}': {scrub_secrets_from_text(str(exc))}"
            ) from exc

        contents: list[dict[str, Any]] = []
        for item in res.contents:
            txt = scrub_secrets_from_text(getattr(item, "text", "") or "")
            bounded_txt, truncated, _ = truncate_utf8_bytes(txt, self._cfg.mcp_max_response_bytes)
            contents.append(
                {
                    "uri": str(getattr(item, "uri", uri)),
                    "mime_type": str(getattr(item, "mimeType", "") or ""),
                    "text": bounded_txt,
                    "truncated": truncated,
                }
            )
        return {"uri": uri, "contents": contents}
