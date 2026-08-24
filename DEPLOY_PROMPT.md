# Deployment prompt — move this bot to an Arduino UNO Q

Copy everything below the line into a fresh Claude Code session **running on the
UNO Q** (or with SSH access to it). It is written to be self-contained.

---

I want to move an existing, working Python Telegram bot off my Windows laptop and
run it permanently as a service on my Arduino UNO Q (the dual-brain board whose
Qualcomm side runs Debian Linux). The bot currently runs fine on Windows with
Python 3.12; the goal is 24/7 unattended operation on the board instead.

## Verify the environment before assuming anything

Do not trust my description of the board — check it and report back what you
find, then adapt the plan to reality:

```bash
uname -m && cat /etc/os-release && python3 --version && free -h && df -h /
```

Constraints that matter:

- **Python must be 3.9–3.13.** `python-telegram-bot` 21 calls
  `asyncio.get_event_loop()` inside `run_polling()`, which raises on 3.14. If the
  board has 3.14+, install an older interpreter or pin a newer PTB — tell me
  which you chose and why.
- All dependencies are pure Python (`python-telegram-bot[job-queue]`,
  `openai`, `python-dotenv`, `tzdata`, `pypdf`, `python-docx`), so there should
  be no arm64 build step. If a wheel is missing, say so rather than silently
  installing build tools.
- Use a virtualenv, not system-wide pip. Debian may enforce PEP 668
  (`externally-managed-environment`) — use the venv, do not pass
  `--break-system-packages`.

## The project

A Telegram group assistant for an engineering team. ~15 modules plus a test
suite. Structure:

```
main.py              entry point; builds Application, long polling
config.py            .env loading, TOPIC_IDS, per-topic prompts, logging
llm.py               DeepSeek client (OpenAI-compatible), retries, tool calls
agent.py             tool schemas, assistant prompt, argument validation
reminders.py         scheduling, repeats, firing, restore-after-restart
tasks.py             task formatting
documents.py         PDF/DOCX/CSV/text extraction
notify.py            admin notifications
ai.py                prompt assembly, cooldown, message splitting
store.py             SQLite: messages, turns, reminders, tasks + migrations
handlers/            one module per feature, wired by register_all()
tests/               103 tests, all API calls mocked
requirements.txt
.env                 secrets — see below
```

What it does: long-polls Telegram, answers questions via DeepSeek with
per-topic system prompts, and runs an agent loop over private messages that can
draft announcements and schedule reminders/tasks (each confirmed by an inline
button before anything reaches the group). It stores state in a local SQLite
file and uses PTB's `JobQueue` (APScheduler) for timed reminders.

## Critical: only one instance may run

Telegram permits exactly one long-poller per bot token. A second one makes both
fail with `Conflict: terminated by other getUpdates request`. So:

1. Confirm the Windows copy is stopped before the board starts polling.
2. Make sure the service cannot start twice on the board.

## Time must be correct, or reminders fire at the wrong moment

The bot resolves phrases like "tomorrow 9am" against local time and schedules
jobs from it. This is the highest-risk part of the migration — a board with a
wrong clock will fire reminders at the wrong time or skip them.

- Set the timezone to `Asia/Kolkata` (matches `TIMEZONE` in `.env`).
- Verify NTP is enabled and synchronised: `timedatectl status`.
- Tell me whether the board has a battery-backed RTC. If it does not, it depends
  on network time at every boot — say so explicitly and make the service wait for
  time sync (`systemd-time-wait-sync.service` or equivalent) before starting,
  otherwise a boot without network schedules everything against a bogus clock.

## Secrets

`.env` holds a live Telegram bot token, a DeepSeek API key, and my group's chat
id. It is gitignored and must stay that way.

- Transfer it over SCP/SSH, never through a git remote, a paste site, or a chat
  message.
- On the board: `chmod 600 .env`, owned by the service user.
- Do not print the token or key in logs, terminal output, or your summary to me.
  If you need to prove it loaded, show the last 4 characters at most.

## What I want built

1. **A dedicated non-root service user** (e.g. `botuser`) owning the app
   directory. Do not run this as root.
2. **Virtualenv** at a stable path, dependencies installed from
   `requirements.txt`.
3. **A systemd unit** that:
   - starts on boot, after the network is genuinely online (and after time sync,
     per the clock section above),
   - restarts on failure with a sane backoff — but does **not** restart-loop on
     exit code 2 (`InvalidToken`) or 4 (`Conflict`), which are permanent
     conditions the bot deliberately exits on. Use `RestartPreventExitStatus`.
   - runs with a working directory such that the SQLite path in `.env`
     (`DB_PATH=bot.db`) resolves somewhere persistent and writable,
   - applies basic hardening (`NoNewPrivileges`, `PrivateTmp`,
     `ProtectSystem=strict` with a `ReadWritePaths` for the data directory).
4. **Log handling.** The app already logs to console and a rotating
   `logs/bot.log`. Make sure journald does not duplicate that into unbounded
   growth on eMMC, and tell me the command to tail live logs.
5. **eMMC longevity note.** SQLite writes on every group message and agent turn.
   Tell me whether the write volume is a real concern for this board's flash and
   what you'd do about it (WAL mode, `synchronous` setting, or leave it alone) —
   recommend, don't silently change the schema.
6. **A one-command update path** for when I change the code on my laptop, and a
   documented rollback if a deploy breaks the bot.

## Verification — do not tell me it works until you have shown it

In this order, reporting real output at each step:

1. `python -m pytest -q` on the board — expect 103 passing. Fix or report any
   arm64/Python-version failures.
2. Token reachable from the board:
   `curl -s "https://api.telegram.org/bot<TOKEN>/getMe"` → `"ok":true`.
   (Redact the token in what you show me.)
3. Service starts, and the log shows `Connected as @...`, the DB opening,
   reminders restored, `DeepSeek enabled`, and `Application started`.
4. The bot posts its startup notice to my group — confirm it arrived.
5. `systemctl restart` and confirm the pending reminders are re-scheduled from
   SQLite (the log prints `Restored N pending reminder(s)`).
6. **Reboot the board** and confirm the service comes back unattended with the
   clock correct and reminders intact. This is the test that actually matters.
7. Send `/status` in Telegram and paste what comes back.

## Then tell me

- The exact commands to start, stop, restart, and tail logs.
- What you changed relative to the Windows setup, and why.
- Anything you could not verify, stated plainly rather than assumed. In
  particular, if you could not test a real reboot or real time-sync behaviour,
  say so.
- Whether the board's network is stable enough for long polling, and what
  happens to the bot when the Wi-Fi drops for a few minutes. (The code retries
  network failures and treats them as non-fatal, but I want to know the
  practical behaviour on this hardware.)

Work incrementally and show me output as you go. If something about the board
contradicts these instructions, stop and tell me instead of improvising around
it.
