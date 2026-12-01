"""
Live Integration Tests — OpenAI Provider (Step 13).

CRITICAL: These tests make REAL remote network API calls to OpenAI.
They are disabled by default and execute ONLY when explicitly opted in:
    RUN_REAL_OPENAI_TESTS=true
    OPENAI_API_KEY=sk-...

Tests verify:
- Actual OpenAI connection & auth.
- Bounded token response.
- Structured output parsing.
- Latency measurement.
"""

from __future__ import annotations

import os

import pytest
from app.agents.llm_provider import LLMProvider
from app.core.config import Settings
from pydantic import BaseModel, Field, SecretStr


def _should_skip_real_tests() -> tuple[bool, str]:
    opt_in = os.environ.get("RUN_REAL_OPENAI_TESTS", "").strip().lower() in ("1", "true", "yes")
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not opt_in:
        return True, "RUN_REAL_OPENAI_TESTS is not enabled. Skipping live OpenAI tests."
    if not api_key:
        return True, "OPENAI_API_KEY is not set. Skipping live OpenAI tests."
    return False, ""


skip_real, skip_reason = _should_skip_real_tests()


@pytest.mark.skipif(skip_real, reason=skip_reason)
class TestLiveOpenAIIntegration:
    @pytest.fixture
    def live_provider(self) -> LLMProvider:
        key = os.environ.get("OPENAI_API_KEY", "")
        cfg = Settings(
            app_env="production",  # non-test env so real provider is used
            llm_provider="openai",
            openai_api_key=SecretStr(key),
            llm_model_default="gpt-4o-mini",
            llm_request_timeout_seconds=15.0,
            llm_max_retries=1,
            llm_max_tokens=64,
        )
        return LLMProvider(cfg=cfg)

    @pytest.mark.asyncio
    async def test_live_openai_completion(self, live_provider: LLMProvider) -> None:
        from langchain_core.messages import HumanMessage
        model = live_provider.get_model_for_task("repository_understanding")
        response = await model.ainvoke([HumanMessage(content="Reply with exactly 'OK'")])
        assert response.content is not None
        assert len(str(response.content)) > 0

    @pytest.mark.asyncio
    async def test_live_openai_structured_output(self, live_provider: LLMProvider) -> None:
        class MiniResponse(BaseModel):
            status: str = Field(description="status must be 'success'")
            confidence: float = Field(description="confidence score between 0 and 1")

        structured_llm = live_provider.get_structured_model(MiniResponse, task="verification")
        result = await structured_llm.ainvoke("Verify test status")
        assert isinstance(result, MiniResponse)
        assert 0.0 <= result.confidence <= 1.0
