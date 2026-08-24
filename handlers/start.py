"""/start — confirms the bot is alive."""

import logging

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import config

logger = logging.getLogger(__name__)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    logger.info(
        "/start from user=%s chat=%s thread=%s",
        user.id if user else "?",
        chat.id if chat else "?",
        update.effective_message.message_thread_id if update.effective_message else None,
    )

    bot = await context.bot.get_me()
    await update.effective_message.reply_text(
        f"{config.BOT_NAME} is alive. I'm @{bot.username} ({bot.first_name})."
    )


def register(application: Application) -> None:
    application.add_handler(CommandHandler("start", start))
