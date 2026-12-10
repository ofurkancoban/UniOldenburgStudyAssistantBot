"""Mutable runtime state shared across modules (sessions, servers, watcher flags).

Part of the unibot package (split out of the former single-file studip_bot.py).
"""

import asyncio
import logging
import subprocess
from datetime import datetime
from typing import Any, Optional

import aiohttp

from studip_login_server import LoginServer
from studip_session import StudIPSession
from studip_tunnel import QuickTunnel


_background_tasks: set = set()


def spawn(coro, name: Optional[str] = None) -> asyncio.Task:
    """asyncio.create_task that keeps a reference until the task ends (the
    loop holds only a weak one, so an unreferenced task can vanish) and
    logs an exception instead of losing it."""
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if not t.cancelled() and (exc := t.exception()) is not None:
            logging.error(
                "Background task %s failed", t.get_name(),
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    task.add_done_callback(_done)
    return task


last_full_check_time: Optional[datetime] = None
global_scan_count = 0
# ── global runtime state ───────────────────────────────────────────────────────
global_session: Optional[StudIPSession] = None
user_sessions: dict[int, StudIPSession] = {}
global_watcher_paused = False
message_poll_task: Optional[asyncio.Task] = None  # see message_poll_loop
session_keepalive_task: Optional[asyncio.Task] = None  # see session_keepalive_loop
unified_watcher_task: Optional[asyncio.Task] = None
scheduled_jobs_task: Optional[asyncio.Task] = None
deadline_reminders_task: Optional[asyncio.Task] = None
watcher_controller_running = False
courses_map: dict[str, str] = {}  # cid -> course_name
courses_map_complete = False  # latest watcher course map did not omit a semester on fetch failure
user_courses_map: dict[int, dict[str, str]] = {}  # user_id -> {cid: course_name}
course_watch_plan_complete = False  # latest watched_courses() plan includes every active signed-in user's course list


_shared_http_session: Optional[aiohttp.ClientSession] = None

# Handle to the WhatsApp microservice subprocess, set once it's spawned in __main__.
# Referenced by restart_command() so a self-restart can shut it down cleanly first.
wa_process: Optional[subprocess.Popen] = None
_login_failure_notified = False


# ── web / Mini App login ──────────────────────────────────────────────────────
login_server: Optional[LoginServer] = None
quick_tunnel: Optional[QuickTunnel] = None
_menu_app: Any = None  # telegram.ext.Application, set at startup
on_signed_in: Any = None  # async (bot, user_id, session) run after a student signs in; set by the app (first-run setup)
_last_notified_studip_cookie: Optional[str] = None
operator_contact: Optional[str] = None  # the primary administrator's @username, see auth.operator_contact


_courses_map_built_with_prev: Optional[bool] = None  # tracks whether the shared courses_map currently reflects the watch_previous_semester preference == True/False, so it's rebuilt only when that's actually changed
_courses_map_refreshed_at: float = 0.0  # last successful watcher course-list rebuild
_studip_api_user_id: Optional[str] = None
_studip_user_profile: Optional[dict] = None
_studip_api_semester_starts: Optional[dict] = None  # {semester_id: start datetime}
_studip_api_current_semester: Optional[str] = None
_studip_api_semesters_refreshed_at = 0.0

# Today's prepared summary ({"date": "YYYY-MM-DD", "data": <prepare_morning_summary result>})
# and the task that delivers it at MORNING_SUMMARY_HOUR. In memory only: if
# the bot restarts in between, the watcher just prepares it again.
_prepared_morning: dict = {}  # "YYYY-MM-DD#HH:MM" -> prepared summary of that morning slot
_morning_delivery_tasks: dict = {}  # "YYYY-MM-DD#HH:MM" -> task sending that slot at its time
_morning_delivery_data: dict = {}  # same key -> data retained by the delivery task


# ──────────────────────────────────────────────────────────────────────────────
#  CALLBACK ROUTER + REPLY KEYBOARD + MAIN BOT LOOP
# ──────────────────────────────────────────────────────────────────────────────
# Separate pause control for each watcher:
_gwdg_blocked_until = 0.0

# cid -> set of telegram ids taking that course (built by monitoring.watched_courses)
course_members: dict = {}
