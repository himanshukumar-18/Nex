"""
Tests — LLM Provider (Phase 3 LangGraph Engine).

Covers: LLMProvider, mock/openai/anthropic selection, SecretStr safety,
command-to-model mapping, test-env defaulting.
"""

from __future__ import annotations

import pytest
from app.agents.exceptions import LLMProviderNotConfiguredError
from app.agents.llm_provider import LLMProvider, _build_mock_model
from app.core.config import Settings


def _make_settings(**overrides: object) -> Settings:
    """Build a Settings instance with safe test defaults + overrides."""
    base = dict(
        app_env="test",
        app_name="test",
        internal_service_secret="test-secret-32chars-xxxxxxxxxxxxxxx",
        backend_url="http://backend:8000",
        redis_url="redis://redis:6379/1",
        llm_provider="mock",
        checkpoint_enabled=False,
    )
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


class TestLLMProviderMock:
    def test_mock_provider_returns_fake_chat_model(self) -> None:
        cfg = _make_settings(llm_provider="mock")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model()
        assert model is not None
        assert model._llm_type == "fake-nex-mock"

    def test_app_env_test_always_returns_mock(self) -> None:
        """Even if LLM_PROVIDER=openai, test env must use mock."""
        cfg = _make_settings(app_env="test", llm_provider="openai")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model()
        assert model._llm_type == "fake-nex-mock"

    def test_mock_model_llm_type(self) -> None:
        model = _build_mock_model()
        assert model._llm_type == "fake-nex-mock"

    @pytest.mark.asyncio
    async def test_mock_model_ainvoke_returns_response(self) -> None:
        from langchain_core.messages import HumanMessage
        model = _build_mock_model()
        result = await model.ainvoke([HumanMessage(content="hello")])
        assert result.content == "[mock response — LLM_PROVIDER=mock]"


class TestLLMProviderOpenAI:
    def test_openai_raises_without_key_in_non_test_env(self) -> None:
        cfg = _make_settings(app_env="development", llm_provider="openai", openai_api_key=None)
        provider = LLMProvider(cfg=cfg)
        with pytest.raises(LLMProviderNotConfiguredError) as exc_info:
            provider.get_model()
        assert "openai" in exc_info.value.message.lower()

    def test_openai_configured_error_has_hint(self) -> None:
        exc = LLMProviderNotConfiguredError("openai")
        assert exc.detail is not None
        assert "OPENAI_API_KEY" in str(exc.detail)


class TestLLMProviderAnthropic:
    def test_anthropic_raises_without_key_in_non_test_env(self) -> None:
        cfg = _make_settings(app_env="development", llm_provider="anthropic", anthropic_api_key=None)
        provider = LLMProvider(cfg=cfg)
        with pytest.raises(LLMProviderNotConfiguredError) as exc_info:
            provider.get_model()
        assert "anthropic" in exc_info.value.message.lower()


class TestLLMProviderSecretStr:
    def test_openai_key_not_in_str_representation(self) -> None:
        """SecretStr must not expose the key value via str()."""
        from pydantic import SecretStr
        cfg = _make_settings(openai_api_key=SecretStr("sk-super-secret-key"))
        # str(settings) must not contain the raw key
        assert "sk-super-secret-key" not in str(cfg)

    def test_anthropic_key_not_in_str_representation(self) -> None:
        from pydantic import SecretStr
        cfg = _make_settings(anthropic_api_key=SecretStr("sk-ant-super-secret"))
        assert "sk-ant-super-secret" not in str(cfg)

    def test_checkpoint_dsn_not_in_str_representation(self) -> None:
        from pydantic import SecretStr
        cfg = _make_settings(checkpoint_database_url=SecretStr("postgres://nex:password123@postgres:5432/nex"))
        assert "password123" not in str(cfg)


class TestCommandModelMapping:
    def test_get_model_for_inspect_command(self) -> None:
        cfg = _make_settings(llm_model_inspect="gpt-4o-mini")
        provider = LLMProvider(cfg=cfg)
        # In test env always returns mock, but mapping resolution is still exercised
        model = provider.get_model_for_command("inspect")
        assert model is not None

    def test_get_model_for_fix_command(self) -> None:
        cfg = _make_settings(llm_model_fix="gpt-4o")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_command("fix")
        assert model is not None

    def test_get_model_for_unknown_command_uses_default(self) -> None:
        cfg = _make_settings(llm_model_default="gpt-4o-mini")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_command("unknown-command")
        assert model is not None

    def test_get_model_no_command_uses_default(self) -> None:
        cfg = _make_settings(llm_model_default="gpt-4o-mini")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model()
        assert model is not None


