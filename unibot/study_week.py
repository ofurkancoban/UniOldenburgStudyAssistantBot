"""Beyond the single day: the study windows as a calendar feed for the
student's phone, common free time with classmates who opted in, and the
Sunday report (free time used, deadline streak).

Part of the unibot package.
"""

from __future__ import annotations

import hashlib
import html
import io
import logging
import math
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from exam_reminder import background_stums, get_registered_exam_schedule
from studip_utils import TZ_BERLIN, format_hours
from unibot import db, state
from unibot.auth import ACTIVE, INACTIVE, NEEDS_REAUTH, acting_as, get_user_session, has_stored_login, is_user_allowed, lifecycle_state
from unibot.config import CLOUDFLARE_TUNNEL
from unibot.schedule import get_calendar_events, plan_study_day
from unibot.storage import (
    calendar_token,
    get_study_buddy_enabled,
    get_user_name,
    reset_calendar_token,
    set_study_buddy_enabled,
    task_outcomes,
    user_for_calendar_token,
)

CALENDAR_FEED_WEEKS = 2          # this week and the next
FEED_RETRY_SECONDS = 15 * 60     # after a failed timetable read the feed leaves the university alone this long
FEED_STALE_SECONDS = 7 * 86400   # the last good feed stands in for at most this long
BUDDY_MIN_MINUTES = 60           # a common window shorter than this is not worth meeting for
TASK_ON_TIME_GRACE_SECONDS = 3600  # "Done" on the deadline reminder still counts as on time
WEEKLY_REPORT_WEEKDAY, WEEKLY_REPORT_HOUR = 6, 18  # Sunday evening


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


async def plan_entries(user_id: int, week_start: date, session=None) -> list[dict]:
    """The student's study windows and lunch breaks for the planned days of one week
    (see schedule.plan_study_day), from their own timetable; [] without a
    stored login."""
    if not is_user_allowed(user_id):
        return []
    session = session or get_user_session(user_id)
    if not has_stored_login(session):
        return []
    with acting_as(user_id):
        if not db.private_context_is_current(user_id) or not is_user_allowed(user_id):
            return []
        events = await get_calendar_events(session=session, week_start=week_start, user_id=user_id) or []
        if not db.private_context_is_current(user_id) or not is_user_allowed(user_id):
            return []
        entries: list[dict] = []
        for offset in range(7):  # the weekend only when the student plans it
            plan = plan_study_day(events, week_start + timedelta(days=offset), user_id=user_id)
            entries += plan["windows"] + ([plan["lunch"]] if plan["lunch"] else [])
    return sorted(entries, key=lambda e: e["start_dt"])


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=TZ_BERLIN)


async def lecture_entries(user_id: int, week_start: date, session=None) -> list[dict]:
    """The student's lectures and seminars of one week as calendar entries, cancelled ones marked as such;
    [] without a stored login."""
    if not is_user_allowed(user_id):
        return []
    session = session or get_user_session(user_id)
    if not has_stored_login(session):
        return []
    with acting_as(user_id):
        if not db.private_context_is_current(user_id) or not is_user_allowed(user_id):
            return []
        events = await get_calendar_events(session=session, week_start=week_start, user_id=user_id) or []
        if not db.private_context_is_current(user_id) or not is_user_allowed(user_id):
            return []
    entries = []
    for ev in events:
        start, end = ev.get("start_dt"), ev.get("end_dt")
        if not start or not end or not ev.get("title") or ev["title"] == "Untitled":
            continue
        entries.append({"kind": "lecture", "title": str(ev["title"]), "location": str(ev.get("location") or ""),
                        "start_dt": _aware(start), "end_dt": _aware(end), "cancelled": bool(ev.get("is_cancelled")),
                        "event_id": str(ev.get("id") or "")})
    return entries


EXAM_ENTRY_MINUTES = 90        # StuMS gives the start only
EXAM_CACHE_SECONDS = 3 * 3600  # the exam list changes rarely and every refresh asks StuMS
_exam_cache: dict[int, tuple[float, list]] = {}


