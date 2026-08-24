"""Admin notifications about other people's use of the bot."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.error import Forbidden

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ai  # noqa: E402
import config  # noqa: E402
import llm  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
from handlers import agent_chat  # noqa: E402

ADMIN_ID = 1234567890
OUTSIDER_ID = 111


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    store.close()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "notify.db")
    monkeypatch.setattr(config, "AI_ENABLED", True)
    monkeypatch.setattr(config, "AI_COOLDOWN_S", 0)
    monkeypatch.setattr(config, "AGENT_AUTOCONFIRM", False)
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {ADMIN_ID})
    monkeypatch.setattr(config, "ADMIN_NOTIFY", True)
    ai._last_call.clear()
    yield
    store.close()


def make_message(text="hi", chat_id=OUTSIDER_ID):
    return SimpleNamespace(
        text=text, chat_id=chat_id, message_thread_id=None,
        reply_text=AsyncMock(),
        get_bot=lambda: SimpleNamespace(send_chat_action=AsyncMock()),
    )


def make_update(message, user_id=OUTSIDER_ID, name="Arun"):
    return SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(id=user_id, full_name=name, username="arun_k"),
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


def admin_notices(ctx):
    return [
        c.kwargs["text"]
        for c in ctx.bot.send_message.await_args_list
        if c.kwargs.get("chat_id") == ADMIN_ID
    ]


# --- formatting --------------------------------------------------------------


def test_user_description_includes_handle_and_id():
    user = SimpleNamespace(id=111, full_name="Arun K", username="arun_k")
    described = notify.describe_user(user)
    assert "Arun K" in described and "@arun_k" in described and "111" in described


def test_user_without_a_username_still_describes():
    user = SimpleNamespace(id=111, full_name="Arun K", username=None)
    assert "@" not in notify.describe_user(user)


def test_long_messages_are_excerpted():
    out = notify.excerpt("x" * 900)
    assert len(out) < 900 and out.endswith("…")


def test_short_messages_are_untouched():
    assert notify.excerpt("hello") == "hello"


# --- delivery ----------------------------------------------------------------


def test_notice_goes_to_every_admin(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {1, 2})
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(notify.to_admins(bot, "hello"))
    assert {c.kwargs["chat_id"] for c in bot.send_message.await_args_list} == {1, 2}


def test_the_actor_is_not_notified_about_themselves(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {1, 2})
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(notify.to_admins(bot, "hello", exclude=1))
    assert {c.kwargs["chat_id"] for c in bot.send_message.await_args_list} == {2}


def test_disabled_notifications_send_nothing(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_NOTIFY", False)
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(notify.to_admins(bot, "hello"))
    bot.send_message.assert_not_awaited()


def test_a_failed_notification_is_swallowed():
    """An admin who never started a chat must not break someone else's turn."""
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("blocked")))
    asyncio.run(notify.to_admins(bot, "hello"))  # must not raise


# --- integration -------------------------------------------------------------


def test_someone_elses_question_is_reported():
    message = make_message("what battery do we use?")
    ctx = make_context()
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("A 4S pack."))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    notices = admin_notices(ctx)
    assert len(notices) == 1
    assert "Arun" in notices[0]
    assert "what battery do we use?" in notices[0]
    assert "A 4S pack." in notices[0]


def test_my_own_messages_are_not_reported_back_to_me():
    message = make_message("what battery?", chat_id=ADMIN_ID)
    ctx = make_context()
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("A 4S pack."))):
        asyncio.run(agent_chat.on_private_message(
            make_update(message, user_id=ADMIN_ID, name="Rizwan"), ctx))
    assert admin_notices(ctx) == []


def test_a_blocked_group_post_is_reported_with_its_text():
    message = make_message("announce the meeting")
    ctx = make_context()
    calls = (("post_announcement", {"text": "Meeting moved to 6pm."}),)
    with patch.object(llm, "complete", new=AsyncMock(return_value=result("", calls))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    notices = admin_notices(ctx)
    assert any("Blocked group post" in n for n in notices)
    assert any("Meeting moved to 6pm." in n for n in notices)
    # And nothing reached the group.
    assert not [
        c for c in ctx.bot.send_message.await_args_list
        if c.kwargs.get("chat_id") == config.GROUP_CHAT_ID
    ]


def test_the_notice_lists_what_the_bot_did():
    message = make_message("what tasks are open?")
    ctx = make_context()
    store.add_task("Arun", "wiring", None, None, ADMIN_ID)
    with patch.object(llm, "complete",
                      new=AsyncMock(return_value=result("", (("list_tasks", {}),)))):
        asyncio.run(agent_chat.on_private_message(make_update(message), ctx))

    notices = admin_notices(ctx)
    assert any("list_tasks" in n for n in notices)
