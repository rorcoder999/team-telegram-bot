"""Configuration loaded from the environment (.env)."""

import logging
import logging.handlers
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "bot.log"

load_dotenv(BASE_DIR / ".env")

BOT_NAME = os.getenv("BOT_NAME", "TeamBot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
_raw_group_chat_id = os.getenv("GROUP_CHAT_ID")
GROUP_CHAT_ID = int(_raw_group_chat_id) if _raw_group_chat_id else None

# Forum topic (message_thread_id) for each section of the group.
TOPIC_IDS = {
    "announcements": 2,
    "hardware": 3,
    "software": 4,
    "cad": 5,
    "docs": 7,
    "random": 8,
}

TOPIC_BY_ID = {thread_id: name for name, thread_id in TOPIC_IDS.items()}

# Steers the model per topic, so a CAD question is not answered like a
# software one. Falls back to GENERAL_PROMPT off-topic.
TOPIC_PROMPTS = {
    "announcements": "Keep it crisp and factual, like a team notice board.",
    "hardware": (
        "You are helping with electronics and drone hardware: components, wiring, "
        "power budgets, sensors, motors, ESCs, PCB and bring-up debugging. "
        "Give concrete part numbers and numbers with units where you can."
    ),
    "software": (
        "You are helping with software: firmware, flight control, embedded C/C++, "
        "Python, ROS, build systems and debugging. Prefer working code over prose, "
        "and say plainly when something is version-specific."
    ),
    "cad": (
        "You are helping with mechanical design and CAD: SolidWorks/Fusion modelling, "
        "tolerances, materials, 3D printing and machining, structural trade-offs. "
        "Give dimensions and materials explicitly."
    ),
    "docs": (
        "You are helping write and review documentation: reports, specs, submissions. "
        "Be precise, structured, and terse. Flag anything that reads as unsupported."
    ),
    "random": "Be helpful and conversational. Keep it short.",
}

GENERAL_PROMPT = (
    "You are {bot_name}, the assistant in an engineering team's Telegram group. "
    "Answer accurately and concisely. Say when you are unsure rather than guessing. "
    "Telegram messages are short — avoid long preambles, prefer bullets and code "
    "blocks. Never exceed roughly 3000 characters."
)

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# --- DeepSeek ---------------------------------------------------------------
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
DEEPSEEK_TIMEOUT_S = float(os.getenv("DEEPSEEK_TIMEOUT_S", "90"))
MAX_ANSWER_TOKENS = int(os.getenv("MAX_ANSWER_TOKENS", "900"))

# Conversation turns kept per (chat, topic) for free-form replies.
MAX_CONTEXT_TURNS = int(os.getenv("MAX_CONTEXT_TURNS", "8"))
# Seconds a user must wait between AI calls. 0 disables.
AI_COOLDOWN_S = float(os.getenv("AI_COOLDOWN_S", "5"))
# Messages retained per topic for /summary.
SUMMARY_WINDOW = int(os.getenv("SUMMARY_WINDOW", "200"))

DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "bot.db")))

# Telegram user ids allowed to run /announce. Empty = group admins only.
_raw_admins = os.getenv("ADMIN_USER_IDS", "")
ADMIN_USER_IDS = {
    int(part) for part in _raw_admins.replace(" ", "").split(",") if part.strip()
}

AI_ENABLED = bool(DEEPSEEK_API_KEY)

