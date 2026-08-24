"""Scheduling and firing of reminders.

Jobs live in PTB's in-memory JobQueue, so the SQLite table is the real record:
on startup `restore()` rebuilds the queue from it, and anything whose time
passed while the bot was down fires shortly after boot rather than being lost.
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dt_time, timedelta

from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

import config
import store
from agent import tz

logger = logging.getLogger(__name__)

JOB_PREFIX = "reminder-"
# A reminder missed during downtime fires this soon after startup.
CATCHUP_DELAY_S = 20

REPEATS = ("once", "daily", "weekdays", "weekly")
REPEAT_LABELS = {
    "once": "",
    "daily": " · daily",
    "weekdays": " · Mon-Fri",
    "weekly": " · weekly",
}


def job_name(reminder_id: int) -> str:
    return f"{JOB_PREFIX}{reminder_id}"


def next_occurrence(due: datetime, repeat: str) -> datetime | None:
    """When a repeating reminder should next fire, or None if it is one-off."""
    if repeat == "daily":
        return due + timedelta(days=1)
    if repeat == "weekly":
        return due + timedelta(weeks=1)
    if repeat == "weekdays":
        nxt = due + timedelta(days=1)
        while nxt.weekday() >= 5:  # skip Saturday and Sunday
            nxt += timedelta(days=1)
        return nxt
    return None


def catch_up(due: datetime, repeat: str, now: datetime) -> datetime | None:
    """Advance a repeating time past `now` — for downtime longer than a period."""
    nxt = next_occurrence(due, repeat)
    while nxt is not None and nxt <= now:
        nxt = next_occurrence(nxt, repeat)
    return nxt


async def fire(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Post a due reminder to its topic."""
    reminder_id = context.job.data["reminder_id"]
    reminder = store.get_reminder(reminder_id)
    if reminder is None:
        logger.info("Reminder %s vanished before firing", reminder_id)
        return

    if reminder.target == "dm":
        if not reminder.created_by:
            logger.error("Reminder %s targets a DM but has no owner", reminder_id)
            store.mark_reminder_fired(reminder_id)
            return
        chat_id, thread_id, where = reminder.created_by, None, "DM"
    else:
        chat_id = config.GROUP_CHAT_ID
        thread_id = config.TOPIC_IDS.get(reminder.topic or "", None)
        where = reminder.topic or "group"

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=f"⏰ *Reminder*\n\n{reminder.text}",
            parse_mode="Markdown",
        )
        logger.info("Fired reminder %s into %s", reminder_id, where)
    except TelegramError as exc:
        # Leave it unfired so the next restart retries it.
        logger.error("Could not deliver reminder %s: %s", reminder_id, exc)
        return

    upcoming = catch_up(
        datetime.fromtimestamp(reminder.due_ts, tz()), reminder.repeat, datetime.now(tz())
    )
    if upcoming is None:
        store.mark_reminder_fired(reminder_id)
        return

    # Repeating: roll it forward rather than closing it out.
    store.reschedule_reminder(reminder_id, upcoming.timestamp())
    schedule(context.application, store.get_reminder(reminder_id))


def schedule(application: Application, reminder: store.Reminder) -> None:
    """Put one reminder on the queue, catching up if its time already passed."""
    if application.job_queue is None:
        logger.error(
            "No job queue available — install python-telegram-bot[job-queue]. "
            "Reminder %s is stored but will not fire.",
            reminder.id,
        )
        return

    due = datetime.fromtimestamp(reminder.due_ts, tz())
    now = datetime.now(tz())
    if due <= now:
        if reminder.repeat != "once":
            # A repeat missed during downtime resumes at its next slot rather
            # than firing a burst of stale occurrences.
            upcoming = catch_up(due, reminder.repeat, now)
            if upcoming is not None:
                store.reschedule_reminder(reminder.id, upcoming.timestamp())
                due = upcoming
                logger.info("Repeat %s resumes at %s", reminder.id, due)
        elif now - due > timedelta(hours=config.STALE_REMINDER_HOURS):
            # "Standup is at 9am today" delivered at 3pm is misinformation, not
            # a late reminder. Retire it instead of posting it.
            store.mark_reminder_fired(reminder.id)
            logger.warning(
                "Dropped reminder %s — it was due %s, over %dh ago: %r",
                reminder.id,
                due.strftime("%d %b %H:%M"),
                config.STALE_REMINDER_HOURS,
                reminder.text[:60],
            )
            return
        else:
            due = now + timedelta(seconds=CATCHUP_DELAY_S)
            logger.info("Reminder %s was overdue; firing shortly", reminder.id)

    application.job_queue.run_once(
        fire,
        when=due,
        data={"reminder_id": reminder.id},
        name=job_name(reminder.id),
    )
    logger.info("Scheduled reminder %s for %s", reminder.id, due.strftime("%d %b %H:%M"))


def cancel(application: Application, reminder_id: int) -> bool:
    """Drop the job and the row. True if something was actually cancelled."""
    if application.job_queue is not None:
        for job in application.job_queue.get_jobs_by_name(job_name(reminder_id)):
            job.schedule_removal()
    return store.cancel_reminder(reminder_id)


def restore(application: Application) -> int:
    """Rebuild the queue from the database. Returns how many were restored."""
    pending = store.pending_reminders()
    for reminder in pending:
        schedule(application, reminder)
    if pending:
        logger.info("Restored %d pending reminder(s)", len(pending))
    return len(pending)