class TestTaskModelMapping:
    def test_get_model_for_repository_understanding(self) -> None:
        cfg = _make_settings(llm_model_repository_understanding="gpt-4o-mini")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_task("repository_understanding")
        assert model is not None

    def test_get_model_for_planning(self) -> None:
        cfg = _make_settings(llm_model_planning="gpt-4o")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_task("planning")
        assert model is not None

    def test_get_model_for_code_generation(self) -> None:
        cfg = _make_settings(llm_model_code_generation="gpt-4o")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_task("code_generation")
        assert model is not None

    def test_get_model_for_debugging(self) -> None:
        cfg = _make_settings(llm_model_debugging="gpt-4o")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_task("debugging")
        assert model is not None

    def test_get_model_for_verification(self) -> None:
        cfg = _make_settings(llm_model_verification="gpt-4o-mini")
        provider = LLMProvider(cfg=cfg)
        model = provider.get_model_for_task("verification")
        assert model is not None


class TestStructuredOutputAndCost:
    @pytest.mark.asyncio
    async def test_get_structured_model_with_pydantic_schema(self) -> None:
        from pydantic import BaseModel, Field

        class TestOutputSchema(BaseModel):
            summary: str = Field(default="test summary")
            score: int = Field(default=95)

        provider = LLMProvider(cfg=_make_settings())
        structured_llm = provider.get_structured_model(TestOutputSchema, task="planning")
        res = await structured_llm.ainvoke("Analyze codebase")
        assert isinstance(res, TestOutputSchema)
        assert res.score == 95

    def test_estimate_cost_usd_gpt4o(self) -> None:
        from app.agents.llm_provider import estimate_cost_usd
        # 1,000 prompt tokens ($0.0025) + 500 completion tokens ($0.005) = $0.0075
        cost = estimate_cost_usd("gpt-4o", prompt_tokens=1000, completion_tokens=500)
        assert cost == 0.0075

    def test_estimate_cost_usd_gpt4o_mini(self) -> None:
        from app.agents.llm_provider import estimate_cost_usd
        # 10,000 prompt tokens ($0.0015) + 2,000 completion tokens ($0.0012) = $0.0027
        cost = estimate_cost_usd("gpt-4o-mini", prompt_tokens=10000, completion_tokens=2000)
        assert cost == 0.0027

    def test_estimate_cost_unknown_model_fallback(self) -> None:
        from app.agents.llm_provider import estimate_cost_usd
        # Unknown model falls back to gpt-4o-mini rates
        cost = estimate_cost_usd("custom-internal-model", prompt_tokens=1000, completion_tokens=1000)
        assert cost > 0.0


class TestErrorNormalizationAndFallback:
    def test_normalize_auth_error(self) -> None:
        from app.agents.exceptions import LLMAuthenticationError
        from app.agents.llm_provider import normalize_llm_error

        class FakeAuthError(Exception):
            pass

        FakeAuthError.__name__ = "AuthenticationError"
        err = normalize_llm_error(FakeAuthError("Incorrect API key provided: sk-***"))
        assert isinstance(err, LLMAuthenticationError)
        assert err.status_code == 401

    def test_normalize_rate_limit_error(self) -> None:
        from app.agents.exceptions import LLMRateLimitError
        from app.agents.llm_provider import normalize_llm_error

        class FakeRateLimitError(Exception):
            retry_after = 5.0

        FakeRateLimitError.__name__ = "RateLimitError"
        err = normalize_llm_error(FakeRateLimitError("Rate limit reached for requests"))
        assert isinstance(err, LLMRateLimitError)
        assert err.status_code == 429
        assert err.retry_after == 5.0

    def test_normalize_timeout_error(self) -> None:
        from app.agents.exceptions import LLMTimeoutError
        from app.agents.llm_provider import normalize_llm_error

        class FakeTimeoutError(Exception):
            pass

        FakeTimeoutError.__name__ = "APITimeoutError"
        err = normalize_llm_error(FakeTimeoutError("Request timed out."))
        assert isinstance(err, LLMTimeoutError)
        assert err.status_code == 504

    def test_fallback_model_none_by_default(self) -> None:
        cfg = _make_settings(llm_fallback_model=None)
        provider = LLMProvider(cfg=cfg)
        assert provider.get_fallback_model() is None

    def test_fallback_model_when_configured(self) -> None:
        cfg = _make_settings(llm_fallback_model="gpt-4o-mini")
        provider = LLMProvider(cfg=cfg)
        fallback = provider.get_fallback_model()
        assert fallback is not None


