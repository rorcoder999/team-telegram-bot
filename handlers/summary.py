"""/summary — digest what the bot has seen in the current topic.

With Telegram privacy mode ON the bot only receives commands, @mentions and
replies to itself, so the digest covers those. Disable privacy in @BotFather and
the same code starts summarising the whole topic, no changes needed.
"""

import logging
from datetime import datetime

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import ai
import config
import llm
import store

logger = logging.getLogger(__name__)

DEFAULT_COUNT = 50

SUMMARY_PROMPT = (
    "Summarise this team chat transcript. Output exactly these sections, omitting "
    "any that are empty:\n"
    "*Discussed* — 2-5 bullets of what was talked about\n"
    "*Decided* — decisions actually made\n"
    "*Open* — unresolved questions\n"
    "*Action items* — who owes what, if stated\n"
    "Attribute points to the named people. Do not invent anything that is not in "
    "the transcript."
)


async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    thread_id = message.message_thread_id

    count = DEFAULT_COUNT
    if context.args:
        try:
            count = max(5, min(int(context.args[0]), config.SUMMARY_WINDOW))
        except ValueError:
            await message.reply_text("Usage: `/summary [how many messages]`", parse_mode="Markdown")
            return

    if not config.AI_ENABLED:
        await message.reply_text(llm.NotConfigured.user_message)
        return

    messages = store.recent_messages(message.chat_id, thread_id, count)
    if len(messages) < 3:
        await message.reply_text(
            "Not enough captured messages here to summarise yet.\n"
            "Privacy mode is on, so I only see commands, @mentions and replies to me."
        )
        return

    try:
        ai.check_cooldown(user.id)
    except ai.CooldownActive as exc:
        await message.reply_text(f"⏳ Slow down — try again in {exc.wait_s:.0f}s.")
        return

    transcript = "\n".join(
        f"[{datetime.fromtimestamp(m.ts):%d %b %H:%M}] {m.author}: {m.text}"
        for m in messages
    )
    topic = ai.topic_name(thread_id) or "this topic"
    logger.info("/summary topic=%s messages=%d", topic, len(messages))

    try:
        answer = await ai.answer(
            message,
            f"Transcript from the '{topic}' topic:\n\n{transcript}",
            system=SUMMARY_PROMPT,
            temperature=0.2,
        )
    except llm.LLMError as exc:
        logger.error("/summary failed: %s", exc)
        await message.reply_text(exc.user_message)
        return

    header = f"🧾 *Summary — {topic}* ({len(messages)} messages)\n\n"
    await ai.reply_long(message, header + answer)


def register(application: Application) -> None:
    application.add_handler(CommandHandler("summary", summary))