async def nag_overdue(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Daily post listing overdue tasks. Silent when there is nothing overdue."""
    import tasks as tasks_module

    overdue = store.overdue_tasks(datetime.now(tz()).timestamp())
    if not overdue:
        return

    thread_id = config.TOPIC_IDS.get(config.TASK_NAG_TOPIC)
    try:
        await context.bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            message_thread_id=thread_id,
            text=tasks_module.summarise_overdue(overdue),
            parse_mode="Markdown",
        )
        logger.info("Posted overdue nudge for %d task(s)", len(overdue))
    except TelegramError as exc:
        logger.error("Could not post the overdue nudge: %s", exc)


def schedule_nag(application: Application) -> None:
    if not config.TASK_NAG_ENABLED or application.job_queue is None:
        return
    application.job_queue.run_daily(
        nag_overdue,
        time=dt_time(hour=config.TASK_NAG_HOUR, tzinfo=tz()),
        name="overdue-tasks",
    )
    logger.info("Daily overdue-task nudge at %02d:00", config.TASK_NAG_HOUR)


def due_alerts(deadline: store.Deadline, days_left: int) -> list[int]:
    """Thresholds this deadline has crossed but not yet announced.

    A deadline added only two days out has already blown past the 7- and 3-day
    marks. Both are returned so both get recorded, but the caller posts a single
    message — otherwise adding a late deadline would fire a burst of countdowns.
    """
    return [
        days
        for days in config.DEADLINE_ALERT_DAYS
        if days_left <= days and not deadline.already_alerted(days)
    ]


async def alert_deadlines(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Daily countdown for tracked deadlines. Silent when nothing crossed."""
    now = datetime.now(tz())
    crossed: list[tuple[store.Deadline, list[int]]] = []
    for deadline in store.upcoming_deadlines():
        due = datetime.fromtimestamp(deadline.due_ts, tz())
        # Calendar days, so "due tomorrow" reads the same whatever the clock time.
        days_left = (due.date() - now.date()).days
        pending = due_alerts(deadline, days_left)
        if pending:
            crossed.append((deadline, pending))

    if not crossed:
        return

    lines = "\n".join(describe_deadline(d, now) for d, _ in crossed)
    thread_id = config.TOPIC_IDS.get(config.DEADLINE_ALERT_TOPIC)
    try:
        await context.bot.send_message(
            chat_id=config.GROUP_CHAT_ID,
            message_thread_id=thread_id,
            text=f"📅 *Deadline countdown*\n\n{lines}",
            parse_mode="Markdown",
        )
    except TelegramError as exc:
        # Leave the thresholds unmarked so tomorrow's sweep tries again.
        logger.error("Could not post the deadline countdown: %s", exc)
        return

    for deadline, pending in crossed:
        for days in pending:
            store.mark_deadline_alerted(deadline.id, days)
    logger.info("Posted deadline countdown for %d deadline(s)", len(crossed))


def schedule_deadline_alerts(application: Application) -> None:
    if not config.DEADLINE_ALERT_ENABLED or application.job_queue is None:
        return
    if not config.DEADLINE_ALERT_DAYS:
        logger.warning("DEADLINE_ALERT_DAYS is empty — no countdowns will be posted.")
        return
    application.job_queue.run_daily(
        alert_deadlines,
        time=dt_time(hour=config.DEADLINE_ALERT_HOUR, tzinfo=tz()),
        name="deadline-countdown",
    )
    logger.info(
        "Daily deadline countdown at %02d:00 for %s",
        config.DEADLINE_ALERT_HOUR,
        ", ".join(f"{d}d" for d in config.DEADLINE_ALERT_DAYS),
    )


def describe(reminder: store.Reminder) -> str:
    due = datetime.fromtimestamp(reminder.due_ts, tz())
    where = "you privately" if reminder.target == "dm" else (reminder.topic or "announcements")
    repeat = REPEAT_LABELS.get(reminder.repeat, "")
    return (
        f"`#{reminder.id}`  {due:%a %d %b %H:%M}{repeat}  ({where})\n"
        f"    {reminder.text}"
    )


def time_left(due: datetime, now: datetime | None = None) -> str:
    """Human countdown: '3 days', 'tomorrow', '4 hours', 'overdue by 2 days'."""
    now = now or datetime.now(tz())
    delta = due - now
    past = delta.total_seconds() < 0
    seconds = abs(delta.total_seconds())

    days, hours = int(seconds // 86400), int((seconds % 86400) // 3600)
    if days >= 1:
        amount = f"{days} day{'s' if days != 1 else ''}"
    elif hours >= 1:
        amount = f"{hours} hour{'s' if hours != 1 else ''}"
    else:
        minutes = max(1, int(seconds // 60))
        amount = f"{minutes} min"

    return f"overdue by {amount}" if past else f"in {amount}"


def describe_deadline(deadline: store.Deadline, now: datetime | None = None) -> str:
    due = datetime.fromtimestamp(deadline.due_ts, tz())
    left = time_left(due, now)
    flag = "⚠️ " if left.startswith("overdue") else ""
    return f"`#{deadline.id}`  {flag}*{deadline.name}*\n    {due:%a %d %b %H:%M} — {left}"
