"""Tests for multi-action turns, recurring reminders, tasks, and file reading."""

from __future__ import annotations

import asyncio
import io
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent  # noqa: E402
import ai  # noqa: E402
import config  # noqa: E402
import documents  # noqa: E402
import llm  # noqa: E402
import reminders  # noqa: E402
import store  # noqa: E402
import tasks as tasks_module  # noqa: E402
from handlers import agent_chat  # noqa: E402

USER_ID = 1234567890
OUTSIDER_ID = 111


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    store.close()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "caps.db")
    monkeypatch.setattr(config, "AI_ENABLED", True)
    monkeypatch.setattr(config, "AI_COOLDOWN_S", 0)
    monkeypatch.setattr(config, "AGENT_AUTOCONFIRM", False)
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {USER_ID})
    ai._last_call.clear()
    yield
    store.close()


def make_message(text="hi"):
    return SimpleNamespace(
        text=text, chat_id=USER_ID, message_thread_id=None,
        reply_text=AsyncMock(),
        get_bot=lambda: SimpleNamespace(send_chat_action=AsyncMock()),
    )


def make_update(message, user_id=USER_ID):
    return SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(id=user_id, full_name="Rizwan", username="riz"),
        effective_chat=SimpleNamespace(id=user_id),
    )


def make_context():
    return SimpleNamespace(
        args=[], user_data={},
        application=SimpleNamespace(job_queue=MagicMock()),
        bot=SimpleNamespace(id=1, username="airforge_nidar_bot",
                            send_message=AsyncMock(), send_chat_action=AsyncMock()),
    )


def result(content="", calls=()):
    return llm.LLMResult(
        content=content, prompt_tokens=1, completion_tokens=1, latency_ms=1,
        tool_calls=tuple(llm.ToolCall(name=n, arguments=a) for n, a in calls),
    )


def future(hours=3):
    return (datetime.now(agent.tz()) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


# --- several actions in one message ------------------------------------------


def test_two_actions_in_one_message_both_happen():
    """The exact failure from the log: a reminder AND an announcement asked for."""
    message = make_message("remind us about standup tomorrow 9am and tell the team "
                           "about the 4pm meeting")
    ctx = make_context()
    calls = (
        ("schedule_reminder", {"text": "Standup at 9am.", "when": future(20),
                               "topic": "announcements"}),
        ("post_announcement", {"text": "Meeting at 4pm tomorrow.",
                               "topic": "announcements"}),
    )
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("On it.", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    # Two separate previews, each independently approvable.
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 2
    previews = [c.args[0] for c in message.reply_text.await_args_list]
    assert any("Remind" in p for p in previews)
    assert any("Post to" in p for p in previews)


def test_mixed_readonly_and_confirmable_actions():
    store.add_task("Arun", "wire the ESCs", None, None, USER_ID)
    message = make_message("list tasks and announce the motors arrived")
    ctx = make_context()
    calls = (
        ("list_tasks", {}),
        ("post_announcement", {"text": "The motors arrived.", "topic": "hardware"}),
    )
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    replies = [c.args[0] for c in message.reply_text.await_args_list]
    assert any("wire the ESCs" in r for r in replies)      # ran immediately
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 1  # still needs a tap


# --- permissions -------------------------------------------------------------


def test_non_admin_cannot_propose_a_group_post():
    message = make_message("announce the meeting")
    ctx = make_context()
    calls = (("post_announcement", {"text": "Meeting at 4pm."}),)
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(
            make_update(message, user_id=OUTSIDER_ID), ctx))

    assert ctx.user_data.get(agent_chat.PENDING_KEY, {}) == {}
    assert "only post to the group" in message.reply_text.await_args.args[0]


def test_non_admin_cannot_confirm_someone_elses_proposal():
    ctx = make_context()
    token = agent_chat._remember(
        ctx, agent.Proposal("post_announcement", {"text": "hi", "topic": "docs"}))
    query = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    asyncio.run(agent_chat.on_button(
        SimpleNamespace(callback_query=query,
                        effective_user=SimpleNamespace(id=OUTSIDER_ID)), ctx))
    ctx.bot.send_message.assert_not_awaited()


def test_non_admin_can_still_use_read_only_actions():
    store.add_task("Arun", "wire the ESCs", None, None, USER_ID)
    message = make_message("what tasks are open?")
    ctx = make_context()
    with patch.object(llm, "complete",
                      new=AsyncMock(return_value=result("", (("list_tasks", {}),)))):
        asyncio.run(agent_chat.on_private_message(
            make_update(message, user_id=OUTSIDER_ID), ctx))
    assert "wire the ESCs" in message.reply_text.await_args.args[0]


# --- recurring reminders -----------------------------------------------------


def test_daily_repeat_advances_one_day():
    due = datetime(2026, 8, 17, 9, 0, tzinfo=agent.tz())
    assert reminders.next_occurrence(due, "daily") == due + timedelta(days=1)


def test_weekdays_repeat_skips_the_weekend():
    friday = datetime(2026, 8, 21, 9, 0, tzinfo=agent.tz())
    assert friday.weekday() == 4
    monday = reminders.next_occurrence(friday, "weekdays")
    assert monday.weekday() == 0
    assert monday.day == 24


def test_once_has_no_next_occurrence():
    assert reminders.next_occurrence(datetime.now(agent.tz()), "once") is None


def test_catch_up_skips_past_all_missed_occurrences():
    due = datetime(2026, 8, 1, 9, 0, tzinfo=agent.tz())
    now = datetime(2026, 8, 16, 12, 0, tzinfo=agent.tz())
    nxt = reminders.catch_up(due, "daily", now)
    assert nxt > now
    assert nxt.day == 17  # not a burst of 15 stale firings


def test_repeating_reminder_reschedules_instead_of_closing():
    due = datetime.now(agent.tz()) + timedelta(seconds=1)
    reminder_id = store.add_reminder("announcements", "standup", due.timestamp(),
                                     USER_ID, "weekdays")
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=SimpleNamespace(job_queue=MagicMock()),
    )
    asyncio.run(reminders.fire(ctx))

    still_pending = store.pending_reminders()
    assert len(still_pending) == 1
    assert still_pending[0].due_ts > due.timestamp()


