"""Look-up-then-act rounds, polls, project memory, deadlines, DM reminders."""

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
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "loop.db")
    monkeypatch.setattr(config, "AI_ENABLED", True)
    monkeypatch.setattr(config, "AI_COOLDOWN_S", 0)
    monkeypatch.setattr(config, "AGENT_AUTOCONFIRM", False)
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {USER_ID})
    monkeypatch.setattr(config, "ADMIN_NOTIFY", False)
    ai._last_call.clear()
    yield
    store.close()


def make_message(text="hi"):
    return SimpleNamespace(
        text=text, chat_id=USER_ID, message_thread_id=None,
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
    return SimpleNamespace(
        args=[], user_data={},
        application=SimpleNamespace(job_queue=MagicMock()),
        bot=SimpleNamespace(id=1, username="airforge_nidar_bot",
                            send_message=AsyncMock(), send_poll=AsyncMock(),
                            send_chat_action=AsyncMock()),
    )


def result(content="", calls=()):
    return llm.LLMResult(
        content=content, prompt_tokens=1, completion_tokens=1, latency_ms=1,
        tool_calls=tuple(
            llm.ToolCall(name=n, arguments=a, id=f"call_{i}")
            for i, (n, a) in enumerate(calls)
        ),
    )


def future(hours=3):
    return (datetime.now(agent.tz()) + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")


def replies(message):
    return [c.args[0] for c in message.reply_text.await_args_list]


# --- the loop ----------------------------------------------------------------


def test_lookup_result_is_fed_back_to_the_model():
    """Round 1 looks up, round 2 sees the answer and can act on it."""
    store.add_fact("The ESCs are BLHeli_32 45A", "esc", USER_ID)
    message = make_message("what ESCs do we use?")
    ctx = make_context()

    rounds = [
        result("", (("recall_facts", {"query": "esc"}),)),
        result("You're on BLHeli_32 45A ESCs."),
    ]
    with patch.object(llm, "complete", new=AsyncMock(side_effect=rounds)) as complete:
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    # The second call must contain the tool result from the first.
    second_call_messages = complete.await_args_list[1].args[0]
    tool_messages = [m for m in second_call_messages if m.get("role") == "tool"]
    assert tool_messages
    assert "BLHeli_32" in tool_messages[0]["content"]
    assert any("BLHeli_32 45A ESCs" in r for r in replies(message))


def test_lookup_then_act_in_one_turn():
    store.add_task("Arun", "ESC wiring", None, None, USER_ID)
    message = make_message("how many tasks does arun have? then tell the team")
    ctx = make_context()

    rounds = [
        result("", (("list_tasks", {"assignee": "Arun"}),)),
        result("", (("post_announcement", {"text": "Arun has 1 open task."},),)),
        result("Done."),
    ]
    with patch.object(llm, "complete", new=AsyncMock(side_effect=rounds)):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 1


def test_the_loop_stops_when_nothing_was_looked_up():
    message = make_message("announce the meeting")
    ctx = make_context()
    with patch.object(
        llm, "complete",
        new=AsyncMock(return_value=result("", (("post_announcement", {"text": "Hi."}),))),
    ) as complete:
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert complete.await_count == 1


def test_the_loop_is_bounded():
    """A model that keeps looking things up must not loop forever."""
    message = make_message("check everything")
    ctx = make_context()
    endless = result("", (("list_tasks", {}),))
    with patch.object(llm, "complete", new=AsyncMock(return_value=endless)) as complete:
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert complete.await_count == agent_chat.MAX_TOOL_ROUNDS


def test_a_repeated_action_is_only_raised_once():
    """A model that re-emits the same call across rounds must not duplicate it."""
    message = make_message("announce it")
    ctx = make_context()
    repeated = result("", (("list_tasks", {}),
                           ("post_announcement", {"text": "The motors arrived."})))
    with patch.object(llm, "complete", new=AsyncMock(return_value=repeated)):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 1


def test_different_actions_are_both_raised():
    message = make_message("two announcements")
    ctx = make_context()
    calls = (("post_announcement", {"text": "First."}),
             ("post_announcement", {"text": "Second."}))
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 2


def test_every_tool_call_gets_a_result_message():
    """The API rejects an assistant turn whose calls are not all answered."""
    message = make_message("list tasks and announce it")
    ctx = make_context()
    rounds = [
        result("", (("list_tasks", {}), ("post_announcement", {"text": "Hi."}))),
        result("Done."),
    ]
    with patch.object(llm, "complete", new=AsyncMock(side_effect=rounds)) as complete:
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    sent = complete.await_args_list[1].args[0]
    assistant = [m for m in sent if m.get("role") == "assistant" and m.get("tool_calls")]
    tool_ids = {m["tool_call_id"] for m in sent if m.get("role") == "tool"}
    assert {c["id"] for c in assistant[0]["tool_calls"]} == tool_ids


# --- polls -------------------------------------------------------------------


def test_poll_is_proposed_not_posted():
    message = make_message("ask the team about carbon fibre arms")
    ctx = make_context()
    calls = (("create_poll", {"question": "Switch to carbon fibre arms?",
                              "options": ["Yes", "No", "Need more data"]}),)
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    ctx.bot.send_poll.assert_not_awaited()
    assert len(ctx.user_data[agent_chat.PENDING_KEY]) == 1
    assert "Switch to carbon fibre arms?" in replies(message)[-1]


def test_confirming_sends_a_native_poll():
    ctx = make_context()
    token = agent_chat._remember(ctx, agent.Proposal(
        "create_poll", {"question": "Carbon fibre?", "options": ["Yes", "No"],
                        "topic": "cad"}))
    query = SimpleNamespace(
        data=f"do:{token}", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(text="preview", chat_id=USER_ID),
    )
    asyncio.run(agent_chat.on_button(
        SimpleNamespace(callback_query=query,
                        effective_user=SimpleNamespace(id=USER_ID)), ctx))

    kwargs = ctx.bot.send_poll.await_args.kwargs
    assert kwargs["question"] == "Carbon fibre?"
    assert kwargs["options"] == ["Yes", "No"]
    assert kwargs["message_thread_id"] == config.TOPIC_IDS["cad"]


def test_poll_needs_two_distinct_options():
    with pytest.raises(agent.BadArguments):
        agent.validate_poll({"question": "Yes?", "options": ["Yes"]})
    with pytest.raises(agent.BadArguments):
        agent.validate_poll({"question": "Yes?", "options": ["Yes", "Yes"]})


def test_poll_options_are_deduplicated_and_trimmed():
    _, options, _, _ = agent.validate_poll(
        {"question": "Pick", "options": ["A", "A", " B ", "x" * 200]})
    assert options[:2] == ["A", "B"]
    assert all(len(o) <= agent.POLL_OPTION_MAX for o in options)


def test_too_many_poll_options_are_rejected():
    with pytest.raises(agent.BadArguments):
        agent.validate_poll({"question": "Pick", "options": [str(i) for i in range(11)]})


# --- project memory ----------------------------------------------------------


def test_remembering_needs_no_confirmation():
    message = make_message("remember the ESCs are BLHeli_32 45A")
    ctx = make_context()
    calls = (("remember_fact", {"text": "The ESCs are BLHeli_32 45A", "tags": "esc"}),)
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    assert ctx.user_data.get(agent_chat.PENDING_KEY, {}) == {}
    assert len(store.search_facts()) == 1


def test_fact_search_matches_text_and_tags():
    store.add_fact("The ESCs are BLHeli_32 45A", "power esc", USER_ID)
    store.add_fact("Frame is 450mm carbon", "frame", USER_ID)
    assert len(store.search_facts("esc")) == 1
    assert len(store.search_facts("power")) == 1        # tag hit
    assert len(store.search_facts("carbon")) == 1
    assert store.search_facts("gearbox") == []


def test_fact_search_requires_all_words():
    store.add_fact("The ESCs are BLHeli_32 45A", "esc", USER_ID)
    assert len(store.search_facts("esc blheli")) == 1
    assert store.search_facts("esc gearbox") == []


def test_empty_query_lists_everything():
    store.add_fact("one", None, USER_ID)
    store.add_fact("two", None, USER_ID)
    assert len(store.search_facts("")) == 2


def test_forgetting_a_fact():
    fact_id = store.add_fact("wrong thing", None, USER_ID)
    assert store.delete_fact(fact_id) is True
    assert store.search_facts() == []
    assert store.delete_fact(fact_id) is False


def test_a_fact_needs_text():
    with pytest.raises(agent.BadArguments):
        agent.validate_fact({"tags": "esc"})


# --- deadlines ---------------------------------------------------------------


def test_deadline_countdown_wording():
    now = datetime(2026, 8, 16, 12, 0, tzinfo=agent.tz())
    assert reminders.time_left(now + timedelta(days=3), now) == "in 3 days"
    assert reminders.time_left(now + timedelta(hours=4), now) == "in 4 hours"
    assert reminders.time_left(now + timedelta(minutes=30), now) == "in 30 min"
    assert reminders.time_left(now - timedelta(days=2), now) == "overdue by 2 days"


def test_deadlines_are_listed_soonest_first():
    now = datetime.now(agent.tz()).timestamp()
    store.add_deadline("final submission", now + 86400 * 30, USER_ID)
    store.add_deadline("design review", now + 86400 * 2, USER_ID)
    names = [d.name for d in store.upcoming_deadlines()]
    assert names == ["design review", "final submission"]


def test_overdue_deadline_is_flagged():
    now = datetime.now(agent.tz())
    deadline = store.Deadline(1, "late thing", (now - timedelta(days=1)).timestamp())
    assert "⚠️" in reminders.describe_deadline(deadline, now)


def test_a_deadline_needs_a_name():
    with pytest.raises(agent.BadArguments):
        agent.validate_deadline({"when": "2026-09-30 23:59"})


# --- personal reminders ------------------------------------------------------


def test_a_dm_reminder_skips_confirmation():
    assert not agent.Proposal("schedule_reminder", {"target": "dm"}).needs_confirmation
    assert agent.Proposal("schedule_reminder", {"target": "group"}).needs_confirmation
    assert agent.Proposal("schedule_reminder", {}).needs_confirmation


def test_dm_reminder_is_scheduled_immediately():
    message = make_message("remind me to charge the batteries at 8pm")
    ctx = make_context()
    calls = (("schedule_reminder", {"text": "Charge the batteries.",
                                    "when": future(4), "target": "dm"}),)
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    assert ctx.user_data.get(agent_chat.PENDING_KEY, {}) == {}
    pending = store.pending_reminders()
    assert len(pending) == 1 and pending[0].target == "dm"


def test_a_dm_reminder_fires_to_the_owner_not_the_group():
    due = datetime.now(agent.tz()) + timedelta(seconds=1)
    reminder_id = store.add_reminder(None, "charge batteries", due.timestamp(),
                                     USER_ID, "once", "dm")
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=SimpleNamespace(job_queue=MagicMock()),
    )
    asyncio.run(reminders.fire(ctx))

    kwargs = ctx.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == USER_ID
    assert kwargs["chat_id"] != config.GROUP_CHAT_ID


def test_a_group_reminder_still_goes_to_the_topic():
    due = datetime.now(agent.tz()) + timedelta(seconds=1)
    reminder_id = store.add_reminder("hardware", "check props", due.timestamp(),
                                     USER_ID, "once", "group")
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=SimpleNamespace(job_queue=MagicMock()),
    )
    asyncio.run(reminders.fire(ctx))
    assert ctx.bot.send_message.await_args.kwargs["chat_id"] == config.GROUP_CHAT_ID


