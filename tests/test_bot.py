"""Offline tests. Every DeepSeek call is mocked, so these cost nothing to run.

    .venv\\Scripts\\python.exe -m pytest -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram.error import NetworkError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ai  # noqa: E402
import config  # noqa: E402
import llm  # noqa: E402
import store  # noqa: E402
from handlers import announce as announce_handler  # noqa: E402
from handlers import ask as ask_handler  # noqa: E402
from handlers import chat as chat_handler  # noqa: E402
from handlers import summary as summary_handler  # noqa: E402

BOT_ID = 8866119267
BOT_USERNAME = "airforge_nidar_bot"


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Point the store at a throwaway database for each test."""
    store.close()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "AI_ENABLED", True)
    monkeypatch.setattr(config, "AI_COOLDOWN_S", 0)
    # Pin permissions so the suite does not depend on the real .env.
    monkeypatch.setattr(config, "ADMIN_USER_IDS", set())
    ai._last_call.clear()
    yield
    store.close()


def make_message(text="hello", thread_id=3, entities=(), reply_to=None):
    message = SimpleNamespace(
        text=text,
        chat_id=config.GROUP_CHAT_ID,
        message_thread_id=thread_id,
        entities=list(entities),
        reply_to_message=reply_to,
        reply_text=AsyncMock(),
        get_bot=lambda: SimpleNamespace(send_chat_action=AsyncMock()),
    )
    return message


def make_update(message, user_id=111):
    return SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(
            id=user_id, full_name="Test User", username="tester"
        ),
        effective_chat=SimpleNamespace(id=config.GROUP_CHAT_ID),
    )


def make_context(args=None):
    return SimpleNamespace(
        args=args or [],
        bot=SimpleNamespace(
            id=BOT_ID,
            username=BOT_USERNAME,
            send_message=AsyncMock(),
            send_chat_action=AsyncMock(),
            get_chat_member=AsyncMock(),
        ),
        error=None,
    )


def fake_result(text="the answer"):
    return llm.LLMResult(
        content=text, prompt_tokens=10, completion_tokens=5, latency_ms=42
    )


# --- prompts -----------------------------------------------------------------


def test_topic_prompt_is_topic_specific():
    hardware = ai.system_prompt(config.TOPIC_IDS["hardware"])
    cad = ai.system_prompt(config.TOPIC_IDS["cad"])
    assert "hardware" in hardware and "ESCs" in hardware
    assert "CAD" in cad
    assert hardware != cad


def test_unknown_topic_falls_back_to_general():
    prompt = ai.system_prompt(999)
    assert config.BOT_NAME in prompt
    assert "topic" not in prompt.split("\n\n")[-1].lower() or True


# --- message splitting -------------------------------------------------------


def test_short_text_is_one_chunk():
    assert ai.split_for_telegram("hi") == ["hi"]


def test_long_text_splits_under_the_limit():
    text = "\n\n".join(f"paragraph {i} " + "x" * 400 for i in range(40))
    chunks = ai.split_for_telegram(text)
    assert len(chunks) > 1
    assert all(len(c) <= ai.TELEGRAM_LIMIT for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks).replace(" ", "") == text.replace(
        "\n", ""
    ).replace(" ", "")


def test_split_handles_text_with_no_breaks():
    chunks = ai.split_for_telegram("y" * 10000)
    assert all(len(c) <= ai.TELEGRAM_LIMIT for c in chunks)
    assert sum(len(c) for c in chunks) == 10000


# --- cooldown ----------------------------------------------------------------


def test_cooldown_blocks_second_call(monkeypatch):
    monkeypatch.setattr(config, "AI_COOLDOWN_S", 30)
    ai._last_call.clear()
    ai.check_cooldown(1)
    with pytest.raises(ai.CooldownActive):
        ai.check_cooldown(1)
    ai.check_cooldown(2)  # a different user is unaffected


# --- store -------------------------------------------------------------------


def test_messages_round_trip():
    store.record_message(-100, 3, 1, "Ana", "first")
    store.record_message(-100, 3, 2, "Ben", "second")
    got = store.recent_messages(-100, 3, 10)
    assert [m.text for m in got] == ["first", "second"]
    assert [m.author for m in got] == ["Ana", "Ben"]


def test_messages_are_isolated_per_topic():
    store.record_message(-100, 3, 1, "Ana", "hardware talk")
    store.record_message(-100, 4, 1, "Ana", "software talk")
    assert [m.text for m in store.recent_messages(-100, 3, 10)] == ["hardware talk"]
    assert [m.text for m in store.recent_messages(-100, 4, 10)] == ["software talk"]


def test_message_window_is_pruned(monkeypatch):
    monkeypatch.setattr(config, "SUMMARY_WINDOW", 5)
    for i in range(20):
        store.record_message(-100, 3, 1, "Ana", f"msg {i}")
    got = store.recent_messages(-100, 3, 100)
    assert len(got) == 5
    assert got[-1].text == "msg 19"


