"""Agent tests â€” tool routing, confirmation gating, reminders. All calls mocked."""

from __future__ import annotations

import asyncio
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
import llm  # noqa: E402
import reminders  # noqa: E402
import store  # noqa: E402
from handlers import agent_chat  # noqa: E402

USER_ID = 1234567890


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    store.close()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "agent.db")
    monkeypatch.setattr(config, "AI_ENABLED", True)
    monkeypatch.setattr(config, "AI_COOLDOWN_S", 0)
    monkeypatch.setattr(config, "AGENT_AUTOCONFIRM", False)
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {USER_ID})
    ai._last_call.clear()
    yield
    store.close()


def make_message(text="hi"):
    return SimpleNamespace(
        text=text,
        chat_id=USER_ID,
        message_thread_id=None,
        reply_text=AsyncMock(),
        get_bot=lambda: SimpleNamespace(send_chat_action=AsyncMock()),
    )


def make_update(message):
    return SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(id=USER_ID, full_name="Rizwan", username="riz"),
        effective_chat=SimpleNamespace(id=USER_ID),
    )


def make_context():
    job_queue = MagicMock()
    application = SimpleNamespace(job_queue=job_queue)
    return SimpleNamespace(
        args=[],
        user_data={},
        application=application,
        bot=SimpleNamespace(
            id=1, username="airforge_nidar_bot",
            send_message=AsyncMock(), send_chat_action=AsyncMock(),
        ),
    )


def result(content="", tool=None, arguments=None):
    calls = ()
    if tool:
        calls = (llm.ToolCall(name=tool, arguments=arguments or {}),)
    return llm.LLMResult(
        content=content, prompt_tokens=1, completion_tokens=1, latency_ms=1,
        tool_calls=calls,
    )


def future(hours=3):
    return (datetime.now(agent.tz()) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


# --- time parsing ------------------------------------------------------------


def test_parse_when_accepts_the_documented_format():
    parsed = agent.parse_when("2026-09-01 16:30")
    assert (parsed.year, parsed.month, parsed.day, parsed.hour) == (2026, 9, 1, 16)
    assert parsed.tzinfo is not None


def test_parse_when_rejects_prose():
    with pytest.raises(agent.BadArguments):
        agent.parse_when("tomorrow afternoon")


def test_reminder_in_the_past_is_rejected():
    past = (datetime.now(agent.tz()) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    with pytest.raises(agent.BadArguments):
        agent.validate_reminder({"text": "standup", "when": past})


def test_unknown_topic_falls_back_to_announcements():
    text, topic = agent.validate_announcement({"text": "hi", "topic": "nonsense"})
    assert topic == "announcements"


def test_empty_announcement_is_rejected():
    with pytest.raises(agent.BadArguments):
        agent.validate_announcement({"text": "   "})


# --- routing -----------------------------------------------------------------


def test_plain_question_gets_a_plain_answer():
    message = make_message("what's a good 4S pack?")
    ctx = make_context()
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("Use 5000mAh."))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert message.reply_text.await_args.args[0] == "Use 5000mAh."
    ctx.bot.send_message.assert_not_awaited()


def test_announcement_is_proposed_not_posted():
    message = make_message("design review moved to friday 4pm")
    ctx = make_context()
    with patch.object(
        llm, "complete",
        new=AsyncMock(return_value=result(tool="post_announcement",
                                          arguments={"text": "Design review: Friday 4pm.",
                                                     "topic": "announcements"})),
    ):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    # Nothing reached the group.
    ctx.bot.send_message.assert_not_awaited()
    kwargs = message.reply_text.await_args.kwargs
    assert kwargs["reply_markup"] is not None
    assert "Design review: Friday 4pm." in message.reply_text.await_args.args[0]
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 1


def test_confirming_posts_to_the_group():
    ctx = make_context()
    proposal = agent.Proposal("post_announcement",
                              {"text": "Parts arrived.", "topic": "hardware"})
    token = agent_chat._remember(ctx, proposal)

    query = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    update = SimpleNamespace(callback_query=query,
                             effective_user=SimpleNamespace(id=USER_ID))
    asyncio.run(agent_chat.on_button(update, ctx))

    kwargs = ctx.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == config.GROUP_CHAT_ID
    assert kwargs["message_thread_id"] == config.TOPIC_IDS["hardware"]
    assert "Parts arrived." in kwargs["text"]


def test_confirming_records_the_outcome_in_history():
    """Without this the model re-proposes when the user says 'done'."""
    ctx = make_context()
    token = agent_chat._remember(
        ctx, agent.Proposal("schedule_reminder",
                            {"text": "standup", "when": future(20), "topic": "announcements"})
    )
    query = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    asyncio.run(agent_chat.on_button(
        SimpleNamespace(callback_query=query,
                        effective_user=SimpleNamespace(id=USER_ID)), ctx))

    history = store.context_turns(USER_ID, None)
    assert any("Reminder" in turn["content"] for turn in history)


def test_history_is_sent_to_the_model():
    store.add_turn(USER_ID, None, "user", "remind everyone about standup 9am")
    store.add_turn(USER_ID, None, "assistant", "Reminder #1 set for Mon 17 Aug 09:00.")

    message = make_message("done")
    ctx = make_context()
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("Got it."))) as complete:
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    sent = complete.await_args.args[0]
    assert any("Reminder #1 set" in m["content"] for m in sent)


