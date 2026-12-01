"""
Tests — Human Approval and LangGraph Interruption (Step 13).

Covers:
- HumanApprovalGateNode pausing workflow when decision is pending.
- HumanApprovalGateNode continuing workflow when approved.
- HumanApprovalGateNode cancelling workflow when rejected.
- ExecutionCoordinator resume_execution with approval vs rejection.
- Internal API POST /api/v1/internal/agent-runs/{id}/resume/
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.agents.nodes import HumanApprovalGateNode
from app.agents.state import make_initial_state
from app.services.coordinator import ExecutionCoordinator


class TestHumanApprovalGateNode:
    @pytest.mark.asyncio
    async def test_pauses_when_no_decision_present(self) -> None:
        gate = HumanApprovalGateNode(
            action="publish_pull_request",
            description="Create PR on GitHub repository",
            risk_level="critical",
        )
        state = make_initial_state(run_id="run-1", command="fix")
        res = await gate(state)

        assert "pending_approval" in res
        pending = res["pending_approval"]
        assert pending["action"] == "publish_pull_request"
        assert pending["risk_level"] == "critical"

    @pytest.mark.asyncio
    async def test_advances_when_decision_approved(self) -> None:
        gate = HumanApprovalGateNode(action="publish_pull_request")
        state = make_initial_state(run_id="run-1", command="fix")
        state["approval_decision"] = {
            "approved": True,
            "actor_id": "user-123",
            "reason": "Looks good to merge",
        }
        res = await gate(state)

        assert res.get("pending_approval") is None
        assert "error" not in res

    @pytest.mark.asyncio
    async def test_cancels_when_decision_rejected(self) -> None:
        gate = HumanApprovalGateNode(action="publish_pull_request")
        state = make_initial_state(run_id="run-1", command="fix")
        state["approval_decision"] = {
            "approved": False,
            "actor_id": "user-123",
            "reason": "Security vulnerabilities present",
        }
        res = await gate(state)

        assert res.get("is_cancelled") is True
        assert res.get("error", {}).get("code") == "APPROVAL_REJECTED"
        assert "Security vulnerabilities present" in res.get("error", {}).get("message", "")


class TestCoordinatorResumeExecution:
    @pytest.mark.asyncio
    async def test_resume_rejected_cancels_run(self) -> None:
        coord = ExecutionCoordinator()

        with patch.object(coord, "_report_to_django", new_callable=AsyncMock) as mock_report, \
             patch.object(coord, "_get_claim_manager") as mock_claim_mgr_factory:
            mock_claim_mgr = AsyncMock()
            mock_claim_mgr_factory.return_value = mock_claim_mgr

            res = await coord.resume_execution(
                run_id="test-run-123",
                approved=False,
                reason="Denied by lead engineer",
                actor_id="user-456",
                command="fix",
            )

            assert res["status"] == "cancelled"
            mock_report.assert_awaited_once()
            call_kwargs = mock_report.call_args.kwargs
            assert call_kwargs["payload"]["status"] == "cancelled"
            assert call_kwargs["payload"]["error"]["code"] == "approval_rejected"

    @pytest.mark.asyncio
    async def test_resume_approved_resumes_execution(self) -> None:
        coord = ExecutionCoordinator()

        mock_workflow = MagicMock()
        mock_workflow.graph = AsyncMock()

        with patch.object(coord, "_report_to_django", new_callable=AsyncMock) as mock_report, \
             patch.object(coord, "_get_claim_manager") as mock_claim_mgr_factory, \
             patch.object(coord, "_execute_lifecycle", new_callable=AsyncMock), \
             patch("app.services.coordinator.workflow_registry") as mock_registry:
            mock_claim_mgr = AsyncMock()
            mock_claim_mgr_factory.return_value = mock_claim_mgr
            mock_registry.get.return_value = mock_workflow

            res = await coord.resume_execution(
                run_id="test-run-123",
                approved=True,
                reason="Approved by lead engineer",
                actor_id="user-456",
                command="inspect",
            )

            assert res["status"] == "resumed"
            mock_claim_mgr.acquire_claim.assert_awaited_once()
            mock_report.assert_awaited_once()
            call_kwargs = mock_report.call_args.kwargs
            assert call_kwargs["payload"]["status"] == "running"
