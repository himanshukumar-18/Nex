"""
Tests — Agent State Safety and Validation (Step 13).

Covers:
- Rejection of sensitive API keys (sk-, ghp-, gho-).
- Rejection of private keys.
- Detection of dangerous dict keys (password, api_key, secret, token).
- Payload size bounding.
- Acceptance of safe, sanitized states.
"""

from __future__ import annotations

import pytest
from app.agents.exceptions import StateSafetyError
from app.agents.state import make_initial_state, validate_state_safety


class TestStateSafetyValidator:
    def test_clean_state_passes_validation(self) -> None:
        state = make_initial_state(
            run_id="run-valid-1",
            command="inspect",
            task_description="Analyze repository architecture",
            metadata={"tech_detected": ["python", "django", "fastapi"]},
        )
        # Should not raise
        validate_state_safety(state)

    def test_detects_raw_openai_key_in_metadata(self) -> None:
        state = make_initial_state(
            run_id="run-unsafe-1",
            command="inspect",
            metadata={"leak": "sk-1234567890abcdef1234567890abcdef"},
        )
        with pytest.raises(StateSafetyError) as exc_info:
            validate_state_safety(state)
        assert "credential pattern" in str(exc_info.value).lower()

    def test_detects_github_personal_token_in_metadata(self) -> None:
        state = make_initial_state(
            run_id="run-unsafe-2",
            command="inspect",
            metadata={"github_token": "ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"},
        )
        with pytest.raises(StateSafetyError) as exc_info:
            validate_state_safety(state)
        assert "sensitive key" in str(exc_info.value).lower() or "credential" in str(exc_info.value).lower()

    def test_detects_rsa_private_key_in_result(self) -> None:
        state = make_initial_state(run_id="run-unsafe-3", command="fix")
        state["result"] = {"key_dump": "-----BEGIN RSA PRIVATE KEY-----\nMIIE..."}
        with pytest.raises(StateSafetyError) as exc_info:
            validate_state_safety(state)
        assert "credential pattern" in str(exc_info.value).lower()

    def test_detects_sensitive_key_name_without_masking(self) -> None:
        state = make_initial_state(run_id="run-unsafe-4", command="inspect")
        state["metadata"] = {"db_password": "supersecretpassword"}
        with pytest.raises(StateSafetyError) as exc_info:
            validate_state_safety(state)
        assert "sensitive key" in str(exc_info.value).lower()

    def test_masked_values_are_permitted(self) -> None:
        state = make_initial_state(run_id="run-safe-5", command="inspect")
        state["metadata"] = {"db_password": "masked_configured"}
        # Should not raise because it is masked
        validate_state_safety(state)

    def test_oversized_payload_rejected(self) -> None:
        state = make_initial_state(run_id="run-large-6", command="inspect")
        state["metadata"] = {"huge_blob": "x" * 600_000}
        with pytest.raises(StateSafetyError) as exc_info:
            validate_state_safety(state, max_bytes=500_000)
        assert "exceeds maximum limit" in str(exc_info.value).lower()
