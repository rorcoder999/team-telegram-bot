# team-telegram-bot

Telegram group bot for the Air Forge team group — python-telegram-bot 21, long
polling, DeepSeek for the AI commands.

## The assistant (private chat)

DM the bot casually and it works out what you meant:

| You send | It does |
| --- | --- |
| "design review moved to friday 4pm" | Drafts an announcement, shows it to you |
| "remind everyone about the CAD deadline tomorrow 9am" | Schedules a reminder into the `cad` topic |
| "remind everyone about standup every weekday at 9am" | One repeating reminder, Mon–Fri |
| "Arun is doing the ESC wiring by thursday" | Tracks a task with owner and deadline |
| "what's everyone working on?" / "task 2 is done" | Lists or closes tasks immediately |
| "remind me to charge the batteries at 8pm" | A reminder to you privately, not the group |
| "ask the team whether we should switch to carbon fibre arms" | Posts a native Telegram poll |
| "remember the ESCs are BLHeli_32 45A" → "what ESCs do we use?" | Saves the fact, then recalls it later |
| "submission is due 30 september" → "how long have we got?" | Tracks the milestone, then counts down |
| "remind us about standup 9am **and** tell the team about the 4pm meeting" | Both — one message can trigger several actions |
| "remind the team about the thing" | Asks what and when — it will not guess |
| "what prop pitch for a 4S setup?" | Just answers; no action taken |
| "thinking we should switch to carbon fibre, not sure" | Recognises you're musing; posts nothing |

**Nothing reaches the group until you approve it.** Announcements and reminders
come back as a preview with **✅ Send it / ✏️ Edit / ✖️ Cancel**. Edit replaces the
wording with exactly what you type next — no model call, so what you write is
what gets posted. Read-only actions (listing, cancelling) run immediately.

Set `AGENT_AUTOCONFIRM=true` to let it post unattended. Think before you do: a
misread message then reaches the whole team with no chance to catch it.

Only ids in `ADMIN_USER_IDS` can cause a group post — checked when proposing
*and* again when the button is tapped. Everyone else can still ask questions,
list tasks, and close them.

### Seeing what the team asks the bot

With `ADMIN_NOTIFY=true`, every DM or upload from a **non-admin** is summarised
to the admins: who sent it, what they said, and what the bot did in response.
A blocked group post is reported with its full drafted text, so you can send it
yourself if it should go out. Your own messages are never echoed back to you,
and a notification that fails to deliver never breaks the other person's turn.

Because this forwards private messages, the bot says so — `/help` carries a
line about it and `/whoami` tells each person whether they can post and whether
their messages are summarised. Turn the whole thing off with `ADMIN_NOTIFY=false`.

Reminders live in SQLite, so they survive restarts — `restore()` rebuilds the
queue at startup, and anything whose time passed while the bot was down fires
~20s after boot instead of being silently lost. A reminder that fails to send
stays pending and is retried on the next start. Repeating reminders (`daily`,
`weekdays`, `weekly`) roll forward as they fire; if the bot was off for a week,
the repeat resumes at its next slot rather than firing a burst of stale copies.

### Look up, then act

A single message can take several rounds. The bot's read-only tools
(`recall_facts`, `list_tasks`, `list_deadlines`, `list_reminders`) return their
results *to the model*, so it can use what it found in the same turn — "how many
tasks does Arun have? then tell the team" looks up, then drafts the
announcement. Bounded to `MAX_TOOL_ROUNDS` (3), and the same action cannot be
raised twice in one turn, which is what would otherwise duplicate an
announcement. Look-up results are also shown to you verbatim, because they carry
the ids `/done` and `cancel reminder N` need.

### Project memory

`remember_fact` stores durable facts (chosen parts, settings, decisions);
`recall_facts` searches them by keyword across text and tags. Every word must
match, so "esc firmware" narrows rather than widens. Deliberately a `LIKE` scan
— at team scale that beats introducing an embedding store. `/facts [search]`
lists them; the bot is told to look before claiming it doesn't know something
project-specific.

### Stale reminders are dropped, not delivered late

A one-off reminder missed by more than `STALE_REMINDER_HOURS` (2) is retired
with a log line instead of posted. "Standup is at 9am today" arriving at 3pm is
misinformation, not a late nudge. Repeating reminders are never dropped — they
resume at their next slot. Missed by minutes, it still fires just after boot.

## Documents

Send a PDF, DOCX, CSV, or any text/code file and the bot summarises it —
leading with what it is, then key points, deadlines, requirements and numbers.
Add a caption to ask something specific instead ("what's the payload limit?").
Works in DMs and in group topics.

Scanned PDFs are images, not text, and are reported as unreadable rather than
returning an empty summary. Telegram caps bot downloads at 20MB.

## Commands

