"""unibot: the Uni Oldenburg study assistant Telegram bot.

The package replaces the former single 16,000-line studip_bot.py. Modules are
layered; a module only imports from modules listed *before* it at the top of
the file. The few references to a later module are imported inside the
function that needs them, which keeps the import graph free of cycles
(tests/test_package.py enforces both rules).

Mutable runtime state that several modules rebind (the Stud.IP session, the
login server, watcher flags, ...) lives in unibot.state and is always accessed
as ``state.<name>``, never imported by name, so every module sees the
current value.

Entry point: ``python studip_bot.py`` (calls unibot.app.run()).
"""

# Dependency order, lowest layer first.
MODULE_ORDER = (
    "config",       # environment, constants, logging (side effects: chdir, .env)
    "security_events",  # bounded privacy-conscious security audit records
    "db",           # SQLite document store (caches and settings)
    "state",        # mutable runtime state
    "diagnostics",  # read-only connection report for /healthcheck
    "storage",      # JSON caches, stored settings, shared HTTP session, job locks
    "preferences",  # per-student profile and preferences (one JSON per student)
    "formatting",   # text/HTML/date helpers
    "stagger",      # per-student personal check times (pure)
    "telegram_ui",  # Telegram message helpers
    "auth",         # access control, Stud.IP login, /login Mini App
    "canary",       # nightly check that the university pages still look as the parsers expect
    "studip_api",   # Stud.IP JSON:API and HTML access
    "ai",           # LLM providers, speech-to-text, text-to-speech
    "documents",    # text extraction from course files
    "weather",
    "mensa",
    "food_alarm",   # a message when a favourite dish is on the Mensa plan
    "wardrobe",
    "study_day",    # lunch break and campus travel around the free time (pure)
    "commute",      # leave-home alert for the first class (VBN journey planner)
    "schedule",     # calendar, rooms, study windows
    "whatsapp",
    "monitoring_fetch",   # watcher fetch layer: Stud.IP reads and parsing
    "monitoring_diff",    # watcher change detection (pure)
    "course_registry",    # one scan per course, rotating scanner, per-user fan-out
    "monitoring_alerts",  # watcher notification layer
    "monitoring",   # announcement/file/forum/message watchers
    "exams",
    "study_plan",
    "tasks",
    "study_week",   # calendar feed, study buddy, Sunday report
    "enrollment",
    "morning",      # morning summary and spoken plans
    "voice",        # voice notes, intents, Q&A
    "system",       # health checks, status, restart
    "menus",        # menus, callback router, wizards
    "watcher",      # background watcher loop
    "privacy",      # privacy screen: check times, check now, delete my data
    "settings_menu",  # /settings: every per-student preference on buttons
    "onboarding",   # first-run setup after sign-in: every choice on one message
    "app",          # startup and handler registration
)

# config must run before anything else: it anchors the working directory and
# loads .env, which other modules (and studip_oauth) read at import time.
from unibot import config  # noqa: E402

__all__ = ["MODULE_ORDER", "config"]
