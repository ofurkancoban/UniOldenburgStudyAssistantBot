"""Course enrolment, de-enrolment, Fast Enroll jobs and semester settings.

Part of the unibot package (split out of the former single-file studip_bot.py).
"""

import logging
import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from telegram.error import TelegramError

from fast_enroll import (
    clear_pending_job,
    decline_course,
    enroll_now,
    get_semester_options,
    load_pending,
    resolve_target,
    semester_display,
)

from unibot import state
from unibot import db
from unibot.preferences import get_pref, set_pref
from unibot.storage import (
    clear_default_semester,
    load_default_semester,
    rebuild_watched_courses,
    save_default_semester,
    withdraw_course_access,
)
from unibot.telegram_ui import (
    user_data,
    _delete_status_message,
    _show_typing,
    _start_loading_animation,
    _stop_loading_animation,
    get_main_keyboard,
)
from unibot.auth import ACTIVE, is_user_allowed, lifecycle_state, login_studip
from unibot.schedule import fastenroll_tasks, schedule_fastenroll_job
from unibot.study_plan import _render_enrolled_courses_for_semester, _render_open_courses_for_semester
from unibot.tasks import _run_fastenroll_task


SEM_ID_RE = re.compile(r"(?:sem_id=|course_id=)?([a-f0-9]{32})")
_pending_course_actions: set[tuple[int, str]] = set()


def extract_sem_id(text: str) -> Optional[str]:
    """Pull a 32-char hex Stud.IP course id out of a raw id or a pasted course URL."""
    match = SEM_ID_RE.search(text.strip())
    return match.group(1) if match else None


