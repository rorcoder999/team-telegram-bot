"""Small utility commands: /help, /topics, /id, /reset, /status."""

import logging
import time

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import ai
import config
import reminders
import store
import tasks

logger = logging.getLogger(__name__)

STARTED_AT = time.monotonic()

HELP_TEXT = """*{name}*

*Message me privately* and I'll work out what you need — announcements get
drafted, reminders scheduled, decisions put to a poll. I ask first if something's
unclear, and nothing reaches the team until you tap ✅.
  _"design review moved to friday 4pm"_
  _"remind everyone about standup every weekday 9am"_
  _"remind me to charge the batteries at 8pm"_
  _"ask the team whether we should switch to carbon fibre arms"_
  _"remember the ESCs are BLHeli_32 45A"_ → then _"what ESCs do we use?"_
  _"submission is due 30 september"_ → then _"how long do we have?"_

*Ask things*
/ask <question> — answer, tuned to the topic you ask in
  reply to any message with /ask to ask about it
@{username} <question> — same, conversational, keeps context
/reset — forget the conversation context in this topic

*Team*
/announce <text> — post to announcements (admins)
  add `--polish` to have the wording tidied first
/poll <question> | <a> | <b> — put it to the team (admins)
  add `--multi` to allow several answers
/summary [n] — digest the last n messages in this topic
/tasks [who] — open tasks, optionally for one person
/done <id> — close a task

*Files*
Send me a PDF, DOCX, CSV or text file and I'll summarise it.
Add a caption to ask something specific about it instead.
I keep the text, so you can find it again later.
/docs — documents I'm holding

*Project memory*
/search <words> — look through facts, documents and recent messages
/facts [search] — what I've been told to remember
/remember <text> — remember something
/forget <id> — drop a fact
/deadlines — milestones with time remaining
/deadline <date> | <what> — track a new one

*Info*
/reminders — what's scheduled
/whoami — whether you can post to the group
/topics — topic ids I know about
/id — your user id and this topic's id
/status — uptime, AI status, stored messages
/help — this message

_Messages you send me privately are summarised to the team admin._"""


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        HELP_TEXT.format(name=config.BOT_NAME, username=context.bot.username),
        parse_mode="Markdown",
    )


async def topics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = [f"`{tid}`  {name}" for name, tid in sorted(config.TOPIC_IDS.items(), key=lambda kv: kv[1])]
    await update.effective_message.reply_text(
        "*Topics*\n" + "\n".join(lines), parse_mode="Markdown"
    )


async def ident(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/id — the ids you need when configuring TOPIC_IDS and ADMIN_USER_IDS."""
    message = update.effective_message
    user = update.effective_user
    thread_id = message.message_thread_id
    name = ai.topic_name(thread_id)
    await message.reply_text(
        f"user id: `{user.id}`\n"
        f"chat id: `{message.chat_id}`\n"
        f"topic id: `{thread_id or 'General'}`"
        + (f" ({name})" if name else " — not in TOPIC_IDS"),
        parse_mode="Markdown",
    )


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/whoami — whether you are allowed to make the bot post to the group."""
    user = update.effective_user
    may_post = not config.ADMIN_USER_IDS or user.id in config.ADMIN_USER_IDS
    lines = [f"You are {user.full_name} (`{user.id}`)."]
    lines.append(
        "✅ You can make me post to the group."
        if may_post
        else "🔒 You can ask me things, but only an admin can make me post to the group."
    )
    if config.ADMIN_NOTIFY and not may_post:
        lines.append("_Your messages to me are summarised to the admin._")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    removed = store.clear_context(message.chat_id, message.message_thread_id)
    await message.reply_text(f"🧹 Cleared {removed} stored turns for this topic.")


async def list_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = store.pending_reminders()
    if not pending:
        await update.effective_message.reply_text(
            "No reminders scheduled. Message me privately to set one."
        )
        return
    lines = "\n".join(reminders.describe(r) for r in pending)
    await update.effective_message.reply_text(
        f"⏰ *Scheduled reminders*\n\n{lines}", parse_mode="Markdown"
    )


async def list_facts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip() if context.args else ""
    items = store.search_facts(query)
    if not items:
        await update.effective_message.reply_text(
            f"Nothing remembered matching '{query}'." if query
            else "No facts remembered yet. Tell me things like "
                 "\"remember the ESCs are BLHeli_32 45A\"."
        )
        return
    lines = "\n".join(f"`#{f.id}`  {f.text}" for f in items)
    heading = f"Remembered{f' — {query}' if query else ''}"
    await update.effective_message.reply_text(
        f"🧠 *{heading}*\n\n{lines}", parse_mode="Markdown"
    )


async def list_deadlines(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    items = store.upcoming_deadlines()
    if not items:
        await update.effective_message.reply_text(
            "No deadlines tracked. Tell me one, e.g. \"submission is due 30 September\"."
        )
        return
    lines = "\n".join(reminders.describe_deadline(d) for d in items)
    await update.effective_message.reply_text(
        f"📅 *Deadlines*\n\n{lines}", parse_mode="Markdown"
    )


async def list_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    who = " ".join(context.args).strip() if context.args else None
    items = store.open_tasks(who)
    if not items:
        await update.effective_message.reply_text(
            f"No open tasks{f' for {who}' if who else ''}."
        )
        return
    lines = "\n".join(tasks.describe(t) for t in items)
    heading = f"Open tasks{f' — {who}' if who else ''}"
    await update.effective_message.reply_text(
        f"📋 *{heading}*\n\n{lines}\n\n_Close one with_ `/done <id>`",
        parse_mode="Markdown",
    )


async def done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not context.args:
        await message.reply_text("Usage: `/done 3`", parse_mode="Markdown")
        return
    try:
        task_id = int(context.args[0].lstrip("#"))
    except ValueError:
        await message.reply_text("Give me the task number, e.g. `/done 3`",
                                 parse_mode="Markdown")
        return

    if store.complete_task(task_id):
        await message.reply_text(f"✅ Task `#{task_id}` done.", parse_mode="Markdown")
    else:
        await message.reply_text(f"No open task `#{task_id}`.", parse_mode="Markdown")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    uptime_s = int(time.monotonic() - STARTED_AT)
    hours, rem = divmod(uptime_s, 3600)
    minutes, seconds = divmod(rem, 60)
    stored = len(store.recent_messages(message.chat_id, message.message_thread_id, config.SUMMARY_WINDOW))

    await message.reply_text(
        f"✅ *{config.BOT_NAME}* is running\n"
        f"uptime: {hours}h {minutes}m {seconds}s\n"
        f"AI: {'DeepSeek — ' + config.DEEPSEEK_MODEL if config.AI_ENABLED else 'not configured'}\n"
        f"confirm before posting: {'no — auto' if config.AGENT_AUTOCONFIRM else 'yes'}\n"
        f"reminders pending: {len(store.pending_reminders())}\n"
        f"messages stored in this topic: {stored}",
        parse_mode="Markdown",
    )


def register(application: Application) -> None:
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("topics", topics))
    application.add_handler(CommandHandler("id", ident))
    application.add_handler(CommandHandler("reset", reset))
    application.add_handler(CommandHandler("reminders", list_reminders))
    application.add_handler(CommandHandler("whoami", whoami))
    application.add_handler(CommandHandler("facts", list_facts))
    application.add_handler(CommandHandler("deadlines", list_deadlines))
    application.add_handler(CommandHandler("tasks", list_tasks))
    application.add_handler(CommandHandler("done", done))
    application.add_handler(CommandHandler("status", status))
