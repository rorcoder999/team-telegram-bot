"""DeepSeek client — non-streaming chat completions with retries.

Errors are classified into a small set the handlers can turn straight into a
user-facing message, so no handler ever has to inspect an HTTP status code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)

import config

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_STATUS = (429, 500, 502, 503, 504)


class LLMError(RuntimeError):
    user_message = "⚠️ Something went wrong talking to DeepSeek. Try again."


class NotConfigured(LLMError):
    user_message = "⚠️ AI is not configured — DEEPSEEK_API_KEY is missing from .env."


class InsufficientBalance(LLMError):
    user_message = "⚠️ The DeepSeek account is out of credit."


class ModelBusy(LLMError):
    user_message = "⚠️ DeepSeek is busy. Give it a few seconds and try again."


class ModelTimeout(LLMError):
    user_message = "⏱️ That took too long and timed out. Try a shorter question."


@dataclass(frozen=True, slots=True)
class ToolCall:
    name: str
    arguments: dict
    # The API's id for this call. Required to send a result back for it, so a
    # second round can build on what the first one found.
    id: str = ""

    def as_assistant_entry(self) -> dict:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": json.dumps(self.arguments)},
        }

    def result_message(self, content: str) -> dict:
        return {"role": "tool", "tool_call_id": self.id, "content": content}


@dataclass(frozen=True, slots=True)
class LLMResult:
    content: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    tool_calls: tuple[ToolCall, ...] = ()


_client: AsyncOpenAI | None = None


def get_client() -> AsyncOpenAI:
    global _client
    if not config.DEEPSEEK_API_KEY:
        raise NotConfigured("DEEPSEEK_API_KEY is empty")
    if _client is None:
        _client = AsyncOpenAI(
            api_key=config.DEEPSEEK_API_KEY,
            base_url=config.DEEPSEEK_BASE_URL,
            timeout=config.DEEPSEEK_TIMEOUT_S,
            max_retries=0,  # we do our own, with backoff
        )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None


def _backoff(attempt: int) -> float:
    return min(2**attempt, 8) + random.uniform(0, 0.75)


def _parse_tool_calls(message) -> tuple[ToolCall, ...]:
    raw = getattr(message, "tool_calls", None) or ()
    calls: list[ToolCall] = []
    for call in raw:
        function = getattr(call, "function", None)
        if function is None:
            continue
        try:
            arguments = json.loads(function.arguments or "{}")
        except json.JSONDecodeError:
            logger.warning("Model sent unparseable arguments for %s", function.name)
            continue
        if isinstance(arguments, dict):
            calls.append(
                ToolCall(
                    name=function.name,
                    arguments=arguments,
                    id=getattr(call, "id", "") or "",
                )
            )
    return tuple(calls)


def assistant_message(content: str, calls: tuple[ToolCall, ...]) -> dict:
    """Rebuild the assistant turn so tool results can be attached to it."""
    return {
        "role": "assistant",
        "content": content or None,
        "tool_calls": [c.as_assistant_entry() for c in calls],
    }


async def complete(
    messages: list[dict],
    *,
    model: str | None = None,
    max_tokens: int | None = None,
    temperature: float = 0.3,
    tools: list[dict] | None = None,
) -> LLMResult:
    """One chat completion, retrying transient failures with backoff."""
    client = get_client()
    model = model or config.DEEPSEEK_MODEL
    started = time.monotonic()
    extra: dict = {}
    if tools:
        extra["tools"] = tools
        extra["tool_choice"] = "auto"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = await client.chat.completions.create(
                model=model,
                messages=messages,  # type: ignore[arg-type]
                max_tokens=max_tokens or config.MAX_ANSWER_TOKENS,
                temperature=temperature,
                **extra,
            )
            break
        except APITimeoutError as exc:
            raise ModelTimeout(str(exc)) from exc
        except APIStatusError as exc:
            if exc.status_code == 402:
                raise InsufficientBalance(str(exc)) from exc
            if exc.status_code == 401:
                raise NotConfigured("DeepSeek rejected the API key") from exc
            if exc.status_code not in RETRY_STATUS:
                raise LLMError(f"{exc.status_code}: {exc}") from exc
            if attempt == MAX_ATTEMPTS:
                raise ModelBusy(str(exc)) from exc
            await asyncio.sleep(_backoff(attempt))
        except (RateLimitError, InternalServerError, APIConnectionError) as exc:
            if attempt == MAX_ATTEMPTS:
                raise ModelBusy(str(exc)) from exc
            await asyncio.sleep(_backoff(attempt))
    else:  # pragma: no cover - loop always breaks or raises
        raise ModelBusy("exhausted retries")

    choice_message = resp.choices[0].message
    content = (choice_message.content or "").strip()
    tool_calls = _parse_tool_calls(choice_message)

    # A tool call with no prose is a valid, common reply shape.
    if not content and not tool_calls:
        raise LLMError("the model returned an empty response")

    usage = resp.usage
    result = LLMResult(
        content=content,
        prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
        latency_ms=int((time.monotonic() - started) * 1000),
        tool_calls=tool_calls,
    )
    logger.info(
        "%s in=%d out=%d %dms",
        model,
        result.prompt_tokens,
        result.completion_tokens,
        result.latency_ms,
    )
    return result
