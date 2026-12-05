"""
NEX Agent Runtime — LangChain & LangGraph MCP Tool Bridge (Step 16).

Bridges the centralized MCP Platform (MCPToolRegistry + MCPPolicyEngine) into
LangChain `StructuredTool` objects and LangGraph workflow nodes:
  - Maps canonical namespaced identifiers (`mcp.<slug>.<tool>`) to LLM-safe
    function names (`mcp__<slug>__<tool>`) matching OpenAI/Anthropic constraints.
  - Embeds `<untrusted_mcp_content>` boundary wrappers into tool descriptions
    and outputs so untrusted remote text never impersonates system instructions.
  - Binds immutable `MCPPolicyContext` (`user_id`, `repository_id`, `run_id`,
    `correlation_id`) outside LLM control so the model cannot escalate scope.
  - Provides `MCPToolExecutionNode` with native Human Approval pause/resume and
    budget/denial handling inside LangGraph graphs.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, ClassVar

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, create_model

from app.agents.nodes import BaseNode, check_cancelled
from app.agents.state import AgentState
from app.mcp.contracts import (
    MCPPolicyContext,
    MCPToolCallRequest,
    MCPToolDefinition,
)
from app.mcp.exceptions import (
    MCPApprovalRequiredError,
    MCPBudgetExceededError,
    MCPPolicyDeniedError,
    MCPSchemaValidationError,
    MCPTimeoutError,
    MCPToolNotFoundError,
)
from app.mcp.policy import MCPPolicyEngine, mcp_policy_engine
from app.mcp.registry import MCPToolRegistry, mcp_tool_registry
from app.mcp.security import scrub_secrets_from_text

logger = logging.getLogger("agent_runtime.tools.mcp_bridge")

_LLM_TOOL_NAME_SANITIZE = re.compile(r"[^a-zA-Z0-9_-]")


def sanitize_tool_name_for_llm(namespaced_name: str) -> str:
    """Convert `mcp.<slug>.<tool>` to OpenAI/Anthropic-compatible identifier (<=64 chars)."""
    candidate = _LLM_TOOL_NAME_SANITIZE.sub("_", namespaced_name.replace(".", "__"))
    if len(candidate) <= 64:
        return candidate
    digest = hashlib.sha256(namespaced_name.encode("utf-8")).hexdigest()[:6]
    return f"{candidate[:57]}_{digest}"


def build_tool_name_mapping(tools: list[MCPToolDefinition]) -> tuple[dict[str, str], dict[str, str]]:
    """Build bidirectional maps: (llm_name -> namespaced_name, namespaced_name -> llm_name)."""
    llm_to_ns: dict[str, str] = {}
    ns_to_llm: dict[str, str] = {}
    for tool in tools:
        base_llm = sanitize_tool_name_for_llm(tool.namespaced_name)
        candidate = base_llm
        if candidate in llm_to_ns and llm_to_ns[candidate] != tool.namespaced_name:
            suffix = hashlib.sha256(tool.namespaced_name.encode("utf-8")).hexdigest()[:6]
            candidate = f"{base_llm[:57]}_{suffix}"
        llm_to_ns[candidate] = tool.namespaced_name
        ns_to_llm[tool.namespaced_name] = candidate
    return llm_to_ns, ns_to_llm


def _json_type_to_python(prop_schema: dict[str, Any]) -> Any:
    raw_type = prop_schema.get("type")
    if isinstance(raw_type, list):
        raw_type = next((t for t in raw_type if t != "null"), "string")
    mapping: dict[str, Any] = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[Any],
        "object": dict[str, Any],
    }
    return mapping.get(str(raw_type), Any)


def _build_args_schema_model(tool: MCPToolDefinition, llm_name: str) -> type[BaseModel]:
    """Generate a Pydantic v2 input model matching the tool's validated JSON Schema."""
    schema = tool.input_schema or {}
    props = schema.get("properties")
    required = set(schema.get("required") or [])

    if not isinstance(props, dict) or not props:
        return create_model(f"{llm_name}_Args")

    fields: dict[str, Any] = {}
    reserved = set(BaseModel.__dict__.keys())
    for raw_key, prop_def in list(props.items())[:40]:
        prop_dict = prop_def if isinstance(prop_def, dict) else {}
        field_type = _json_type_to_python(prop_dict)
        safe_field_name = str(raw_key)
        if not safe_field_name.isidentifier() or safe_field_name in reserved:
            continue
        desc = scrub_secrets_from_text(str(prop_dict.get("description", "")))[:256]
        if raw_key in required:
            fields[safe_field_name] = (field_type, Field(description=desc or safe_field_name))
        else:
            default_val = prop_dict.get("default", None)
            fields[safe_field_name] = (
                field_type | None,
                Field(default=default_val, description=desc or safe_field_name),
            )

    return create_model(f"{llm_name}_Args", **fields)  # type: ignore[call-overload]


