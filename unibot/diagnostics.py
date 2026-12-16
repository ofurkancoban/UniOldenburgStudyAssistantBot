"""Connection diagnostics for the admin /healthcheck: request counters per
university host, throttle cooldowns, Cloudflare Worker routing and the sign-in
state of every user session. Read-only: nothing here sends a request."""

from __future__ import annotations

import html
import logging
import json
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Iterable, Optional

from studip_http import THROTTLE
from studip_utils import TZ_BERLIN
from studip_http import uni_proxy_reachable
from studip_session import worker_status
from unibot import db, state
from unibot.config import PROJECT_ROOT


def _session_line(uid, sess) -> str:
    jar = getattr(getattr(sess, "session", None), "cookie_jar", None)
    hosts = {c["domain"].lstrip(".") for c in jar} if jar is not None else set()
    studip = "✅" if any(h.startswith("elearning.") for h in hosts) else "❌"
    verified_at = sess.stums.verified_at
    if verified_at:
        stums = f"✅ {int((time.time() - verified_at) // 60)} min ago"
    else:
        # verified_at lives in memory: after a restart it is empty until the
        # next StuMS check (every few hours) signs in again
        stums = "not checked since restart"
    paused = sess.stums.blocked_until - time.time()
    if paused > 0:
        stums += f" (paused {int(paused // 60) + 1} min)"
    state_label = "signed out" if getattr(sess, "explicitly_logged_out", False) else "active"
    watcher = " 👁" if sess is state.global_session else ""
    return (f"• <code>{html.escape(str(uid))}</code>{watcher}: {state_label}, "
            f"Stud.IP cookie {studip}, StuMS {stums}")


def _worker_usage_line(worker: dict) -> str:
    used, limit = worker["requests_today"], worker["daily_limit"]
    share = used / limit if limit else 0.0
    icon = "🔴" if share >= 0.9 else "🟠" if share >= 0.7 else "☁️"
    return f"{icon} Worker requests today (UTC): {used} of {limit} ({share:.0%}); the free plan stops answering at the limit"


def connection_report() -> list[str]:
    """HTML lines for the admin part of /healthcheck."""
    lines = ["🌐 <b>University connections</b> (since start)"]
    if not THROTTLE.stats:
        lines.append("• no requests yet")
    for host in sorted(THROTTLE.stats):
        c = THROTTLE.stats[host]
        line = (f"• {html.escape(host)}: {c['requests']} req, {c['ok']} ok, "
                f"{c['throttled']} throttled, {c['server_errors']} 5xx, {c['network_errors']} network")
        cooldown = THROTTLE.cooldown_remaining(host)
        if cooldown > 0:
            line += f" ⏸ cooldown {int(cooldown)} s"
        lines.append(line)

    proxy_up = uni_proxy_reachable()
    if proxy_up is not None:
        lines.append("🛡️ University proxy: " + ("✅ reachable (the server address is hidden)" if proxy_up
                                              else "🔴 NOT reachable, university requests fail until it is back"))
    worker = worker_status()
    if proxy_up is not None:
        pass  # the proxy replaces the Worker
    elif not worker["configured"]:
        lines.append("☁️ Cloudflare Worker: not configured (direct requests)")
    elif worker["down_for"] > 0:
        lines.append(f"☁️ Cloudflare Worker: ⚠️ down, direct requests for {int(worker['down_for'] // 60) + 1} min "
                     f"({worker['failovers']} failovers)")
    else:
        lines.append(f"☁️ Cloudflare Worker: ✅ in use ({worker['failovers']} failovers since start)")
    if worker["refused_hosts"]:
        lines.append("☁️ Refused by the worker: " + ", ".join(worker["refused_hosts"]))
    if worker["configured"]:
        lines.append(_worker_usage_line(worker))

    sessions = {uid: s for uid, s in state.user_sessions.items() if s is not None}
    lines.append(f"👥 <b>Sessions</b> ({len(sessions)})")
    for uid, sess in sorted(sessions.items(), key=lambda kv: str(kv[0])):
        lines.append(_session_line(uid, sess))
    if state.global_session is not None and state.global_session not in sessions.values():
        lines.append(_session_line("watcher", state.global_session))
    return lines


