"""Private-chat assistant: casual message in, decision out.

Group behaviour is unchanged — this only handles DMs to the bot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import agent
import ai
import config
import llm
import notify
import reminders
import store
import tasks as tasks_module

logger = logging.getLogger(__name__)

PENDING_KEY = "pending_proposals"
AWAITING_EDIT_KEY = "awaiting_edit"
# How many look-up-then-act rounds one message may take before we stop.
MAX_TOOL_ROUNDS = 3


def _keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Send it", callback_data=f"do:{token}"),
                InlineKeyboardButton("✏️ Edit", callback_data=f"ed:{token}"),
                InlineKeyboardButton("✖️ Cancel", callback_data=f"no:{token}"),
            ]
        ]
    )


def _may_post(user_id: int) -> bool:
    """Who can cause a message to reach the team group."""
    # Empty allowlist keeps the old behaviour: anyone the bot talks to.
    return not config.ADMIN_USER_IDS or user_id in config.ADMIN_USER_IDS


def _remember(context: ContextTypes.DEFAULT_TYPE, proposal: agent.Proposal) -> str:
    token = uuid.uuid4().hex[:12]
    context.user_data.setdefault(PENDING_KEY, {})[token] = proposal
    return token


def _preview(proposal: agent.Proposal) -> str:
    """What the user sees before approving."""
    if proposal.action == "post_announcement":
        text, topic = agent.validate_announcement(proposal.arguments)
        return f"📢 Post to *{topic}*:\n\n{text}"

    if proposal.action == "create_poll":
        question, options, topic, multiple = agent.validate_poll(proposal.arguments)
        listed = "\n".join(f"  • {o}" for o in options)
        note = "\n_(multiple answers allowed)_" if multiple else ""
        return f"📊 Poll in *{topic}*:\n\n*{question}*\n{listed}{note}"

    text, due, topic, repeat, _target = agent.validate_reminder(proposal.arguments)
    when = due.strftime("%A %d %b, %H:%M")
    label = reminders.REPEAT_LABELS.get(repeat, "")
    return f"⏰ Remind *{topic}* on *{when}*{label}:\n\n{text}"


SEND_ATTEMPTS = 3


async def _send_to_group(context: ContextTypes.DEFAULT_TYPE, topic: str, text: str):
    """Post to the group, retrying transient network failures.

    A dropped connection is common on a weak link, and losing an approved
    announcement to one is worse than waiting a couple of seconds.
    """
    last: NetworkError | None = None
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            return await context.bot.send_message(
                chat_id=config.GROUP_CHAT_ID,
                message_thread_id=config.TOPIC_IDS[topic],
                text=text,
                parse_mode="Markdown",
            )
        except NetworkError as exc:
            last = exc
            logger.warning("Send attempt %d/%d failed: %s", attempt, SEND_ATTEMPTS, exc)
            if attempt < SEND_ATTEMPTS:
                await asyncio.sleep(2**attempt)
    raise last  # type: ignore[misc]


async def _execute(
    proposal: agent.Proposal,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int | None,
) -> str:
    """Carry out an approved proposal. Returns what to tell the user."""
    if proposal.action == "post_announcement":
        text, topic = agent.validate_announcement(proposal.arguments)
        await _send_to_group(context, topic, f"📢 *Announcement*\n\n{text}")
        logger.info("Agent posted an announcement to %s for user %s", topic, user_id)
        return f"✅ Posted to *{topic}*."

    if proposal.action == "schedule_reminder":
        text, due, topic, repeat, target = agent.validate_reminder(proposal.arguments)
        reminder_id = store.add_reminder(
            topic, text, due.timestamp(), user_id, repeat, target
        )
        stored = store.get_reminder(reminder_id)
        reminders.schedule(context.application, stored)
        label = reminders.REPEAT_LABELS.get(repeat, "")
        where = "you privately" if target == "dm" else f"*{topic}*"
        return (
            f"✅ Reminder `#{reminder_id}` set for "
            f"*{due:%a %d %b %H:%M}*{label} — {where}."
        )

    if proposal.action == "create_poll":
        question, options, topic, multiple = agent.validate_poll(proposal.arguments)
        await _send_poll(context, topic, question, options, multiple)
        logger.info("Agent posted a poll to %s for user %s", topic, user_id)
        return f"✅ Poll posted to *{topic}*."

    raise agent.BadArguments(f"unknown action {proposal.action}")


async def _send_poll(
    context: ContextTypes.DEFAULT_TYPE,
    topic: str,
    question: str,
    options: list[str],
    multiple: bool,
):
    """Post a native Telegram poll, retrying transient network failures."""
    last: NetworkError | None = None
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            return await context.bot.send_poll(
                chat_id=config.GROUP_CHAT_ID,
                message_thread_id=config.TOPIC_IDS[topic],
                question=question,
                options=options,
                is_anonymous=True,
                allows_multiple_answers=multiple,
            )
        except NetworkError as exc:
            last = exc
            logger.warning("Poll attempt %d/%d failed: %s", attempt, SEND_ATTEMPTS, exc)
            if attempt < SEND_ATTEMPTS:
                await asyncio.sleep(2**attempt)
    raise last  # type: ignore[misc]


async def _run_readonly(
    proposal: agent.Proposal, context: ContextTypes.DEFAULT_TYPE, user=None
) -> str:
    """Actions with no outward effect run without asking."""
    if proposal.action == "schedule_reminder":
        # Only reachable for target='dm', which nobody but the asker sees.
        return await _execute(proposal, context, getattr(user, "id", None))

    if proposal.action == "remember_fact":
        text, tags = agent.validate_fact(proposal.arguments)
        fact_id = store.add_fact(text, tags, getattr(user, "id", None))
        return f"🧠 Noted as fact `#{fact_id}`."

    if proposal.action == "recall_facts":
        query = (proposal.arguments.get("query") or "").strip()
        facts = store.search_facts(query)
        if not facts:
            return (
                f"Nothing remembered matching '{query}'."
                if query
                else "No facts remembered yet."
            )
        lines = "\n".join(f"`#{f.id}`  {f.text}" for f in facts)
        return f"🧠 *Remembered*\n\n{lines}"

    if proposal.action == "forget_fact":
        fact_id = proposal.arguments.get("fact_id")
        if not isinstance(fact_id, int):
            return "Which fact? Give me its number."
        if store.delete_fact(fact_id):
            return f"🗑️ Forgot fact `#{fact_id}`."
        return f"No fact `#{fact_id}`."

    if proposal.action == "add_deadline":
        name, due = agent.validate_deadline(proposal.arguments)
        deadline_id = store.add_deadline(name, due.timestamp(), getattr(user, "id", None))
        return (
            f"📅 Deadline `#{deadline_id}` — *{name}* on {due:%a %d %b %H:%M} "
            f"({reminders.time_left(due)})."
        )

    if proposal.action == "list_deadlines":
        items = store.upcoming_deadlines()
        if not items:
            return "No deadlines tracked."
        lines = "\n".join(reminders.describe_deadline(d) for d in items)
        return f"📅 *Deadlines*\n\n{lines}"

    if proposal.action == "list_reminders":
        pending = store.pending_reminders()
        if not pending:
            return "No reminders scheduled."
        lines = "\n".join(reminders.describe(r) for r in pending)
        return f"⏰ *Scheduled reminders*\n\n{lines}"

    if proposal.action == "cancel_reminder":
        reminder_id = proposal.arguments.get("reminder_id")
        if not isinstance(reminder_id, int):
            return "Which reminder? Give me its number, e.g. `cancel reminder 3`."
        if reminders.cancel(context.application, reminder_id):
            return f"🗑️ Cancelled reminder `#{reminder_id}`."
        return f"No pending reminder `#{reminder_id}`."

    if proposal.action == "create_task":
        text, assignee, due, topic = agent.validate_task(proposal.arguments)
        if assignee and assignee.lower() == "me":
            assignee = "me"
        task_id = store.add_task(
            assignee, text, due.timestamp() if due else None, topic, None
        )
        who = f" for *{assignee}*" if assignee else ""
        when = f", due *{due:%a %d %b %H:%M}*" if due else ""
        return f"📋 Task `#{task_id}` noted{who}{when}."

    if proposal.action == "list_tasks":
        assignee = proposal.arguments.get("assignee")
        tasks = store.open_tasks(assignee)
        if not tasks:
            return f"No open tasks{f' for {assignee}' if assignee else ''}."
        lines = "\n".join(tasks_module.describe(t) for t in tasks)
        heading = f"open tasks{f' — {assignee}' if assignee else ''}"
        return f"📋 *{heading.capitalize()}*\n\n{lines}"

    if proposal.action == "complete_task":
        task_id = proposal.arguments.get("task_id")
        if not isinstance(task_id, int):
            return "Which task? Give me its number, e.g. `task 3 is done`."
        if store.complete_task(task_id):
            return f"✅ Task `#{task_id}` marked done."
        return f"No open task `#{task_id}`."

    raise agent.BadArguments(f"unknown action {proposal.action}")


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not message.text or not user:
        return

    # An edit in progress consumes this message as replacement wording — no
    # model call, so what you type is exactly what gets posted.
    token = context.user_data.get(AWAITING_EDIT_KEY)
    if token:
        context.user_data.pop(AWAITING_EDIT_KEY, None)
        proposal = context.user_data.get(PENDING_KEY, {}).get(token)
        if proposal is None:
            await message.reply_text("⌛ That request expired — send it again.")
            return
        proposal.arguments["text"] = message.text.strip()
        try:
            preview = _preview(proposal)
        except agent.BadArguments as exc:
            await message.reply_text(f"⚠️ {exc}. Try again?")
            return
        await message.reply_text(
            preview, parse_mode="Markdown", reply_markup=_keyboard(token)
        )
        return

    if not config.AI_ENABLED:
        await message.reply_text(llm.NotConfigured.user_message)
        return

    try:
        ai.check_cooldown(user.id)
    except ai.CooldownActive as exc:
        await message.reply_text(f"⏳ Slow down — try again in {exc.wait_s:.0f}s.")
        return

    try:
        await context.bot.send_chat_action(
            chat_id=message.chat_id, action=ChatAction.TYPING
        )
    except TelegramError as exc:
        logger.debug("Could not send the typing action: %s", exc)

    # DM context is stored under the private chat id, separate from group topics.
    history = store.context_turns(message.chat_id, None)
    messages = [{"role": "system", "content": agent.system_prompt()}]
    messages.extend(history)
    messages.append({"role": "user", "content": message.text})

    store.add_turn(message.chat_id, None, "user", message.text)

    outcomes: list[str] = []
    said: list[str] = []
    handled: set[tuple[str, str]] = set()

    # Look-up tools return their result to the model so it can act on what it
    # found in the same turn ("how many tasks does Arun have? remind him").
    for round_number in range(1, MAX_TOOL_ROUNDS + 1):
        try:
            result = await llm.complete(messages, tools=agent.TOOLS, temperature=0.3)
        except llm.LLMError as exc:
            logger.error("Agent turn failed: %s", exc)
            await message.reply_text(exc.user_message)
            return

        if result.content:
            said.append(result.content)
            store.add_turn(message.chat_id, None, "assistant", result.content)
            await ai.reply_long(message, result.content)

        if not result.tool_calls:
            break

        lookups = [c for c in result.tool_calls if c.name in agent.LOOKUP_TOOLS]
        actions = [c for c in result.tool_calls if c.name not in agent.LOOKUP_TOOLS]

        # Every call in the assistant turn needs a matching result, so the
        # actions get a placeholder explaining they are pending.
        messages.append(llm.assistant_message(result.content, result.tool_calls))

        for call in lookups:
            proposal = agent.Proposal(action=call.name, arguments=call.arguments)
            logger.info("Agent looked up %s (round %d)", call.name, round_number)
            try:
                found = await _run_readonly(proposal, context, user)
            except agent.BadArguments as exc:
                found = f"error: {exc}"
            outcomes.append(f"{call.name} — looked up")
            # Show the user the real list too: it carries the ids they need for
            # /done and /cancel, which a prose summary would lose.
            await ai.reply_long(message, found)
            messages.append(call.result_message(found))

        for call in actions:
            # One turn must not raise the same action twice, however many
            # rounds it takes — that is how duplicate announcements happen.
            signature = (call.name, json.dumps(call.arguments, sort_keys=True))
            if signature in handled:
                logger.info("Skipping repeated %s in the same turn", call.name)
                messages.append(call.result_message("Already handled this turn."))
                continue
            handled.add(signature)

            proposal = agent.Proposal(action=call.name, arguments=call.arguments)
            logger.info("Agent proposed %s for user %s", call.name, user.id)
            outcome = await _handle_proposal(proposal, message, context, user)
            outcomes.append(outcome)
            messages.append(call.result_message(outcome))

        # Nothing was looked up, so another round would add nothing.
        if not lookups:
            break
    else:
        logger.warning("Agent hit the %d-round limit", MAX_TOOL_ROUNDS)

    await _notify_admins(context, user, message.text, outcomes, " ".join(said))


async def _notify_admins(
    context: ContextTypes.DEFAULT_TYPE,
    user,
    text: str,
    outcomes: list[str],
    reply: str,
) -> None:
    """Let the admins see other people's conversations with the bot."""
    if user.id in config.ADMIN_USER_IDS:
        return
    await notify.to_admins(
        context.bot, notify.format_dm(user, text, outcomes, reply), exclude=user.id
    )


