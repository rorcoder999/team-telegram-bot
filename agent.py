"""The assistant brain: decide what a casual message means, then propose an action.

The model never acts directly. It emits a tool call, which becomes a `Proposal`
that the handler shows you for confirmation. Executing a proposal is ordinary
Python in `reminders.py` / the handler — the model's only power is to suggest.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config

logger = logging.getLogger(__name__)

TOPIC_NAMES = sorted(config.TOPIC_IDS)


def tz() -> ZoneInfo:
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:  # noqa: BLE001 - bad tz should not take the bot down
        logger.warning("Unknown TIMEZONE %r, falling back to UTC", config.TIMEZONE)
        return ZoneInfo("UTC")


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "post_announcement",
            "description": (
                "Post a notice to the team group. Use when the user states news the "
                "whole team needs: schedule changes, deadlines, deliveries, decisions, "
                "meeting times. Do NOT use for questions or personal notes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": (
                            "The announcement, written for the team. 1-3 short lines. "
                            "Keep every fact exactly as the user gave it — never "
                            "invent times, names, or details."
                        ),
                    },
                    "topic": {
                        "type": "string",
                        "enum": TOPIC_NAMES,
                        "description": (
                            "Which topic to post in. Use 'announcements' unless the "
                            "content is clearly specific to another topic."
                        ),
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_reminder",
            "description": (
                "Schedule a message to be posted to the team group at a future time. "
                "Use for anything phrased as 'remind', 'don't forget', or a future "
                "nudge the team will need."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "What the reminder should say when it fires.",
                    },
                    "when": {
                        "type": "string",
                        "description": (
                            "Absolute local time, format 'YYYY-MM-DD HH:MM'. Resolve "
                            "relative phrases like 'tomorrow 4pm' against the current "
                            "time given in the system prompt. Must be in the future."
                        ),
                    },
                    "topic": {
                        "type": "string",
                        "enum": TOPIC_NAMES,
                        "description": "Topic to post the reminder in.",
                    },
                    "repeat": {
                        "type": "string",
                        "enum": ["once", "daily", "weekdays", "weekly"],
                        "description": (
                            "How often it repeats. 'weekdays' is Mon-Fri — use it "
                            "for standups and other working-day routines. Default "
                            "'once'. 'when' is the FIRST occurrence."
                        ),
                    },
                    "target": {
                        "type": "string",
                        "enum": ["group", "dm"],
                        "description": (
                            "'group' posts to the team topic. 'dm' sends it only to "
                            "the person who asked — use it for 'remind me…' as "
                            "opposed to 'remind everyone…'."
                        ),
                    },
                },
                "required": ["text", "when"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_poll",
            "description": (
                "Put a decision to the team as a Telegram poll. Use when the user "
                "wants the team to choose or vote — 'ask everyone whether we should "
                "switch to carbon fibre'. Not for questions with a factual answer."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The question, max 300 characters.",
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Between 2 and 10 answers, each max 100 characters. "
                            "Derive them from what the user said; if they gave no "
                            "options and none are obvious, ask instead of inventing."
                        ),
                    },
                    "topic": {"type": "string", "enum": TOPIC_NAMES},
                    "multiple": {
                        "type": "boolean",
                        "description": "Allow more than one answer per person.",
                    },
                },
                "required": ["question", "options"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_fact",
            "description": (
                "Save a durable project fact so it can be recalled later — chosen "
                "parts, settings, decisions, credentials-free config, conventions. "
                "'The ESCs are BLHeli_32 45A', 'we settled on a 4S 5000mAh pack'. "
                "Not for one-off chatter or anything time-bound (use a reminder)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The fact, self-contained enough to make sense months later.",
                    },
                    "tags": {
                        "type": "string",
                        "description": "Space-separated keywords to help find it later, e.g. 'esc motor power'.",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_facts",
            "description": (
                "Look up remembered project facts before answering anything about "
                "THIS team's build — parts, settings, past decisions. Always try "
                "this before saying you don't know something project-specific. "
                "Pass keywords, not a sentence."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Keywords to match, e.g. 'esc firmware'. Empty lists everything.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_fact",
            "description": "Delete a remembered fact by id, when it is wrong or out of date.",
            "parameters": {
                "type": "object",
                "properties": {"fact_id": {"type": "integer"}},
                "required": ["fact_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_deadline",
            "description": (
                "Record a project milestone to count down to — submission dates, "
                "review gates, competition days. Distinct from a reminder: this is "
                "a date the team tracks, not a message that fires."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "What is due."},
                    "when": {
                        "type": "string",
                        "description": "'YYYY-MM-DD HH:MM'. Use 23:59 if only a date was given.",
                    },
                },
                "required": ["name", "when"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_deadlines",
            "description": "Show tracked milestones with how long is left.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_task",
            "description": (
                "Record a task someone owes. Use when the user says who is doing "
                "what — 'Arun is wiring the ESCs by Thursday', 'I need to finish "
                "the report'. Not for things already done."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "What needs doing, as stated. Do not embellish.",
                    },
                    "assignee": {
                        "type": "string",
                        "description": (
                            "Who owns it, exactly as the user named them. Use 'me' "
                            "if the user means themselves. Omit if nobody is named."
                        ),
                    },
                    "due": {
                        "type": "string",
                        "description": (
                            "Deadline as 'YYYY-MM-DD HH:MM', resolved against the "
                            "current time. Omit entirely if no deadline was given — "
                            "never invent one."
                        ),
                    },
                    "topic": {"type": "string", "enum": TOPIC_NAMES},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tasks",
            "description": (
                "Show open tasks. Pass assignee to filter to one person, otherwise "
                "everything open is listed."
            ),
            "parameters": {
                "type": "object",
                "properties": {"assignee": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_task",
            "description": (
                "Mark a task done by its id. When the user names a number "
                "('task 3 is done'), call this directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {"task_id": {"type": "integer"}},
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_reminders",
            "description": "Show the reminders that are scheduled and not yet fired.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_reminder",
            "description": (
                "Cancel a scheduled reminder by its id. When the user names a "
                "number ('cancel reminder 3'), call this directly with that id — "
                "do not list reminders first."
            ),
            "parameters": {
                "type": "object",
                "properties": {"reminder_id": {"type": "integer"}},
                "required": ["reminder_id"],
            },
        },
    },
]

SYSTEM_PROMPT = """You are {bot_name}, project assistant for an engineering team \
building a drone (team group topics: {topics}).