# ── daily digest ──────────────────────────────────────────────────────────────
# One summary per day for the admins: what went wrong in the last 24 hours
# (error/warning log lines), how the university hosts answered since the last
# digest, Cloudflare Worker failovers and the sign-in state of every session.

_LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (ERROR|WARNING|CRITICAL) \| (.*)$")
DIGEST_TOP_MESSAGES = 5


def _normalise_message(message: str) -> str:
    """Group log lines that differ only in numbers (ids, counts, times)."""
    # HTTP status codes stay readable ("HTTP 401"), other numbers are grouped
    text = re.sub(r"(?<!HTTP )\b\d+", "#", message.strip())
    return text[:120]


def scan_log_problems(paths: Iterable[str], since: datetime) -> dict[str, Counter]:
    """Count ERROR/WARNING lines newer than `since` in the given log files,
    keyed by level, grouped by normalised message. Missing files are skipped;
    traceback continuation lines carry no prefix and are ignored."""
    counts: dict[str, Counter] = {"ERROR": Counter(), "WARNING": Counter()}
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    m = _LOG_LINE.match(line.rstrip("\n"))
                    if not m:
                        continue
                    try:
                        stamp = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        continue
                    if stamp < since:
                        continue
                    level = "ERROR" if m.group(2) == "CRITICAL" else m.group(2)
                    counts[level][_normalise_message(m.group(3))] += 1
        except OSError:
            continue
    return counts


def traffic_snapshot() -> dict:
    """Current cumulative counters, stored so the next digest can show deltas."""
    return {
        "hosts": {host: dict(c) for host, c in THROTTLE.stats.items()},
        "failovers": worker_status()["failovers"],
    }


def _delta(now: dict, before: dict) -> dict:
    """Counter growth since `before`. A counter that shrank means the bot
    restarted in between, so the current value is the growth since then."""
    out = {}
    for key, value in now.items():
        prev = before.get(key, 0)
        out[key] = value - prev if value >= prev else value
    return out


def backup_line(backup_dir: Optional[str] = None, now: Optional[float] = None) -> str:
    """The newest database backup, flagged when it is older than two days."""
    backup_dir = backup_dir or os.path.join(PROJECT_ROOT, db.BACKUP_DIR)
    try:
        names = sorted(f for f in os.listdir(backup_dir) if f.startswith("bot_data_") and f.endswith(".sqlite3.gz"))
    except OSError:
        names = []
    if not names:
        return "💾 Database backup: ⚠️ none yet"
    path = os.path.join(backup_dir, names[-1])
    now_ts = time.time() if now is None else now
    age_hours = (now_ts - os.path.getmtime(path)) / 3600
    size_mb = os.path.getsize(path) / (1024 * 1024)
    flag = "⚠️" if age_hours > 48 else "✅"
    return f"💾 Database backup: {flag} {names[-1]} ({size_mb:.1f} MB, {len(names)} kept)"


OFFSITE_STATUS_FILE = "offsite_status.json"
OFFSITE_STALE_HOURS = 36