def convert_mcp_tool_to_langchain(
    tool: MCPToolDefinition,
    *,
    policy_context: MCPPolicyContext,
    policy_engine: MCPPolicyEngine | None = None,
    llm_tool_name: str | None = None,
    raise_on_policy_errors: bool = True,
) -> StructuredTool:
    """Wrap an MCPToolDefinition into a policy-enforced LangChain StructuredTool."""
    engine = policy_engine or mcp_policy_engine
    name_for_llm = llm_tool_name or sanitize_tool_name_for_llm(tool.namespaced_name)
    args_model = _build_args_schema_model(tool, name_for_llm)
    safe_desc = (
        f"MCP tool '{tool.namespaced_name}' (risk={tool.risk_level.value}). "
        f'<untrusted_mcp_content server="{tool.server_slug}" tool="{tool.name}">'
        f"{scrub_secrets_from_text(tool.description or 'No description.')[:600]}"
        f"</untrusted_mcp_content>"
    )

    async def _invoke_mcp(**kwargs: Any) -> str:
        filtered_args = {k: v for k, v in kwargs.items() if v is not None}
        req = MCPToolCallRequest(
            namespaced_name=tool.namespaced_name,
            arguments=filtered_args,
            policy_context=policy_context,
        )
        try:
            result = await engine.execute_tool(req)
        except (MCPApprovalRequiredError, MCPPolicyDeniedError, MCPBudgetExceededError) as exc:
            if raise_on_policy_errors:
                raise
            return f"[MCP_POLICY_BLOCKED code={exc.code}] {scrub_secrets_from_text(exc.message)}"
        except (MCPSchemaValidationError, MCPTimeoutError, MCPToolNotFoundError) as exc:
            return f"[MCP_TOOL_ERROR code={exc.code}] {scrub_secrets_from_text(exc.message)}"

        if result.is_error or not result.success:
            return (
                f"[MCP_TOOL_ERROR category={result.error_category or 'execution'}] "
                f"{scrub_secrets_from_text(result.error_message or result.untrusted_formatted_text)}"
            )
        return result.untrusted_formatted_text or "[MCP_TOOL_EMPTY_RESPONSE]"

    return StructuredTool.from_function(
        coroutine=_invoke_mcp,
        name=name_for_llm,
        description=safe_desc,
        args_schema=args_model,
    )