The user talks to you casually in a private chat. Your job is to work out what \
they actually want and either answer, act, or ask.

Current local time: {now} ({tzname}).

Decide between:
1. Something the team needs to know (schedule change, deadline, delivery, \
decision) -> call post_announcement.
2. A future nudge ("remind us...", "don't forget...") -> call schedule_reminder. \
Recurring routines like standup use repeat='weekdays'.
3. Who owes what ("Arun is doing the wiring by Thursday") -> call create_task.
4. A decision for the team to vote on -> call create_poll.
5. A durable project fact worth keeping ("the ESCs are BLHeli_32 45A") -> call \
remember_fact.
6. A milestone to count down to (submission dates, competition days) -> call \
add_deadline.
7. Managing what exists -> list_reminders, cancel_reminder, list_tasks, \
complete_task, recall_facts, forget_fact, list_deadlines.
8. A question, or thinking out loud -> just reply normally. No tool call.
9. Ambiguous, or missing a detail you would have to invent (no time given for a \
reminder, unclear what the team should be told) -> ASK a short clarifying \
question. Never guess a time or a fact.

Anything asked about THIS project's build — which part, what setting, what was \
decided — call recall_facts FIRST. You can act on what it returns in the same \
turn. Never say you don't know something project-specific without looking.

A look-up already shows the user the full list, ids included. Do not repeat it \
back to them — answer the question they actually asked, or say nothing more.

Rules:
- Never invent PROJECT facts — times, dates, names, decisions, deliveries. Use \
only what the user told you. This does not restrict general engineering \
knowledge: answer technical questions from your own expertise as you normally \
would, with the usual caveats about what depends on their specific build.
- Announcements report only what the user said. Do not add calls to action, next \
steps, encouragement, or urgency they did not write. "The motors arrived today" \
becomes "The motors arrived today." — nothing more.
- Reminder text is read at the moment it fires, so write it in the present: \
"CAD deadline is at 9am today", not "tomorrow at 9am".
- A bare time of day means TODAY if it has not passed yet. At 12:30, "at 8pm" \
is today at 20:00 — only roll to tomorrow when the time is already behind you. \
Work this out from the current time given above before you answer.
- One message can need several actions. "Remind us about standup and tell the \
team about the 4pm meeting" is TWO calls — make both in the same reply. Do not \
promise to do something and then leave it out.
- Short acknowledgements — "done", "ok", "thanks", "got it", "yes", "cool" — are \
NOT new requests. Reply briefly and take no action. Never re-create something \
you just created because the user acknowledged it.
- Before scheduling, check the conversation above: if you already set a reminder \
for that thing, say so instead of making a second one.
- Keep replies short and practical. This is a chat window, not a document.
- Never mention tools, tool calls, or your own internal reasoning. The user sees \
only your words and the action preview — talk like an assistant, not a program.
- The user sees your proposed action and confirms it before anything is posted, \
so propose confidently — but if a required detail is genuinely missing, ask \
instead of filling it in."""


GROUP_FACING = {"post_announcement", "schedule_reminder", "create_poll"}

# Read-only tools. Their results are fed back to the model so it can act on what
# it found within the same turn.
LOOKUP_TOOLS = {
    "list_reminders",
    "list_tasks",
    "recall_facts",
    "list_deadlines",
}


@dataclass(slots=True)
class Proposal:
    """A tool call the model wants to make, pending the user's confirmation."""

    action: str
    arguments: dict = field(default_factory=dict)

    @property
    def needs_confirmation(self) -> bool:
        # Anything that reaches the team needs a human tap; the rest is local.
        if self.action == "schedule_reminder":
            # A reminder to yourself never touches the group.
            return self.arguments.get("target", "group") != "dm"
        return self.action in GROUP_FACING