def offsite_backup_status(backup_dir: Optional[str] = None, now: Optional[float] = None) -> Optional[tuple[bool, str]]:
    """(ok, detail) of the encrypted Google Drive copy that scripts/offsite_backup.sh makes every night,
    or None when that job was never set up (no status file)."""
    backup_dir = backup_dir or os.path.join(PROJECT_ROOT, db.BACKUP_DIR)
    path = os.path.join(backup_dir, OFFSITE_STATUS_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            status = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False, "the status file is unreadable"
    now_ts = time.time() if now is None else now
    try:
        age_hours = (now_ts - float(status["at"])) / 3600
    except (KeyError, TypeError, ValueError):
        return False, "the status file has no time"
    if not status.get("ok"):
        return False, f"the last upload failed ({str(status.get('detail') or 'no reason given')[:120]})"
    if age_hours > OFFSITE_STALE_HOURS:
        return False, f"the last upload was {age_hours:.0f} hours ago"
    return True, f"{status.get('files', 0)} encrypted file(s) on Drive, last upload {age_hours:.0f} h ago"


def offsite_line(backup_dir: Optional[str] = None, now: Optional[float] = None) -> Optional[str]:
    status = offsite_backup_status(backup_dir, now)
    if status is None:
        return None
    ok, detail = status
    return f"☁️ Off-site backup (Google Drive): {'✅' if ok else '⚠️'} {detail}"


# ── restarts ──────────────────────────────────────────────────────────────────
RESTART_LOG = "restart_log.json"
RESTART_LOG_KEEP = 200


def current_commit(root: Optional[str] = None) -> Optional[str]:
    """The checked out commit, read from .git without running git; None
    outside a checkout."""
    git = os.path.join(root or PROJECT_ROOT, ".git")
    try:
        with open(os.path.join(git, "HEAD"), encoding="utf-8") as fh:
            head = fh.read().strip()
        if not head.startswith("ref: "):
            return head or None
        ref = head[5:]
        ref_path = os.path.join(git, ref)
        if os.path.exists(ref_path):
            with open(ref_path, encoding="utf-8") as fh:
                return fh.read().strip() or None
        with open(os.path.join(git, "packed-refs"), encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except OSError as ignored_error:
        logging.info("Ignored a failed best-effort step: %s: %s", type(ignored_error).__name__, ignored_error)
    return None


def _restart_log() -> list:
    try:
        data = db.load(RESTART_LOG) if db.exists(RESTART_LOG) else []
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        logging.warning("Ignoring malformed restart log: expected a list")
        return []
    valid = [entry for entry in data
             if isinstance(entry, dict)
             and isinstance(entry.get("ts"), (int, float))
             and not isinstance(entry.get("ts"), bool)]
    if len(valid) != len(data):
        logging.warning("Ignored %s malformed restart-log entries", len(data) - len(valid))
    return valid


def record_start(now_ts: Optional[float] = None, commit: Optional[str] = None) -> None:
    """Log this process start with the commit it runs (see restart_line)."""
    log = _restart_log()
    timestamp = time.time() if now_ts is None else now_ts
    log.append({"ts": int(timestamp), "commit": commit if commit is not None else current_commit()})
    db.save(RESTART_LOG, log[-RESTART_LOG_KEEP:])


def restart_line(now_ts: Optional[float] = None) -> str:
    """Starts in the last 24 h: a start on a new commit is a deploy, one on
    the same commit as the run before it a crash or a manual restart."""
    now_ts = time.time() if now_ts is None else now_ts
    log = _restart_log()
    recent = [(i, e) for i, e in enumerate(log) if e["ts"] >= now_ts - 86400]
    if not recent:
        return "🔄 No restarts in the last 24 h"
    unexpected = [e for i, e in recent if i > 0 and e.get("commit") and e.get("commit") == log[i - 1].get("commit")]
    if not unexpected:
        return f"🔄 Restarts (24 h): {len(recent)}, all deploys ✅"
    times = ", ".join(datetime.fromtimestamp(e["ts"], TZ_BERLIN).strftime("%H:%M") for e in unexpected)
    return (f"🔄 Restarts (24 h): {len(recent)}, {len(recent) - len(unexpected)} deploys, "
            f"⚠️ {len(unexpected)} on the same commit (crash or manual restart at {times})")


def daily_digest(now: datetime, log_paths: Iterable[str], previous: Optional[dict] = None) -> list[str]:
    """HTML lines of the admin daily digest. `now` is naive local time, like
    the log timestamps; `previous` is the traffic_snapshot() of the last digest."""
    previous = previous or {}
    lines = [f"🩺 <b>Daily health digest</b> ({now.strftime('%Y-%m-%d %H:%M')})"]

    problems = scan_log_problems(log_paths, now - timedelta(hours=24))
    errors, warnings = problems["ERROR"], problems["WARNING"]
    total_errors, total_warnings = sum(errors.values()), sum(warnings.values())
    if not total_errors and not total_warnings:
        lines.append("✅ No errors or warnings in the last 24 h")
    else:
        lines.append(f"📋 Last 24 h: {total_errors} errors, {total_warnings} warnings")
        for label, counter in (("❌", errors), ("⚠️", warnings)):
            for message, n in counter.most_common(DIGEST_TOP_MESSAGES):
                lines.append(f"{label} {n}× <code>{html.escape(message)}</code>")

    current = traffic_snapshot()
    prev_hosts = previous.get("hosts", {})
    lines.append("🌐 <b>University requests</b> (since the last digest)")
    shown = False
    for host in sorted(current["hosts"]):
        d = _delta(current["hosts"][host], prev_hosts.get(host, {}))
        if not d.get("requests"):
            continue
        shown = True
        lines.append(f"• {html.escape(host)}: {d.get('requests', 0)} req, {d.get('throttled', 0)} throttled, "
                     f"{d.get('server_errors', 0)} 5xx, {d.get('network_errors', 0)} network")
    if not shown:
        lines.append("• no requests")

    failovers = _delta({"f": current["failovers"]}, {"f": previous.get("failovers", 0)})["f"]
    worker = worker_status()
    if worker["configured"]:
        state_label = "⚠️ down" if worker["down_for"] > 0 else "✅ up"
        lines.append(f"☁️ Cloudflare Worker: {state_label}, {failovers} failovers since the last digest")
        lines.append(_worker_usage_line(worker))

    lines.append(backup_line())
    offsite = offsite_line()
    if offsite:
        lines.append(offsite)
    lines.append(restart_line())

    sessions = {uid: s for uid, s in state.user_sessions.items() if s is not None}
    lines.append(f"👥 <b>Sessions</b> ({len(sessions)})")
    for uid, sess in sorted(sessions.items(), key=lambda kv: str(kv[0])):
        lines.append(_session_line(uid, sess))
    return lines


# ── the short daily report ────────────────────────────────────────────────────
# The digest above holds everything; the admins get only this: what needs them,
# in plain words, with the digest behind a "Details" button.

DIGEST_DETAILS_KEY = "daily_digest_details"  # general cache: the full digest behind the report's button
DIGEST_DETAILS_CALLBACK = "admin_digest_details"

_STUMS_SIGNIN_MARKERS = ("StuMS checks for", "StuMS needs a fresh university sign-in", "StuMS sign-in stopped",
                         "Interactive login required", "Max redirect depth reached at https://auth.",
                         "StuMS refused", "StuMS session check failed")
_CALENDAR_MARKERS = ("check_calendar_reminders", "Calendar reminders failed")
_UNREACHABLE_MARKERS = ("Connection refused", "Host unreachable", "TimeoutError", "Cannot connect", "timed out",
                        "Couldn't connect to proxy", "Network unreachable", "Server disconnected")
_TELEGRAM_MARKERS = ("Exception happened while polling for updates",)
TELEGRAM_DROPS_WORTH_A_LINE = 20  # a few dropped polls a day are normal
# Failed requests while the university (or the proxy to it) is briefly away: every
# job tries again on its own, so only an outage of about a quarter of an hour
# (the calendar reminders alone fail about 4 times a minute) is worth a line.
UNREACHABLE_WORTH_A_LINE = 60
_CALENDAR_DUPLICATE = "Calendar reminders failed for"  # repeats the error just logged


def _problem_kind(message: str) -> str:
    if any(marker in message for marker in _UNREACHABLE_MARKERS):
        return "unreachable"
    # a refused session (HTTP 401) is a sign-in matter, told per student
    if "HTTP 401" in message or any(marker in message for marker in _STUMS_SIGNIN_MARKERS):
        return "stums"
    if any(marker in message for marker in _CALENDAR_MARKERS):
        return "calendar"
    if any(marker in message for marker in _TELEGRAM_MARKERS):
        return "telegram"
    return "other"


def _needs_signin(sess, now_ts: float) -> Optional[str]:
    """What the student has to sign in to again, or None."""
    jar = getattr(getattr(sess, "session", None), "cookie_jar", None)
    hosts = {c["domain"].lstrip(".") for c in jar} if jar is not None else set()
    if getattr(sess, "explicitly_logged_out", False) or not any(h.startswith("elearning.") for h in hosts):
        return "Stud.IP"
    stums = sess.stums
    if stums.needs_signin or (stums.failing_since and stums.blocked_until > now_ts):
        return "StuMS"
    return None


def digest_summary(now: datetime, log_paths: Iterable[str]) -> list[str]:
    """HTML lines of the short daily report: a verdict, then only what needs
    an admin, each in one plain sentence."""
    now_ts = time.time()
    problems = scan_log_problems(log_paths, now - timedelta(hours=24))
    by_kind: dict[str, Counter] = {kind: Counter() for kind in
                                   ("stums", "calendar", "telegram", "unreachable", "other")}
    for level in ("ERROR", "WARNING"):
        for message, n in problems[level].items():
            if _CALENDAR_DUPLICATE in message:
                continue  # the same failure as the error before it
            kind = _problem_kind(message)
            if kind == "other" and level == "WARNING":
                continue  # a warning nobody classified is detail, not news
            by_kind[kind][message] += n

    items = []
    healed = []  # past trouble that fixed itself: told, but no reason for a warning
    sessions = {uid: s for uid, s in state.user_sessions.items() if s is not None}
    signin = {uid: what for uid, s in sessions.items() if (what := _needs_signin(s, now_ts))}
    for uid, what in sorted(signin.items(), key=lambda kv: str(kv[0])):
        paused = "exam and grade checks are paused" if what == "StuMS" else "course alerts are paused"
        items.append(f"🔑 <code>{html.escape(str(uid))}</code> has to sign in to {what} again ({paused}).")
    stums_failures = sum(by_kind["stums"].values())
    if stums_failures and not any(what == "StuMS" for what in signin.values()):
        healed.append(f"the background university sign-in failed {stums_failures} times; "
                      "every session works again now")

    calendar = sum(by_kind["calendar"].values())
    if calendar:
        items.append(f"📅 Calendar reminders failed {calendar} times.")

    unreachable = sum(by_kind["unreachable"].values())
    if unreachable >= UNREACHABLE_WORTH_A_LINE:
        items.append(f"🌐 The university could not be reached {unreachable} times (an outage of a quarter "
                     "of an hour or more; the bot tries again by itself).")

    drops = sum(by_kind["telegram"].values())
    if drops >= TELEGRAM_DROPS_WORTH_A_LINE:
        items.append(f"📡 The connection to Telegram dropped {drops} times.")

    other = by_kind["other"]
    if other:
        example, _n = other.most_common(1)[0]
        items.append(f"❌ {sum(other.values())} other errors, most often: <code>{html.escape(example)}</code>")

    backup = backup_line()
    if "✅" not in backup:
        items.append(backup)
    offsite = offsite_backup_status()
    if offsite is not None and not offsite[0]:
        items.append(f"☁️ Off-site backup: {html.escape(offsite[1])}.")
    restarts = restart_line()
    if "⚠️" in restarts:
        items.append(restarts)
    worker = worker_status()
    if worker["configured"] and worker["daily_limit"] and worker["requests_today"] >= 0.7 * worker["daily_limit"]:
        items.append(_worker_usage_line(worker))

    lines = [f"🩺 <b>Daily report</b> · {now.strftime('%a %d %b')}"]
    if not items:
        lines.append("✅ Everything works.")
    else:
        lines.append(f"⚠️ {len(items)} thing{'s' if len(items) != 1 else ''} to look at:")
        lines.extend(f"• {item}" for item in items)
    lines.extend(f"<i>ℹ️ Fixed by itself: {note}.</i>" for note in healed)
    lines.append(f"👥 {len(sessions)} student{'s' if len(sessions) != 1 else ''} signed in"
                 + (f", {len(signin)} of them need{'s' if len(signin) == 1 else ''} to sign in again" if signin else ""))
    return lines