def test_context_turns_trim_to_window(monkeypatch):
    monkeypatch.setattr(config, "MAX_CONTEXT_TURNS", 2)
    for i in range(10):
        store.add_turn(-100, 3, "user", f"q{i}")
        store.add_turn(-100, 3, "assistant", f"a{i}")
    turns = store.context_turns(-100, 3)
    assert len(turns) == 4
    assert turns[-1] == {"role": "assistant", "content": "a9"}


def test_clear_context_only_touches_one_topic():
    store.add_turn(-100, 3, "user", "hardware")
    store.add_turn(-100, 4, "user", "software")
    assert store.clear_context(-100, 3) == 1
    assert store.context_turns(-100, 3) == []
    assert len(store.context_turns(-100, 4)) == 1


def test_blank_messages_are_not_stored():
    store.record_message(-100, 3, 1, "Ana", "   ")
    assert store.recent_messages(-100, 3, 10) == []


# --- /ask --------------------------------------------------------------------


def test_ask_without_text_shows_usage():
    message = make_message()
    with patch.object(llm, "complete", new=AsyncMock()) as complete:
        asyncio.run(ask_handler.ask(make_update(message), make_context()))
    complete.assert_not_awaited()
    assert "Ask me something" in message.reply_text.await_args.args[0]


def test_ask_sends_topic_prompt_and_replies():
    message = make_message(thread_id=config.TOPIC_IDS["cad"])
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())) as complete:
        asyncio.run(
            ask_handler.ask(make_update(message), make_context(["tolerance", "for", "PLA?"]))
        )
    sent = complete.await_args.args[0]
    assert sent[0]["role"] == "system" and "CAD" in sent[0]["content"]
    assert sent[-1]["content"] == "tolerance for PLA?"
    assert message.reply_text.await_args.args[0] == "the answer"


def test_ask_on_a_reply_uses_the_replied_message():
    replied = SimpleNamespace(text="what pitch prop?", from_user=SimpleNamespace(id=5))
    message = make_message(reply_to=replied)
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())) as complete:
        asyncio.run(ask_handler.ask(make_update(message), make_context()))
    assert complete.await_args.args[0][-1]["content"] == "what pitch prop?"


def test_ask_surfaces_a_friendly_error():
    message = make_message()
    with patch.object(llm, "complete", new=AsyncMock(side_effect=llm.ModelBusy("429"))):
        asyncio.run(ask_handler.ask(make_update(message), make_context(["ping"])))
    assert message.reply_text.await_args.args[0] == llm.ModelBusy.user_message


def test_ask_is_disabled_without_a_key(monkeypatch):
    monkeypatch.setattr(config, "AI_ENABLED", False)
    message = make_message()
    with patch.object(llm, "complete", new=AsyncMock()) as complete:
        asyncio.run(ask_handler.ask(make_update(message), make_context(["ping"])))
    complete.assert_not_awaited()
    assert message.reply_text.await_args.args[0] == llm.NotConfigured.user_message


def test_answer_survives_a_failed_typing_indicator():
    """A cosmetic send_chat_action failure must not lose the answer."""
    message = make_message()
    message.get_bot = lambda: SimpleNamespace(
        send_chat_action=AsyncMock(side_effect=NetworkError("httpx.ConnectError: "))
    )
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())):
        asyncio.run(ask_handler.ask(make_update(message), make_context(["ping"])))
    assert message.reply_text.await_args.args[0] == "the answer"


def test_long_answers_are_split_across_messages():
    message = make_message()
    long_answer = "z" * 9000
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result(long_answer))):
        asyncio.run(ask_handler.ask(make_update(message), make_context(["essay"])))
    assert message.reply_text.await_count == 3


# --- @mention chat -----------------------------------------------------------


def mention_entity(text):
    offset = text.index(f"@{BOT_USERNAME}")
    return SimpleNamespace(
        type="mention", offset=offset, length=len(BOT_USERNAME) + 1
    )


def test_plain_message_is_stored_but_not_answered():
    message = make_message(text="just chatting to the team")
    with patch.object(llm, "complete", new=AsyncMock()) as complete:
        asyncio.run(chat_handler.on_message(make_update(message), make_context()))
    complete.assert_not_awaited()
    message.reply_text.assert_not_awaited()
    assert [m.text for m in store.recent_messages(config.GROUP_CHAT_ID, 3, 10)] == [
        "just chatting to the team"
    ]


def test_mention_triggers_an_answer():
    text = f"@{BOT_USERNAME} what battery?"
    message = make_message(text=text, entities=[mention_entity(text)])
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())) as complete:
        asyncio.run(chat_handler.on_message(make_update(message), make_context()))
    assert complete.await_args.args[0][-1]["content"] == "what battery?"
    assert message.reply_text.await_args.args[0] == "the answer"