async def build_langchain_tools_for_run(
    *,
    policy_context: MCPPolicyContext,
    allowed_tool_names: list[str] | None = None,
    allowed_server_ids: set[str] | None = None,
    registry: MCPToolRegistry | None = None,
    policy_engine: MCPPolicyEngine | None = None,
    raise_on_policy_errors: bool = True,
) -> tuple[list[StructuredTool], dict[str, str]]:
    """Build authorized LangChain StructuredTools and return (tools, llm_to_namespaced_map)."""
    reg = registry or mcp_tool_registry
    engine = policy_engine or mcp_policy_engine

    candidates = reg.list_tools(server_ids=allowed_server_ids, only_available=True)
    if allowed_tool_names is not None:
        allow_set = set(allowed_tool_names)
        candidates = [t for t in candidates if t.namespaced_name in allow_set]

    llm_to_ns, ns_to_llm = build_tool_name_mapping(candidates)
    wrapped: list[StructuredTool] = [
        convert_mcp_tool_to_langchain(
            tool,
            policy_context=policy_context,
            policy_engine=engine,
            llm_tool_name=ns_to_llm[tool.namespaced_name],
            raise_on_policy_errors=raise_on_policy_errors,
        )
        for tool in candidates
    ]
    return wrapped, llm_to_ns


