"""Glue between Telegram handlers and the DeepSeek client."""

from __future__ import annotations

import logging
import time

from telegram import Message
from telegram.constants import ChatAction
from telegram.error import TelegramError

import config
import llm

logger = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4096
_last_call: dict[int, float] = {}


class CooldownActive(Exception):
    def __init__(self, wait_s: float) -> None:
        super().__init__(f"wait {wait_s:.0f}s")
        self.wait_s = wait_s


def topic_name(thread_id: int | None) -> str | None:
    return config.TOPIC_BY_ID.get(thread_id) if thread_id else None


def system_prompt(thread_id: int | None) -> str:
    base = config.GENERAL_PROMPT.format(bot_name=config.BOT_NAME)
    name = topic_name(thread_id)
    extra = config.TOPIC_PROMPTS.get(name or "", "")
    if extra:
        return f"{base}\n\nThis question is in the '{name}' topic. {extra}"
    return base


def check_cooldown(user_id: int) -> None:
    """Cheap per-user throttle so one person cannot burn the API budget."""
    if config.AI_COOLDOWN_S <= 0:
        return
    now = time.monotonic()
    previous = _last_call.get(user_id)
    if previous is not None:
        elapsed = now - previous
        if elapsed < config.AI_COOLDOWN_S:
            raise CooldownActive(config.AI_COOLDOWN_S - elapsed)
    _last_call[user_id] = now


def split_for_telegram(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split on paragraph, then line, then hard boundaries."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def reply_long(message: Message, text: str) -> None:
    """Reply, splitting anything over Telegram's per-message limit."""
    for chunk in split_for_telegram(text):
        await message.reply_text(chunk)


async def answer(
    message: Message,
    question: str,
    *,
    history: list[dict[str, str]] | None = None,
    system: str | None = None,
    temperature: float = 0.3,
) -> str:
    """Send a question to DeepSeek, showing 'typing…' while it thinks."""
    thread_id = message.message_thread_id
    messages = [{"role": "system", "content": system or system_prompt(thread_id)}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": question})

    # Cosmetic only — a failed typing indicator must never lose the answer.
    try:
        await message.get_bot().send_chat_action(
            chat_id=message.chat_id,
            action=ChatAction.TYPING,
            message_thread_id=thread_id,
        )
    except TelegramError as exc:
        logger.debug("Could not send the typing action: %s", exc)

    result = await llm.complete(messages, temperature=temperature)
    return result.content