def test_send_retries_before_giving_up():
    ctx = make_context()
    from telegram.error import NetworkError as NE

    ctx.bot.send_message = AsyncMock(side_effect=[NE("drop"), NE("drop"), "sent"])
    with patch("asyncio.sleep", new=AsyncMock()):
        asyncio.run(agent_chat._send_to_group(ctx, "announcements", "hello"))
    assert ctx.bot.send_message.await_count == 3


def test_a_dropped_send_keeps_the_proposal_for_retry():
    """The approved announcement must not evaporate when the link drops."""
    from telegram.error import NetworkError as NE

    ctx = make_context()
    ctx.bot.send_message = AsyncMock(side_effect=NE("connection dropped"))
    token = agent_chat._remember(
        ctx, agent.Proposal("post_announcement", {"text": "Meeting 4pm.", "topic": "announcements"})
    )
    query = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    with patch("asyncio.sleep", new=AsyncMock()):
        asyncio.run(agent_chat.on_button(
            SimpleNamespace(callback_query=query,
                            effective_user=SimpleNamespace(id=USER_ID)), ctx))

    # Still pending, and the keyboard is still attached so ✅ works again.
    assert token in ctx.user_data[agent_chat.PENDING_KEY]
    assert query.edit_message_text.await_args.kwargs["reply_markup"] is not None
    assert "Nothing was sent" in query.edit_message_text.await_args.args[0]


