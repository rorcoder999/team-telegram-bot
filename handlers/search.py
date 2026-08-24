"""/search — look through what the bot has stored, and /docs — list uploads.

Searches three stores at once: remembered facts, the text of uploaded
documents, and captured group messages. Message capture is pruned to
SUMMARY_WINDOW rows per topic, so message hits cover recent history rather
than all time; documents and facts are kept indefinitely.
"""

import logging
from datetime import datetime

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import ai
import config
import store
from agent import tz

logger = logging.getLogger(__name__)

# Legacy-Markdown specials. Search echoes arbitrary stored text, so anything
# unescaped here would make Telegram reject the whole message.
_SPECIALS = ("\\", "_", "*", "`", "[")


def escape_md(text: str) -> str:
    for char in _SPECIALS:
        text = text.replace(char, "\\" + char)
    return text


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz()).strftime("%d %b %H:%M")


async def search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    query = " ".join(context.args).strip() if context.args else ""
    if len(query) < 2:
        await message.reply_text(
            "Usage: `/search esc firmware`\n"
            "I'll look through remembered facts, uploaded documents and "
            "recent messages.",
            parse_mode="Markdown",
        )
        return

    limit = config.SEARCH_LIMIT
    facts = store.search_facts(query, limit)
    docs = store.search_documents(query, limit)
    messages = store.search_messages(message.chat_id, query, limit)

    if not (facts or docs or messages):
        await message.reply_text(
            f"Nothing found for '{escape_md(query)}'.\n"
            "I search remembered facts, uploaded documents and recent messages.",
        )
        return

    sections: list[str] = [f"🔎 *Results for* {escape_md(query)}"]

    if facts:
        lines = "\n".join(f"`#{f.id}`  {escape_md(f.text)}" for f in facts)
        sections.append(f"\n🧠 *Facts*\n{lines}")

    if docs:
        lines = "\n".join(
            f"`#{d.id}`  *{escape_md(d.filename)}*"
            f"{f' — {escape_md(d.author)}' if d.author else ''}, {_when(d.uploaded_at)}"
            f"\n    {escape_md(d.excerpt)}"
            for d in docs
        )
        sections.append(f"\n📄 *Documents*\n{lines}")

    if messages:
        lines = "\n".join(
            f"[{_when(m.ts)}] *{escape_md(m.author)}*: {escape_md(m.text)}"
            for m in messages
        )
        sections.append(f"\n💬 *Messages*\n{lines}")

    logger.info(
        "/search %r -> %d facts, %d docs, %d messages",
        query, len(facts), len(docs), len(messages),
    )

    for chunk in ai.split_for_telegram("\n".join(sections)):
        await message.reply_text(chunk, parse_mode="Markdown")


async def docs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not config.DOC_MEMORY_ENABLED:
        await message.reply_text(
            "Document memory is off (DOC_MEMORY_ENABLED=false), so uploads "
            "aren't kept for searching."
        )
        return

    items = store.search_documents("", config.SEARCH_LIMIT)
    if not items:
        await message.reply_text(
            "No documents stored yet. Send me a PDF, DOCX, CSV or text file and "
            "I'll remember it."
        )
        return

    lines = "\n".join(
        f"`#{d.id}`  *{escape_md(d.filename)}*"
        f"{f' — {escape_md(d.author)}' if d.author else ''}, {_when(d.uploaded_at)}"
        for d in items
    )
    total = store.document_count()
    footer = f"\n\n_{total} stored._ Search them with `/search <words>`"
    await message.reply_text(
        f"📄 *Documents*\n\n{lines}{footer}", parse_mode="Markdown"
    )


def register(application: Application) -> None:
    application.add_handler(CommandHandler("search", search))
    application.add_handler(CommandHandler("docs", docs))
