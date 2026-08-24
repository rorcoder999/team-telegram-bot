"""Free-form replies when the bot is @mentioned or replied to.

Also the capture point for /summary: every group text message that reaches the
bot is recorded before the mention check, so widening privacy mode later
automatically widens what /summary can see.
"""

import logging

from telegram import Update
from telegram.constants import MessageEntityType
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import ai
import config
import llm
import store

logger = logging.getLogger(__name__)


def _mentions_bot(update: Update, username: str) -> bool:
    message = update.effective_message
    text = message.text or ""
    for entity in message.entities:
        if entity.type == MessageEntityType.MENTION:
            if text[entity.offset : entity.offset + entity.length].lower() == f"@{username}".lower():
                return True
    return False


def _is_reply_to_bot(update: Update, bot_id: int) -> bool:
    replied = update.effective_message.reply_to_message
    return bool(replied and replied.from_user and replied.from_user.id == bot_id)


def _strip_mention(text: str, username: str) -> str:
    return text.replace(f"@{username}", "").strip()


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not message.text or not user:
        return

    author = user.full_name or user.username or str(user.id)
    store.record_message(
        message.chat_id, message.message_thread_id, user.id, author, message.text
    )

    bot = context.bot
    username = bot.username
    addressed = _mentions_bot(update, username) or _is_reply_to_bot(update, bot.id)
    if not addressed:
        return

    question = _strip_mention(message.text, username)
    if not question:
        await message.reply_text("Yes? Ask me something, or use /help.")
        return

    if not config.AI_ENABLED:
        await message.reply_text(llm.NotConfigured.user_message)
        return

    try:
        ai.check_cooldown(user.id)
    except ai.CooldownActive as exc:
        await message.reply_text(f"⏳ Slow down — try again in {exc.wait_s:.0f}s.")
        return

    thread_id = message.message_thread_id
    history = store.context_turns(message.chat_id, thread_id)

    # When replying to one of my messages, that message is the thing being
    # discussed — make it explicit rather than relying on stored history.
    replied = message.reply_to_message
    if replied and replied.from_user and replied.from_user.id == bot.id and replied.text:
        question = f'Regarding your earlier message:\n"""{replied.text}"""\n\n{question}'

    logger.info("mention topic=%s user=%s", ai.topic_name(thread_id) or "general", user.id)

    try:
        answer = await ai.answer(message, question, history=history, temperature=0.5)
    except llm.LLMError as exc:
        logger.error("mention reply failed: %s", exc)
        await message.reply_text(exc.user_message)
        return

    store.add_turn(message.chat_id, thread_id, "user", question)
    store.add_turn(message.chat_id, thread_id, "assistant", answer)
    await ai.reply_long(message, answer)


def register(application: Application) -> None:
    # Groups only — private chats go to the assistant in handlers/agent_chat.py.
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, on_message
        )
    )