class TestEmbeddingsHardening:
    """Step 15 tests for embedding batching, validation, retry policy, and error handling."""

    def test_embed_chunks_batches_and_skips_empty_content(self) -> None:
        from unittest.mock import MagicMock

        cfg = _make_settings(
            app_env="development",
            llm_provider="openai",
            openai_api_key="sk-test-embed-key-1234",
            embedding_batch_size=2,
            embedding_dimensions=1536,
        )
        provider = LLMProvider(cfg=cfg)
        fake_embedder = MagicMock()
        fake_embedder.embed_documents.side_effect = [
            [[0.1] * 1536, [0.2] * 1536],
            [[0.3] * 1536],
        ]
        provider.get_embeddings_model = MagicMock(return_value=fake_embedder)  # type: ignore[method-assign]

        result = provider.embed_chunks(["chunk one", "   ", "chunk two", "", "chunk three"])
        assert len(result) == 5
        assert result[0] is not None and len(result[0]) == 1536
        assert result[1] is None
        assert result[2] is not None and len(result[2]) == 1536
        assert result[3] is None
        assert result[4] is not None and len(result[4]) == 1536
        assert fake_embedder.embed_documents.call_count == 2
        assert fake_embedder.embed_documents.call_args_list[0][0][0] == ["chunk one", "chunk two"]
        assert fake_embedder.embed_documents.call_args_list[1][0][0] == ["chunk three"]

    def test_embed_query_and_documents_reject_empty_inputs(self) -> None:
        from app.agents.exceptions import LLMInvalidRequestError

        cfg = _make_settings()
        provider = LLMProvider(cfg=cfg)
        with pytest.raises(LLMInvalidRequestError):
            provider.embed_query("   ")
        with pytest.raises(LLMInvalidRequestError):
            provider.embed_documents(["valid", "   "])

    def test_dimension_mismatch_and_non_finite_rejected(self) -> None:
        from unittest.mock import MagicMock

        from app.agents.exceptions import LLMInvalidRequestError

        cfg = _make_settings(embedding_dimensions=1536)
        provider = LLMProvider(cfg=cfg)
        bad_dim_embedder = MagicMock()
        bad_dim_embedder.embed_query.return_value = [0.1] * 10
        provider.get_embeddings_model = MagicMock(return_value=bad_dim_embedder)  # type: ignore[method-assign]

        with pytest.raises(LLMInvalidRequestError, match="dimension mismatch"):
            provider.embed_query("hello world")

        nan_embedder = MagicMock()
        nan_embedder.embed_query.return_value = [float("nan")] + [0.0] * 1535
        provider.get_embeddings_model = MagicMock(return_value=nan_embedder)  # type: ignore[method-assign]
        with pytest.raises(LLMInvalidRequestError, match="non-finite"):
            provider.embed_query("hello world")

    def test_transient_retry_then_succeed_with_bounded_backoff(self) -> None:
        from unittest.mock import MagicMock, patch

        class RateLimitError(Exception):
            pass

        cfg = _make_settings(
            app_env="development",
            llm_provider="openai",
            openai_api_key="sk-test-retry-1234",
            embedding_max_retries=2,
            llm_retry_backoff_factor=0.5,
            llm_max_retry_delay_seconds=5.0,
            embedding_dimensions=1536,
        )
        provider = LLMProvider(cfg=cfg)
        embedder = MagicMock()
        embedder.embed_query.side_effect = [
            RateLimitError("rate_limit exceeded"),
            [0.25] * 1536,
        ]
        provider.get_embeddings_model = MagicMock(return_value=embedder)  # type: ignore[method-assign]

        with patch("app.agents.llm_provider.time.sleep") as mock_sleep:
            vec = provider.embed_query("authentication jwt handler")
            assert len(vec) == 1536
            assert embedder.embed_query.call_count == 2
            mock_sleep.assert_called_once_with(0.5)

    def test_auth_error_never_retried(self) -> None:
        from unittest.mock import MagicMock, patch

        from app.agents.exceptions import LLMAuthenticationError

        class AuthenticationError(Exception):
            pass

        cfg = _make_settings(
            app_env="development",
            llm_provider="openai",
            openai_api_key="sk-bad-key",
            embedding_max_retries=3,
        )
        provider = LLMProvider(cfg=cfg)
        embedder = MagicMock()
        embedder.embed_query.side_effect = AuthenticationError("invalid_api_key sk-secret")
        provider.get_embeddings_model = MagicMock(return_value=embedder)  # type: ignore[method-assign]

        with patch("app.agents.llm_provider.time.sleep") as mock_sleep:
            with pytest.raises(LLMAuthenticationError):
                provider.embed_query("query text")
            assert embedder.embed_query.call_count == 1
            mock_sleep.assert_not_called()

    def test_missing_openai_key_raises_provider_not_configured(self) -> None:
        from app.agents.exceptions import LLMProviderNotConfiguredError

        cfg = _make_settings(
            app_env="development",
            llm_provider="openai",
            openai_api_key=None,
        )
        provider = LLMProvider(cfg=cfg)
        with pytest.raises(LLMProviderNotConfiguredError):
            provider.get_embeddings_model()
