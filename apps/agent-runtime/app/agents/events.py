"""
NEX Agent Runtime — Event Instrumentation & Publishing Client (Phase 5).

Provides event type constants, telemetry data structures, and the asynchronous
HTTP publisher for reporting runtime events to the Django backend.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from app.core.http_client import get_http_client_instance
from app.core.logging import get_correlation_id
from langchain_core.callbacks import AsyncCallbackHandler
from pydantic import BaseModel, Field

logger = logging.getLogger("agent_runtime.agents.events")

# ---------------------------------------------------------------------------
# Event Catalog Constants (Synchronized with Django Backend)
# ---------------------------------------------------------------------------
RUN_CREATED = "run.created"
RUN_QUEUED = "run.queued"
RUN_STARTED = "run.started"
RUN_COMPLETED = "run.completed"
RUN_FAILED = "run.failed"
RUN_CANCELLED = "run.cancelled"

WORKFLOW_STARTED = "workflow.started"
WORKFLOW_STAGE_STARTED = "workflow.stage.started"
WORKFLOW_STAGE_COMPLETED = "workflow.stage.completed"
WORKFLOW_STAGE_FAILED = "workflow.stage.failed"
WORKFLOW_COMPLETED = "workflow.completed"

WORKFLOW_NODE_STARTED = "workflow.node.started"
WORKFLOW_NODE_COMPLETED = "workflow.node.completed"
WORKFLOW_NODE_FAILED = "workflow.node.failed"
WORKFLOW_NODE_RETRYING = "workflow.node.retrying"

TOOL_STARTED = "tool.started"
TOOL_COMPLETED = "tool.completed"
TOOL_FAILED = "tool.failed"

MCP_DISCOVERY_COMPLETED = "mcp.discovery.completed"
MCP_POLICY_DENIED = "mcp.policy.denied"
MCP_APPROVAL_REQUESTED = "mcp.approval.requested"
MCP_APPROVAL_RESOLVED = "mcp.approval.resolved"

SANDBOX_QUEUED = "sandbox.queued"
SANDBOX_CREATING = "sandbox.creating"
SANDBOX_STARTED = "sandbox.started"
SANDBOX_COMPLETED = "sandbox.completed"
SANDBOX_FAILED = "sandbox.failed"
SANDBOX_TIMED_OUT = "sandbox.timed_out"
SANDBOX_CANCELLED = "sandbox.cancelled"
SANDBOX_CLEANED = "sandbox.cleaned"
SANDBOX_CLEANUP_FAILED = "sandbox.cleanup_failed"
SANDBOX_DENIED = "sandbox.denied"

LLM_REQUEST_STARTED = "llm.request.started"
LLM_REQUEST_COMPLETED = "llm.request.completed"
LLM_REQUEST_FAILED = "llm.request.failed"
LLM_USAGE = "llm.usage"

EXECUTION_PROGRESS = "execution.progress"
EXECUTION_WARNING = "execution.warning"
EXECUTION_LOG = "execution.log"
EXECUTION_METRIC = "execution.metric"

RUN_CANCELLATION_REQUESTED = "run.cancellation.requested"
RUN_CANCELLATION_ACKNOWLEDGED = "run.cancellation.acknowledged"


class RuntimeEventPayload(BaseModel):
    """Event payload sent from agent runtime to Django internal events endpoint."""

    event_type: str
    workflow: str = ""
    stage: str = ""
    node: str = ""
    severity: str = "info"
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    source: str = "agent-runtime"


class RuntimeEventPublisher:
    """
    Asynchronously transmits execution events from FastAPI runtime to Django backend.

    Non-blocking, fault-tolerant: network errors or reporting timeouts are logged
    as warnings and do not interrupt or fail the active workflow.
    """

    async def emit(
        self,
        *,
        run_id: str,
        event_type: str,
        data: dict[str, Any] | None = None,
        stage: str = "",
        node: str = "",
        severity: str = "info",
        message: str = "",
        workflow: str = "",
        correlation_id: str = "",
    ) -> bool:
        """Publish single event to Django internal events API."""
        if not run_id:
            return False

        payload = {
            "event_type": event_type,
            "data": data or {},
            "stage": stage,
            "node": node,
            "severity": severity,
            "message": message,
            "workflow": workflow,
            "source": "agent-runtime",
        }

        cid = correlation_id or get_correlation_id()
        headers = {"X-Correlation-Id": cid} if cid else {}

        try:
            client = await get_http_client_instance()
            url = f"/api/v1/internal/agent-runs/{run_id}/events/"
            resp = await client.post(url, json=payload, headers=headers, timeout=3.0)
            if resp.status_code in (200, 201):
                return True
            logger.warning(
                "Django rejected event %s for run %s (HTTP %d): %s",
                event_type,
                run_id,
                resp.status_code,
                resp.text[:256],
            )
            return False
        except (httpx.RequestError, OSError) as exc:
            logger.warning(
                "Network error transmitting event %s for run %s to Django: %s",
                event_type,
                run_id,
                exc,
            )
            return False

    async def emit_batch(
        self,
        *,
        run_id: str,
        events: list[dict[str, Any]],
        correlation_id: str = "",
    ) -> bool:
        """Publish list of events to Django in a single batch request."""
        if not run_id or not events:
            return False

        cid = correlation_id or get_correlation_id()
        headers = {"X-Correlation-Id": cid} if cid else {}

        try:
            client = await get_http_client_instance()
            url = f"/api/v1/internal/agent-runs/{run_id}/events/"
            resp = await client.post(url, json=events, headers=headers, timeout=5.0)
            if resp.status_code in (200, 201):
                return True
            logger.warning(
                "Django rejected batch events for run %s (HTTP %d): %s",
                run_id,
                resp.status_code,
                resp.text[:256],
            )
            return False
        except (httpx.RequestError, OSError) as exc:
            logger.warning(
                "Network error transmitting batch events for run %s to Django: %s",
                run_id,
                exc,
            )
            return False


# Singleton runtime event publisher
runtime_event_publisher = RuntimeEventPublisher()


class NexLLMObservabilityCallbackHandler(AsyncCallbackHandler):
    """
    LangChain callback handler capturing LLM invocation lifecycle and token telemetry.
    Emits llm.request.started, llm.request.completed, and llm.usage.
    """

    def __init__(
        self,
        *,
        run_id: str,
        workflow: str = "",
        correlation_id: str = "",
    ) -> None:
        super().__init__()
        self.run_id = run_id
        self.workflow = workflow
        self.correlation_id = correlation_id
        self._start_times: dict[str, float] = {}
        self._models: dict[str, str] = {}

    async def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: Any,
        **kwargs: Any,
    ) -> None:
        run_key = str(run_id)
        self._start_times[run_key] = time.perf_counter()
        model_name = (
            kwargs.get("invocation_params", {}).get("model")
            or serialized.get("kwargs", {}).get("model")
            or serialized.get("name", "unknown_model")
        )
        self._models[run_key] = model_name
        prompt_preview = (prompts[0][:200] + "...") if prompts else ""

        await runtime_event_publisher.emit(
            run_id=self.run_id,
            event_type=LLM_REQUEST_STARTED,
            workflow=self.workflow,
            correlation_id=self.correlation_id,
            data={
                "model": model_name,
                "prompt_preview": prompt_preview,
            },
            message=f"LLM request initiated [{model_name}]",
        )

    async def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: Any,
        **kwargs: Any,
    ) -> None:
        run_key = str(run_id)
        self._start_times[run_key] = time.perf_counter()
        model_name = (
            kwargs.get("invocation_params", {}).get("model")
            or serialized.get("kwargs", {}).get("model")
            or serialized.get("name", "unknown_model")
        )
        self._models[run_key] = model_name
        preview = ""
        if messages and messages[0]:
            first_msg = messages[0][0]
            preview = str(getattr(first_msg, "content", ""))[:200]

        await runtime_event_publisher.emit(
            run_id=self.run_id,
            event_type=LLM_REQUEST_STARTED,
            workflow=self.workflow,
            correlation_id=self.correlation_id,
            data={
                "model": model_name,
                "prompt_preview": preview,
            },
            message=f"LLM chat request initiated [{model_name}]",
        )

    async def on_llm_end(
        self,
        response: Any,
        *,
        run_id: Any,
        **kwargs: Any,
    ) -> None:
        run_key = str(run_id)
        t0 = self._start_times.pop(run_key, None)
        duration_ms = round((time.perf_counter() - t0) * 1000, 2) if t0 else 0.0
        model_name = self._models.pop(run_key, "unknown_model")

        token_usage: dict[str, Any] = {}
        if hasattr(response, "llm_output") and isinstance(response.llm_output, dict):
            token_usage = response.llm_output.get("token_usage", {}) or {}

        if not token_usage and hasattr(response, "generations") and response.generations:
            gen_list = response.generations[0]
            if gen_list and hasattr(gen_list[0], "message"):
                msg = gen_list[0].message
                usage_meta = getattr(msg, "usage_metadata", None)
                if isinstance(usage_meta, dict):
                    token_usage = {
                        "prompt_tokens": usage_meta.get("input_tokens", 0),
                        "completion_tokens": usage_meta.get("output_tokens", 0),
                        "total_tokens": usage_meta.get("total_tokens", 0),
                    }

        input_tokens = token_usage.get("prompt_tokens", 0)
        output_tokens = token_usage.get("completion_tokens", 0)
        total_tokens = token_usage.get("total_tokens", input_tokens + output_tokens)

        from app.agents.llm_provider import estimate_cost_usd
        cost_usd = estimate_cost_usd(model_name, input_tokens, output_tokens)

        await runtime_event_publisher.emit(
            run_id=self.run_id,
            event_type=LLM_REQUEST_COMPLETED,
            workflow=self.workflow,
            correlation_id=self.correlation_id,
            data={
                "model": model_name,
                "duration_ms": duration_ms,
                "estimated_cost_usd": cost_usd,
            },
            message=f"LLM request completed in {duration_ms}ms [{model_name}]",
        )

        await runtime_event_publisher.emit(
            run_id=self.run_id,
            event_type=LLM_USAGE,
            workflow=self.workflow,
            correlation_id=self.correlation_id,
            data={
                "model": model_name,
                "prompt_tokens": input_tokens,
                "completion_tokens": output_tokens,
                "total_tokens": total_tokens,
                "duration_ms": duration_ms,
                "estimated_cost_usd": cost_usd,
            },
            message=f"Tokens used: {total_tokens} (in={input_tokens}, out={output_tokens}, est=${cost_usd:.6f})",
        )

    async def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        **kwargs: Any,
    ) -> None:
        run_key = str(run_id)
        t0 = self._start_times.pop(run_key, None)
        duration_ms = round((time.perf_counter() - t0) * 1000, 2) if t0 else 0.0
        model_name = self._models.pop(run_key, "unknown_model")

        await runtime_event_publisher.emit(
            run_id=self.run_id,
            event_type=LLM_REQUEST_FAILED,
            workflow=self.workflow,
            severity="error",
            correlation_id=self.correlation_id,
            data={
                "model": model_name,
                "duration_ms": duration_ms,
                "error": str(error),
            },
            message=f"LLM request failed: {error}",
        )