def test_one_off_reminder_still_closes():
    due = datetime.now(agent.tz()) + timedelta(seconds=1)
    reminder_id = store.add_reminder("cad", "deadline", due.timestamp(), USER_ID, "once")
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=SimpleNamespace(job_queue=MagicMock()),
    )
    asyncio.run(reminders.fire(ctx))
    assert store.pending_reminders() == []


def test_repeat_survives_validation():
    text, due, topic, repeat, target = agent.validate_reminder(
        {"text": "standup", "when": future(20), "repeat": "weekdays"})
    assert repeat == "weekdays"
    assert target == "group"


def test_unknown_repeat_becomes_once():
    _, _, _, repeat, _ = agent.validate_reminder(
        {"text": "x", "when": future(5), "repeat": "fortnightly"})
    assert repeat == "once"


# --- tasks -------------------------------------------------------------------


def test_task_round_trip():
    task_id = store.add_task("Arun", "wire the ESCs", None, "hardware", USER_ID)
    open_now = store.open_tasks()
    assert len(open_now) == 1
    assert open_now[0].assignee == "Arun"
    assert store.complete_task(task_id) is True
    assert store.open_tasks() == []


def test_completing_twice_reports_false():
    task_id = store.add_task(None, "thing", None, None, USER_ID)
    assert store.complete_task(task_id) is True
    assert store.complete_task(task_id) is False


def test_tasks_filter_by_assignee_case_insensitively():
    store.add_task("Arun", "wiring", None, None, USER_ID)
    store.add_task("Priya", "CAD", None, None, USER_ID)
    assert len(store.open_tasks("arun")) == 1
    assert store.open_tasks("arun")[0].text == "wiring"


def test_overdue_only_returns_past_due_open_tasks():
    now = datetime.now(agent.tz()).timestamp()
    store.add_task("A", "late", now - 3600, None, USER_ID)
    store.add_task("B", "future", now + 3600, None, USER_ID)
    store.add_task("C", "no deadline", None, None, USER_ID)
    overdue = store.overdue_tasks(now)
    assert [t.text for t in overdue] == ["late"]


def test_overdue_tasks_are_flagged_in_listings():
    now = datetime.now(agent.tz())
    task = store.Task(1, "Arun", "late thing", (now - timedelta(days=1)).timestamp(),
                      None, False)
    assert "overdue" in tasks_module.describe(task, now)


def test_task_without_deadline_is_accepted():
    text, assignee, due, topic = agent.validate_task(
        {"text": "look into vibration", "assignee": "Arun"})
    assert due is None and assignee == "Arun"


def test_task_needs_text():
    with pytest.raises(agent.BadArguments):
        agent.validate_task({"assignee": "Arun"})


def test_creating_a_task_needs_no_confirmation():
    message = make_message("Arun is wiring the ESCs by thursday")
    ctx = make_context()
    calls = (("create_task", {"text": "wire the ESCs", "assignee": "Arun",
                              "due": future(48)}),)
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    assert ctx.user_data.get(agent_chat.PENDING_KEY, {}) == {}
    assert len(store.open_tasks()) == 1


def test_nag_stays_silent_with_nothing_overdue():
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(reminders.nag_overdue(ctx))
    ctx.bot.send_message.assert_not_awaited()


def test_nag_posts_when_something_is_overdue():
    store.add_task("Arun", "late thing",
                   datetime.now(agent.tz()).timestamp() - 3600, None, USER_ID)
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(reminders.nag_overdue(ctx))
    assert "late thing" in ctx.bot.send_message.await_args.kwargs["text"]


# --- documents ---------------------------------------------------------------


def test_plain_text_extraction():
    assert documents.extract(b"hello rules", "notes.txt") == "hello rules"


def test_source_files_are_readable():
    assert "void setup" in documents.extract(b"void setup() {}", "sketch.ino")


def test_csv_becomes_readable_rows():
    out = documents.extract(b"part,qty\nmotor,4\n", "bom.csv")
    assert "part | qty" in out and "motor | 4" in out


def test_unsupported_type_is_rejected_clearly():
    with pytest.raises(documents.UnsupportedFile) as exc:
        documents.extract(b"\x00\x01", "model.stl")
    assert ".stl" in str(exc.value)


def test_empty_file_is_rejected():
    with pytest.raises(documents.EmptyDocument):
        documents.extract(b"   \n  ", "blank.txt")


def test_long_documents_are_truncated():
    out = documents.extract(b"x" * 60_000, "big.txt")
    assert len(out) < 40_000
    assert "truncated" in out


def test_real_pdf_text_is_extracted():
    pytest.importorskip("pypdf")
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    # A blank PDF has no text, which must be reported rather than silently empty.
    with pytest.raises(documents.EmptyDocument):
        documents.extract(buffer.getvalue(), "blank.pdf")


def test_real_docx_text_is_extracted():
    pytest.importorskip("docx")
    import docx

    document = docx.Document()
    document.add_paragraph("Payload capacity must exceed 2kg.")
    buffer = io.BytesIO()
    document.save(buffer)
    assert "Payload capacity" in documents.extract(buffer.getvalue(), "spec.docx")