async def exam_entries(user_id: int, session=None) -> list[dict]:
    """The exams the student is registered for as calendar entries (all-day when StuMS has no time yet).
    Kept for a few hours; on any StuMS problem the last list, else none: the feed itself never fails over it."""
    cached = _exam_cache.get(user_id)
    if cached and time.monotonic() - cached[0] < EXAM_CACHE_SECONDS:
        return cached[1]
    if not is_user_allowed(user_id):
        return []
    session = session or get_user_session(user_id)
    if not has_stored_login(session):
        return []
    try:
        with acting_as(user_id), background_stums():
            exams = await get_registered_exam_schedule(session) or []
    except Exception as e:
        logging.info("Exam dates for the calendar feed unavailable: %s", type(e).__name__)
        return cached[1] if cached else []
    entries = []
    for exam in exams:
        title = str(exam.get("title") or "Exam")
        try:
            if exam.get("start_datetime"):
                start = _aware(datetime.fromisoformat(exam["start_datetime"]))
                entries.append({"kind": "exam", "title": title, "start_dt": start,
                                "end_dt": start + timedelta(minutes=EXAM_ENTRY_MINUTES), "all_day": False})
            elif exam.get("date"):
                entries.append({"kind": "exam", "title": title, "day": date.fromisoformat(exam["date"]),
                                "all_day": True})
        except (TypeError, ValueError) as ignored_error:
            logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)
    _exam_cache[user_id] = (time.monotonic(), entries)
    return entries


# ── calendar feed (iCalendar, RFC 5545) ───────────────────────────────────────
def _ics_text(value: str) -> str:
    # Normalize every newline form before escaping. Escaping LF first would
    # turn CRLF into a literal CR plus an escaped LF, leaving an invalid raw
    # control character inside the iCalendar property value.
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return (normalized.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def _ics_fold(line: str) -> list[str]:
    """Lines longer than 75 octets continue on the next line after a space."""
    out: list[str] = []
    current = ""
    for ch in line:
        if len((current + ch).encode("utf-8")) > (75 if not out else 74):
            out.append(current)
            current = ch
        else:
            current += ch
    out.append(current)
    return [out[0]] + [" " + part for part in out[1:]]


def _ics_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _ics_day(day: date) -> str:
    return day.strftime("%Y%m%d")


def _entry_day(entry: dict) -> date:
    return entry["day"] if entry.get("all_day") else entry["start_dt"].date()


def build_ics(entries: list[dict], user_id: int, now: Optional[datetime] = None) -> str:
    """An iCalendar of the student's lectures (cancelled ones marked), registered exams, study windows
    ("busy", so the phone calendar shows the time as taken) and lunch breaks."""
    stamp = _ics_time(now or datetime.now(TZ_BERLIN))
    owner = hashlib.sha256(str(user_id).encode()).hexdigest()[:12]
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//UniAssistant//Timetable//EN", "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH", "X-WR-CALNAME:UniAssistant", "X-WR-TIMEZONE:Europe/Berlin",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H",
    ]
    for e in entries:
        if e.get("kind") in ("lecture", "exam"):
            lines += _ics_event_lines(e, owner, stamp)
            continue
        if e.get("kind") == "lunch":
            summary, kind = f"🥗 Lunch at {e['mensa']}", "lunch"
            description, location = "Lunch break.", e["mensa"]
        else:
            summary = "🕒 Free time"
            kind = "study"  # keeps the event UIDs already in students' calendars
            parts = [e.get("description") or ""]
            if e.get("travel_minutes"):
                parts.append(f"Starts after {e['travel_minutes']} min travel between the campuses.")
            description = " ".join(p for p in parts if p)
            location = ""
        lines += [
            "BEGIN:VEVENT",
            f"UID:{kind}-{e['start_dt']:%Y%m%dT%H%M}-{owner}@uniassistant",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{_ics_time(e['start_dt'])}",
            f"DTEND:{_ics_time(e['end_dt'])}",
            f"SUMMARY:{_ics_text(summary)}",
            f"DESCRIPTION:{_ics_text(description)}",
            "TRANSP:OPAQUE",
            "STATUS:CONFIRMED",
        ]
        if location:
            lines.append(f"LOCATION:{_ics_text(location)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(folded for line in lines for folded in _ics_fold(line)) + "\r\n"


def _ics_event_lines(e: dict, owner: str, stamp: str) -> list[str]:
    """One lecture or exam as VEVENT lines."""
    if e["kind"] == "exam":
        uid_part = hashlib.sha256(f"{e['title']}|{_entry_day(e)}".encode()).hexdigest()[:10]
        lines = ["BEGIN:VEVENT", f"UID:exam-{uid_part}-{owner}@uniassistant", f"DTSTAMP:{stamp}"]
        if e.get("all_day"):
            lines += [f"DTSTART;VALUE=DATE:{_ics_day(e['day'])}", f"DTEND;VALUE=DATE:{_ics_day(e['day'] + timedelta(days=1))}"]
        else:
            lines += [f"DTSTART:{_ics_time(e['start_dt'])}", f"DTEND:{_ics_time(e['end_dt'])}"]
        lines += [f"SUMMARY:{_ics_text('📝 Exam: ' + e['title'])}",
                  "DESCRIPTION:" + _ics_text("You are registered for this exam." + (
                      "" if not e.get("all_day") else " The time is not set in StuMS yet.")),
                  "TRANSP:OPAQUE", "STATUS:CONFIRMED", "END:VEVENT"]
        return lines
    ident = e.get("event_id") or hashlib.sha256(e["title"].encode()).hexdigest()[:8]
    cancelled = bool(e.get("cancelled"))
    summary = ("❌ Cancelled: " if cancelled else "🎓 ") + e["title"]
    lines = ["BEGIN:VEVENT", f"UID:lecture-{ident}-{e['start_dt']:%Y%m%dT%H%M}-{owner}@uniassistant", f"DTSTAMP:{stamp}",
             f"DTSTART:{_ics_time(e['start_dt'])}", f"DTEND:{_ics_time(e['end_dt'])}",
             f"SUMMARY:{_ics_text(summary)}", f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}",
             "TRANSP:TRANSPARENT" if cancelled else "TRANSP:OPAQUE"]
    if e.get("location"):
        lines.append(f"LOCATION:{_ics_text(e['location'])}")
    return lines + ["END:VEVENT"]