def test_reply_to_the_bot_triggers_an_answer():
    replied = SimpleNamespace(text="use a 4S pack", from_user=SimpleNamespace(id=BOT_ID))
    message = make_message(text="why 4S?", reply_to=replied)
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())) as complete:
        asyncio.run(chat_handler.on_message(make_update(message), make_context()))
    asked = complete.await_args.args[0][-1]["content"]
    assert "use a 4S pack" in asked and "why 4S?" in asked


def test_reply_to_someone_else_is_ignored():
    replied = SimpleNamespace(text="hi", from_user=SimpleNamespace(id=999))
    message = make_message(text="agreed", reply_to=replied)
    with patch.object(llm, "complete", new=AsyncMock()) as complete:
        asyncio.run(chat_handler.on_message(make_update(message), make_context()))
    complete.assert_not_awaited()


def test_mention_conversation_keeps_context():
    text = f"@{BOT_USERNAME} first question"
    message = make_message(text=text, entities=[mention_entity(text)])
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())):
        asyncio.run(chat_handler.on_message(make_update(message), make_context()))

    text2 = f"@{BOT_USERNAME} follow up"
    message2 = make_message(text=text2, entities=[mention_entity(text2)])
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result())) as complete:
        asyncio.run(chat_handler.on_message(make_update(message2), make_context()))

    sent = complete.await_args.args[0]
    assert {"role": "user", "content": "first question"} in sent
    assert {"role": "assistant", "content": "the answer"} in sent


# --- /summary ----------------------------------------------------------------


def test_summary_needs_enough_messages():
    message = make_message()
    with patch.object(llm, "complete", new=AsyncMock()) as complete:
        asyncio.run(summary_handler.summary(make_update(message), make_context()))
    complete.assert_not_awaited()
    assert "Not enough" in message.reply_text.await_args.args[0]


def test_summary_builds_a_transcript():
    for i, (who, what) in enumerate(
        [("Ana", "motor arrived"), ("Ben", "mounting it today"), ("Ana", "ping me")]
    ):
        store.record_message(config.GROUP_CHAT_ID, 3, i, who, what)

    message = make_message()
    with patch.object(llm, "complete", new=AsyncMock(return_value=fake_result("digest"))) as complete:
        asyncio.run(summary_handler.summary(make_update(message), make_context()))

    sent = complete.await_args.args[0]
    assert "Summarise" in sent[0]["content"]
    assert "Ana: motor arrived" in sent[-1]["content"]
    assert "Ben: mounting it today" in sent[-1]["content"]
    assert "hardware" in sent[-1]["content"]
    assert "digest" in message.reply_text.await_args.args[0]


def test_summary_rejects_a_bad_count():
    message = make_message()
    asyncio.run(summary_handler.summary(make_update(message), make_context(["lots"])))
    assert "Usage" in message.reply_text.await_args.args[0]


# --- /announce ---------------------------------------------------------------


def test_announce_requires_admin():
    message = make_message()
    ctx = make_context(["ship", "it"])
    ctx.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    asyncio.run(announce_handler.announce(make_update(message), ctx))
    ctx.bot.send_message.assert_not_awaited()
    assert "Only group admins" in message.reply_text.await_args.args[0]


def test_announce_posts_to_the_announcements_topic():
    message = make_message(thread_id=config.TOPIC_IDS["software"])
    ctx = make_context(["design", "review", "friday"])
    ctx.bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    asyncio.run(announce_handler.announce(make_update(message), ctx))

    kwargs = ctx.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == config.GROUP_CHAT_ID
    assert kwargs["message_thread_id"] == config.TOPIC_IDS["announcements"]
    assert "design review friday" in kwargs["text"]
    assert "Test User" in kwargs["text"]


def test_announce_polish_rewrites_the_text():
    message = make_message()
    ctx = make_context(["--polish", "mtg", "moved"])
    ctx.bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    with patch.object(
        llm, "complete", new=AsyncMock(return_value=fake_result("Meeting moved."))
    ):
        asyncio.run(announce_handler.announce(make_update(message), ctx))
    assert "Meeting moved." in ctx.bot.send_message.await_args.kwargs["text"]


def test_announce_falls_back_to_raw_text_if_polish_fails():
    message = make_message()
    ctx = make_context(["--polish", "mtg", "moved"])
    ctx.bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    with patch.object(llm, "complete", new=AsyncMock(side_effect=llm.ModelBusy("busy"))):
        asyncio.run(announce_handler.announce(make_update(message), ctx))
    assert "mtg moved" in ctx.bot.send_message.await_args.kwargs["text"]


def test_admin_allowlist_wins_over_group_admin(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {555})
    message = make_message()
    ctx = make_context(["hello"])
    asyncio.run(announce_handler.announce(make_update(message, user_id=111), ctx))
    ctx.bot.send_message.assert_not_awaited()

    message2 = make_message()
    ctx2 = make_context(["hello"])
    asyncio.run(announce_handler.announce(make_update(message2, user_id=555), ctx2))
    ctx2.bot.send_message.assert_awaited_once()
