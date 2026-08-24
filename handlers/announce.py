"""/announce — post a notice into the announcements topic.

Admin-only: either an id in ADMIN_USER_IDS, or an admin of the group itself.
"""

import logging

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

import ai
import config
import llm

logger = logging.getLogger(__name__)

POLISH_PROMPT = (
    "Rewrite the following as a clear team announcement. Keep every fact, date and "
    "name exactly as given — do not invent details. Two or three short lines at most. "
    "Return only the announcement text."
)


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if config.ADMIN_USER_IDS:
        return user.id in config.ADMIN_USER_IDS
    try:
        member = await context.bot.get_chat_member(config.GROUP_CHAT_ID, user.id)
    except TelegramError as exc:
        logger.warning("Could not check admin status for %s: %s", user.id, exc)
        return False
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)


async def announce(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user

    raw = " ".join(context.args).strip() if context.args else ""
    polish = False
    if raw.startswith("--polish"):
        polish, raw = True, raw[len("--polish") :].strip()

    if not raw:
        await message.reply_text(
            "Usage: `/announce Design review moved to Friday 4pm`\n"
            "Add `--polish` to have DeepSeek tidy the wording first.",
            parse_mode="Markdown",
        )
        return

    if not await is_admin(update, context):
        await message.reply_text("🔒 Only group admins can post announcements.")
        return

    text = raw
    if polish:
        if not config.AI_ENABLED:
            await message.reply_text(llm.NotConfigured.user_message)
            return
        try:
            text = await ai.answer(message, raw, system=POLISH_PROMPT, temperature=0.2)
        except llm.LLMError as exc:
            logger.error("/announce polish failed: %s", exc)
            await message.reply_text(f"{exc.user_message}\nPosting your original text.")
            text = raw

    author = user.full_name or user.username or str(user.id)
    body = f"📢 *Announcement*\n\n{text}\n\n— {author}"

    try:
        await context.bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            message_thread_id=config.TOPIC_IDS["announcements"],
            text=body,
            parse_mode="Markdown",
        )
    except TelegramError as exc:
        logger.error("/announce could not post: %s", exc)
        await message.reply_text(f"⚠️ Could not post to announcements: {exc}")
        return

    logger.info("Announcement posted by %s (%d chars)", user.id, len(text))
    if message.message_thread_id != config.TOPIC_IDS["announcements"]:
        await message.reply_text("✅ Posted to announcements.")


def register(application: Application) -> None:
    application.add_handler(CommandHandler("announce", announce))