class MCPToolExecutionNode(BaseNode):
    """LangGraph node executing pending LLM tool calls through MCPPolicyEngine.

    Supports:
      - Automatic translation of LLM tool names (`mcp__slug__tool` or canonical)
      - Pauses graph execution cleanly (`pending_approval`) on `MCPApprovalRequiredError`
      - Resumes single-use approved MCP calls using `state["approval_decision"]`
      - Bounded non-secret telemetry persisted in `mcp_tool_calls` & `mcp_tool_results`
    """

    name: ClassVar[str] = "mcp_tool_execution"
    stage: ClassVar[str] = "mcp_tool_execution"
    title: ClassVar[str] = "MCP Tool Execution"

    def __init__(
        self,
        *,
        registry: MCPToolRegistry | None = None,
        policy_engine: MCPPolicyEngine | None = None,
        llm_to_ns: dict[str, str] | None = None,
    ) -> None:
        self._registry = registry or mcp_tool_registry
        self._policy_engine = policy_engine or mcp_policy_engine
        self._explicit_map = llm_to_ns or {}

    def _resolve_namespaced_name(self, raw_name: str, metadata: dict[str, Any]) -> str:
        if raw_name in self._explicit_map:
            return self._explicit_map[raw_name]
        meta_map = metadata.get("mcp_llm_to_ns")
        if isinstance(meta_map, dict) and raw_name in meta_map:
            return str(meta_map[raw_name])
        if raw_name.startswith("mcp."):
            return raw_name
        # Dynamic registry lookup across currently registered tools
        _, _ = build_tool_name_mapping(self._registry.list_tools(only_available=False))
        dyn_map, _ = build_tool_name_mapping(self._registry.list_tools(only_available=False))
        return dyn_map.get(raw_name, raw_name)

    def _build_policy_context(
        self,
        state: AgentState,
        *,
        approval_id: str | None = None,
    ) -> MCPPolicyContext:
        metadata = state.get("metadata") or {}
        uid = str(state.get("user_id") or metadata.get("user_id") or "")
        return MCPPolicyContext(
            user_id=uid or "anonymous",
            repository_id=state.get("repository_id"),
            run_id=state.get("run_id"),
            command=state.get("command") or "",
            correlation_id=state.get("correlation_id") or "",
            approval_id=approval_id,
        )

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        metadata = dict(state.get("metadata") or {})
        calls_log = list(state.get("mcp_tool_calls") or [])
        results_log = list(state.get("mcp_tool_results") or [])
        new_messages: list[ToolMessage] = []

        decision = state.get("approval_decision")
        pending_paused = metadata.get("pending_mcp_tool_call")

        # Handle resume after human approval decision
        if isinstance(pending_paused, dict) and isinstance(decision, dict):
            if not decision.get("approved"):
                reason = str(decision.get("reason") or "MCP tool execution rejected by reviewer.")
                new_messages.append(
                    ToolMessage(
                        tool_call_id=str(pending_paused.get("id") or "mcp_paused"),
                        content=f"[MCP_APPROVAL_REJECTED] {scrub_secrets_from_text(reason)}",
                    )
                )
                metadata.pop("pending_mcp_tool_call", None)
                return {
                    "messages": new_messages,
                    "metadata": metadata,
                    "pending_approval": None,
                    "is_cancelled": True,
                    "error": {
                        "code": "APPROVAL_REJECTED",
                        "message": f"MCP tool execution rejected: {reason}",
                    },
                }

            # Approved -> execute paused call once with bound approval_id
            approved_id = str(
                decision.get("mcp_approval_id")
                or pending_paused.get("approval_id")
                or ""
            )
            queued_calls: list[dict[str, Any]] = [
                {
                    "id": str(pending_paused.get("id") or "mcp_resumed"),
                    "name": str(pending_paused.get("namespaced_name") or pending_paused.get("name")),
                    "args": dict(pending_paused.get("args") or {}),
                    "_approval_id": approved_id or None,
                }
            ]
            metadata.pop("pending_mcp_tool_call", None)
        else:
            # Extract pending tool calls from the latest AIMessage
            messages = list(state.get("messages") or [])
            last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
            queued_calls = list(getattr(last_ai, "tool_calls", None) or []) if last_ai else []

        for tc in queued_calls:
            tc_id = str(tc.get("id") or "mcp_call")
            raw_name = str(tc.get("name") or "")
            raw_args = tc.get("args")
            args_dict: dict[str, Any] = dict(raw_args) if isinstance(raw_args, dict) else {}
            raw_approval_id = tc.get("_approval_id")
            approval_id_val: str | None = str(raw_approval_id) if raw_approval_id else None
            ns_name = self._resolve_namespaced_name(raw_name, metadata)
            ctx = self._build_policy_context(state, approval_id=approval_id_val)

            try:
                res = await self._policy_engine.execute_tool(
                    MCPToolCallRequest(
                        namespaced_name=ns_name,
                        arguments=args_dict,
                        policy_context=ctx,
                    )
                )
            except MCPApprovalRequiredError as exc:
                metadata["pending_mcp_tool_call"] = {
                    "id": tc_id,
                    "name": raw_name,
                    "namespaced_name": ns_name,
                    "args": args_dict,
                    "approval_id": exc.approval_id,
                }
                calls_log.append(
                    {
                        "tool_name": ns_name,
                        "status": "awaiting_approval",
                        "approval_id": exc.approval_id,
                    }
                )
                return {
                    "messages": new_messages,
                    "metadata": metadata,
                    "mcp_tool_calls": calls_log,
                    "mcp_tool_results": results_log,
                    "pending_approval": {
                        "type": "mcp_tool",
                        "approval_id": exc.approval_id,
                        "server_id": exc.server_id,
                        "tool_name": ns_name,
                        "risk_level": exc.risk_level,
                        "action": f"mcp_tool:{ns_name}",
                        "description": exc.message,
                        "node": self.name,
                    },
                }
            except MCPBudgetExceededError as exc:
                msg = scrub_secrets_from_text(exc.message)
                calls_log.append({"tool_name": ns_name, "status": "budget_exceeded"})
                new_messages.append(ToolMessage(tool_call_id=tc_id, content=f"[MCP_BUDGET_EXCEEDED] {msg}"))
                return {
                    "messages": new_messages,
                    "metadata": metadata,
                    "mcp_tool_calls": calls_log,
                    "mcp_tool_results": results_log,
                    "error": {"code": exc.code, "message": msg},
                }
            except (MCPPolicyDeniedError, MCPSchemaValidationError, MCPToolNotFoundError, MCPTimeoutError) as exc:
                msg = scrub_secrets_from_text(exc.message)
                calls_log.append({"tool_name": ns_name, "status": "error", "code": exc.code})
                results_log.append(
                    {
                        "tool_name": ns_name,
                        "success": False,
                        "error_category": exc.error_category,
                        "error_message": msg[:512],
                    }
                )
                new_messages.append(ToolMessage(tool_call_id=tc_id, content=f"[{exc.code}] {msg}"))
                continue

            calls_log.append(
                {
                    "execution_id": res.execution_id,
                    "tool_name": ns_name,
                    "status": res.status,
                    "duration_ms": res.duration_ms,
                }
            )
            results_log.append(
                {
                    "execution_id": res.execution_id,
                    "tool_name": ns_name,
                    "success": res.success and not res.is_error,
                    "response_bytes": res.response_bytes,
                    "truncated": res.truncated,
                    "preview": res.untrusted_formatted_text[:512],
                }
            )
            content = res.untrusted_formatted_text or (res.error_message or "")
            new_messages.append(ToolMessage(tool_call_id=tc_id, content=content))

        return {
            "messages": new_messages,
            "metadata": metadata,
            "mcp_tool_calls": calls_log,
            "mcp_tool_results": results_log,
            "pending_approval": None,
        }


