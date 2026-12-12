"""NEX Coding Agent — Bounded Structured LLM Invocation Helper (Step 18.2)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.agents.exceptions import (
    LLMInvalidRequestError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.agents.llm_provider import llm_provider
from app.core.config import settings
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, ValidationError

logger = logging.getLogger("agent_runtime.agents.coding.llm")

_TRANSIENT_LLM_ERRORS = (
    LLMRateLimitError,
    LLMTimeoutError,
    LLMProviderUnavailableError,
    TimeoutError,
)


async def invoke_structured_llm[T: BaseModel](
    schema: type[T],
    messages: list[BaseMessage],
    *,
    task: str,
    max_retries: int | None = None,
) -> T:
    """Invoke centralized LLMProvider structured output with bounded retries & validation.

    Never fabricates fallback outputs on provider error or schema mismatch.
    """
    attempts = 1 + max(0, min(max_retries if max_retries is not None else settings.llm_max_retries, 3))
    structured = llm_provider.get_structured_model(schema, task=task)

    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            if hasattr(structured, "ainvoke"):
                raw: Any = await structured.ainvoke(messages)
            else:
                raw = await structured(messages)
            return schema.model_validate(raw)
        except ValidationError as exc:
            raise LLMInvalidRequestError(
                f"LLM returned malformed structured output for {schema.__name__}: {exc.error_count()} validation error(s)."
            ) from exc
        except Exception as exc:
            normalized = llm_provider.normalize_error(exc)
            last_exc = normalized if isinstance(normalized, Exception) else exc
            is_transient = isinstance(last_exc, _TRANSIENT_LLM_ERRORS) or isinstance(
                exc, _TRANSIENT_LLM_ERRORS
            )
            if not is_transient or attempt >= attempts - 1:
                raise last_exc from exc
            backoff = min(2.0, 0.1 * (2**attempt))
            logger.warning(
                "Transient LLM error on %s (attempt %d/%d): %s; retrying in %.2fs",
                task,
                attempt + 1,
                attempts,
                type(last_exc).__name__,
                backoff,
            )
            await asyncio.sleep(backoff)

    assert last_exc is not None
    raise last_exc