def normalize_enroll_time(text: Optional[str]) -> Optional[str]:
    """"8:30" and "08:30" mean 08:30:00; a full HH:MM:SS stays as it is;
    anything else comes back unchanged (the validator then rejects it)."""
    value = (text or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", value)
    if not m:
        return text
    return f"{int(m.group(1)):02d}:{m.group(2)}:{m.group(3) or '00'}"


def validate_fastenroll_args(sem_id: Optional[str], target_time_str: Optional[str], target_date_str: Optional[str]) -> Optional[str]:
    """Return an error message if invalid, else None."""
    if not isinstance(sem_id, str) or not re.fullmatch(r"[a-f0-9]{32}", sem_id):
        return "Could not find a valid course id (expected a 32-char hex sem_id, or a course link containing one)."
    if not isinstance(target_time_str, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", target_time_str):
        return "Time must be in HH:MM:SS format (Europe/Berlin)."
    try:
        datetime.strptime(target_time_str, "%H:%M:%S")
    except ValueError:
        return "Time must be a real time between 00:00:00 and 23:59:59."
    if target_date_str not in (None, ""):
        if not isinstance(target_date_str, str) or not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", target_date_str):
            return "Date must be in DD.MM.YYYY format."
        try:
            datetime.strptime(target_date_str, "%d.%m.%Y")
        except ValueError:
            return "Date must be a real calendar date in DD.MM.YYYY format."
    return None


def _fastenroll_job_line(sem_id: str, job: dict) -> str:
    when = f"{job.get('target_date_str')} {job.get('target_time_str')}" if job.get("target_date_str") else f"{job.get('target_time_str')} (next occurrence)"
    return f"• {sem_id} - {when}"


def _build_fastenroll_list_content(chat_id: int):
    """Return (text, InlineKeyboardMarkup | None) for this student's own jobs.
    Each job enrolls with its owner's own login, so another student's jobs
    (their courses and chat) are neither shown nor cancellable here."""
    jobs = load_pending().get(str(chat_id)) or {}
    if not jobs:
        return "No fast-enroll jobs scheduled.", None

    lines = ["📋 Your scheduled fast-enroll jobs:"]
    keyboard = []
    for sem_id, job in jobs.items():
        lines.append(_fastenroll_job_line(sem_id, job))
        keyboard.append([InlineKeyboardButton(
            f"🛑 Cancel {sem_id[:8]}…",
            callback_data=f"fastenroll_cancel|{chat_id}|{sem_id}",
        )])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def send_fastenroll_list(chat, chat_id: int):
    """Send the pending-jobs list with an inline Cancel button per job. `chat` is
    anything with a .reply_text(...) coroutine (an Update.message or CallbackQuery.message)."""
    text, markup = _build_fastenroll_list_content(chat_id)
    await chat.reply_text(text, reply_markup=markup)


async def fastenroll_list_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if user_id is None or not is_user_allowed(user_id):
        await update.message.reply_text("Not authorized to use this bot.")
        return
    await send_fastenroll_list(update.message, update.effective_chat.id)


async def cancel_fastenroll_job(chat_id: int, sem_id: str) -> str:
    """Cancel a running/pending job for one course. Returns the result message."""
    task = fastenroll_tasks.get(chat_id, {}).get(sem_id)
    if task and not task.done():
        task.cancel()
        clear_pending_job(chat_id, sem_id)  # the task keeps the stored job on cancellation (restarts)
        return f"🛑 Cancelled fast-enroll job for course {sem_id}."
    clear_pending_job(chat_id, sem_id)
    return f"No running job found for {sem_id}, removed from pending list if present."


async def fastenroll_cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if user_id is None or not is_user_allowed(user_id):
        await update.message.reply_text("Not authorized to use this bot.")
        return
    chat_id = update.effective_chat.id
    args = context.args or []
    if len(args) != 1:
        if not load_pending().get(str(chat_id)):
            await update.message.reply_text("No fast-enroll jobs scheduled to cancel.")
            return
        await send_fastenroll_list(update.message, chat_id)
        return

    sem_id = extract_sem_id(args[0]) or args[0]
    result = await cancel_fastenroll_job(chat_id, sem_id)  # only the student's own job
    await update.message.reply_text(result)


async def fastenroll_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id if update.effective_user else None
    if user_id is None or not is_user_allowed(user_id):
        await query.message.reply_text("Not authorized to use this bot.")
        return
    _, owner_chat_id_str, sem_id = query.data.split("|", 2)
    if owner_chat_id_str != str(query.message.chat_id):
        # a button from another student's list (forwarded, or from before
        # the lists were per student) never cancels their job
        await query.message.reply_text("⚠️ That job isn't yours to cancel.")
        return
    result = await cancel_fastenroll_job(query.message.chat_id, sem_id)

    text, markup = _build_fastenroll_list_content(query.message.chat_id)
    try:
        await query.edit_message_text(f"{result}\n\n{text}", reply_markup=markup)
    except TelegramError:
        # Message may be too old to edit (>48h) or already identical; fall back to a fresh reply.
        await query.message.reply_text(result)


async def fastenroll_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Usage: /fastenroll <sem_id_or_link> <HH:MM:SS> [DD.MM.YYYY]  - waits until the
    given Berlin-time clock reading (tracked from the site's own clock widget, not
    the local machine's clock), then submits the course enrollment the instant it
    arrives. If the date is omitted, the next occurrence of that time (today or
    tomorrow) is used."""
    user_id = update.effective_user.id if update.effective_user else None
    if user_id is None or not is_user_allowed(user_id):
        await update.message.reply_text("Not authorized to use this bot.")
        return

    chat_id = update.effective_chat.id
    args = context.args or []
    if len(args) not in (2, 3):
        await update.message.reply_text(
            "Usage: /fastenroll <sem_id_or_link> <HH:MM:SS> [DD.MM.YYYY]\n"
            "Example: /fastenroll c62312911d752b8f2e11344377cc1bff 08:30:00\n"
            "Example with date: /fastenroll c62312911d752b8f2e11344377cc1bff 08:30:00 15.09.2026\n\n"
            "Tip: send ⚡ Fast Enroll from the menu for a guided step-by-step setup."
        )
        return

    sem_id = extract_sem_id(args[0])
    target_time_str = args[1]
    target_date_str = args[2] if len(args) == 3 else None

    reply = await schedule_fastenroll_job(chat_id, sem_id, target_time_str, target_date_str, context)
    await update.message.reply_text(reply)


async def handle_browse_courses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle browse_courses callback. If a default semester is set (via
    /status's "Set Default Semester"), skip straight to that semester's open
    courses; otherwise show a semester picker first, listing the semesters
    available in the student's own degree-programme module directory."""
    from unibot.menus import _show_semester_picker
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    default = load_default_semester()
    if default.get("id"):
        await _render_open_courses_for_semester(query, default["id"])
        return

    await _show_semester_picker(query, "course_sem", "📚 Pick a semester to see courses currently open for enrolment:")


async def handle_course_semester_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle course_sem|<id> callback - list this semester's currently
    open-for-enrolment courses within the student's own degree programme."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    semester_id = query.data.split("|", 1)[1]
    await _render_open_courses_for_semester(query, semester_id)


async def handle_toggle_prev_sem_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle toggle_prev_sem_scan|<semester_id> - flip the "include the
    previous semester too" setting (the scan_previous_semester preference)
    and re-render the same semester's open-courses view with the new
    setting applied."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    semester_id = query.data.split("|", 1)[1]
    set_pref(user_id, "scan_previous_semester", not get_pref(user_id, "scan_previous_semester"))
    await _render_open_courses_for_semester(query, semester_id)


async def handle_course_enroll_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirm before actually submitting an enrolment request."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    sem_id = query.data.split("|", 1)[1]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, enroll", callback_data=f"course_enroll_confirm|{sem_id}"),
        InlineKeyboardButton("❌ Cancel", callback_data="course_enroll_cancel"),
    ]])
    await query.message.reply_text("⚠️ Enroll in this course now?", reply_markup=keyboard)