async def calendar_for(user_id: int, today: Optional[date] = None) -> str:
    today = today or datetime.now(TZ_BERLIN).date()
    entries: list[dict] = []
    for week in range(CALENDAR_FEED_WEEKS):
        week_start = _week_start(today) + timedelta(weeks=week)
        entries += await plan_entries(user_id, week_start)
        try:
            entries += await lecture_entries(user_id, week_start)
        except Exception as e:  # the free time is still worth showing
            logging.info("Lectures for the calendar feed unavailable: %s", type(e).__name__)
    entries += await exam_entries(user_id)
    keep = [e for e in entries if (e["day"] if e.get("all_day") else e["end_dt"].date()) >= today]
    return build_ics(sorted(keep, key=lambda e: e["day"] if e.get("all_day") else e["start_dt"].date()), user_id)


_last_feeds: dict[int, tuple[float, str]] = {}  # user -> (built at, the last good feed)
_feed_retry_at: dict[int, float] = {}            # user -> no timetable read for the feed before this


def forget_feed(user_id: int) -> None:
    """Drop what the feed keeps in memory about a student (deleted data)."""
    for table in (_last_feeds, _feed_retry_at, _exam_cache):
        table.pop(user_id, None)


async def _feed_body(user_id: int) -> Optional[str]:
    """A fresh feed, else the last good one, else None.

    Calendar apps answer an error with a retry every minute or two, so a
    student whose sign-in ran out (or an outage) must not turn each of those
    into timetable requests to the university."""
    now = time.monotonic()
    if lifecycle_state(user_id) != NEEDS_REAUTH and now >= _feed_retry_at.get(user_id, 0.0):
        try:
            body = await calendar_for(user_id)
        except Exception as e:
            _feed_retry_at[user_id] = time.monotonic() + FEED_RETRY_SECONDS
            logging.warning("Calendar feed failed for %s: %s", user_id, e)
        else:
            _feed_retry_at.pop(user_id, None)
            return body
    last = _last_feeds.get(user_id)
    return last[1] if last and now - last[0] < FEED_STALE_SECONDS else None


