"""Tests for deadline countdowns, document memory, search, digests and the
quick commands. Every network and model call is mocked.

    .venv\\Scripts\\python.exe -m pytest -q tests/test_features.py
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram.error import TelegramError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import digest  # noqa: E402
import llm  # noqa: E402
import reminders  # noqa: E402
import store  # noqa: E402
from agent import BadArguments, tz  # noqa: E402
from handlers import quick as quick_handler  # noqa: E402
from handlers import search as search_handler  # noqa: E402

CHAT_ID = -1004409707981


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    store.close()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "GROUP_CHAT_ID", CHAT_ID)
    monkeypatch.setattr(config, "AI_ENABLED", True)
    monkeypatch.setattr(config, "DEADLINE_ALERT_DAYS", [7, 3, 1, 0])
    monkeypatch.setattr(config, "DEADLINE_ALERT_TOPIC", "announcements")
    monkeypatch.setattr(config, "DOC_MEMORY_ENABLED", True)
    yield
    store.close()


def make_context():
    return SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))


def in_days(days: float) -> float:
    return (datetime.now(tz()) + timedelta(days=days)).timestamp()


# --- document memory --------------------------------------------------------


def test_a_stored_document_is_found_by_its_text():
    store.add_document(CHAT_ID, 2, "esc-spec.pdf", "Rated 45A continuous, BLHeli_32.", 5, "Riz")
    hits = store.search_documents("blheli")
    assert [h.filename for h in hits] == ["esc-spec.pdf"]
    assert "BLHeli_32" in hits[0].excerpt


def test_a_stored_document_is_found_by_its_filename():
    store.add_document(CHAT_ID, 2, "airframe-report.docx", "unrelated body", 5, "Riz")
    assert len(store.search_documents("airframe")) == 1


def test_document_search_requires_every_word():
    store.add_document(CHAT_ID, 2, "a.pdf", "carbon fibre arms", 5, "Riz")
    assert store.search_documents("carbon arms")
    assert not store.search_documents("carbon titanium")


def test_document_text_is_truncated_to_the_configured_limit(monkeypatch):
    monkeypatch.setattr(config, "DOC_TEXT_LIMIT", 50)
    store.add_document(CHAT_ID, 2, "big.txt", "x" * 5000, 5, "Riz")
    conn = store.connect()
    stored = conn.execute("SELECT text FROM documents").fetchone()[0]
    assert len(stored) == 50


def test_document_count_reflects_what_was_stored():
    assert store.document_count() == 0
    store.add_document(CHAT_ID, 2, "a.pdf", "one", 5, "Riz")
    store.add_document(CHAT_ID, 2, "b.pdf", "two", 5, "Riz")
    assert store.document_count() == 2


def test_an_empty_query_lists_recent_documents():
    store.add_document(CHAT_ID, 2, "a.pdf", "one", 5, "Riz")
    assert len(store.search_documents("")) == 1


# --- message search ---------------------------------------------------------


def test_message_search_matches_every_word():
    store.record_message(CHAT_ID, 2, 5, "Riz", "we should switch to carbon fibre arms")
    store.record_message(CHAT_ID, 2, 6, "Sam", "the battery is fine")
    assert len(store.search_messages(CHAT_ID, "carbon arms")) == 1
    assert not store.search_messages(CHAT_ID, "carbon battery")


def test_message_search_can_be_scoped_to_one_topic():
    store.record_message(CHAT_ID, 2, 5, "Riz", "shared keyword here")
    store.record_message(CHAT_ID, 3, 6, "Sam", "shared keyword here")
    assert len(store.search_messages(CHAT_ID, "shared keyword")) == 2
    assert len(store.search_messages(CHAT_ID, "shared keyword", thread_id=3)) == 1


def test_message_search_ignores_an_empty_query():
    store.record_message(CHAT_ID, 2, 5, "Riz", "anything")
    assert store.search_messages(CHAT_ID, "") == []


# --- deadline countdown -----------------------------------------------------


def test_alerted_thresholds_are_remembered_and_deduplicated():
    did = store.add_deadline("Submission", in_days(5), 5)
    store.mark_deadline_alerted(did, 7)
    store.mark_deadline_alerted(did, 7)
    store.mark_deadline_alerted(did, 3)
    deadline = store.upcoming_deadlines()[0]
    assert deadline.alerted == "7,3"
    assert deadline.already_alerted(7) and not deadline.already_alerted(1)


@pytest.mark.parametrize(
    "alerted, days_left, expected",
    [
        ("", 10, []),
        ("", 7, [7]),
        ("", 2, [7, 3]),          # added late: both marks consumed at once
        ("7,3", 2, []),
        ("7,3", 1, [1]),
        ("7,3,1", 0, [0]),
        ("7,3,1,0", 0, []),
        ("7,3,1,0", -4, []),      # overdue but already announced
        ("", -4, [7, 3, 1, 0]),   # overdue, never announced: one message
    ],
)
def test_which_thresholds_a_deadline_has_crossed(alerted, days_left, expected):
    deadline = store.Deadline(1, "x", 0.0, alerted)
    assert reminders.due_alerts(deadline, days_left) == expected


def test_the_countdown_posts_once_and_then_stays_quiet():
    store.add_deadline("Submission", in_days(2), 5)
    context = make_context()

    asyncio.run(reminders.alert_deadlines(context))
    assert context.bot.send_message.await_count == 1
    assert "Submission" in context.bot.send_message.await_args.kwargs["text"]

    # Same day, nothing new has crossed.
    asyncio.run(reminders.alert_deadlines(context))
    assert context.bot.send_message.await_count == 1


def test_a_failed_countdown_is_retried_rather_than_marked_sent():
    store.add_deadline("Submission", in_days(2), 5)
    context = make_context()
    context.bot.send_message.side_effect = TelegramError("boom")

    asyncio.run(reminders.alert_deadlines(context))
    assert store.upcoming_deadlines()[0].alerted == ""

    context.bot.send_message.side_effect = None
    asyncio.run(reminders.alert_deadlines(context))
    assert store.upcoming_deadlines()[0].alerted != ""


def test_nothing_is_posted_when_no_deadline_is_near():
    store.add_deadline("Far off", in_days(60), 5)
    context = make_context()
    asyncio.run(reminders.alert_deadlines(context))
    context.bot.send_message.assert_not_awaited()


# --- digest -----------------------------------------------------------------


def test_digest_covers_configured_topics_only(monkeypatch):
    monkeypatch.setattr(config, "DIGEST_TOPICS", ["hardware", "nonsense"])
    assert digest.topics_to_digest() == ["hardware"]


def test_digest_covers_every_topic_when_unconfigured(monkeypatch):
    monkeypatch.setattr(config, "DIGEST_TOPICS", [])
    assert digest.topics_to_digest() == list(config.TOPIC_IDS)


def test_a_quiet_topic_produces_no_digest(monkeypatch):
    monkeypatch.setattr(config, "DIGEST_MIN_MESSAGES", 5)
    store.record_message(CHAT_ID, 3, 5, "Riz", "only one message")
    assert asyncio.run(digest.digest_for("hardware")) is None


def test_the_model_can_decline_to_report_a_dull_day(monkeypatch):
    monkeypatch.setattr(config, "DIGEST_MIN_MESSAGES", 1)
    store.record_message(CHAT_ID, 3, 5, "Riz", "hello")
    with patch.object(
        llm, "complete", AsyncMock(return_value=SimpleNamespace(content="NOTHING"))
    ):
        assert asyncio.run(digest.digest_for("hardware")) is None


def test_a_digest_is_built_from_the_transcript(monkeypatch):
    monkeypatch.setattr(config, "DIGEST_MIN_MESSAGES", 1)
    store.record_message(CHAT_ID, 3, 5, "Riz", "swapped the ESCs")
    with patch.object(
        llm, "complete", AsyncMock(return_value=SimpleNamespace(content="*Moved*\n- ESCs"))
    ):
        body = asyncio.run(digest.digest_for("hardware"))
    assert body is not None and "Digest" in body and "hardware" in body


def test_one_failing_topic_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr(config, "DIGEST_MIN_MESSAGES", 1)
    monkeypatch.setattr(config, "DIGEST_TOPICS", ["hardware", "software"])
    store.record_message(CHAT_ID, 3, 5, "Riz", "hardware talk")
    store.record_message(CHAT_ID, 4, 5, "Riz", "software talk")
    context = make_context()

    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise llm.LLMError("upstream down")
        return SimpleNamespace(content="*Moved*\n- something")

    with patch.object(llm, "complete", flaky):
        asyncio.run(digest.post_digest(context))
    assert context.bot.send_message.await_count == 1


# --- quick commands ---------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2026-09-30", "2026-09-30 23:59"),
        ("2026-09-30 17:30", "2026-09-30 17:30"),
        ("30/09/2026", "2026-09-30 23:59"),
        ("30 Sep 2026", "2026-09-30 23:59"),
        ("30 September", "2026-09-30 23:59"),
    ],
)
def test_deadline_dates_people_actually_type(text, expected):
    now = datetime(2026, 8, 18, 12, 0, tzinfo=tz())
    assert quick_handler.parse_date(text, now).strftime("%Y-%m-%d %H:%M") == expected


def test_a_bare_date_already_past_rolls_to_next_year():
    now = datetime(2026, 8, 18, 12, 0, tzinfo=tz())
    assert quick_handler.parse_date("1 March", now).year == 2027


@pytest.mark.parametrize("text", ["", "tomorrow", "not a date", "31 Februaryy"])
def test_unparseable_dates_are_rejected(text):
    with pytest.raises(BadArguments):
        quick_handler.parse_date(text, datetime(2026, 8, 18, 12, 0, tzinfo=tz()))


# --- search formatting ------------------------------------------------------


def test_markdown_in_stored_text_cannot_break_the_reply():
    assert search_handler.escape_md("ESC_32 *bold* [x]") == r"ESC\_32 \*bold\* \[x]"


def test_backslashes_are_escaped_before_anything_else():
    assert search_handler.escape_md("a\\b") == "a\\\\b"