async def handle_course_enroll_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    sem_id = query.data.split("|", 1)[1]
    await _submit_course_action(query, user_id, sem_id, "enroll")


async def handle_course_enroll_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Cancelled")

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    await query.edit_message_text("Cancelled.")


async def handle_browse_my_courses_for_deenroll(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle browse_my_courses_deenroll callback. If a default semester is
    set (via /status's "Set Default Semester"), skip straight to that
    semester's enrolled courses; otherwise show a semester picker first."""
    from unibot.menus import _show_semester_picker
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    default = load_default_semester()
    if default.get("id"):
        await _render_enrolled_courses_for_semester(query, default["id"])
        return

    await _show_semester_picker(query, "deenroll_sem", "🚪 Pick a semester to see its enrolled courses:")


async def handle_deenroll_semester_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle deenroll_sem|<id> callback - list that semester's currently
    enrolled courses so the student can pick one to sign out of."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    semester_id = query.data.split("|", 1)[1]
    await _render_enrolled_courses_for_semester(query, semester_id)


async def handle_course_deenroll_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirm before actually signing the student out of a course."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    cid = query.data.split("|", 1)[1]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, sign out", callback_data=f"course_deenroll_confirm|{cid}"),
        InlineKeyboardButton("❌ Cancel", callback_data="course_deenroll_cancel"),
    ]])
    await query.message.reply_text("⚠️ Sign out of this course now? This withdraws your enrolment.", reply_markup=keyboard)


async def handle_course_deenroll_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    cid = query.data.split("|", 1)[1]
    await _submit_course_action(query, user_id, cid, "deenroll")


async def _submit_course_action(query, user_id: int, course_id: str, action: str) -> None:
    """Run one confirmed course mutation, suppressing duplicate taps."""
    if not isinstance(course_id, str) or not re.fullmatch(r"[a-f0-9]{32}", course_id):
        await query.message.reply_text("⚠️ This course reference is invalid or expired. Open the course list again.")
        return
    if action not in ("enroll", "deenroll"):
        logging.error("Rejected unknown course action %r", action)
        return
    # Opposite stale confirmation buttons must not submit contradictory
    # mutations for the same course concurrently either.
    action_key = (user_id, course_id)
    if action_key in _pending_course_actions:
        await query.message.reply_text("⏳ This course action is already being submitted.")
        return
    _pending_course_actions.add(action_key)
    status_msg = None
    stop_evt = anim_task = None
    label = "Enrolling..." if action == "enroll" else "Signing out..."
    try:
        status_msg = await query.edit_message_text(f"⏳ {label}")
        await _show_typing(query)
        stop_evt, anim_task = _start_loading_animation(status_msg, label)
        try:
            if not is_user_allowed(user_id) or not db.private_context_is_current(user_id):
                return
            session = await login_studip(user_id=user_id)
            # Access can be revoked while login is waiting. Check immediately
            # before the irreversible Stud.IP mutation.
            if not is_user_allowed(user_id) or not db.private_context_is_current(user_id):
                return
            operation = enroll_now if action == "enroll" else decline_course
            success, message = await operation(session, course_id, user_id=user_id)
            if success and is_user_allowed(user_id) and db.private_context_is_current(user_id):
                if action == "deenroll":
                    withdraw_course_access(user_id, course_id)
                else:
                    db.confirm_course_memberships(user_id, [course_id], float("inf"))
                    from unibot.monitoring import forget_user_runtime_state
                    forget_user_runtime_state(user_id)
        except Exception as e:
            logging.error("course %s action failed: %s", action, e)
            await query.message.reply_text(f"❌ Failed: {str(e)[:200]}")
            return
        finally:
            if stop_evt is not None:
                await _stop_loading_animation(stop_evt, anim_task)
            if status_msg is not None:
                await _delete_status_message(status_msg)

        if not is_user_allowed(user_id) or not db.private_context_is_current(user_id):
            return
        if success:
            text = "✅ Enrolled successfully!" if action == "enroll" else "✅ Signed out of the course successfully!"
        else:
            text = f"❌ {message}"
        await query.message.reply_text(text)
    finally:
        _pending_course_actions.discard(action_key)