async def feed_handler(request: web.Request) -> web.Response:
    """GET /cal/<token>.ics: the student's live calendar feed."""
    token = request.match_info.get("token", "").removesuffix(".ics")
    user_id = user_for_calendar_token(token)
    # a student who stopped the bot gets no background work, a feed included
    if user_id is None or not is_user_allowed(user_id) or lifecycle_state(user_id) == INACTIVE:
        return web.Response(status=404, text="Not found")
    body = await _feed_body(user_id)
    # Generating the feed awaits multiple timetable requests. The owner may
    # pause the bot, delete their data, or revoke this link while those
    # requests are in flight; do not return the already-built private feed.
    if (lifecycle_state(user_id) == INACTIVE or not is_user_allowed(user_id)
            or user_for_calendar_token(token) != user_id):
        return web.Response(status=404, text="Not found")
    if body is None:
        return web.Response(status=503, text="Try again later", headers={"Retry-After": str(FEED_RETRY_SECONDS)})
    previous = _last_feeds.get(user_id)
    if previous is None or previous[1] is not body:  # a stand-in keeps its age
        _last_feeds[user_id] = (time.monotonic(), body)
    return web.Response(text=body, content_type="text/calendar", charset="utf-8",
                        headers={"Cache-Control": "private, no-store"})


def register_calendar_feed(server) -> None:
    server.add_route("GET", "/cal/{token}", feed_handler)


def feed_url(user_id: int) -> Optional[str]:
    """The https feed link, when the web server is reachable from outside."""
    server = state.login_server
    if server is None:
        return None
    base = server.base_url()
    if not base.startswith("https://"):
        return None
    return f"{base}/cal/{calendar_token(user_id)}.ics"


