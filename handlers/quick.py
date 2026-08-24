"""Direct commands for things previously only reachable via the private agent.

The agent understands "ask the team whether we should switch to carbon arms",
but that only works in a DM with the bot. These give the whole group the same
capabilities in the topic they are already standing in.

/poll posts to the group, so it is admin-gated like /announce. /remember,
/forget and /deadline only touch the bot's own memory and are open to everyone.
"""

import logging
from datetime import datetime

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

import agent
import ai
import config
import reminders
import store
from agent import tz
from handlers.announce import is_admin

logger = logging.getLogger(__name__)

# Accepted date forms, friendliest first. %Y is filled in when omitted.
_DATE_FORMATS = (
    ("%Y-%m-%d %H:%M", False),
    ("%Y-%m-%d", False),
    ("%d/%m/%Y %H:%M", False),
    ("%d/%m/%Y", False),
    ("%d %b %Y %H:%M", False),
    ("%d %b %Y", False),
    ("%d %B %Y %H:%M", False),
    ("%d %B %Y", False),
    ("%d %b", True),
    ("%d %B", True),
)

# When only a date is given, treat the deadline as end of that day — matching
# what the agent's add_deadline tool does.
END_OF_DAY = {"hour": 23, "minute": 59}


def parse_date(text: str, now: datetime | None = None) -> datetime:
    """Parse a human-typed date into an aware datetime.

    Accepts '2026-09-30', '30 Sep 2026', '30 September', '30/09/2026', with an
    optional 'HH:MM'. A form without a year means the next occurrence.
    """
    now = now or datetime.now(tz())
    raw = " ".join((text or "").split())
    if not raw:
        raise agent.BadArguments("no date given")

    for fmt, needs_year in _DATE_FORMATS:
        # Supply the year explicitly rather than patching it in afterwards:
        # strptime deprecated year-less parsing in 3.13 and it mishandles 29 Feb.
        parsed = _try(raw, fmt, now.year if needs_year else None)
        if parsed is None:
            continue

        # "30 September" typed in October means next year, not eight months ago.
        if needs_year and parsed < now:
            parsed = _try(raw, fmt, now.year + 1)
            if parsed is None:
                # 29 February with no year, and next year is not a leap year.
                raise agent.BadArguments(
                    f"{text!r} does not exist next year — give the year you mean"
                )
        return parsed

    raise agent.BadArguments(
        f"could not read the date {text!r} — try '2026-09-30' or '30 September'"
    )


def _try(raw: str, fmt: str, year: int | None) -> datetime | None:
    """Parse `raw` against `fmt`, appending `year` when the format lacks one."""
    text, pattern = (raw, fmt) if year is None else (f"{raw} {year}", f"{fmt} %Y")
    try:
        parsed = datetime.strptime(text, pattern)
    except ValueError:
        return None
    if "%H" not in fmt:
        parsed = parsed.replace(**END_OF_DAY)
    return parsed.replace(tzinfo=tz())


def _split_args(context: ContextTypes.DEFAULT_TYPE) -> str:
    return " ".join(context.args).strip() if context.args else ""


async def poll(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    raw = _split_args(context)

    multiple = False
    if "--multi" in raw:
        multiple, raw = True, raw.replace("--multi", "").strip()

    parts = [p.strip() for p in raw.split("|") if p.strip()]
    if len(parts) < 3:
        await message.reply_text(
            "Usage: `/poll Should we switch to carbon arms? | Yes | No`\n"
            "Separate the question and each option with `|`. "
            "Add `--multi` to allow several answers.",
            parse_mode="Markdown",
        )
        return

    if not await is_admin(update, context):
        await message.reply_text("🔒 Only group admins can put a poll to the team.")
        return

    here = ai.topic_name(message.message_thread_id)
    try:
        question, options, topic, multi = agent.validate_poll(
            {
                "question": parts[0],
                "options": parts[1:],
                "topic": here or "announcements",
                "multiple": multiple,
            }
        )
    except agent.BadArguments as exc:
        await message.reply_text(f"⚠️ {exc}")
        return

    try:
        await context.bot.send_poll(
            chat_id=config.GROUP_CHAT_ID,
            message_thread_id=config.TOPIC_IDS[topic],
            question=question,
            options=options,
            is_anonymous=True,
            allows_multiple_answers=multi,
        )
    except TelegramError as exc:
        logger.error("/poll could not post: %s", exc)
        await message.reply_text(f"⚠️ Could not post the poll: {exc}")
        return

    logger.info("Poll posted to %s by %s (%d options)", topic, update.effective_user.id, len(options))
    if message.message_thread_id != config.TOPIC_IDS[topic]:
        await message.reply_text(f"✅ Poll posted to {topic}.")


async def remember(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    text = _split_args(context)
    if len(text) < 3:
        await message.reply_text(
            "Usage: `/remember the ESCs are BLHeli_32 45A`\n"
            "Find it later with `/facts` or `/search`.",
            parse_mode="Markdown",
        )
        return

    fact_id = store.add_fact(text, None, update.effective_user.id)
    logger.info("Fact #%s remembered by %s", fact_id, update.effective_user.id)
    await message.reply_text(
        f"🧠 Remembered as `#{fact_id}`.", parse_mode="Markdown"
    )


async def forget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    raw = _split_args(context)
    if not raw:
        await message.reply_text(
            "Usage: `/forget 4` — the number shown by `/facts`.",
            parse_mode="Markdown",
        )
        return
    try:
        fact_id = int(raw.lstrip("#").split()[0])
    except ValueError:
        await message.reply_text(
            "Give me the fact number, e.g. `/forget 4`.", parse_mode="Markdown"
        )
        return

    if store.delete_fact(fact_id):
        logger.info("Fact #%s forgotten by %s", fact_id, update.effective_user.id)
        await message.reply_text(f"🗑️ Forgot `#{fact_id}`.", parse_mode="Markdown")
    else:
        await message.reply_text(f"No fact `#{fact_id}`.", parse_mode="Markdown")


async def deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    raw = _split_args(context)
    if "|" not in raw:
        await message.reply_text(
            "Usage: `/deadline 30 September | Final submission`\n"
            "Date first, then `|`, then what is due.",
            parse_mode="Markdown",
        )
        return

    when, _, name = raw.partition("|")
    name = name.strip()
    if not name:
        await message.reply_text("Tell me what is due after the `|`.", parse_mode="Markdown")
        return

    try:
        due = parse_date(when)
    except agent.BadArguments as exc:
        await message.reply_text(f"⚠️ {exc}")
        return

    deadline_id = store.add_deadline(name, due.timestamp(), update.effective_user.id)
    logger.info("Deadline #%s added by %s: %s", deadline_id, update.effective_user.id, name)
    left = reminders.time_left(due)
    await message.reply_text(
        f"📅 Deadline `#{deadline_id}` — *{name}*\n{due:%a %d %b %H:%M} — {left}",
        parse_mode="Markdown",
    )


def register(application: Application) -> None:
    application.add_handler(CommandHandler("poll", poll))
    application.add_handler(CommandHandler("remember", remember))
    application.add_handler(CommandHandler("forget", forget))
    application.add_handler(CommandHandler("deadline", deadline))