def test_a_failed_edit_does_not_crash_the_handler():
    from telegram.error import NetworkError as NE

    ctx = make_context()
    token = agent_chat._remember(ctx, agent.Proposal("post_announcement", {"text": "hi"}))
    query = SimpleNamespace(
        data=f"no:{token}", answer=AsyncMock(side_effect=NE("drop")),
        edit_message_text=AsyncMock(side_effect=NE("drop")),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    # Must not raise.
    asyncio.run(agent_chat.on_button(
        SimpleNamespace(callback_query=query,
                        effective_user=SimpleNamespace(id=USER_ID)), ctx))


def test_cancelling_posts_nothing():
    ctx = make_context()
    token = agent_chat._remember(ctx, agent.Proposal("post_announcement", {"text": "x"}))
    query = SimpleNamespace(
        data=f"no:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    update = SimpleNamespace(callback_query=query,
                             effective_user=SimpleNamespace(id=USER_ID))
    asyncio.run(agent_chat.on_button(update, ctx))

    ctx.bot.send_message.assert_not_awaited()
    assert "Cancelled" in query.edit_message_text.await_args.args[0]


def test_a_stale_token_does_nothing():
    ctx = make_context()
    query = SimpleNamespace(
        data="do:deadbeef", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    update = SimpleNamespace(callback_query=query,
                             effective_user=SimpleNamespace(id=USER_ID))
    asyncio.run(agent_chat.on_button(update, ctx))
    ctx.bot.send_message.assert_not_awaited()
    assert "expired" in query.edit_message_text.await_args.args[0]


def test_each_proposal_gets_its_own_token():
    ctx = make_context()
    first = agent_chat._remember(ctx, agent.Proposal("post_announcement", {"text": "a"}))
    second = agent_chat._remember(ctx, agent.Proposal("post_announcement", {"text": "b"}))
    assert first != second
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 2


def test_edit_replaces_the_wording_without_calling_the_model():
    ctx = make_context()
    proposal = agent.Proposal("post_announcement",
                              {"text": "Motors arrived. Let's get assembling!",
                               "topic": "announcements"})
    token = agent_chat._remember(ctx, proposal)

    query = SimpleNamespace(
        data=f"ed:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    update = SimpleNamespace(callback_query=query,
                             effective_user=SimpleNamespace(id=USER_ID))
    asyncio.run(agent_chat.on_button(update, ctx))
    assert ctx.user_data[agent_chat.AWAITING_EDIT_KEY] == token

    # The next message becomes the text verbatim â€” no model call at all.
    message = make_message("The motors arrived today.")
    with patch.object(llm, "complete", new=AsyncMock()) as complete:
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    complete.assert_not_awaited()

    assert proposal.arguments["text"] == "The motors arrived today."
    assert "The motors arrived today." in message.reply_text.await_args.args[0]
    assert message.reply_text.await_args.kwargs["reply_markup"] is not None


def test_edited_proposal_can_then_be_confirmed():
    ctx = make_context()
    token = agent_chat._remember(
        ctx, agent.Proposal("post_announcement", {"text": "draft", "topic": "docs"})
    )
    query = SimpleNamespace(
        data=f"ed:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    update = SimpleNamespace(callback_query=query,
                             effective_user=SimpleNamespace(id=USER_ID))
    asyncio.run(agent_chat.on_button(update, ctx))

    message = make_message("Final wording.")
    asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    confirm = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    asyncio.run(agent_chat.on_button(
        SimpleNamespace(callback_query=confirm,
                        effective_user=SimpleNamespace(id=USER_ID)), ctx))

    assert "Final wording." in ctx.bot.send_message.await_args.kwargs["text"]


def test_autoconfirm_posts_without_asking(monkeypatch):
    monkeypatch.setattr(config, "AGENT_AUTOCONFIRM", True)
    message = make_message("parts arrived")
    ctx = make_context()
    with patch.object(
        llm, "complete",
        new=AsyncMock(return_value=result(tool="post_announcement",
                                          arguments={"text": "Parts arrived."})),
    ):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    ctx.bot.send_message.assert_awaited_once()


# --- reminders ---------------------------------------------------------------


def test_reminder_is_stored_and_scheduled_on_confirm():
    ctx = make_context()
    when = future(3)
    token = agent_chat._remember(
        ctx, agent.Proposal("schedule_reminder",
                            {"text": "CAD deadline", "when": when, "topic": "cad"})
    )
    query = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    update = SimpleNamespace(callback_query=query,
                             effective_user=SimpleNamespace(id=USER_ID))
    asyncio.run(agent_chat.on_button(update, ctx))

    pending = store.pending_reminders()
    assert len(pending) == 1
    assert pending[0].text == "CAD deadline"
    assert pending[0].topic == "cad"
    ctx.application.job_queue.run_once.assert_called_once()


def test_missing_time_asks_instead_of_guessing():
    message = make_message("remind everyone about the deadline")
    ctx = make_context()
    with patch.object(
        llm, "complete",
        new=AsyncMock(return_value=result(tool="schedule_reminder",
                                          arguments={"text": "deadline"})),
    ):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    reply = message.reply_text.await_args.args[0]
    assert "couldn't act on that" in reply
    assert ctx.user_data.get(agent_chat.PENDING_KEY, {}) == {}


def test_list_reminders_runs_without_confirmation():
    store.add_reminder("cad", "deadline", datetime.now().timestamp() + 3600, USER_ID)
    message = make_message("what's scheduled?")
    ctx = make_context()
    with patch.object(llm, "complete",
                      new=AsyncMock(return_value=result(tool="list_reminders"))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert "deadline" in message.reply_text.await_args.args[0]


def test_cancel_reminder_removes_it():
    reminder_id = store.add_reminder(
        "cad", "deadline", datetime.now().timestamp() + 3600, USER_ID
    )
    message = make_message(f"cancel reminder {reminder_id}")
    ctx = make_context()
    ctx.application.job_queue.get_jobs_by_name.return_value = []
    with patch.object(
        llm, "complete",
        new=AsyncMock(return_value=result(tool="cancel_reminder",
                                          arguments={"reminder_id": reminder_id})),
    ):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert store.pending_reminders() == []


def test_firing_marks_the_reminder_done():
    reminder_id = store.add_reminder(
        "hardware", "check batteries", datetime.now().timestamp() + 60, USER_ID
    )
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    asyncio.run(reminders.fire(ctx))

    kwargs = ctx.bot.send_message.await_args.kwargs
    assert kwargs["message_thread_id"] == config.TOPIC_IDS["hardware"]
    assert "check batteries" in kwargs["text"]
    assert store.pending_reminders() == []


def test_a_failed_delivery_stays_pending():
    from telegram.error import NetworkError

    reminder_id = store.add_reminder(
        "cad", "review", datetime.now().timestamp() + 60, USER_ID
    )
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=NetworkError("down"))),
    )
    asyncio.run(reminders.fire(ctx))
    # Still pending, so the next restart retries it.
    assert len(store.pending_reminders()) == 1


def test_restore_reschedules_everything_pending():
    for i in range(3):
        store.add_reminder("cad", f"r{i}", datetime.now().timestamp() + 3600, USER_ID)
    application = SimpleNamespace(job_queue=MagicMock())
    assert reminders.restore(application) == 3
    assert application.job_queue.run_once.call_count == 3


def test_recently_overdue_reminders_are_caught_up_not_dropped():
    """Missed by minutes, not hours — still worth delivering just after boot."""
    store.add_reminder("cad", "missed", datetime.now().timestamp() - 600, USER_ID)
    application = SimpleNamespace(job_queue=MagicMock())
    reminders.restore(application)
    scheduled_for = application.job_queue.run_once.call_args.kwargs["when"]
    assert scheduled_for > datetime.now(agent.tz())


def test_tools_expose_only_known_topics():
    for tool in agent.TOOLS:
        topic = tool["function"]["parameters"]["properties"].get("topic")
        if topic:
            assert set(topic["enum"]) == set(config.TOPIC_IDS)

