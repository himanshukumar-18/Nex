"""
NEX Agent Runtime — Centralized OpenAI & LLM Provider Layer (Step 13).

Provides a centralized, production-grade interface for obtaining and using
language models (primarily OpenAI, with Anthropic and deterministic Mock options).

Key Architectural Capabilities:
- Centralized client lifecycle and connection caching (prevents socket leaks).
- Secure credential management via SecretStr (keys are never logged or stored in graph state).
- Task-specific model selection:
    * repository_understanding
    * planning
    * code_generation
    * debugging
    * verification
- Command-specific model overrides (inspect, review, fix, test, security).
- Centralized structured output support with Pydantic validation.
- Standardized request timeouts and bounded retries.
- Provider error normalization into clean NEX domain exceptions.
- Accurate per-token cost estimation catalog for OpenAI & Anthropic models.
- Strict fallback model policy: NO silent model fallback is permitted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from collections.abc import Callable
from typing import Any, TypeVar

from app.agents.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMInvalidRequestError,
    LLMProviderError,
    LLMProviderNotConfiguredError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.core.exceptions import NexRuntimeError
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, Field

logger = logging.getLogger("agent_runtime.agents.llm_provider")

T = TypeVar("T", bound=BaseModel)

# ---------------------------------------------------------------------------
# Per-Token Pricing Catalog (USD per 1M tokens)
# ---------------------------------------------------------------------------
PRICING_CATALOG: dict[str, dict[str, float]] = {
    "gpt-4o": {"prompt": 2.50 / 1_000_000, "completion": 10.00 / 1_000_000},
    "gpt-4o-2024-08-06": {"prompt": 2.50 / 1_000_000, "completion": 10.00 / 1_000_000},
    "gpt-4o-mini": {"prompt": 0.15 / 1_000_000, "completion": 0.60 / 1_000_000},
    "gpt-4o-mini-2024-07-18": {"prompt": 0.15 / 1_000_000, "completion": 0.60 / 1_000_000},
    "gpt-4-turbo": {"prompt": 10.00 / 1_000_000, "completion": 30.00 / 1_000_000},
    "gpt-4": {"prompt": 30.00 / 1_000_000, "completion": 60.00 / 1_000_000},
    "gpt-3.5-turbo": {"prompt": 0.50 / 1_000_000, "completion": 1.50 / 1_000_000},
    "claude-3-5-sonnet": {"prompt": 3.00 / 1_000_000, "completion": 15.00 / 1_000_000},
    "claude-3-haiku": {"prompt": 0.25 / 1_000_000, "completion": 1.25 / 1_000_000},
}


def estimate_cost_usd(model_name: str, prompt_tokens: int, completion_tokens: int) -> float:
    """
    Calculate estimated monetary cost in USD for a completion based on model pricing.

    Falls back to gpt-4o-mini pricing if model name is unrecognized.
    """
    clean_name = model_name.strip().lower()
    rates = PRICING_CATALOG.get(clean_name)

    # Prefix match sorted by length descending so gpt-4o-mini matches before gpt-4o
    if not rates:
        for m_key in sorted(PRICING_CATALOG.keys(), key=len, reverse=True):
            if clean_name.startswith(m_key):
                rates = PRICING_CATALOG[m_key]
                break

    if not rates:
        rates = PRICING_CATALOG["gpt-4o-mini"]

    prompt_cost = prompt_tokens * rates["prompt"]
    completion_cost = completion_tokens * rates["completion"]
    return round(prompt_cost + completion_cost, 6)


def normalize_llm_error(exc: Exception) -> NexRuntimeError:
    """
    Map downstream provider / SDK exceptions into standardized NEX domain errors.
    Preserves original exception context while returning clean, normalized envelopes.
    """
    if isinstance(exc, NexRuntimeError):
        return exc

    exc_str = str(exc)
    exc_type = type(exc).__name__

    # 1. Authentication failures (401)
    if "AuthenticationError" in exc_type or "invalid_api_key" in exc_str.lower() or "incorrect api key" in exc_str.lower():
        return LLMAuthenticationError(
            message="LLM provider authentication failed. Check API key configuration.",
            detail={"original_error": exc_str},
        )

    # 2. Rate limiting / Quota exceeded (429)
    if "RateLimitError" in exc_type or "rate_limit" in exc_str.lower() or "quota" in exc_str.lower():
        retry_after = getattr(exc, "retry_after", None)
        return LLMRateLimitError(
            message="LLM provider rate limit or quota exceeded.",
            retry_after=float(retry_after) if retry_after else None,
            detail={"original_error": exc_str},
        )

    # 3. Timeouts (504)
    if "Timeout" in exc_type or "timed out" in exc_str.lower():
        return LLMTimeoutError(
            message="LLM request timed out.",
            detail={"original_error": exc_str},
        )

    # 4. Invalid Request / Context window / Schema errors (422)
    if "BadRequestError" in exc_type or "context_length_exceeded" in exc_str.lower() or "maximum context length" in exc_str.lower():
        return LLMInvalidRequestError(
            message=f"LLM request invalid or context length exceeded: {exc_str}",
            detail={"original_error": exc_str},
        )

    # 5. Service unavailable (502/503)
    if "APIConnectionError" in exc_type or "InternalServerError" in exc_type or "service unavailable" in exc_str.lower():
        return LLMProviderUnavailableError(
            message="LLM provider service is temporarily unavailable.",
            detail={"original_error": exc_str},
        )

    # 6. Generic provider error
    return LLMProviderError(
        message=f"LLM provider error: {exc_str}",
        detail={"error_type": exc_type, "original_error": exc_str},
    )


# ---------------------------------------------------------------------------
# Provider client builders
# ---------------------------------------------------------------------------


def _build_openai_model(cfg: Settings, model_name: str) -> BaseChatModel:
    """Build a configured ChatOpenAI instance from application settings."""
    from langchain_openai import ChatOpenAI  # type: ignore[import-untyped]

    if not cfg.openai_api_key:
        raise LLMProviderNotConfiguredError("openai")

    logger.info(
        "Building OpenAI LLM client [model=%s, timeout=%.1fs, max_retries=%d, key_configured=True]",
        model_name,
        cfg.llm_request_timeout_seconds,
        cfg.llm_max_retries,
    )
    return ChatOpenAI(  # type: ignore[call-arg]
        model=model_name,
        api_key=cfg.openai_api_key,
        temperature=cfg.llm_temperature,
        max_tokens=cfg.llm_max_tokens,
        request_timeout=cfg.llm_request_timeout_seconds,
        max_retries=cfg.llm_max_retries,
    )


def _build_anthropic_model(cfg: Settings, model_name: str) -> BaseChatModel:
    """Build a configured ChatAnthropic instance from application settings."""
    from langchain_anthropic import ChatAnthropic  # type: ignore[import-untyped]

    if not cfg.anthropic_api_key:
        raise LLMProviderNotConfiguredError("anthropic")

    logger.info(
        "Building Anthropic LLM client [model=%s, timeout=%.1fs, max_retries=%d, key_configured=True]",
        model_name,
        cfg.llm_request_timeout_seconds,
        cfg.llm_max_retries,
    )
    return ChatAnthropic(  # type: ignore[call-arg]
        model=model_name,
        api_key=cfg.anthropic_api_key,
        temperature=cfg.llm_temperature,
        max_tokens=cfg.llm_max_tokens,
        timeout=cfg.llm_request_timeout_seconds,
        max_retries=cfg.llm_max_retries,
    )


def _build_mock_model(model_name: str = "mock-model") -> BaseChatModel:
    """Build a deterministic FakeChatModel with structured output support for tests."""
    from langchain_core.messages import AIMessage, BaseMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.runnables import RunnableLambda

    class FakeChatModel(BaseChatModel):
        """Deterministic fake chat model returning predictable output and tool calls for tests."""

        model_name: str = "fake-mock"
        bound_tools: list[str] = Field(default_factory=list)
        scripted_tool_calls: list[dict[str, Any]] = Field(default_factory=list)

        @property
        def _llm_type(self) -> str:
            return "fake-nex-mock"

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            from langchain_core.messages import ToolMessage

            # If a ToolMessage was already appended after tool execution, return final summary
            if messages and isinstance(messages[-1], ToolMessage):
                response = AIMessage(
                    content="[mock response after tool execution — LLM_PROVIDER=mock]",
                    response_metadata={"token_usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
                )
                return ChatResult(generations=[ChatGeneration(message=response)])

            # Support deterministic scripted tool calls when bind_tools is active
            if self.scripted_tool_calls:
                calls = [
                    {
                        "name": tc["name"],
                        "args": tc.get("args", {}),
                        "id": tc.get("id", f"call_mock_{idx}"),
                    }
                    for idx, tc in enumerate(self.scripted_tool_calls, start=1)
                ]
                return ChatResult(
                    generations=[
                        ChatGeneration(
                            message=AIMessage(
                                content="",
                                tool_calls=calls,
                                response_metadata={"token_usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}},
                            )
                        )
                    ]
                )

            if messages and self.bound_tools:
                last_content = getattr(messages[-1], "content", "")
                if isinstance(last_content, str) and "[MOCK_TOOL_CALL:" in last_content:
                    try:
                        marker_start = last_content.index("[MOCK_TOOL_CALL:") + len("[MOCK_TOOL_CALL:")
                        marker_end = last_content.index("]", marker_start)
                        parsed_tc = json.loads(last_content[marker_start:marker_end])
                        tc_name = str(parsed_tc.get("name", ""))
                        if tc_name in self.bound_tools:
                            return ChatResult(
                                generations=[
                                    ChatGeneration(
                                        message=AIMessage(
                                            content="",
                                            tool_calls=[
                                                {
                                                    "name": tc_name,
                                                    "args": parsed_tc.get("args") or {},
                                                    "id": str(parsed_tc.get("id") or "call_mock_1"),
                                                }
                                            ],
                                            response_metadata={"token_usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}},
                                        )
                                    )
                                ]
                            )
                    except Exception:
                        pass

            response = AIMessage(
                content="[mock response — LLM_PROVIDER=mock]",
                response_metadata={"token_usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
            )
            return ChatResult(generations=[ChatGeneration(message=response)])

        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            return self._generate(messages, stop, run_manager, **kwargs)

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """Bind tool schemas deterministically for LangGraph agent tests."""
            names: list[str] = []
            for t in tools:
                t_name = getattr(t, "name", None)
                if not t_name and isinstance(t, dict):
                    t_name = t.get("name") or (t.get("function") or {}).get("name")
                if t_name:
                    names.append(str(t_name))
            return self.model_copy(update={"bound_tools": names})

        def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
            """Deterministic structured output mock support."""
            async def _fake_structured(input_data: Any) -> Any:
                if isinstance(schema, type) and issubclass(schema, BaseModel):
                    try:
                        return schema()
                    except Exception:
                        fields: dict[str, Any] = {}
                        for f_name, f_info in schema.model_fields.items():
                            if f_info.default is not None:
                                fields[f_name] = f_info.default
                            elif getattr(f_info, "default_factory", None) is not None:
                                fields[f_name] = f_info.default_factory()  # type: ignore[misc,call-arg]
                            elif f_info.annotation is str:
                                fields[f_name] = "mock_value"
                            elif f_info.annotation is int:
                                fields[f_name] = 1
                            elif f_info.annotation is float:
                                fields[f_name] = 1.0
                            elif f_info.annotation is bool:
                                fields[f_name] = True
                            elif f_info.annotation in (list, list[str]):
                                fields[f_name] = []
                            elif f_info.annotation in (dict, dict[str, Any]):
                                fields[f_name] = {}
                            else:
                                fields[f_name] = None
                        return schema.model_construct(**fields)
                return {"mock_structured": True}

            return RunnableLambda(_fake_structured)

    logger.debug("Using deterministic mock LLM provider (no remote API calls)")
    return FakeChatModel()


class DeterministicMockEmbeddings(Embeddings):
    """Deterministic mock embeddings returning normalized vectors derived from text hash."""

    def __init__(self, dimensions: int = 1536) -> None:
        self.dimensions = dimensions

    def _hash_to_vector(self, text: str) -> list[float]:
        seed = hashlib.sha256(text.encode("utf-8")).digest()
        raw: list[float] = []
        for i in range(self.dimensions):
            byte_val = seed[i % len(seed)]
            val = ((byte_val ^ (i & 0xFF)) / 128.0) - 1.0
            raw.append(val)
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [round(x / norm, 6) for x in raw]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._hash_to_vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._hash_to_vector(text)


def _build_openai_embeddings(cfg: Settings, model_name: str) -> Embeddings:
    """Build configured OpenAIEmbeddings client."""
    from langchain_openai import OpenAIEmbeddings  # type: ignore[import-untyped]

    if not cfg.openai_api_key or not cfg.openai_api_key.get_secret_value().strip():
        raise LLMProviderNotConfiguredError("openai")

    logger.info(
        "Building OpenAI Embeddings client [model=%s, dimensions=%d, timeout=%.1fs, max_retries=%d, key_configured=True]",
        model_name,
        cfg.embedding_dimensions,
        cfg.llm_request_timeout_seconds,
        cfg.embedding_max_retries,
    )
    return OpenAIEmbeddings(  # type: ignore[call-arg]
        model=model_name,
        api_key=cfg.openai_api_key,
        dimensions=cfg.embedding_dimensions,
        request_timeout=cfg.llm_request_timeout_seconds,
        # Bounded retries are handled uniformly by LLMProvider._call_embeddings_with_retry
        # so transient vs non-retryable failures obey exact retry budgets.
        max_retries=0,
    )


_RETRYABLE_EMBEDDING_ERRORS = (
    LLMRateLimitError,
    LLMTimeoutError,
    LLMProviderUnavailableError,
)


def _validate_embedding_vector(vector: Any, expected_dimensions: int) -> list[float]:
    """Ensure embedding output is a finite float list matching configured dimensions."""
    if not isinstance(vector, (list, tuple)):
        raise LLMInvalidRequestError(
            f"Invalid embedding payload type: expected list, got {type(vector).__name__}."
        )
    if len(vector) != expected_dimensions:
        raise LLMInvalidRequestError(
            f"Embedding dimension mismatch: expected {expected_dimensions}, got {len(vector)}."
        )
    validated: list[float] = []
    for idx, val in enumerate(vector):
        try:
            fval = float(val)
        except (TypeError, ValueError) as exc:
            raise LLMInvalidRequestError(
                f"Embedding contains non-numeric value at index {idx}."
            ) from exc
        if not math.isfinite(fval):
            raise LLMInvalidRequestError(
                f"Embedding contains non-finite value (NaN/Inf) at index {idx}."
            )
        validated.append(fval)
    return validated


# ---------------------------------------------------------------------------
# Centralized LLM Provider Interface
# ---------------------------------------------------------------------------


class LLMProvider:
    """
    Centralized, production-grade LLM provider interface.

    Manages provider selection, task-specific models, client caching,
    generation parameters, structured outputs, cost estimation, and error normalization.

    Usage::

        provider = LLMProvider()
        # Task-specific model selection:
        plan_model = provider.get_model_for_task("planning")
        # Command-specific model selection:
        inspect_model = provider.get_model_for_command("inspect")
        # Structured output runnable:
        structured_llm = provider.get_structured_model(MySchema, task="planning")
    """

    def __init__(self, cfg: Settings | None = None) -> None:
        self._cfg = cfg or global_settings
        # Client cache: (provider, model_name, temp, max_tokens, timeout, retries) -> BaseChatModel
        self._client_cache: dict[tuple[Any, ...], BaseChatModel] = {}
        # Embeddings cache: ("embeddings", provider, model_name, dimensions) -> Embeddings
        self._embeddings_cache: dict[tuple[Any, ...], Embeddings] = {}

    def _resolve_model_name(
        self,
        task: str | None = None,
        command: str | None = None,
        override_name: str | None = None,
    ) -> str:
        """
        Determine model name from explicit override, task name, or command name.
        Falls back to llm_model_default if no match is found.
        """
        if override_name:
            return override_name.strip()

        # 1. Task-specific mapping
        if task:
            task_clean = task.strip().lower()
            task_map = {
                "repository_understanding": self._cfg.llm_model_repository_understanding,
                "planning": self._cfg.llm_model_planning,
                "code_generation": self._cfg.llm_model_code_generation,
                "debugging": self._cfg.llm_model_debugging,
                "verification": self._cfg.llm_model_verification,
            }
            if task_clean in task_map:
                return task_map[task_clean]

        # 2. Command-specific mapping
        if command:
            cmd_clean = command.strip().lower()
            cmd_map = {
                "inspect": self._cfg.llm_model_inspect,
                "review": self._cfg.llm_model_review,
                "fix": self._cfg.llm_model_fix,
                "test": self._cfg.llm_model_test,
                "security": self._cfg.llm_model_security,
            }
            if cmd_clean in cmd_map:
                return cmd_map[cmd_clean]

        return self._cfg.llm_model_default

    def get_model(
        self,
        model_name: str | None = None,
        task: str | None = None,
        command: str | None = None,
    ) -> BaseChatModel:
        """
        Return a configured BaseChatModel instance using centralized client caching.

        Args:
            model_name: Direct model name override.
            task: Task identifier (e.g. 'planning', 'code_generation').
            command: Command name (e.g. 'inspect', 'fix').

        Returns:
            Configured BaseChatModel instance.
        """
        name = self._resolve_model_name(task=task, command=command, override_name=model_name)
        provider = self._cfg.llm_provider

        # Test environment always uses deterministic mock
        if self._cfg.app_env == "test" or provider == "mock":
            return _build_mock_model(model_name=name)

        cache_key = (
            provider,
            name,
            self._cfg.llm_temperature,
            self._cfg.llm_max_tokens,
            self._cfg.llm_request_timeout_seconds,
            self._cfg.llm_max_retries,
        )

        if cache_key in self._client_cache:
            return self._client_cache[cache_key]

        if provider == "openai":
            client = _build_openai_model(self._cfg, name)
        elif provider == "anthropic":
            client = _build_anthropic_model(self._cfg, name)
        else:
            raise LLMConfigurationError(f"Unknown or unsupported LLM provider: {provider!r}")

        self._client_cache[cache_key] = client
        return client

    def get_model_for_task(self, task: str) -> BaseChatModel:
        """Return configured model for a specific engineering task."""
        return self.get_model(task=task)

    def get_model_for_command(self, command: str) -> BaseChatModel:
        """Return configured model for a specific command."""
        return self.get_model(command=command)

    def get_structured_model(
        self,
        schema: type[T],
        *,
        task: str | None = None,
        command: str | None = None,
        model_name: str | None = None,
        method: str = "json_schema",
    ) -> Any:
        """
        Return a model wrapped with structured output enforcement for a Pydantic schema.
        """
        base_model = self.get_model(model_name=model_name, task=task, command=command)
        if hasattr(base_model, "with_structured_output"):
            try:
                return base_model.with_structured_output(schema, method=method)
            except Exception:
                # Fall back to default method if json_schema is unsupported by the model version
                return base_model.with_structured_output(schema)
        return base_model

    def bind_tools(
        self,
        tools: list[Any],
        *,
        task: str | None = None,
        command: str | None = None,
        model_name: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Bind authorized LangChain/MCP tools to the configured chat model."""
        base_model = self.get_model(model_name=model_name, task=task, command=command)
        if not tools:
            return base_model
        if hasattr(base_model, "bind_tools"):
            return base_model.bind_tools(tools, **kwargs)
        return base_model

    def get_fallback_model(self) -> BaseChatModel | None:
        """
        Return the explicitly configured fallback model, or None if fallback is disabled.
        Guarantees that silent model fallback NEVER occurs.
        """
        if not self._cfg.llm_fallback_model:
            return None
        return self.get_model(model_name=self._cfg.llm_fallback_model)

    def estimate_cost(self, model_name: str, prompt_tokens: int, completion_tokens: int) -> float:
        """Calculate estimated cost in USD for a completion."""
        return estimate_cost_usd(model_name, prompt_tokens, completion_tokens)

    def normalize_error(self, exc: Exception) -> NexRuntimeError:
        """Normalize an external provider error into a standardized NEX domain exception."""
        return normalize_llm_error(exc)

    def get_embedding_metadata(self, model_name: str | None = None) -> dict[str, Any]:
        """Return effective embedding model, dimensions, provider, and batching config."""
        resolved_model = model_name or self._cfg.llm_model_embedding
        effective_provider = (
            "mock"
            if self._cfg.app_env == "test" or self._cfg.llm_provider == "mock"
            else self._cfg.llm_provider
        )
        return {
            "provider": effective_provider,
            "model": resolved_model,
            "dimensions": self._cfg.embedding_dimensions,
            "batch_size": self._cfg.embedding_batch_size,
            "max_retries": self._cfg.embedding_max_retries,
        }

    def get_embeddings_model(self, model_name: str | None = None) -> Embeddings:
        """
        Return configured Embeddings model using client caching.
        Falls back to DeterministicMockEmbeddings in test or mock environments.
        """
        name = model_name or self._cfg.llm_model_embedding
        provider = self._cfg.llm_provider

        if self._cfg.app_env == "test" or provider == "mock":
            return DeterministicMockEmbeddings(dimensions=self._cfg.embedding_dimensions)

        cache_key = ("embeddings", provider, name, self._cfg.embedding_dimensions)
        if cache_key in self._embeddings_cache:
            return self._embeddings_cache[cache_key]

        if provider == "openai":
            client = _build_openai_embeddings(self._cfg, name)
        else:
            raise LLMConfigurationError(f"Embeddings unsupported for provider: {provider!r}")

        self._embeddings_cache[cache_key] = client
        return client

    def _call_embeddings_with_retry(self, fn: Callable[[], Any]) -> Any:
        """
        Execute an embedding call with bounded exponential backoff on transient errors.
        Non-retryable errors (auth, config, invalid request) fail immediately.
        """
        max_retries = max(0, int(self._cfg.embedding_max_retries))
        backoff_factor = max(0.0, float(self._cfg.llm_retry_backoff_factor))
        max_delay = max(0.0, float(self._cfg.llm_max_retry_delay_seconds))

        for attempt in range(max_retries + 1):
            try:
                return fn()
            except Exception as exc:
                normalized = normalize_llm_error(exc)
                if not isinstance(normalized, _RETRYABLE_EMBEDDING_ERRORS) or attempt >= max_retries:
                    raise normalized from exc

                retry_after = getattr(normalized, "retry_after", None)
                if retry_after is not None and retry_after > 0:
                    delay = min(max_delay, float(retry_after))
                else:
                    delay = min(max_delay, backoff_factor * (2**attempt))

                logger.warning(
                    "Transient embedding error [%s] on attempt %d/%d; retrying in %.2fs",
                    normalized.code,
                    attempt + 1,
                    max_retries + 1,
                    delay,
                )
                if delay > 0:
                    time.sleep(delay)

    def embed_chunks(
        self, texts: list[str], model_name: str | None = None
    ) -> list[list[float] | None]:
        """
        Generate validated dense embeddings aligned 1:1 with input chunk texts.

        Blank/whitespace-only texts are skipped without calling the remote provider
        and yield ``None`` at their original indices. Non-empty texts are batched
        according to ``embedding_batch_size`` and validated against configured
        ``embedding_dimensions``.
        """
        if not texts:
            return []

        results: list[list[float] | None] = [None] * len(texts)
        non_empty_items: list[tuple[int, str]] = [
            (idx, text) for idx, text in enumerate(texts) if isinstance(text, str) and text.strip()
        ]
        if not non_empty_items:
            return results

        embedder = self.get_embeddings_model(model_name)
        batch_size = max(1, int(self._cfg.embedding_batch_size))
        expected_dims = int(self._cfg.embedding_dimensions)

        for i in range(0, len(non_empty_items), batch_size):
            batch_items = non_empty_items[i : i + batch_size]
            batch_texts = [item[1] for item in batch_items]

            def _embed_batch(bt: list[str] = batch_texts) -> Any:
                return embedder.embed_documents(bt)

            raw_embeddings = self._call_embeddings_with_retry(_embed_batch)
            if not isinstance(raw_embeddings, list) or len(raw_embeddings) != len(batch_texts):
                raise LLMProviderError(
                    f"Embedding provider returned {len(raw_embeddings) if isinstance(raw_embeddings, list) else type(raw_embeddings).__name__} vectors for batch of {len(batch_texts)} chunks."
                )
            for (orig_idx, _), vec in zip(batch_items, raw_embeddings, strict=True):
                results[orig_idx] = _validate_embedding_vector(vec, expected_dims)

        return results

    def embed_documents(
        self, texts: list[str], model_name: str | None = None
    ) -> list[list[float]]:
        """
        Generate vector embeddings for a list of non-empty document strings in bounded batches.
        Handles bounded transient retries, dimension validation, and normalizes provider errors.
        """
        if not texts:
            return []

        for idx, text in enumerate(texts):
            if not isinstance(text, str) or not text.strip():
                raise LLMInvalidRequestError(
                    f"Document text at index {idx} must be a non-empty string for embedding."
                )

        embedded = self.embed_chunks(texts, model_name=model_name)
        return [vec for vec in embedded if vec is not None]

    def embed_query(self, text: str, model_name: str | None = None) -> list[float]:
        """Generate and validate a dense vector embedding for a non-empty search query string."""
        if not isinstance(text, str) or not text.strip():
            raise LLMInvalidRequestError("Search query text must not be empty.")

        cleaned = text.strip()
        embedder = self.get_embeddings_model(model_name)
        expected_dims = int(self._cfg.embedding_dimensions)
        raw_vector = self._call_embeddings_with_retry(lambda: embedder.embed_query(cleaned))
        return _validate_embedding_vector(raw_vector, expected_dims)


# Singleton provider instance shared across the application lifecycle.
llm_provider = LLMProvider()