| Command | What it does |
| --- | --- |
| `/ask <question>` | DeepSeek answer, with a system prompt tuned to the topic you asked in. Reply to any message with `/ask` to ask about that message. |
| `@bot <question>` | Same, but conversational — keeps the last `MAX_CONTEXT_TURNS` exchanges per topic. Replying to one of the bot's messages works too. |
| `/summary [n]` | Digest of the last `n` captured messages in this topic (default 50). See the privacy note below. |
| `/announce <text>` | Posts a formatted notice into the announcements topic. Admins only. Add `--polish` to have DeepSeek tidy the wording first (facts preserved; on failure it posts your original). |
| `/reset` | Forget this topic's conversation context. |
| `/tasks [who]` | Open tasks, optionally for one person. Overdue ones are flagged. |
| `/done <id>` | Close a task. |
| `/reminders` | What's scheduled and not yet fired, with repeat shown. |
| `/topics` `/id` `/status` `/start` `/help` | Topic ids, your ids, uptime and AI status, liveness check, command list. |

Answers longer than Telegram's 4096-character limit are split across messages.

## Privacy mode and what `/summary` can see

Telegram has no history API — a bot can only summarize messages it received
while running. With privacy mode **ON** (the current setting) the bot only
receives commands, `@mentions`, and replies to itself, so `/summary` covers just
those. Normal team chatter is invisible to it.

To summarize whole topics: @BotFather → `/setprivacy` → **Disable**, then remove
and re-add the bot to the group. No code changes needed — `handlers/chat.py`
already records every message it receives, so coverage widens automatically.

## Requirements

**Python 3.12.** python-telegram-bot 21 calls `asyncio.get_event_loop()` inside
`run_polling()`, which raises on Python 3.14; `main.py` fails fast with a clear
message if you start it on 3.14.

## Setup

```bash
py -3.12 -m venv .venv
```

```bash
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in:

| Variable | Notes |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | From @BotFather. |
| `GROUP_CHAT_ID` | The supergroup id (negative, `-100…`). |
| `DEEPSEEK_API_KEY` | From platform.deepseek.com. **Blank disables all AI commands**; the rest of the bot still runs. |
| `DEEPSEEK_MODEL` | `deepseek-chat` by default. |
| `ADMIN_USER_IDS` | Comma-separated ids allowed to make the bot post to the group, via `/announce` or the assistant. Empty = anyone. `/id` shows yours. |
| `TASK_NAG_ENABLED` | Daily post listing overdue tasks (`TASK_NAG_HOUR`, `TASK_NAG_TOPIC`). Off by default — it reaches the group unapproved. |
| `TIMEZONE` | Resolves "tomorrow 4pm" into a real time. Default `Asia/Kolkata`. |
| `AGENT_AUTOCONFIRM` | `false` (default) = every announcement/reminder needs your tap. `true` = posts unattended. |
| `AI_COOLDOWN_S` | Per-user seconds between AI calls (default 5). Keeps one person from burning the budget. |
| `MAX_ANSWER_TOKENS` | Cap per answer (default 900). |
| `SUMMARY_WINDOW` | Messages retained per topic (default 200). |
| `STARTUP_NOTIFY` / `STARTUP_TOPIC` | Startup announcement, and which topic it lands in. |

Check a token before launching — you want `"ok":true`:

```bash
curl -s "https://api.telegram.org/bot<TOKEN>/getMe"
```

## Run

Double-click `start_bot.bat`, or:

```bash
.venv\Scripts\python.exe main.py
```

The `.bat` checks that `.venv` and `.env` exist, runs the bot, and keeps the
window open afterwards so you can read any traceback.

Logs go to the console and to `logs/bot.log` (rotating, 1 MB × 5). Startup
failures are reported as one readable line, not a traceback: exit code **2** for
a rejected token, **3** for an unreachable API.

## Tests

Every DeepSeek call is mocked, so the suite costs nothing to run:

```bash
.venv\Scripts\python.exe -m pytest -q
```

## Layout

| Path | Purpose |
| --- | --- |
| `start_bot.bat` | Double-click launcher (Windows) |
| `main.py` | Builds the `Application`, startup notice, command menu, polling |
| `config.py` | `.env` loading, `TOPIC_IDS`, per-topic prompts, logging |
| `llm.py` | DeepSeek client — retries, backoff, typed errors, tool calls |
| `agent.py` | Tool schemas, assistant prompt, argument validation |
| `reminders.py` | Scheduling, repeats, firing, restore-after-restart |
| `tasks.py` | Task formatting and overdue flagging |
| `documents.py` | Text extraction from PDF/DOCX/CSV/plain files |
| `ai.py` | Prompt assembly, cooldown, message splitting |
| `store.py` | SQLite: messages, turns, reminders, tasks (with migrations) |
| `handlers/` | One module per feature; `register_all()` wires them |
| `tests/` | Offline test suite (91 tests, no API calls) |

The model can only *propose*. Every tool call is validated in `agent.py`
(unknown topic → `announcements`, past time → rejected, empty text → rejected)
and executed by ordinary Python in `handlers/agent_chat.py`. There is no path
from model output to a sent message that skips validation and your approval.

`config.TOPIC_IDS` maps section names to forum `message_thread_id` values;
`TOPIC_PROMPTS` gives each one its own system-prompt framing, which is what
makes a `cad` question get answered differently from a `software` one.