async def _handle_proposal(
    proposal: agent.Proposal,
    message,
    context: ContextTypes.DEFAULT_TYPE,
    user,
) -> str:
    """Run, or ask for approval on, one action. Returns a line for the log/notice."""
    if not proposal.needs_confirmation:
        try:
            reply = await _run_readonly(proposal, context, user)
        except agent.BadArguments as exc:
            reply = f"⚠️ {exc}"
        store.add_turn(message.chat_id, None, "assistant", reply)
        await ai.reply_long(message, reply)
        return f"{proposal.action} — ran"

    if not _may_post(user.id):
        logger.info("User %s is not allowed to post to the group", user.id)
        await message.reply_text(
            "🔒 I can only post to the group for an approved admin. "
            "Ask them to send it, or add your id with /id to ADMIN_USER_IDS."
        )
        # Worth seeing promptly: somebody tried to reach the whole team.
        await notify.to_admins(
            context.bot,
            f"🔒 *Blocked group post*\n\n{notify.describe_user(user)} asked me to "
            f"{proposal.action.replace('_', ' ')}:\n\n"
            f"_{notify.excerpt(proposal.arguments.get('text', ''))}_\n\n"
            "Nothing was sent. Send it yourself if it should go out.",
            exclude=user.id,
        )
        return f"{proposal.action} — blocked (not an admin)"

    try:
        preview = _preview(proposal)
    except agent.BadArguments as exc:
        # Missing or unusable details: ask instead of guessing.
        await message.reply_text(
            f"⚠️ I couldn't act on that — {exc}. Can you give me the details?"
        )
        return f"{proposal.action} — asked for missing details"

    if config.AGENT_AUTOCONFIRM:
        try:
            reply = await _execute(proposal, context, user.id)
        except (agent.BadArguments, TelegramError) as exc:
            reply = f"⚠️ Could not do that: {exc}"
        store.add_turn(message.chat_id, None, "assistant", reply)
        await message.reply_text(reply, parse_mode="Markdown")
        return f"{proposal.action} — done (auto-confirm)"

    token = _remember(context, proposal)
    await message.reply_text(
        preview, parse_mode="Markdown", reply_markup=_keyboard(token)
    )
    return f"{proposal.action} — waiting for approval"


