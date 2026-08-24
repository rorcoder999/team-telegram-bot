"""Read uploaded documents and answer questions about them.

Send a file with a caption to ask something specific; send it bare for a
summary. Works in DMs and in group topics.
"""

import logging
import sqlite3

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import ai
import config
import documents
import llm
import notify
import store

logger = logging.getLogger(__name__)

SUMMARY_PROMPT = (
    "Summarise this document for an engineering team. Lead with what it is and "
    "why it matters, then the key points as bullets. Call out deadlines, "
    "requirements, constraints and numbers explicitly. Be concise — under 400 "
    "words unless the content demands more. Never invent detail that is not in "
    "the text."
)

QUESTION_PROMPT = (
    "Answer the question using only this document. Quote the relevant part when "
    "it helps. If the document does not contain the answer, say so plainly "
    "rather than guessing."
)


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    document = message.document
    if not document or not user:
        return

    if not config.AI_ENABLED:
        await message.reply_text(llm.NotConfigured.user_message)
        return

    if document.file_size and document.file_size > documents.MAX_FILE_BYTES:
        size_mb = document.file_size / 1024 / 1024
        await message.reply_text(
            f"📄 That file is {size_mb:.1f}MB — Telegram caps bot downloads at 20MB."
        )
        return

    try:
        ai.check_cooldown(user.id)
    except ai.CooldownActive as exc:
        await message.reply_text(f"⏳ Slow down — try again in {exc.wait_s:.0f}s.")
        return

    name = document.file_name or "document"
    try:
        await context.bot.send_chat_action(
            chat_id=message.chat_id,
            action=ChatAction.TYPING,
            message_thread_id=message.message_thread_id,
        )
    except TelegramError as exc:
        logger.debug("Could not send the typing action: %s", exc)

    try:
        handle = await context.bot.get_file(document.file_id)
        data = bytes(await handle.download_as_bytearray())
    except TelegramError as exc:
        logger.error("Could not download %s: %s", name, exc)
        await message.reply_text(f"⚠️ Couldn't download that file: {exc}")
        return

    try:
        text = documents.extract(data, name)
    except (documents.UnsupportedFile, documents.EmptyDocument) as exc:
        await message.reply_text(f"📄 {exc}")
        return

    question = (message.caption or "").strip()
    logger.info(
        "Document %s (%d chars) from user %s, question=%s",
        name, len(text), user.id, bool(question),
    )

    # Keep the text before answering: a failed LLM call should not lose the
    # document, and /search is useful even when the summary never arrives.
    if config.DOC_MEMORY_ENABLED:
        try:
            document_id = store.add_document(
                message.chat_id,
                message.message_thread_id,
                name,
                text,
                user.id,
                user.full_name,
            )
            logger.info("Stored document %s as #%s", name, document_id)
        except sqlite3.Error as exc:
            # Storage is a nice-to-have here; the answer still matters.
            logger.error("Could not store document %s: %s", name, exc)

    system = QUESTION_PROMPT if question else SUMMARY_PROMPT
    prompt = f"Document: {name}\n\n{text}"
    if question:
        prompt = f"{prompt}\n\n---\nQuestion: {question}"

    try:
        answer = await ai.answer(message, prompt, system=system, temperature=0.2)
    except llm.LLMError as exc:
        logger.error("Document read failed: %s", exc)
        await message.reply_text(exc.user_message)
        return

    header = f"📄 *{name}*\n\n"
    await ai.reply_long(message, header + answer)

    if user.id not in config.ADMIN_USER_IDS:
        await notify.to_admins(
            context.bot,
            f"📄 *File from* {notify.describe_user(user)}\n\n"
            f"`{name}` ({len(text)} chars)"
            + (f"\n_asked:_ {notify.excerpt(question, 200)}" if question else ""),
            exclude=user.id,
        )


def register(application: Application) -> None:
    application.add_handler(MessageHandler(filters.Document.ALL, on_document))