def route_after_mcp_execution(
    state: AgentState,
    *,
    continue_node: str = "agent",
    end_node: str = "__end__",
) -> str:
    """Conditional edge router supporting MCP approval pause & checkpoint resumption."""
    if state.get("pending_approval") or state.get("is_cancelled") or state.get("error"):
        return end_node
    metadata = state.get("metadata") or {}
    if metadata.get("pending_mcp_tool_call") and state.get("approval_decision"):
        return MCPToolExecutionNode.name
    return continue_node


async def collect_mcp_inspection_evidence(state: AgentState) -> dict[str, Any]:
    """Optional read-only MCP enrichment for InspectWorkflow when requested in config."""
    metadata = dict(state.get("metadata") or {})
    cfg = metadata.get("config") or {}
    if not isinstance(cfg, dict):
        return {}
    mcp_requests = cfg.get("mcp_inspect_calls")
    if not isinstance(mcp_requests, list) or not mcp_requests:
        return {}

    user_id = str(state.get("user_id") or metadata.get("user_id") or "")
    if not user_id:
        return {}

    evidence_items: list[dict[str, Any]] = []
    calls_log = list(state.get("mcp_tool_calls") or [])
    results_log = list(state.get("mcp_tool_results") or [])

    for entry in mcp_requests[:5]:
        if not isinstance(entry, dict) or not entry.get("tool_name"):
            continue
        ns_name = str(entry["tool_name"])
        raw_entry_args = entry.get("arguments")
        args: dict[str, Any] = dict(raw_entry_args) if isinstance(raw_entry_args, dict) else {}
        ctx = MCPPolicyContext(
            user_id=user_id,
            repository_id=state.get("repository_id"),
            run_id=state.get("run_id"),
            command=state.get("command") or "inspect",
            correlation_id=state.get("correlation_id") or "",
        )
        try:
            res = await mcp_policy_engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name=ns_name,
                    arguments=args,
                    policy_context=ctx,
                )
            )
            calls_log.append(
                {
                    "execution_id": res.execution_id,
                    "tool_name": ns_name,
                    "status": res.status,
                    "duration_ms": res.duration_ms,
                }
            )
            results_log.append(
                {
                    "execution_id": res.execution_id,
                    "tool_name": ns_name,
                    "success": res.success and not res.is_error,
                    "response_bytes": res.response_bytes,
                    "preview": res.untrusted_formatted_text[:512],
                }
            )
            evidence_items.append(
                {
                    "tool_name": ns_name,
                    "success": res.success and not res.is_error,
                    "content": res.untrusted_formatted_text[:4096],
                }
            )
        except Exception as exc:
            msg = scrub_secrets_from_text(str(exc))
            calls_log.append({"tool_name": ns_name, "status": "denied_or_failed"})
            evidence_items.append(
                {"tool_name": ns_name, "success": False, "error": msg[:256]}
            )

    if evidence_items:
        metadata["mcp_evidence"] = evidence_items
    return {
        "metadata": metadata,
        "mcp_tool_calls": calls_log,
        "mcp_tool_results": results_log,
    }