async def _edit(query, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    """Update the proposal message. Never let a failed edit escape."""
    try:
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=keyboard)
    except TelegramError as exc:
        logger.warning("Could not update the proposal message: %s", exc)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError as exc:
        # The tap is already registered; a failed ack must not abort the action.
        logger.debug("Could not acknowledge the button tap: %s", exc)

    verb, _, token = (query.data or "").partition(":")
    pending = context.user_data.get(PENDING_KEY, {})
    # Editing keeps the proposal alive; confirm and cancel consume it.
    proposal = pending.get(token) if verb == "ed" else pending.pop(token, None)

    if proposal is None:
        await _edit(query, f"{query.message.text}\n\n⌛ That request expired — send it again.")
        return

    if verb == "ed":
        context.user_data[AWAITING_EDIT_KEY] = token
        await _edit(query, f"{query.message.text}\n\n✏️ Send me the wording you want instead.")
        return

    if verb == "no":
        logger.info("User %s cancelled %s", update.effective_user.id, proposal.action)
        await _edit(query, f"{query.message.text}\n\n✖️ Cancelled.")
        return

    # Re-check at the moment of action, not only when it was proposed.
    if proposal.needs_confirmation and not _may_post(update.effective_user.id):
        await _edit(query, f"{query.message.text}\n\n🔒 Not allowed to post to the group.")
        return

    try:
        result = await _execute(proposal, context, update.effective_user.id)
    except NetworkError as exc:
        # The network dropped, not a bad request: keep the proposal alive so
        # the same button can be tapped again once the link is back.
        logger.error("Network failure executing %s: %s", proposal.action, exc)
        pending[token] = proposal
        await _edit(
            query,
            f"{query.message.text}\n\n🌐 Couldn't reach Telegram. Nothing was sent — "
            "tap ✅ again when you're back online.",
            keyboard=_keyboard(token),
        )
        return
    except (agent.BadArguments, TelegramError) as exc:
        logger.error("Executing %s failed: %s", proposal.action, exc)
        result = f"⚠️ Could not do that: {exc}"

    # Record the outcome so the next turn knows this already happened —
    # otherwise "done" reads as a fresh request and duplicates the action.
    if query.message:
        store.add_turn(query.message.chat_id, None, "assistant", result)

    await _edit(query, f"{query.message.text}\n\n{result}")


def register(application: Application) -> None:
    application.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
                       on_private_message)
    )
    application.add_handler(CallbackQueryHandler(on_button, pattern=r"^(do|ed|no):"))
