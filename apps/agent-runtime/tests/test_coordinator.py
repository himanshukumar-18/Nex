"""
NEX Agent Runtime — Execution Coordinator & Internal Router Integration Tests.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from app.core.claims import ExecutionClaimManager
from app.workflows.base import BaseWorkflow, WorkflowResult
from app.workflows.context import WorkflowContext
from app.workflows.registry import workflow_registry


class MockSuccessWorkflow(BaseWorkflow):
    """Test workflow that succeeds immediately with mock telemetry."""

    async def execute(self, ctx: WorkflowContext) -> WorkflowResult:
        return WorkflowResult.completed(
            result={"summary": "Mock analysis succeeded", "files_analyzed": 5, "token_count": 120}
        )


class MockSlowWorkflow(BaseWorkflow):
    """Test workflow that sleeps longer than timeout to test coordinator timeout enforcement."""

    async def execute(self, ctx: WorkflowContext) -> WorkflowResult:
        # Check cancellation cooperatively or sleep
        for _ in range(50):
            if ctx.is_cancelled():
                return WorkflowResult.cancelled(message="Cancelled by test")
            await asyncio.sleep(0.1)
        return WorkflowResult.completed(result={"done": True})


class MockFailingWorkflow(BaseWorkflow):
    """Test workflow that raises an unexpected exception."""

    async def execute(self, ctx: WorkflowContext) -> WorkflowResult:
        raise RuntimeError("Unexpected pipeline crash")


@pytest.fixture(autouse=True)
def clean_registry():
    """Ensure registry is restored after test modifications."""
    orig = workflow_registry._registry.copy()
    yield
    workflow_registry._registry = orig


@pytest.mark.asyncio
async def test_execute_unregistered_workflow_returns_501(client):
    """When a valid command has no registered workflow, returns 501 WORKFLOW_NOT_IMPLEMENTED."""
    # Ensure 'inspect' is not registered
    workflow_registry._registry.pop("inspect", None)

    response = await client.post(
        "/api/v1/internal/agent-runs/a0000000-0000-0000-0000-000000000001/execute/",
        json={
            "command": "inspect",
            "task_description": "Analyze performance bottleneck",
        },
    )

    assert response.status_code == 501
    data = response.json()
    assert data["error"]["code"] == "WORKFLOW_NOT_IMPLEMENTED"
    assert "not yet registered" in data["error"]["message"]


@pytest.mark.asyncio
async def test_execute_invalid_command_returns_422(client):
    """When command is not in ALLOWED_COMMANDS, returns 422 INVALID_WORKFLOW_COMMAND."""
    response = await client.post(
        "/api/v1/internal/agent-runs/a0000000-0000-0000-0000-000000000002/execute/",
        json={
            "command": "drop_tables",
            "task_description": "Dangerous invalid command",
        },
    )

    assert response.status_code == 422
    data = response.json()
    assert data["error"]["code"] == "UNSUPPORTED_COMMAND"


@pytest.mark.asyncio
async def test_execute_unauthenticated_returns_401(unauth_client):
    """Calls without valid internal service key are rejected with 401."""
    response = await unauth_client.post(
        "/api/v1/internal/agent-runs/a0000000-0000-0000-0000-000000000003/execute/",
        json={"command": "inspect"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_execute_valid_workflow_accepted_and_lifecycle_executed(client):
    """
    Register a test workflow, dispatch execution:
    - Verifies HTTP 202 Accepted.
    - Verifies coordinator reports 'running' and 'completed' to Django backend.
    """
    workflow_registry.register("inspect", MockSuccessWorkflow())

    # Mock Redis claim script calls
    with patch.object(
        ExecutionClaimManager,
        "acquire_claim",
        new_callable=AsyncMock,
        return_value={
            "run_id": "a0000000-0000-0000-0000-000000000004",
            "command": "inspect",
            "status": "running",
            "attempt_id": "att-test",
            "owner_token": "worker:att-test:123",
        },
    ), patch.object(
        ExecutionClaimManager,
        "release_claim",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        ExecutionClaimManager,
        "renew_claim",
        new_callable=AsyncMock,
        return_value=True,
    ), patch(
        "app.services.coordinator.get_http_client_instance"
    ) as mock_get_client:
        mock_http = AsyncMock()
        mock_http.post = AsyncMock(
            return_value=AsyncMock(status_code=200, is_success=True)
        )
        mock_get_client.return_value = mock_http

        response = await client.post(
            "/api/v1/internal/agent-runs/a0000000-0000-0000-0000-000000000004/execute/",
            json={
                "command": "inspect",
                "task_description": "Verify code patterns",
                "target_path": "apps/backend/",
            },
        )

        assert response.status_code == 202
        data = response.json()
        assert data["status"] == "accepted"
        assert str(data["run_id"]) == "a0000000-0000-0000-0000-000000000004"

        # Wait briefly for background execution lifecycle task to complete
        await asyncio.sleep(0.3)

        # Verify Django lifecycle reporting was called
        # Expect at least 'running' and 'completed'
        reported_statuses = [
            call.kwargs.get("json", {}).get("status")
            for call in mock_http.post.call_args_list
            if "/lifecycle/" in call.args[0]
        ]
        assert "running" in reported_statuses
        assert "completed" in reported_statuses


@pytest.mark.asyncio
async def test_execute_duplicate_run_rejected_409(client):
    """When a run is already executing, returns 409 ALREADY_ACTIVE."""
    from app.core.claims import ClaimAlreadyActiveError

    workflow_registry.register("inspect", MockSuccessWorkflow())

    with patch.object(
        ExecutionClaimManager,
        "acquire_claim",
        side_effect=ClaimAlreadyActiveError(
            run_id="a0000000-0000-0000-0000-000000000005"
        ),
    ):
        response = await client.post(
            "/api/v1/internal/agent-runs/a0000000-0000-0000-0000-000000000005/execute/",
            json={"command": "inspect"},
        )

        assert response.status_code == 409
        data = response.json()
        assert data["error"]["code"] == "ALREADY_ACTIVE"


@pytest.mark.asyncio
async def test_execute_terminal_run_rejected_409(client):
    """When a run has already completed/failed, returns 409 RUN_TERMINAL."""
    from app.core.claims import ClaimTerminalError

    workflow_registry.register("inspect", MockSuccessWorkflow())

    with patch.object(
        ExecutionClaimManager,
        "acquire_claim",
        side_effect=ClaimTerminalError(
            run_id="a0000000-0000-0000-0000-000000000006",
            terminal_status="completed",
        ),
    ):
        response = await client.post(
            "/api/v1/internal/agent-runs/a0000000-0000-0000-0000-000000000006/execute/",
            json={"command": "inspect"},
        )

        assert response.status_code == 409
        data = response.json()
        assert data["error"]["code"] == "RUN_TERMINAL"


@pytest.mark.asyncio
async def test_cancel_active_run_cooperatively(client):
    """Cancelling an active execution signals the coordinator and context."""
    workflow_registry.register("inspect", MockSlowWorkflow())

    run_id = "a0000000-0000-0000-0000-000000000007"

    with patch.object(
        ExecutionClaimManager,
        "acquire_claim",
        new_callable=AsyncMock,
        return_value={
            "run_id": run_id,
            "command": "inspect",
            "status": "running",
            "attempt_id": "att-cancel",
            "owner_token": "worker:att-cancel:123",
        },
    ), patch.object(
        ExecutionClaimManager,
        "release_claim",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        ExecutionClaimManager,
        "renew_claim",
        new_callable=AsyncMock,
        return_value=True,
    ), patch.object(
        ExecutionClaimManager,
        "set_cancellation_signal",
        new_callable=AsyncMock,
    ), patch(
        "app.services.coordinator.get_http_client_instance"
    ) as mock_get_client:
        mock_http = AsyncMock()
        mock_http.post = AsyncMock(
            return_value=AsyncMock(status_code=200, is_success=True)
        )
        mock_get_client.return_value = mock_http

        # Start execution
        exec_res = await client.post(
            f"/api/v1/internal/agent-runs/{run_id}/execute/",
            json={"command": "inspect", "timeout_seconds": 30.0},
        )
        assert exec_res.status_code == 202

        # Send cancellation request
        cancel_res = await client.post(
            f"/api/v1/internal/agent-runs/{run_id}/cancel/",
            json={"reason": "User requested abort"},
        )
        assert cancel_res.status_code == 200
        assert cancel_res.json()["status"] == "cancellation_requested"

        # Wait for task to finish cooperatively
        await asyncio.sleep(0.3)

        reported_statuses = [
            call.kwargs.get("json", {}).get("status")
            for call in mock_http.post.call_args_list
            if "/lifecycle/" in call.args[0]
        ]
        assert "cancelled" in reported_statuses


@pytest.mark.asyncio
async def test_get_execution_status(client):
    """GET /api/v1/internal/agent-runs/{run_id}/status/ returns active or cached claim."""
    run_id = "a0000000-0000-0000-0000-000000000008"

    with patch.object(
        ExecutionClaimManager,
        "get_claim",
        new_callable=AsyncMock,
        return_value={
            "run_id": run_id,
            "status": "running",
            "command": "fix",
            "attempt_id": "att-status",
        },
    ):
        response = await client.get(
            f"/api/v1/internal/agent-runs/{run_id}/status/"
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "running"
        assert data["command"] == "fix"
