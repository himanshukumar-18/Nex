"""
NEX Agent Runtime — Centralized MCP Policy Enforcement & Execution Gate (Step 16).

Acts as the mandatory enforcement point between LangGraph / workflow nodes and
MCPConnectionManager:
  1. Validates tool availability and JSON Schema input arguments.
  2. Enforces per-run execution budgets, consecutive failure limits, and loop guards.
  3. Delegates authoritative RBAC, project/run isolation, and single-use human
     approval checks to Django (`/api/v1/internal/mcp/authorize/`), failing closed.
  4. Executes authorized tools via MCPConnectionManager with timeout & output bounds.
  5. Emits observability events (`RuntimeEventPublisher`) and persists immutable
     `MCPExecutionRecord` rows in Django (`/api/v1/internal/mcp/executions/`).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

import httpx
from app.agents import events
from app.agents.events import RuntimeEventPublisher, runtime_event_publisher
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.contracts import (
    MCPAccessLevel,
    MCPCredentialReference,
    MCPDiscoveryResult,
    MCPPolicyContext,
    MCPPolicyDecision,
    MCPRiskLevel,
    MCPServerConfig,
    MCPToolCallRequest,
    MCPToolCallResult,
    MCPTransportType,
)
from app.mcp.exceptions import (
    MCPApprovalRequiredError,
    MCPBudgetExceededError,
    MCPError,
    MCPPolicyDeniedError,
    MCPTimeoutError,
)
from app.mcp.manager import MCPConnectionManager, mcp_connection_manager
from app.mcp.registry import MCPToolRegistry, mcp_tool_registry
from app.mcp.security import compute_arguments_hash, scrub_secrets_from_text
from app.mcp.servers import MCPBuiltinExecutionScope, resolve_builtin_adapter_factory
from pydantic import SecretStr

logger = logging.getLogger("agent_runtime.mcp.policy")

AuthorizerCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
RecorderCallback = Callable[[dict[str, Any]], Awaitable[None]]

_SENSITIVE_ARG_KEYS = ("token", "secret", "password", "api_key", "private_key", "authorization")


def _scrub_arg_preview(args: dict[str, Any]) -> dict[str, Any]:
    """Produce a small, secret-scrubbed preview for telemetry events."""
    preview: dict[str, Any] = {}
    for k, v in list(args.items())[:15]:
        kl = str(k).lower()
        if any(tok in kl for tok in _SENSITIVE_ARG_KEYS):
            preview[k] = "[REDACTED]"
        elif isinstance(v, str):
            preview[k] = scrub_secrets_from_text(v[:160]) + ("..." if len(v) > 160 else "")
        elif isinstance(v, (int, float, bool)) or v is None:
            preview[k] = v
        elif isinstance(v, list):
            preview[k] = f"<list len={len(v)}>"
        elif isinstance(v, dict):
            preview[k] = f"<dict keys={len(v)}>"
        else:
            preview[k] = f"<{type(v).__name__}>"
    return preview


@dataclass
class _RunBudgetTracker:
    """In-memory per-AgentRun execution budget and repeat-loop counter."""

    call_count: int = 0
    consecutive_failures: int = 0
    repeated_calls: dict[str, int] = field(default_factory=dict)


class MCPPolicyEngine:
    """Authoritative runtime policy gate and audited executor for MCP tool calls."""

    def __init__(
        self,
        *,
        cfg: Settings | None = None,
        registry: MCPToolRegistry | None = None,
        manager: MCPConnectionManager | None = None,
        event_publisher: RuntimeEventPublisher | None = None,
        authorizer: AuthorizerCallback | None = None,
        execution_recorder: RecorderCallback | None = None,
        backend_transport: httpx.AsyncBaseTransport | None = None,
        max_identical_calls_per_run: int = 3,
        max_tracked_runs: int = 1024,
    ) -> None:
        self._cfg = cfg or global_settings
        self._registry = registry or mcp_tool_registry
        self._manager = manager or mcp_connection_manager
        self._events = event_publisher or runtime_event_publisher
        self._authorizer = authorizer
        self._recorder = execution_recorder
        self._backend_transport = backend_transport
        self._max_identical_calls_per_run = max(1, int(max_identical_calls_per_run))
        self._max_tracked_runs = max(32, int(max_tracked_runs))
        self._run_trackers: OrderedDict[str, _RunBudgetTracker] = OrderedDict()

    def _get_tracker(self, run_id: str) -> _RunBudgetTracker:
        tracker = self._run_trackers.get(run_id)
        if tracker is not None:
            self._run_trackers.move_to_end(run_id)
            return tracker
        tracker = _RunBudgetTracker()
        self._run_trackers[run_id] = tracker
        while len(self._run_trackers) > self._max_tracked_runs:
            self._run_trackers.popitem(last=False)
        return tracker

    def reset_run_budget(self, run_id: str) -> None:
        """Clear accumulated budget counters for a finished or reset AgentRun."""
        self._run_trackers.pop(run_id, None)

    def get_run_budget_snapshot(self, run_id: str) -> dict[str, Any]:
        """Inspect current budget usage for a given AgentRun."""
        tracker = self._run_trackers.get(run_id)
        if tracker is None:
            return {
                "run_id": run_id,
                "call_count": 0,
                "max_calls": self._cfg.mcp_max_tool_calls_per_run,
                "consecutive_failures": 0,
                "max_consecutive_failures": self._cfg.mcp_max_consecutive_failures,
            }
        return {
            "run_id": run_id,
            "call_count": tracker.call_count,
            "max_calls": self._cfg.mcp_max_tool_calls_per_run,
            "consecutive_failures": tracker.consecutive_failures,
            "max_consecutive_failures": self._cfg.mcp_max_consecutive_failures,
        }

    def _check_run_budget(
        self,
        *,
        run_id: str | None,
        namespaced_name: str,
        args_hash: str,
    ) -> None:
        if not run_id:
            return
        tracker = self._get_tracker(run_id)
        if tracker.call_count >= self._cfg.mcp_max_tool_calls_per_run:
            raise MCPBudgetExceededError(
                f"AgentRun '{run_id}' reached maximum MCP tool call limit "
                f"({self._cfg.mcp_max_tool_calls_per_run}).",
                detail={"run_id": run_id, "call_count": tracker.call_count},
            )
        if tracker.consecutive_failures >= self._cfg.mcp_max_consecutive_failures:
            raise MCPBudgetExceededError(
                f"AgentRun '{run_id}' halted after {tracker.consecutive_failures} "
                f"consecutive MCP tool failures.",
                detail={"run_id": run_id, "consecutive_failures": tracker.consecutive_failures},
            )
        call_sig = f"{namespaced_name}:{args_hash}"
        if tracker.repeated_calls.get(call_sig, 0) >= self._max_identical_calls_per_run:
            raise MCPBudgetExceededError(
                f"Infinite-loop guard blocked repeated identical call to '{namespaced_name}'.",
                detail={"run_id": run_id, "tool": namespaced_name},
            )

    def _internal_headers(self, correlation_id: str = "") -> dict[str, str]:
        headers = {
            "X-Internal-Service-Key": self._cfg.internal_service_secret,
            "Accept": "application/json",
        }
        if correlation_id:
            headers["X-Correlation-ID"] = correlation_id[:64]
        return headers

    async def _backend_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        correlation_id: str = "",
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            base_url=self._cfg.backend_url,
            timeout=self._cfg.backend_timeout_seconds,
            transport=self._backend_transport,
        ) as client:
            return await client.request(
                method=method,
                url=path,
                json=json_body,
                params=params,
                headers=self._internal_headers(correlation_id),
            )

    def _build_credential_ref(
        self,
        cred_data: dict[str, Any] | None,
        *,
        fallback: MCPCredentialReference | None = None,
    ) -> MCPCredentialReference | None:
        if not cred_data or not isinstance(cred_data, dict):
            return fallback
        raw_secret = cred_data.get("secret_value")
        raw_env = cred_data.get("env_vars") or {}
        raw_exp = cred_data.get("expires_at")
        parsed_exp: datetime | None = None
        if isinstance(raw_exp, datetime):
            parsed_exp = raw_exp
        elif isinstance(raw_exp, str) and raw_exp.strip():
            try:
                parsed_exp = datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00"))
            except ValueError:
                parsed_exp = None
        base_cred = fallback or MCPCredentialReference()
        if not raw_secret and not raw_env and parsed_exp is None:
            return fallback
        env_wrapped = {
            str(k): SecretStr(str(v))
            for k, v in raw_env.items()
            if k and v is not None
        }
        return MCPCredentialReference(
            auth_type=str(cred_data.get("auth_type") or base_cred.auth_type or "none"),
            header_name=str(cred_data.get("header_name") or base_cred.header_name or "Authorization"),
            secret_value=SecretStr(str(raw_secret)) if raw_secret else base_cred.secret_value,
            expires_at=parsed_exp if parsed_exp is not None else base_cred.expires_at,
            env_vars=env_wrapped or base_cred.env_vars,
        )

    def _inject_ephemeral_credentials(self, server_id: str, cred_data: dict[str, Any] | None) -> None:
        """Apply ephemeral credentials returned by Django auth only into active runtime config."""
        cfg = self._manager.get_config(server_id)
        if cfg is None:
            return
        updated_cred = self._build_credential_ref(cred_data, fallback=cfg.credential)
        if updated_cred is None or updated_cred is cfg.credential:
            return
        self._manager.register_server(cfg.model_copy(update={"credential": updated_cred}))

    async def _emit_event(
        self,
        *,
        run_id: str | None,
        event_type: str,
        data: dict[str, Any],
        severity: str = "info",
        message: str = "",
        correlation_id: str = "",
    ) -> None:
        if not run_id:
            return
        try:
            await self._events.emit(
                run_id=run_id,
                event_type=event_type,
                stage="mcp_tool",
                node="mcp_policy_engine",
                severity=severity,
                message=message,
                data=data,
                correlation_id=correlation_id,
            )
        except Exception as exc:
            logger.warning("Non-fatal MCP event emission error: %s", scrub_secrets_from_text(str(exc)))

    async def _record_execution(self, payload: dict[str, Any], *, correlation_id: str = "") -> None:
        if self._recorder is not None:
            try:
                await self._recorder(payload)
            except Exception as exc:
                logger.warning("Custom MCP execution recorder error: %s", scrub_secrets_from_text(str(exc)))
            return

        try:
            resp = await self._backend_request(
                "POST",
                "/api/v1/internal/mcp/executions/",
                json_body=payload,
                correlation_id=correlation_id,
            )
            if resp.status_code >= 400:
                logger.warning(
                    "Django MCP execution record failed (HTTP %s): %s",
                    resp.status_code,
                    scrub_secrets_from_text(resp.text[:300]),
                )
        except Exception as exc:
            logger.warning("Failed to record MCP execution audit row: %s", scrub_secrets_from_text(str(exc)))

    async def authorize(
        self,
        *,
        namespaced_name: str,
        arguments: dict[str, Any] | None,
        policy_context: MCPPolicyContext,
    ) -> tuple[MCPPolicyDecision, dict[str, Any]]:
        """Validate tool, schema, run budget, and centralized Django policy."""
        decision, validated_args, _ = await self._authorize_with_raw(
            namespaced_name=namespaced_name,
            arguments=arguments,
            policy_context=policy_context,
        )
        return decision, validated_args

    async def _authorize_with_raw(
        self,
        *,
        namespaced_name: str,
        arguments: dict[str, Any] | None,
        policy_context: MCPPolicyContext,
    ) -> tuple[MCPPolicyDecision, dict[str, Any], dict[str, Any]]:
        """Evaluate policy and return normalized decision alongside raw backend response."""
        if not self._cfg.mcp_enabled:
            raise MCPPolicyDeniedError("MCP subsystem is disabled by runtime configuration.")

        tool = self._registry.get_tool(namespaced_name, require_available=True)
        validated_args = self._registry.validate_arguments(namespaced_name, arguments)
        args_hash = compute_arguments_hash(validated_args)

        self._check_run_budget(
            run_id=policy_context.run_id,
            namespaced_name=namespaced_name,
            args_hash=args_hash,
        )

        auth_payload = {
            "user_id": policy_context.user_id,
            "tool_name": namespaced_name,
            "arguments": validated_args,
            "repository_id": policy_context.repository_id,
            "agent_run_id": policy_context.run_id,
            "approval_id": policy_context.approval_id,
            "schema_fingerprint": tool.schema_fingerprint,
            "correlation_id": policy_context.correlation_id,
        }

        if self._authorizer is not None:
            raw_decision = await self._authorizer(auth_payload)
        else:
            try:
                resp = await self._backend_request(
                    "POST",
                    "/api/v1/internal/mcp/authorize/",
                    json_body=auth_payload,
                    correlation_id=policy_context.correlation_id,
                )
            except Exception as exc:
                logger.error("Django MCP authorization request failed: %s", scrub_secrets_from_text(str(exc)))
                raise MCPPolicyDeniedError(
                    "MCP authorization service unavailable; failing closed."
                ) from exc

            if resp.status_code >= 500:
                raise MCPPolicyDeniedError("MCP authorization backend error; failing closed.")
            if resp.status_code == 404:
                raise MCPPolicyDeniedError("User or tool identity rejected by MCP authorization backend.")
            if resp.status_code >= 400:
                raise MCPPolicyDeniedError(
                    f"MCP authorization rejected request (HTTP {resp.status_code})."
                )
            raw_decision = resp.json()

        decision = MCPPolicyDecision(
            allowed=bool(raw_decision.get("allowed", False)),
            requires_approval=bool(raw_decision.get("requires_approval", False)),
            approval_status=str(raw_decision.get("approval_status", "denied")),
            approval_id=raw_decision.get("approval_id"),
            reason=str(raw_decision.get("reason", "")),
            effective_access_level=MCPAccessLevel(
                str(raw_decision.get("effective_access_level") or MCPAccessLevel.DENY.value)
            ),
            risk_level=MCPRiskLevel(
                str(raw_decision.get("risk_level") or tool.risk_level.value)
            ),
        )

        if not decision.allowed:
            if decision.requires_approval:
                await self._emit_event(
                    run_id=policy_context.run_id,
                    event_type=events.MCP_APPROVAL_REQUESTED,
                    severity="warning",
                    message=decision.reason or f"Human approval required for '{namespaced_name}'.",
                    data={
                        "approval_id": decision.approval_id,
                        "server_id": tool.server_id,
                        "tool_name": namespaced_name,
                        "risk_level": decision.risk_level.value,
                    },
                    correlation_id=policy_context.correlation_id,
                )
                raise MCPApprovalRequiredError(
                    message=decision.reason or f"Human approval required for MCP tool '{namespaced_name}'.",
                    approval_id=decision.approval_id,
                    server_id=tool.server_id,
                    tool_name=namespaced_name,
                    risk_level=decision.risk_level.value,
                )

            await self._emit_event(
                run_id=policy_context.run_id,
                event_type=events.MCP_POLICY_DENIED,
                severity="warning",
                message=decision.reason or f"Access denied for MCP tool '{namespaced_name}'.",
                data={
                    "server_id": tool.server_id,
                    "tool_name": namespaced_name,
                    "risk_level": decision.risk_level.value,
                },
                correlation_id=policy_context.correlation_id,
            )
            raise MCPPolicyDeniedError(
                decision.reason or f"MCP tool '{namespaced_name}' denied by policy."
            )

        self._inject_ephemeral_credentials(tool.server_id, raw_decision.get("credential"))
        return decision, validated_args, raw_decision

    async def _prepare_scoped_builtin_server(
        self,
        *,
        srv_cfg: MCPServerConfig,
        tool_name: str,
        ctx: MCPPolicyContext,
        raw_decision: dict[str, Any],
    ) -> str:
        """Bind managed github/filesystem built-in adapters to an isolated user/run/repository scope."""
        adapter_lower = (srv_cfg.adapter_name or "").strip().lower()
        auth_ctx = raw_decision.get("authorized_context")
        auth_map = auth_ctx if isinstance(auth_ctx, dict) else {}

        auth_user_id = str(auth_map.get("user_id") or ctx.user_id or "").strip() or None
        auth_repo_id = (
            str(auth_map.get("repository_id") or "").strip()
            or (ctx.repository_id or "").strip()
            or (srv_cfg.repository_id or "").strip()
            or None
        )
        auth_repo_full_name = (
            str(auth_map.get("repository_full_name") or "").strip()
            or srv_cfg.repository_full_name
        )
        auth_run_id = (
            str(auth_map.get("run_id") or "").strip()
            or (ctx.run_id or "").strip()
            or None
        )

        if not auth_repo_id:
            raise MCPPolicyDeniedError(
                f"Built-in '{adapter_lower}' MCP adapter requires an authorized repository context."
            )
        if adapter_lower == "coding_workspace" and (not auth_user_id or not auth_run_id):
            raise MCPPolicyDeniedError(
                "Coding workspace MCP adapter requires authorized user_id, repository_id, and AgentRun context."
            )
        if adapter_lower == "github" and tool_name == "get_repository_intelligence" and not auth_run_id:
            raise MCPPolicyDeniedError(
                "GitHub repository intelligence MCP tool requires an authorized AgentRun context."
            )

        scoped_server_id = (
            f"{srv_cfg.server_id}::scope::{auth_user_id or 'anon'}:{auth_repo_id}:{auth_run_id or 'norun'}"
        )
        fresh_cred = self._build_credential_ref(
            raw_decision.get("credential"),
            fallback=srv_cfg.credential,
        ) or srv_cfg.credential
        scoped_cfg = srv_cfg.model_copy(
            update={
                "server_id": scoped_server_id,
                "repository_id": auth_repo_id,
                "repository_full_name": auth_repo_full_name,
                "credential": fresh_cred,
            }
        )

        async def _refresh_token(force_refresh: bool) -> tuple[str | None, datetime | None]:
            refreshed = await self.fetch_runtime_server_config(
                srv_cfg.server_id,
                user_id=auth_user_id,
                repository_id=auth_repo_id,
                include_credentials=True,
                force_refresh=force_refresh,
                correlation_id=ctx.correlation_id,
            )
            tok = (
                refreshed.credential.secret_value.get_secret_value()
                if refreshed.credential.secret_value
                else None
            )
            return tok, refreshed.credential.expires_at

        existing_cfg = self._manager.get_config(scoped_server_id)
        if existing_cfg is None:
            scope = MCPBuiltinExecutionScope(
                user_id=auth_user_id,
                repository_id=auth_repo_id,
                repository_full_name=auth_repo_full_name,
                run_id=auth_run_id,
                token_refresher=_refresh_token,
            )
            factory = resolve_builtin_adapter_factory(scoped_cfg, cfg=self._cfg, scope=scope)
            await self._manager.connect(
                scoped_cfg,
                in_memory_server_factory=factory,
                is_managed_builtin=True,
            )
        else:
            self._manager.register_server(scoped_cfg, is_managed_builtin=True)
        return scoped_server_id

    async def execute_tool(self, request: MCPToolCallRequest) -> MCPToolCallResult:
        """Authorize, budget-check, execute, emit events, and audit an MCP tool call."""
        ctx = request.policy_context
        decision, validated_args, raw_decision = await self._authorize_with_raw(
            namespaced_name=request.namespaced_name,
            arguments=request.arguments,
            policy_context=ctx,
        )
        tool = self._registry.get_tool(request.namespaced_name, require_available=True)
        args_hash = compute_arguments_hash(validated_args)
        req_bytes = len(json.dumps(validated_args, default=str).encode("utf-8"))

        tracker = self._get_tracker(ctx.run_id) if ctx.run_id else None
        if tracker is not None:
            tracker.call_count += 1
            call_sig = f"{request.namespaced_name}:{args_hash}"
            tracker.repeated_calls[call_sig] = tracker.repeated_calls.get(call_sig, 0) + 1

        execution_id = f"mcp-{uuid.uuid4().hex[:16]}"
        started_at = datetime.now(UTC)
        t0 = perf_counter()

        await self._emit_event(
            run_id=ctx.run_id,
            event_type=events.TOOL_STARTED,
            message=f"Executing MCP tool '{request.namespaced_name}'",
            data={
                "execution_id": execution_id,
                "server_id": tool.server_id,
                "tool_name": request.namespaced_name,
                "risk_level": decision.risk_level.value,
                "arguments_preview": _scrub_arg_preview(validated_args),
            },
            correlation_id=ctx.correlation_id,
        )

        srv_cfg = self._manager.get_config(tool.server_id)
        timeout = request.timeout_seconds or (
            srv_cfg.tool_timeout_seconds if srv_cfg else self._cfg.mcp_tool_timeout_seconds
        )

        try:
            target_server_id = tool.server_id
            if (
                srv_cfg is not None
                and srv_cfg.transport == MCPTransportType.INTERNAL_ADAPTER
                and (srv_cfg.adapter_name or "").strip().lower()
                in ("github", "filesystem", "coding_workspace")
                and self._manager.is_managed_builtin(tool.server_id)
            ):
                target_server_id = await self._prepare_scoped_builtin_server(
                    srv_cfg=srv_cfg,
                    tool_name=tool.name,
                    ctx=ctx,
                    raw_decision=raw_decision,
                )

            result = await self._manager.call_tool(
                server_id=target_server_id,
                tool_name=tool.name,
                arguments=validated_args,
                timeout_seconds=timeout,
                correlation_id=ctx.correlation_id,
            )
        except MCPError as exc:
            elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
            completed_at = datetime.now(UTC)
            if tracker is not None:
                tracker.consecutive_failures += 1

            record_status = "timeout" if isinstance(exc, MCPTimeoutError) else "failed"
            safe_err = scrub_secrets_from_text(str(exc.message))
            await self._emit_event(
                run_id=ctx.run_id,
                event_type=events.TOOL_FAILED,
                severity="error",
                message=safe_err,
                data={
                    "execution_id": execution_id,
                    "server_id": tool.server_id,
                    "tool_name": request.namespaced_name,
                    "error_category": exc.error_category,
                    "duration_ms": elapsed_ms,
                },
                correlation_id=ctx.correlation_id,
            )
            await self._record_execution(
                {
                    "user_id": ctx.user_id,
                    "repository_id": ctx.repository_id,
                    "agent_run_id": ctx.run_id,
                    "server_id": tool.server_id,
                    "tool_name": request.namespaced_name,
                    "approval_request_id": decision.approval_id,
                    "execution_id": execution_id,
                    "status": record_status,
                    "error_category": exc.error_category,
                    "error_message": safe_err[:1024],
                    "started_at": started_at.isoformat(),
                    "completed_at": completed_at.isoformat(),
                    "duration_ms": elapsed_ms,
                    "request_bytes": req_bytes,
                    "response_bytes": 0,
                    "correlation_id": ctx.correlation_id,
                },
                correlation_id=ctx.correlation_id,
            )
            raise

        completed_at = datetime.now(UTC)
        succeeded = bool(result.success and not result.is_error)
        if tracker is not None:
            if succeeded:
                tracker.consecutive_failures = 0
            else:
                tracker.consecutive_failures += 1

        final_result = result.model_copy(
            update={
                "execution_id": execution_id,
                "namespaced_name": request.namespaced_name,
                "correlation_id": ctx.correlation_id,
            }
        )

        event_type = events.TOOL_COMPLETED if succeeded else events.TOOL_FAILED
        await self._emit_event(
            run_id=ctx.run_id,
            event_type=event_type,
            severity="info" if succeeded else "error",
            message=(
                f"MCP tool '{request.namespaced_name}' completed"
                if succeeded
                else (final_result.error_message or f"MCP tool '{request.namespaced_name}' failed")
            ),
            data={
                "execution_id": execution_id,
                "server_id": tool.server_id,
                "tool_name": request.namespaced_name,
                "status": "succeeded" if succeeded else "failed",
                "duration_ms": final_result.duration_ms,
                "response_bytes": final_result.response_bytes,
            },
            correlation_id=ctx.correlation_id,
        )

        await self._record_execution(
            {
                "user_id": ctx.user_id,
                "repository_id": ctx.repository_id,
                "agent_run_id": ctx.run_id,
                "server_id": tool.server_id,
                "tool_name": request.namespaced_name,
                "approval_request_id": decision.approval_id,
                "execution_id": execution_id,
                "status": "succeeded" if succeeded else "failed",
                "error_category": final_result.error_category or ("" if succeeded else "tool_error"),
                "error_message": scrub_secrets_from_text(final_result.error_message or "")[:1024],
                "started_at": started_at.isoformat(),
                "completed_at": completed_at.isoformat(),
                "duration_ms": final_result.duration_ms,
                "request_bytes": req_bytes,
                "response_bytes": final_result.response_bytes,
                "correlation_id": ctx.correlation_id,
            },
            correlation_id=ctx.correlation_id,
        )
        return final_result

    async def fetch_runtime_server_config(
        self,
        server_id: str,
        *,
        user_id: str | None = None,
        repository_id: str | None = None,
        include_credentials: bool = True,
        force_refresh: bool = False,
        correlation_id: str = "",
    ) -> MCPServerConfig:
        """Fetch sanitized MCPServerConfig + ephemeral credentials from Django internal API."""
        params: dict[str, Any] = {
            "include_credentials": "true" if include_credentials else "false",
            "force_refresh": "true" if force_refresh else "false",
        }
        if user_id:
            params["user_id"] = user_id
        if repository_id:
            params["repository_id"] = repository_id

        resp = await self._backend_request(
            "GET",
            f"/api/v1/internal/mcp/servers/{server_id}/runtime-config/",
            params=params,
            correlation_id=correlation_id,
        )
        if resp.status_code >= 400:
            raise MCPPolicyDeniedError(
                f"Failed to load MCP server configuration (HTTP {resp.status_code})."
            )
        raw = resp.json()
        cred_raw = raw.get("credential") or {}
        cred = self._build_credential_ref(cred_raw) or MCPCredentialReference()
        return MCPServerConfig(
            server_id=str(raw["server_id"]),
            slug=str(raw["slug"]),
            name=str(raw["name"]),
            transport=MCPTransportType(str(raw["transport"])),
            is_enabled=bool(raw.get("is_enabled", True)),
            is_builtin=bool(raw.get("is_builtin", False)),
            adapter_name=str(raw.get("adapter_name") or ""),
            repository_id=raw.get("repository_id"),
            repository_full_name=str(raw.get("repository_full_name") or ""),
            endpoint_url=str(raw.get("endpoint_url") or ""),
            command=str(raw.get("command") or ""),
            args=list(raw.get("args") or []),
            working_dir=str(raw.get("working_dir") or ""),
            connect_timeout_seconds=float(raw.get("connect_timeout_seconds") or 10.0),
            tool_timeout_seconds=float(raw.get("tool_timeout_seconds") or 30.0),
            default_risk_level=MCPRiskLevel(str(raw.get("default_risk_level") or "read")),
            allowed_domains=list(raw.get("allowed_domains") or []),
            credential=cred,
        )

    async def sync_discovery_to_backend(
        self,
        discovery: MCPDiscoveryResult,
        *,
        status_override: str | None = None,
        error_message: str = "",
        run_id: str | None = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Persist discovered capabilities and tools back to Django PostgreSQL."""
        payload = {
            "capabilities": discovery.capabilities.model_dump(),
            "metadata_fingerprint": discovery.metadata_fingerprint,
            "status": status_override or discovery.status.value,
            "error_message": scrub_secrets_from_text(error_message)[:1024],
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                    "schema_fingerprint": t.schema_fingerprint,
                    "risk_level": t.risk_level.value,
                    "requires_approval": t.requires_approval,
                    "annotations": t.annotations,
                }
                for t in discovery.tools
            ],
        }
        resp = await self._backend_request(
            "POST",
            f"/api/v1/internal/mcp/servers/{discovery.server_id}/sync-tools/",
            json_body=payload,
            correlation_id=correlation_id,
        )
        if resp.status_code >= 400:
            raise MCPPolicyDeniedError(
                f"Failed to sync MCP discovery snapshot to backend (HTTP {resp.status_code})."
            )
        summary: dict[str, Any] = resp.json()
        await self._emit_event(
            run_id=run_id,
            event_type=events.MCP_DISCOVERY_COMPLETED,
            message=f"Discovered {summary.get('total_tools', 0)} MCP tool(s) for '{discovery.server_slug}'",
            data=summary,
            correlation_id=correlation_id,
        )
        return summary


mcp_policy_engine = MCPPolicyEngine()
