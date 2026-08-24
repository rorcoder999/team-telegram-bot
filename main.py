"""Entry point: builds the Application and runs long polling."""

import logging
import sys
from datetime import datetime

from telegram import Update
from telegram.error import Conflict, InvalidToken, NetworkError, TelegramError
from telegram.ext import Application

import config
import digest
import llm
import reminders
import store
from handlers import register_all

logger = logging.getLogger(__name__)

# Shown in Telegram's "/" command menu.
COMMANDS = [
    ("ask", "Ask a question, answered for this topic"),
    ("summary", "Digest recent messages in this topic"),
    ("announce", "Post a notice to announcements (admins)"),
    ("poll", "Put a question to the team (admins)"),
    ("search", "Search facts, documents and recent messages"),
    ("facts", "What I remember about the project"),
    ("remember", "Remember something: /remember <text>"),
    ("forget", "Drop a fact: /forget 4"),
    ("docs", "Documents I'm holding"),
    ("deadlines", "Milestones with time remaining"),
    ("deadline", "Track one: /deadline 30 Sep | Submission"),
    ("tasks", "Open tasks, optionally for one person"),
    ("done", "Mark a task done: /done 3"),
    ("reminders", "List scheduled reminders"),
    ("reset", "Forget this topic's conversation context"),
    ("topics", "List the topic ids I know"),
    ("id", "Show your user id and this topic's id"),
    ("status", "Uptime and AI status"),
    ("help", "What I can do"),
]


async def notify_started(application: Application) -> None:
    """Announce in the group that the bot came online."""
    me = await application.bot.get_me()
    logger.info("Connected as @%s (id %s)", me.username, me.id)

    store.connect()

    restored = reminders.restore(application)
    if restored:
        logger.info("%d reminder(s) back on the queue", restored)
    reminders.schedule_nag(application)
    reminders.schedule_deadline_alerts(application)
    digest.schedule(application)

    try:
        await application.bot.set_my_commands(COMMANDS)
    except TelegramError as exc:
        logger.warning("Could not publish the command menu: %s", exc)

    if config.AI_ENABLED:
        logger.info("DeepSeek enabled (model %s)", config.DEEPSEEK_MODEL)
    else:
        logger.warning("DEEPSEEK_API_KEY is not set — AI commands will be disabled.")

    if not config.STARTUP_NOTIFY:
        return

    ai_line = (
        f"DeepSeek: {config.DEEPSEEK_MODEL}"
        if config.AI_ENABLED
        else "DeepSeek: not configured"
    )

    thread_id = config.TOPIC_IDS.get(config.STARTUP_TOPIC) if config.STARTUP_TOPIC else None
    if config.STARTUP_TOPIC and thread_id is None:
        logger.warning(
            "STARTUP_TOPIC=%r is not in TOPIC_IDS; posting to the General topic.",
            config.STARTUP_TOPIC,
        )

    try:
        await application.bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            message_thread_id=thread_id,
            text=(
                f"✅ {config.BOT_NAME} is online — @{me.username}\n"
                f"Started {datetime.now():%Y-%m-%d %H:%M:%S}\n"
                f"{ai_line} · /help for commands"
            ),
        )
        logger.info("Startup notification sent to chat %s", config.GROUP_CHAT_ID)
    except TelegramError as exc:
        # Not fatal: the bot still polls even if it cannot post to the group.
        logger.error("Could not send startup notification: %s", exc)


async def on_shutdown(application: Application) -> None:
    """Release the DeepSeek HTTP client and the database handle."""
    await llm.aclose()
    store.close()
    logger.info("Shut down cleanly.")


def build_application() -> Application:
    # PTB's 5s default connect timeout drops requests on a flaky link; the
    # long-poll gets a longer read timeout than its own poll interval.
    application = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .post_init(notify_started)
        .post_shutdown(on_shutdown)
        .connect_timeout(20.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(20.0)
        .get_updates_connect_timeout(20.0)
        .get_updates_read_timeout(40.0)
        .build()
    )
    register_all(application)
    return application


def main() -> None:
    # PTB 21's run_polling() calls asyncio.get_event_loop(), which raises on 3.14.
    if sys.version_info >= (3, 14):
        raise RuntimeError(
            f"python-telegram-bot 21 does not support Python {sys.version_info.major}."
            f"{sys.version_info.minor}; run this bot on Python 3.12 (see README)."
        )

    config.setup_logging()
    config.validate()

    logger.info("Starting %s (group chat %s)", config.BOT_NAME, config.GROUP_CHAT_ID)
    application = build_application()

    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    except InvalidToken:
        # A traceback here is noise: the only fix is a new token from @BotFather.
        logger.error(
            "Telegram rejected TELEGRAM_BOT_TOKEN (ending ...%s) with 401 Unauthorized.\n"
            "  The token is wrong, revoked, or belongs to a deleted bot.\n"
            "  Fix: open @BotFather -> /mybots -> your bot -> API Token (or /revoke\n"
            "  for a fresh one), then put it in .env as TELEGRAM_BOT_TOKEN.",
            (config.TELEGRAM_BOT_TOKEN or "")[-6:],
        )
        sys.exit(2)
    except NetworkError as exc:
        logger.error(
            "Could not reach api.telegram.org (%s).\n"
            "  Check your internet connection, VPN, proxy, or firewall, then retry.",
            exc,
        )
        sys.exit(3)
    except Conflict:
        # Telegram allows exactly one long-poller per token.
        logger.error(
            "Another instance of this bot is already running.\n"
            "  Telegram allows only one poller per token, so this one is stopping.\n"
            "  Close the other start_bot.bat window, or run:\n"
            "      Get-Process python | Stop-Process -Force\n"
            "  then start the bot again.",
        )
        sys.exit(4)


if __name__ == "__main__":
    main()
