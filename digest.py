"""Scheduled per-topic digests.

/summary already answers "what happened here?", but only when somebody
remembers to ask. This posts the same kind of digest on a schedule so the team
gets it without anyone running a command.

Runs from the JobQueue, so there is no Message to reply to — it calls the LLM
directly rather than going through ai.answer().
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dt_time

from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

import config
import llm
import store
from agent import tz

logger = logging.getLogger(__name__)

DIGEST_PROMPT = (
    "Summarise this team chat transcript as a short end-of-day digest. Output "
    "only these sections, omitting any that are empty:\n"
    "*Moved* — what actually progressed, 2-5 bullets\n"
    "*Decided* — decisions actually made\n"
    "*Open* — unresolved questions worth picking up tomorrow\n"
    "Attribute points to the named people. Do not invent anything that is not "
    "in the transcript. If nothing of substance happened, reply with exactly: "
    "NOTHING"
)

# The model's opt-out when a topic saw traffic but nothing worth reporting.
NOTHING = "NOTHING"


def topics_to_digest() -> list[str]:
    """Topic names to cover — DIGEST_TOPICS, or every known topic."""
    if config.DIGEST_TOPICS:
        known = [t for t in config.DIGEST_TOPICS if t in config.TOPIC_IDS]
        unknown = [t for t in config.DIGEST_TOPICS if t not in config.TOPIC_IDS]
        if unknown:
            logger.warning(
                "DIGEST_TOPICS names unknown topics, ignoring: %s", ", ".join(unknown)
            )
        return known
    return list(config.TOPIC_IDS)


def transcript_for(topic: str) -> tuple[str, int]:
    """The recent transcript for one topic, and how many messages it covers."""
    thread_id = config.TOPIC_IDS.get(topic)
    messages = store.recent_messages(
        config.GROUP_CHAT_ID, thread_id, config.DIGEST_MESSAGES
    )
    if len(messages) < config.DIGEST_MIN_MESSAGES:
        return "", len(messages)
    lines = "\n".join(
        f"[{datetime.fromtimestamp(m.ts, tz()):%d %b %H:%M}] {m.author}: {m.text}"
        for m in messages
    )
    return lines, len(messages)


async def digest_for(topic: str) -> str | None:
    """Ask the model for one topic's digest, or None if there is nothing to say."""
    transcript, count = transcript_for(topic)
    if not transcript:
        logger.debug("Digest skipped for %s — only %d message(s)", topic, count)
        return None

    messages = [
        {"role": "system", "content": DIGEST_PROMPT},
        {"role": "user", "content": f"Transcript from the '{topic}' topic:\n\n{transcript}"},
    ]
    result = await llm.complete(messages, temperature=0.2)
    body = (result.content or "").strip()
    if not body or body.upper().startswith(NOTHING):
        logger.info("Digest for %s: model reported nothing of substance", topic)
        return None
    return f"🧾 *Digest — {topic}* ({count} messages)\n\n{body}"


async def post_digest(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Build and post a digest for each configured topic."""
    if not config.AI_ENABLED:
        logger.warning("Digest skipped — DEEPSEEK_API_KEY is not set.")
        return

    posted = 0
    for topic in topics_to_digest():
        try:
            body = await digest_for(topic)
        except llm.LLMError as exc:
            # One topic failing must not stop the rest.
            logger.error("Digest for %s failed: %s", topic, exc)
            continue
        if body is None:
            continue

        # DIGEST_TOPIC pins every digest to one place; blank posts each topic's
        # digest back into that topic.
        destination = config.DIGEST_TOPIC or topic
        thread_id = config.TOPIC_IDS.get(destination)
        try:
            await context.bot.send_message(
                chat_id=config.GROUP_CHAT_ID,
                message_thread_id=thread_id,
                text=body,
                parse_mode="Markdown",
            )
            posted += 1
        except TelegramError as exc:
            logger.error("Could not post the %s digest: %s", topic, exc)

    if posted:
        logger.info("Posted %d digest(s)", posted)


def schedule(application: Application) -> None:
    if not config.DIGEST_ENABLED or application.job_queue is None:
        return
    application.job_queue.run_daily(
        post_digest,
        time=dt_time(hour=config.DIGEST_HOUR, tzinfo=tz()),
        name="topic-digest",
    )
    logger.info(
        "Daily digest at %02d:00 for %s",
        config.DIGEST_HOUR,
        ", ".join(topics_to_digest()) or "(no topics)",
    )
