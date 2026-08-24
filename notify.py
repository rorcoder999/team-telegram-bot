"""Tell the admins what other people are doing with the bot."""

from __future__ import annotations

import logging

from telegram.error import TelegramError

import config

logger = logging.getLogger(__name__)

# Keep forwarded text readable in a notification.
EXCERPT = 500


def describe_user(user) -> str:
    name = user.full_name or user.username or "unknown"
    handle = f" @{user.username}" if user.username else ""
    return f"{name}{handle} (`{user.id}`)"


def excerpt(text: str, limit: int = EXCERPT) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


async def to_admins(bot, text: str, exclude: int | None = None) -> None:
    """Send a notice to every admin, skipping one id (usually the actor).

    Never raises: a failed notification must not break the interaction that
    triggered it.
    """
    if not config.ADMIN_NOTIFY:
        return

    for admin_id in config.ADMIN_USER_IDS:
        if exclude is not None and admin_id == exclude:
            continue
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode="Markdown")
        except TelegramError as exc:
            # Most likely the admin has never started a chat with the bot.
            logger.warning("Could not notify admin %s: %s", admin_id, exc)


def format_dm(user, message_text: str, outcomes: list[str], reply: str) -> str:
    """One notification summarising somebody else's conversation turn."""
    lines = [f"👤 *DM from* {describe_user(user)}", "", f"_{excerpt(message_text)}_"]

    if outcomes:
        lines += ["", "*I did:*"] + [f"• {o}" for o in outcomes]
    elif reply:
        lines += ["", f"*I replied:* {excerpt(reply, 300)}"]

    return "\n".join(lines)