# Forward a summary to ADMIN_USER_IDS when somebody else DMs the bot, so you
# can see what the team is asking it and what it did in response.
ADMIN_NOTIFY = os.getenv("ADMIN_NOTIFY", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

# --- Agent ------------------------------------------------------------------
# Casual DMs are routed through a tool-calling agent that can draft
# announcements and schedule reminders.
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata").strip()

# When false (default) every outward action is shown to you with
# Confirm/Cancel buttons first. Setting this true lets the agent post to the
# group without asking — a misread message then reaches the whole team.
AGENT_AUTOCONFIRM = os.getenv("AGENT_AUTOCONFIRM", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
# Minutes before a reminder's due time to also send a heads-up. 0 disables.
REMINDER_LEAD_MINUTES = int(os.getenv("REMINDER_LEAD_MINUTES", "0"))

# A one-off reminder missed by more than this is dropped rather than delivered
# late — "standup is at 9am today" arriving at 3pm is misinformation, not a late
# nudge. Two hours is about the limit of usefulness for a timed reminder.
STALE_REMINDER_HOURS = int(os.getenv("STALE_REMINDER_HOURS", "2"))

# Daily nudge listing overdue tasks. Off by default — it posts to the group
# without anyone approving it, so it should be a deliberate choice.
TASK_NAG_ENABLED = os.getenv("TASK_NAG_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
TASK_NAG_HOUR = int(os.getenv("TASK_NAG_HOUR", "9"))
TASK_NAG_TOPIC = os.getenv("TASK_NAG_TOPIC", "announcements").strip()

# --- Deadline countdown -----------------------------------------------------
# Tracked deadlines are otherwise silent: you only see them if someone runs
# /deadlines. This posts a countdown as each milestone approaches. Off by
# default for the same reason as the task nag — it posts unprompted.
DEADLINE_ALERT_ENABLED = os.getenv("DEADLINE_ALERT_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
DEADLINE_ALERT_HOUR = int(os.getenv("DEADLINE_ALERT_HOUR", "9"))
DEADLINE_ALERT_TOPIC = os.getenv("DEADLINE_ALERT_TOPIC", "announcements").strip()

# Days-before-due at which to speak up. Each fires at most once per deadline;
# 0 means the morning of the day it is due.
DEADLINE_ALERT_DAYS = sorted(
    {
        int(part)
        for part in os.getenv("DEADLINE_ALERT_DAYS", "7,3,1,0").replace(" ", "").split(",")
        if part.strip().lstrip("-").isdigit() and int(part) >= 0
    },
    reverse=True,
)

# --- Scheduled digest -------------------------------------------------------
# A recurring summary of what moved in each topic, so nobody has to remember
# to run /summary. Off by default; posts unprompted.
DIGEST_ENABLED = os.getenv("DIGEST_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "18"))
# Which topics get digested, comma separated. Blank means every topic in
# TOPIC_IDS that has enough traffic.
_raw_digest_topics = os.getenv("DIGEST_TOPICS", "").strip()
DIGEST_TOPICS = [t for t in _raw_digest_topics.replace(" ", "").split(",") if t]
# Where the digest is posted. Blank posts each topic's digest into that topic.
DIGEST_TOPIC = os.getenv("DIGEST_TOPIC", "").strip()
# Messages considered per topic, and the minimum needed to bother posting.
DIGEST_MESSAGES = int(os.getenv("DIGEST_MESSAGES", "60"))
DIGEST_MIN_MESSAGES = int(os.getenv("DIGEST_MIN_MESSAGES", "5"))

# --- Document memory --------------------------------------------------------
# Keep the text extracted from uploads so /search can find it later. The text
# is already in memory to answer the question; this just persists it.
DOC_MEMORY_ENABLED = os.getenv("DOC_MEMORY_ENABLED", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
# Characters stored per document. SQLite handles far more, but this bounds
# growth on the board's eMMC.
DOC_TEXT_LIMIT = int(os.getenv("DOC_TEXT_LIMIT", "200000"))
# Results shown per section of /search.
SEARCH_LIMIT = int(os.getenv("SEARCH_LIMIT", "8"))


# Post a "bot is online" message to the group on startup.
STARTUP_NOTIFY = os.getenv("STARTUP_NOTIFY", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
# Which topic that message lands in; blank sends it to the group's General topic.
STARTUP_TOPIC = os.getenv("STARTUP_TOPIC", "announcements").strip()


def validate() -> None:
    """Fail fast when required settings are missing."""
    missing = [
        name
        for name, value in (
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("GROUP_CHAT_ID", _raw_group_chat_id),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Missing required environment variables: "
            + ", ".join(missing)
            + ". Copy .env.example to .env and fill them in."
        )


def setup_logging() -> None:
    """Log to both a rotating file and the console."""
    LOG_DIR.mkdir(exist_ok=True)

    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    console_handler = logging.StreamHandler()

    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        handlers=[file_handler, console_handler],
    )

    # httpx logs every getUpdates request at INFO; too noisy for long polling.
    logging.getLogger("httpx").setLevel(logging.WARNING)