def calendar_sync_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    url = feed_url(user_id)
    lines = ["📅 <b>Calendar sync</b>", "",
             "Your lectures (cancellations marked), exams you registered for, free time between classes and lunch breaks for this "
             "and the next week in your phone's calendar. <i>Keep the link private: anyone who has it sees your timetable.</i>",
             "", "📄 <b>One tap:</b> open the file below and add it to your calendar."]
    rows = [[InlineKeyboardButton("📄 Send calendar file (.ics)", callback_data="cal_sync|file")]]
    if url:
        webcal = "webcal://" + url.removeprefix("https://")
        lines += ["", "🔄 <b>Live link</b> (updates by itself):",
                  f"Apple Calendar: <code>{html.escape(webcal)}</code>",
                  f"Other apps: <code>{html.escape(url)}</code>"]
        rows.append([InlineKeyboardButton("➕ Add to Google Calendar",
                                          url="https://calendar.google.com/calendar/render?cid=" + quote(webcal, safe=""))])
        if CLOUDFLARE_TUNNEL == "quick":
            lines.append("<i>⚠️ The live link is a temporary address: it changes if the server restarts, "
                         "then use 🔑 New link or the file.</i>")
        rows.append([InlineKeyboardButton("🔑 New link (old one stops working)", callback_data="cal_sync|reset")])
    else:
        lines += ["", "<i>The live link is not available right now; the file always works.</i>"]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def handle_calendar_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """cal_sync, cal_sync|file, cal_sync|reset."""
    query = update.callback_query
    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        await query.answer("Not authorized.")
        return
    data = query.data or ""
    action = data.split("|")[1] if "|" in data else ""
    if action == "file":
        await query.answer("Preparing your calendar...")
        if not db.private_context_is_current(user_id):
            return
        body = await calendar_for(user_id)
        if (not db.private_context_is_current(user_id)
                or lifecycle_state(user_id) == INACTIVE or not is_user_allowed(user_id)):
            return
        with io.BytesIO(body.encode("utf-8")) as buffer:
            await query.message.reply_document(document=buffer, filename="uniassistant.ics",
                                               caption="📅 Open this file to add your timetable to your calendar.")
        return
    if action == "reset":
        try:
            reset_calendar_token(user_id)
        except RuntimeError:
            await query.answer("Could not save the new link. Please try again.", show_alert=True)
            return
        await query.answer("New link created")
    else:
        await query.answer()
    text, markup = calendar_sync_view(user_id)
    if action == "reset":
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# ── study buddy ───────────────────────────────────────────────────────────────
def common_windows(mine: list[dict], theirs: list[dict], min_minutes: int = BUDDY_MIN_MINUTES) -> list[dict]:
    """Overlaps of two students' study windows (lunch breaks excluded) of at
    least `min_minutes`: {"start_dt", "end_dt", "minutes"}."""
    out = []
    for a in (e for e in mine if e.get("kind") != "lunch"):
        for b in (e for e in theirs if e.get("kind") != "lunch"):
            start, end = max(a["start_dt"], b["start_dt"]), min(a["end_dt"], b["end_dt"])
            minutes = int((end - start).total_seconds() // 60)
            if minutes >= min_minutes:
                out.append({"start_dt": start, "end_dt": end, "minutes": minutes})
    return sorted(out, key=lambda w: w["start_dt"])


def buddy_candidates(user_id: int) -> list[tuple[int, list[str]]]:
    """Other students who opted in and share at least one course with this
    one: [(user_id, shared course names)]."""
    if not get_study_buddy_enabled(user_id):
        return []
    mine = state.user_courses_map.get(user_id) or {}
    out = []
    for other, courses in state.user_courses_map.items():
        if other == user_id or not is_user_allowed(other) or lifecycle_state(other) == INACTIVE \
                or not get_study_buddy_enabled(other):
            continue  # a student who stopped the bot is not shown to classmates
        shared = sorted({mine[cid] for cid in mine.keys() & (courses or {}).keys()})
        if shared:
            out.append((other, shared))
    return out


async def study_buddy_matches(user_id: int, week_start: date, after: Optional[datetime] = None) -> list[dict]:
    with acting_as(user_id):
        if not db.private_context_is_current(user_id):
            return []
        return await _study_buddy_matches(user_id, week_start, after)


async def _study_buddy_matches(user_id: int, week_start: date, after: Optional[datetime] = None) -> list[dict]:
    """[{"user_id", "name", "courses", "windows"}] of opted-in classmates with
    common free time in that week (only windows ending after `after`)."""
    if (not db.private_context_is_current(user_id) or lifecycle_state(user_id) == INACTIVE):
        return []
    candidates = buddy_candidates(user_id)
    if not candidates:
        return []
    mine = await plan_entries(user_id, week_start)
    if (not db.private_context_is_current(user_id) or lifecycle_state(user_id) == INACTIVE):
        return []
    matches = []
    for other, shared in candidates:
        if (not is_user_allowed(other) or lifecycle_state(other) != ACTIVE
                or not get_study_buddy_enabled(other)):
            continue
        # Keep the classmate's generation bound across the network wait. If
        # they delete their data and /start reactivates the account before
        # this request finishes, the old timetable must not be used in a new
        # match just because the lifecycle is active again.
        with acting_as(other):
            if (not db.private_context_is_current(other) or not is_user_allowed(other)
                    or lifecycle_state(other) != ACTIVE or not get_study_buddy_enabled(other)):
                continue
            their_entries = await plan_entries(other, week_start)
            if (not db.private_context_is_current(other) or not is_user_allowed(other)
                    or lifecycle_state(other) != ACTIVE or not get_study_buddy_enabled(other)):
                continue
        if (not db.private_context_is_current(user_id) or lifecycle_state(user_id) == INACTIVE):
            return []
        windows = common_windows(mine, their_entries)
        if after is not None:
            windows = [w for w in windows if w["end_dt"] > after]
        if windows:
            matches.append({"user_id": other, "name": get_user_name(other) or "A classmate",
                            "courses": shared, "windows": windows})
    return matches


def format_buddy_lines(matches: list[dict], limit: int = 3) -> list[str]:
    lines = []
    for m in matches:
        first = html.escape(str(m["name"]).split()[0])
        lines.append(f"👥 <b>Common free time with {first}</b> ({html.escape(', '.join(m['courses'][:2]))}):")
        for w in m["windows"][:limit]:
            lines.append(f"   • {w['start_dt']:%a %H:%M}–{w['end_dt']:%H:%M} ({format_hours(w['minutes'])})")
    return lines


async def study_buddy_view(user_id: int, now: Optional[datetime] = None) -> tuple[str, InlineKeyboardMarkup]:
    now = now or datetime.now(TZ_BERLIN)
    enabled = get_study_buddy_enabled(user_id)
    lines = ["👥 <b>Study Buddy</b>", "",
             "Find common free time with classmates from your courses who use the bot too.",
             "<i>Only the free windows you share are shown to each other, never your timetable. "
             "Both of you have to turn this on.</i>",
             "<i>A classmate who turned it on can see your first name, up to two courses you share "
             "and the times you are both free. Turn it off to disappear from their list.</i>", "",
             f"Status: {'✅ On' if enabled else '🔲 Off'}"]
    if enabled:
        matches = await study_buddy_matches(user_id, _week_start(now.date()), after=now)
        lines += [""] + (format_buddy_lines(matches) or ["No common free time with an opted-in classmate this week yet."])
    rows = [[InlineKeyboardButton("🔲 Turn off" if enabled else "✅ Turn on", callback_data="buddy|toggle")]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def handle_study_buddy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """buddy (show) and buddy|toggle."""
    query = update.callback_query
    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        await query.answer("Not authorized.")
        return
    toggle = query.data == "buddy|toggle"
    if toggle:
        try:
            set_study_buddy_enabled(user_id, not get_study_buddy_enabled(user_id))
        except RuntimeError:
            await query.answer("Could not save this preference. Please try again.", show_alert=True)
            return
        await query.answer()
    else:
        await query.answer()
    text, markup = await study_buddy_view(user_id)
    if not db.private_context_is_current(user_id):
        return
    if toggle:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# ── Sunday report ─────────────────────────────────────────────────────────────
def deadline_weeks(outcomes: list[dict], now: datetime) -> dict[date, dict]:
    """Per week (its Monday) of a deadline: {"on_time", "missed": [texts]}.
    Deadlines still ahead (or within the grace) are left out."""
    weeks: dict[date, dict] = {}
    for o in outcomes:
        try:
            due = datetime.fromisoformat(o["due"])
            if due.tzinfo is None:
                due = due.replace(tzinfo=TZ_BERLIN)
            else:
                due = due.astimezone(TZ_BERLIN)
        except (KeyError, TypeError, ValueError):
            continue
        late_after = due.timestamp() + TASK_ON_TIME_GRACE_SECONDS
        done = o.get("done")
        try:
            done_ts = float(done) if done is not None and not isinstance(done, bool) else None
        except (TypeError, ValueError, OverflowError):
            done_ts = None
        if done_ts is not None and not math.isfinite(done_ts):
            done_ts = None
        if done_ts is None and now.timestamp() <= late_after:
            continue  # still open, not late yet
        week = weeks.setdefault(_week_start(due.date()), {"on_time": 0, "missed": []})
        if done_ts is not None and done_ts <= late_after:
            week["on_time"] += 1
        else:
            week["missed"].append(o.get("text") or "a deadline")
    return weeks


def deadline_streak(outcomes: list[dict], now: datetime) -> tuple[int, list[str]]:
    """(weeks in a row, up to this one, with every deadline done on time;
    the deadlines missed this week). Weeks without deadlines don't break it."""
    weeks = deadline_weeks(outcomes, now)
    this_week = _week_start(now.date())
    missed_now = weeks.get(this_week, {}).get("missed", [])
    streak = 0
    for monday in sorted((w for w in weeks if w <= this_week), reverse=True):
        if weeks[monday]["missed"]:
            break
        streak += 1
    return streak, missed_now


async def weekly_report(user_id: int, now: Optional[datetime] = None) -> Optional[str]:
    with acting_as(user_id):
        if not db.private_context_is_current(user_id):
            return None
        return await _weekly_report(user_id, now)


async def _weekly_report(user_id: int, now: Optional[datetime] = None) -> Optional[str]:
    """The Sunday mini report: this week's free time between classes, the
    deadline streak and next week's common free time with study buddies."""
    now = now or datetime.now(TZ_BERLIN)
    monday = _week_start(now.date())
    windows = [e for e in await plan_entries(user_id, monday) if e.get("kind") != "lunch"]
    if not db.private_context_is_current(user_id):
        return None
    free = sum(w["duration_minutes"] for w in windows)

    lines = [f"📊 <b>Weekly report</b> ({monday:%d.%m}–{monday + timedelta(days=6):%d.%m})", ""]
    if free:
        lines.append(f"⏳ Free time between classes this week: <b>{format_hours(free)}</b>")
    else:
        lines.append("⏳ No free time between classes this week.")

    streak, missed = deadline_streak(task_outcomes(user_id), now)
    if missed:
        lines.append(f"⚠️ {len(missed)} deadline(s) missed this week: " + html.escape("; ".join(missed[:3])))
    elif streak >= 2:
        lines.append(f"🔥 {streak} weeks in a row with every deadline done on time! ({streak}-week streak)")
    elif streak == 1:
        lines.append("✅ Every deadline this week done on time.")

    buddies = await study_buddy_matches(user_id, monday + timedelta(days=7))
    if not db.private_context_is_current(user_id):
        return None
    if buddies:
        lines += ["", "<b>Next week</b>"] + format_buddy_lines(buddies, limit=2)
    return "\n".join(lines)


def weekly_report_due(now: datetime) -> bool:
    return now.weekday() == WEEKLY_REPORT_WEEKDAY and now.hour >= WEEKLY_REPORT_HOUR