async def handle_course_deenroll_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Cancelled")

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    await query.edit_message_text("Cancelled.")


async def handle_enrollment_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle enrollment_menu callback (from /status) - submenu grouping the
    three course-enrollment-related actions that used to be separate
    top-level /status buttons."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    keyboard = [
        [InlineKeyboardButton("⚡ Fast Enroll", callback_data="fastenroll_menu")],
        [InlineKeyboardButton("➕ Enroll Course", callback_data="browse_courses")],
        [InlineKeyboardButton("🚪 Sign Out of a Course", callback_data="browse_my_courses_deenroll")],
    ]
    await query.message.reply_text("🎓 Course Enrollment:", reply_markup=InlineKeyboardMarkup(keyboard))


async def handle_set_default_semester(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle set_default_semester callback (from /status) - show a semester
    picker; picking one makes Files, Browse Courses (enroll), and Sign Out
    (deenroll) all skip straight to that semester instead of asking each time."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    try:
        session = await login_studip()
        semesters = await get_semester_options(session)
    except Exception as e:
        logging.error("handle_set_default_semester: failed to fetch semesters: %s", e)
        await query.message.reply_text(f"❌ Could not load semesters: {str(e)[:200]}")
        return

    if not semesters:
        await query.message.reply_text("❌ Could not find any semesters.")
        return

    keyboard = [[InlineKeyboardButton(semester_display(label), callback_data=f"default_sem|{sid}")] for sid, label in semesters]
    current = load_default_semester(query.from_user.id)
    if current.get("id"):
        keyboard.append([InlineKeyboardButton("🗑️ Clear default (always ask)", callback_data="default_sem_clear")])
    await query.message.reply_text(
        "📆 Pick the default semester for Files, Browse Courses, and Sign Out:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def handle_default_semester_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle default_sem|<id> callback - save the picked semester as the
    default used by Files, Browse Courses, and Sign Out."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    semester_id = query.data.split("|", 1)[1]
    try:
        session = await login_studip()
        semesters = await get_semester_options(session)
    except Exception as e:
        logging.error("handle_default_semester_pick: failed to fetch semesters: %s", e)
        await query.message.reply_text(f"❌ Error: {str(e)[:200]}")
        return

    if not is_user_allowed(user_id) or not db.private_context_is_current(user_id):
        return
    label = next((lbl for sid, lbl in semesters if sid == semester_id), None)
    if label is None:
        await query.message.reply_text("⚠️ That semester is no longer available. Open the semester picker again.")
        return
    save_default_semester(semester_id, label, user_id=user_id)
    if not is_user_allowed(user_id) or not db.private_context_is_current(user_id):
        return
    rebuild_watched_courses(user_id)
    await query.edit_message_text(f"✅ Default semester set to: {semester_display(label)}\nFiles, Browse Courses, and Sign Out will now use it directly.")


async def handle_default_semester_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle default_sem_clear callback - go back to asking for a semester
    every time in Files, Browse Courses, and Sign Out."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    clear_default_semester(user_id)
    rebuild_watched_courses(user_id)
    await query.edit_message_text("✅ Default semester cleared. Files, Browse Courses, and Sign Out will ask each time again.")


async def handle_toggle_watch_prev_sem(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle toggle_watch_prev_sem callback (from /status) - flip whether
    the background watchers (announcements, new files, forum posts) also
    monitor the previous semester's courses, not just the current one
    (the watch_previous_semester preference, off by default). Forces courses_map to be
    rebuilt on the next watcher cycle so the change takes effect without
    needing a bot restart."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        return

    new_state = not get_pref(user_id, "watch_previous_semester")
    set_pref(user_id, "watch_previous_semester", new_state)
    rebuild_watched_courses(user_id)

    if new_state:
        await query.edit_message_text("✅ Now also watching the previous semester's courses for new announcements, files, and forum posts - takes effect on the next check cycle.")
    else:
        await query.edit_message_text("🔲 Back to only watching the current semester's courses - takes effect on the next check cycle.")
FASTENROLL_ASK_TIME = "Please type the enrollment time (HH:MM or HH:MM:SS, Europe/Berlin):"
FASTENROLL_ASK_LINK = "Please paste the course link (or its sem_id):"


async def _handle_fastenroll_wizard_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, step: str, text: str) -> bool:
    """If `step` is one of the fast-enroll wizard steps, handle it and return True."""
    state = context.user_data.setdefault("fastenroll_wizard", {})
    message = update.effective_message
    if message is None:
        return False

    if step == "fastenroll_date":
        today = datetime.now(ZoneInfo("Europe/Berlin")).date()
        lowered = text.lower()
        if lowered == "today":
            date_str = today.strftime("%d.%m.%Y")
        elif lowered == "tomorrow":
            date_str = (today + timedelta(days=1)).strftime("%d.%m.%Y")
        elif re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", text):
            try:
                datetime.strptime(text, "%d.%m.%Y")
            except ValueError:
                await message.reply_text(
                    "Please enter a real calendar date in DD.MM.YYYY format, 'today', or 'tomorrow'.",
                    reply_markup=get_main_keyboard(),
                )
                return True
            if datetime.strptime(text, "%d.%m.%Y").date() < today:
                await message.reply_text(
                    "That date has already passed. Please choose today or a future date.",
                    reply_markup=get_main_keyboard(),
                )
                return True
            date_str = text
        else:
            await message.reply_text(
                "Please use DD.MM.YYYY, 'today', or 'tomorrow'.",
                reply_markup=get_main_keyboard(),
            )
            return True  # pending_step stays "fastenroll_date" - ask again
        state["target_date_str"] = date_str
        user_data(context)["pending_step"] = "fastenroll_time"
        await message.reply_text(FASTENROLL_ASK_TIME, reply_markup=get_main_keyboard())
        return True

    if step == "fastenroll_time":
        text = normalize_enroll_time(text) or text
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", text):
            await message.reply_text(
                "Please use HH:MM or HH:MM:SS (Europe/Berlin), e.g. 08:30 or 08:30:00.",
                reply_markup=get_main_keyboard(),
            )
            return True  # pending_step stays "fastenroll_time" - ask again
        try:
            datetime.strptime(text, "%H:%M:%S")
        except ValueError:
            await message.reply_text(
                "Please enter a real time between 00:00 and 23:59 (Europe/Berlin).",
                reply_markup=get_main_keyboard(),
            )
            return True
        try:
            target = resolve_target(
                text,
                state.get("target_date_str"),
                datetime.now(ZoneInfo("Europe/Berlin")),
            )
        except (TypeError, ValueError):
            await message.reply_text(
                "That time does not exist on the selected Berlin date. Please choose another time.",
                reply_markup=get_main_keyboard(),
            )
            return True
        if target.timestamp() <= datetime.now(ZoneInfo("Europe/Berlin")).timestamp():
            await message.reply_text(
                "That date and time has already passed. Please choose a future time.",
                reply_markup=get_main_keyboard(),
            )
            return True
        state["target_time_str"] = text
        user_data(context)["pending_step"] = "fastenroll_link"
        await message.reply_text(FASTENROLL_ASK_LINK, reply_markup=get_main_keyboard())
        return True

    if step == "fastenroll_link":
        sem_id = extract_sem_id(text)
        chat_id = update.effective_chat.id
        reply = await schedule_fastenroll_job(
            chat_id, sem_id, state.get("target_time_str"), state.get("target_date_str"), context
        )
        context.user_data.pop("fastenroll_wizard", None)
        context.user_data.pop("pending_step", None)
        await message.reply_text(reply, reply_markup=get_main_keyboard())
        return True

    return False


async def restore_pending_fastenroll_jobs(app):
    """Re-schedule fast-enroll jobs that were still pending when the bot last stopped
    (e.g. VPS reboot or pm2 restart), so a job scheduled for later is not silently lost."""
    pending = load_pending()
    for chat_id_str, jobs in pending.items():
        try:
            chat_id = int(chat_id_str)
        except (TypeError, ValueError):
            logging.warning("Dropping fast-enroll jobs with invalid chat id %r", chat_id_str)
            clear_pending_job(chat_id_str)
            continue
        if not isinstance(jobs, dict):
            logging.warning("Dropping malformed fast-enroll job list for chat %s", chat_id)
            clear_pending_job(chat_id)
            continue
        if not is_user_allowed(chat_id) or lifecycle_state(chat_id) != ACTIVE:
            # The account is not active, including when it needs sign-in:
            # do not run an unattended enrollment after this restart.
            logging.info("Pending fastenroll jobs of %s dropped: no longer allowed or active", chat_id)
            clear_pending_job(chat_id)
            continue
        for sem_id, job in jobs.items():
            target_time_str = job.get("target_time_str")
            target_date_str = job.get("target_date_str")
            error = validate_fastenroll_args(sem_id, target_time_str, target_date_str)
            now = datetime.now(ZoneInfo("Europe/Berlin"))
            try:
                target = resolve_target(target_time_str, target_date_str, now)
            except (TypeError, ValueError, AttributeError):
                target = None
            if error or target is None:
                logging.warning("Dropping invalid or expired fast-enroll job for chat %s, course %s: %s",
                                chat_id, sem_id, error or "could not resolve target time")
                clear_pending_job(chat_id, sem_id)
                continue
            if target.timestamp() <= now.timestamp():
                logging.info("Fast-enroll job for chat %s, course %s expired while the bot was offline",
                             chat_id, sem_id)
                try:
                    await app.bot.send_message(
                        chat_id=chat_id,
                        text=(f"⚠️ The scheduled fast enroll for course {sem_id} at "
                              f"{target.strftime('%d.%m.%Y %H:%M:%S')} passed while the bot was offline. "
                              "I removed it without submitting a late enrollment. Please check your course list."),
                    )
                except Exception:
                    logging.warning("Could not notify chat %s about an expired fast-enroll job", chat_id,
                                    exc_info=True)
                clear_pending_job(chat_id, sem_id)
                continue
            context = ContextTypes.DEFAULT_TYPE(application=app)
            logging.info("Restoring pending fastenroll job for chat %s: %s @ %s %s", chat_id, sem_id, target_date_str or '', target_time_str)
            try:
                await app.bot.send_message(chat_id=chat_id, text=f"🔄 Resuming previously scheduled fast enroll for course {sem_id} at {target_time_str}.")
            except Exception:
                logging.warning("Could not notify chat %s about resumed fastenroll job", chat_id, exc_info=True)
            # The notification awaits Telegram. Data deletion or /stop may
            # clear this job while it is in flight, so don't resurrect the
            # stale in-memory snapshot after that await.
            current_job = load_pending().get(str(chat_id), {}).get(sem_id)
            if (not is_user_allowed(chat_id) or lifecycle_state(chat_id) != ACTIVE
                    or not isinstance(current_job, dict)
                    or current_job.get("target_time_str") != target_time_str
                    or current_job.get("target_date_str") != target_date_str):
                continue
            task = state.spawn(_run_fastenroll_task(chat_id, sem_id, target_time_str, target_date_str, context),
                               name=f"fastenroll:{chat_id}:{sem_id}")
            fastenroll_tasks.setdefault(chat_id, {})[sem_id] = task