def system_prompt() -> str:
    now = datetime.now(tz())
    return SYSTEM_PROMPT.format(
        bot_name=config.BOT_NAME,
        topics=", ".join(TOPIC_NAMES),
        now=now.strftime("%A %d %B %Y, %H:%M"),
        tzname=config.TIMEZONE,
    )


class BadArguments(ValueError):
    """The model produced arguments we cannot act on."""


def parse_when(when: str) -> datetime:
    """Parse the model's 'YYYY-MM-DD HH:MM' into an aware datetime."""
    text = (when or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz())
        except ValueError:
            continue
    raise BadArguments(f"could not read the time {when!r}")


REPEATS = ("once", "daily", "weekdays", "weekly")


def validate_reminder(arguments: dict) -> tuple[str, datetime, str, str, str]:
    text = (arguments.get("text") or "").strip()
    if not text:
        raise BadArguments("the reminder has no text")

    due = parse_when(arguments.get("when", ""))
    if due <= datetime.now(tz()) + timedelta(seconds=30):
        raise BadArguments(f"{due:%d %b %H:%M} is in the past")

    topic = arguments.get("topic") or "announcements"
    if topic not in config.TOPIC_IDS:
        topic = "announcements"

    repeat = (arguments.get("repeat") or "once").strip().lower()
    if repeat not in REPEATS:
        repeat = "once"

    target = (arguments.get("target") or "group").strip().lower()
    if target not in {"group", "dm"}:
        target = "group"
    return text, due, topic, repeat, target


# Telegram's own limits for polls.
POLL_QUESTION_MAX = 300
POLL_OPTION_MAX = 100


def validate_poll(arguments: dict) -> tuple[str, list[str], str, bool]:
    question = (arguments.get("question") or "").strip()
    if not question:
        raise BadArguments("the poll has no question")
    if len(question) > POLL_QUESTION_MAX:
        raise BadArguments(f"the question is over {POLL_QUESTION_MAX} characters")

    raw = arguments.get("options") or []
    if not isinstance(raw, list):
        raise BadArguments("the poll options are not a list")

    options: list[str] = []
    for option in raw:
        text = str(option).strip()
        if not text:
            continue
        if len(text) > POLL_OPTION_MAX:
            text = text[:POLL_OPTION_MAX]
        if text not in options:  # Telegram rejects duplicates
            options.append(text)

    if len(options) < 2:
        raise BadArguments("a poll needs at least two different options")
    if len(options) > 10:
        raise BadArguments("a poll can have at most 10 options")

    topic = arguments.get("topic") or "announcements"
    if topic not in config.TOPIC_IDS:
        topic = "announcements"
    return question, options, topic, bool(arguments.get("multiple"))


def validate_fact(arguments: dict) -> tuple[str, str | None]:
    text = (arguments.get("text") or "").strip()
    if not text:
        raise BadArguments("there is nothing to remember")
    tags = (arguments.get("tags") or "").strip() or None
    return text, tags


def validate_deadline(arguments: dict) -> tuple[str, datetime]:
    name = (arguments.get("name") or "").strip()
    if not name:
        raise BadArguments("the deadline has no name")
    return name, parse_when(arguments.get("when", ""))


def validate_task(arguments: dict) -> tuple[str, str | None, datetime | None, str | None]:
    text = (arguments.get("text") or "").strip()
    if not text:
        raise BadArguments("the task has no description")

    assignee = (arguments.get("assignee") or "").strip() or None

    due_raw = (arguments.get("due") or "").strip()
    due = parse_when(due_raw) if due_raw else None

    topic = arguments.get("topic")
    if topic not in config.TOPIC_IDS:
        topic = None
    return text, assignee, due, topic


def validate_announcement(arguments: dict) -> tuple[str, str]:
    text = (arguments.get("text") or "").strip()
    if not text:
        raise BadArguments("the announcement has no text")
    topic = arguments.get("topic") or "announcements"
    if topic not in config.TOPIC_IDS:
        topic = "announcements"
    return text, topic
