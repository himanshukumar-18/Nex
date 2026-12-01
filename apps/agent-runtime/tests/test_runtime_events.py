"""
NEX Agent Runtime — Event Instrumentation & Telemetry Tests (Phase 5).

Tests RuntimeEventPublisher, NexLLMObservabilityCallbackHandler, and node telemetry wrapping.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.agents.events import (
    NexLLMObservabilityCallbackHandler,
    RuntimeEventPublisher,
)
from app.agents.graph_factory import _wrap_node_with_telemetry
from app.agents.nodes import BaseNode
from app.agents.state import AgentState, make_initial_state


@pytest.mark.asyncio
async def test_runtime_event_publisher_emit_success() -> None:
    publisher = RuntimeEventPublisher()
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = 201
    mock_client.post.return_value = mock_response

    with patch("app.agents.events.get_http_client_instance", return_value=mock_client):
        success = await publisher.emit(
            run_id="run-123",
            event_type="workflow.node.started",
            stage="discovery",
            node="discovery",
            message="Starting discovery",
            data={"count": 5},
            correlation_id="corr-999",
        )

        assert success is True
        mock_client.post.assert_awaited_once()
        args, kwargs = mock_client.post.call_args
        assert args[0] == "/api/v1/internal/agent-runs/run-123/events/"
        assert kwargs["json"]["event_type"] == "workflow.node.started"
        assert kwargs["json"]["stage"] == "discovery"
        assert kwargs["headers"]["X-Correlation-Id"] == "corr-999"


@pytest.mark.asyncio
async def test_runtime_event_publisher_network_failure_is_resilient() -> None:
    publisher = RuntimeEventPublisher()
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post.side_effect = httpx.ConnectError("Connection refused")

    with patch("app.agents.events.get_http_client_instance", return_value=mock_client):
        success = await publisher.emit(
            run_id="run-123",
            event_type="execution.log",
            message="Test message",
        )
        assert success is False


@pytest.mark.asyncio
async def test_llm_observability_callback_handler() -> None:
    emitted_events: list[dict[str, Any]] = []

    async def mock_emit(**kwargs: Any) -> bool:
        emitted_events.append(kwargs)
        return True

    handler = NexLLMObservabilityCallbackHandler(
        run_id="run-llm-1",
        workflow="inspect",
        correlation_id="corr-llm",
    )

    with patch("app.agents.events.runtime_event_publisher.emit", side_effect=mock_emit):
        # 1. Start LLM call
        await handler.on_llm_start(
            serialized={"name": "test-chat-model", "kwargs": {"model": "gpt-4o"}},
            prompts=["Analyze this codebase structure"],
            run_id="llm-call-uuid-1",
        )

        assert len(emitted_events) == 1
        assert emitted_events[0]["event_type"] == "llm.request.started"
        assert emitted_events[0]["data"]["model"] == "gpt-4o"

        # 2. Finish LLM call with token usage
        mock_response = MagicMock()
        mock_response.llm_output = {
            "token_usage": {
                "prompt_tokens": 150,
                "completion_tokens": 50,
                "total_tokens": 200,
            }
        }
        mock_response.generations = []

        await handler.on_llm_end(
            mock_response,
            run_id="llm-call-uuid-1",
        )

        assert len(emitted_events) == 3
        # Event 1: llm.request.completed
        assert emitted_events[1]["event_type"] == "llm.request.completed"
        # Event 2: llm.usage
        assert emitted_events[2]["event_type"] == "llm.usage"
        assert emitted_events[2]["data"]["prompt_tokens"] == 150
        assert emitted_events[2]["data"]["completion_tokens"] == 50
        assert emitted_events[2]["data"]["total_tokens"] == 200


@pytest.mark.asyncio
async def test_node_telemetry_wrapping() -> None:
    emitted_events: list[dict[str, Any]] = []

    async def mock_emit(**kwargs: Any) -> bool:
        emitted_events.append(kwargs)
        return True

    class DummyTestNode(BaseNode):
        name = "dummy_node"
        stage = "testing_stage"
        title = "Dummy Test Node"

        async def __call__(self, state: AgentState) -> dict[str, Any]:
            return {"metadata": {"dummy_executed": True}}

    node = DummyTestNode()
    wrapped = _wrap_node_with_telemetry(node)

    state = make_initial_state(
        run_id="run-node-test",
        command="test",
        metadata={"correlation_id": "corr-node"},
    )

    with patch("app.agents.graph_factory.runtime_event_publisher.emit", side_effect=mock_emit):
        result = await wrapped(state)

        assert result == {"metadata": {"dummy_executed": True}}
        assert len(emitted_events) == 2
        assert emitted_events[0]["event_type"] == "workflow.node.started"
        assert emitted_events[0]["stage"] == "testing_stage"
        assert emitted_events[0]["node"] == "dummy_node"

        assert emitted_events[1]["event_type"] == "workflow.node.completed"
        assert emitted_events[1]["stage"] == "testing_stage"
        assert emitted_events[1]["node"] == "dummy_node"
        assert "duration_ms" in emitted_events[1]["data"]
