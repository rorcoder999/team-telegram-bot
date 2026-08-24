"""Formatting helpers for tracked tasks."""

from __future__ import annotations

from datetime import datetime

import store
from agent import tz


def describe(task: store.Task, now: datetime | None = None) -> str:
    now = now or datetime.now(tz())
    parts = [f"`#{task.id}`"]

    if task.due_ts:
        due = datetime.fromtimestamp(task.due_ts, tz())
        overdue = "  ⚠️ overdue" if due < now else ""
        parts.append(f"{due:%a %d %b %H:%M}{overdue}")

    if task.assignee:
        parts.append(f"*{task.assignee}*")

    header = "  ".join(parts)
    return f"{header}\n    {task.text}"


def summarise_overdue(tasks: list[store.Task]) -> str:
    lines = "\n".join(describe(t) for t in tasks)
    plural = "task is" if len(tasks) == 1 else "tasks are"
    return f"⚠️ *{len(tasks)} {plural} overdue*\n\n{lines}"
