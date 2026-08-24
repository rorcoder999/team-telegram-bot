"""/ask — a one-shot question, answered with the current topic's framing."""

import logging

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import ai
import config
import llm

logger = logging.getLogger(__name__)


async def ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user

    question = " ".join(context.args).strip() if context.args else ""
    if not question and message.reply_to_message:
        # "/ask" as a reply means: answer about the message being replied to.
        question = (message.reply_to_message.text or "").strip()

    if not question:
        await message.reply_text(
            "Ask me something: `/ask what ESC do we need for a 2814 motor?`\n"
            "You can also reply to any message with /ask.",
            parse_mode="Markdown",
        )
        return

    if not config.AI_ENABLED:
        await message.reply_text(llm.NotConfigured.user_message)
        return

    try:
        ai.check_cooldown(user.id)
    except ai.CooldownActive as exc:
        await message.reply_text(f"⏳ Slow down — try again in {exc.wait_s:.0f}s.")
        return

    topic = ai.topic_name(message.message_thread_id) or "general"
    logger.info("/ask topic=%s user=%s len=%d", topic, user.id, len(question))

    try:
        answer = await ai.answer(message, question)
    except llm.LLMError as exc:
        logger.error("/ask failed: %s", exc)
        await message.reply_text(exc.user_message)
        return

    await ai.reply_long(message, answer)


def register(application: Application) -> None:
    application.add_handler(CommandHandler("ask", ask))
