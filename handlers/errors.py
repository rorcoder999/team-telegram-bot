"""Catch-all error handler.

Without this PTB logs "No error handlers are registered" and dumps a raw
traceback for every transient network blip during polling.
"""

import logging

from telegram import Update
from telegram.error import Conflict, NetworkError, TimedOut
from telegram.ext import Application, ContextTypes

logger = logging.getLogger(__name__)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error

    # Two instances polling the same token. Actionable, and not a code fault.
    if isinstance(error, Conflict):
        logger.error(
            "Another instance of this bot is already polling with the same token. "
            "Close the other window (or Stop-Process the other python.exe) — "
            "only one instance can run at a time."
        )
        return

    is_network = isinstance(error, (NetworkError, TimedOut))
    handling_a_message = isinstance(update, Update) and update.effective_message

    if is_network:
        # Polling reconnects on its own; a traceback per blip is just noise.
        logger.warning("Network issue talking to Telegram: %s", error)
        if not handling_a_message:
            return
        notice = "🌐 Lost the connection to Telegram mid-request. Try that again."
    else:
        logger.exception("Unhandled error while processing update", exc_info=error)
        if not handling_a_message:
            return
        notice = "⚠️ Something went wrong handling that. It's been logged."

    # Best effort: if the network is down this fails too, which is fine.
    try:
        await update.effective_message.reply_text(notice)
    except Exception:  # noqa: BLE001 - never let the handler itself raise
        logger.debug("Could not deliver the error notice", exc_info=True)


def register(application: Application) -> None:
    application.add_error_handler(on_error)