def test_a_long_stale_reminder_is_dropped_not_delivered_late(monkeypatch):
    """Three stale standups must not all fire at boot."""
    monkeypatch.setattr(config, "STALE_REMINDER_HOURS", 6)
    long_ago = (datetime.now(agent.tz()) - timedelta(hours=30)).timestamp()
    for _ in range(3):
        store.add_reminder("announcements", "Standup is at 9am today.",
                           long_ago, USER_ID, "once", "group")

    application = SimpleNamespace(job_queue=MagicMock())
    reminders.restore(application)

    application.job_queue.run_once.assert_not_called()
    assert store.pending_reminders() == []


def test_a_recently_missed_reminder_still_fires(monkeypatch):
    monkeypatch.setattr(config, "STALE_REMINDER_HOURS", 6)
    recent = (datetime.now(agent.tz()) - timedelta(minutes=20)).timestamp()
    store.add_reminder("cad", "review starting", recent, USER_ID, "once", "group")

    application = SimpleNamespace(job_queue=MagicMock())
    reminders.restore(application)
    application.job_queue.run_once.assert_called_once()


def test_a_stale_repeat_resumes_rather_than_being_dropped(monkeypatch):
    monkeypatch.setattr(config, "STALE_REMINDER_HOURS", 6)
    long_ago = (datetime.now(agent.tz()) - timedelta(days=5)).timestamp()
    store.add_reminder("announcements", "standup", long_ago, USER_ID, "weekdays", "group")

    application = SimpleNamespace(job_queue=MagicMock())
    reminders.restore(application)

    application.job_queue.run_once.assert_called_once()
    assert len(store.pending_reminders()) == 1


def test_an_orphaned_dm_reminder_does_not_spam_the_group():
    """No owner recorded must not fall back to broadcasting."""
    due = datetime.now(agent.tz()) + timedelta(seconds=1)
    reminder_id = store.add_reminder(None, "x", due.timestamp(), None, "once", "dm")
    ctx = SimpleNamespace(
        job=SimpleNamespace(data={"reminder_id": reminder_id}),
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=SimpleNamespace(job_queue=MagicMock()),
    )
    asyncio.run(reminders.fire(ctx))
    ctx.bot.send_message.assert_not_awaited()
    assert store.pending_reminders() == []
