"""Course listings for enrollment.

Part of the unibot package (split out of the former single-file studip_bot.py).
"""

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from fast_enroll import get_course_type_map, get_open_courses, get_semester_options

from unibot import db
from unibot.preferences import get_pref
from unibot.telegram_ui import (
    _reply_or_edit,
    _show_typing,
    _start_loading_animation,
    _stop_loading_animation,
)
from unibot.auth import current_user_id, is_user_allowed, login_studip
from unibot.studip_api import (
    _switch_semester_filter,
    list_courses,
)


async def _render_open_courses_for_semester(sender, semester_id: str):
    """List a given semester's currently open-for-enrolment courses within the
    student's own degree programme. Shared by handle_course_semester_pick
    (explicit picker) and handle_browse_courses (when a default semester is
    set, skipping the picker).

    If "include previous semester" is toggled on (the scan_previous_semester preference,
    see handle_toggle_prev_sem_scan), the semester right before this one is
    scanned too and merged in - a module can still have an open retake slot
    on a prior term's course instance. Off by default, since most of the
    time it's just doubling the fetch time for nothing."""
    sender_user = getattr(sender, "from_user", None)
    user_id = getattr(sender_user, "id", None) or current_user_id()

    def request_is_current() -> bool:
        return (user_id is not None and is_user_allowed(user_id)
                and db.private_context_is_current(user_id))

    # Explicitly clear the keyboard here: editing text alone leaves whatever
    # buttons were on the previous message (e.g. the prior semester's "Enroll"
    # rows) live and tappable during this network wait, which let an
    # impatient tap land on stale "Enroll" buttons and silently enroll in the
    # wrong course from the old list.
    sender_user = getattr(sender, "from_user", None)
    scan_prev = bool(sender_user and get_pref(sender_user.id, "scan_previous_semester"))
    loading_text = "📚 Checking which courses are open for enrolment" + (" (this and the previous semester)" if scan_prev else "") + "... this may take a moment."
    status_msg = await _reply_or_edit(sender, loading_text, reply_markup=InlineKeyboardMarkup([]))
    await _show_typing(sender)
    stop_evt, anim_task = _start_loading_animation(status_msg, loading_text)

    try:
        session = await login_studip()
        if not request_is_current():
            return
        semester_options = await get_semester_options(session)
        if not request_is_current():
            return
        current_label = next((label for sid, label in semester_options if sid == semester_id), None)

        open_courses = await get_open_courses(session, semester_id=semester_id)
        # get_open_courses() only reads each component's own "unrestricted
        # access" badge on the module listing page - it doesn't know which of
        # those the student is already enrolled in, so that's cross-checked
        # here against the student's own course list before displaying.
        enrolled_cids = {cid for _, cid in await list_courses(semester_id=semester_id)}
        if not request_is_current():
            return
        open_courses = [c for c in open_courses if c["sem_id"] not in enrolled_cids]

        prev_label = None
        if scan_prev:
            # get_semester_options() is newest-first, so the semester right
            # before this one (chronologically) is the NEXT entry in the list.
            idx = next((i for i, (sid, _) in enumerate(semester_options) if sid == semester_id), None)
            if idx is not None and idx + 1 < len(semester_options):
                prev_id, prev_label = semester_options[idx + 1]
                try:
                    prev_open = await get_open_courses(session, semester_id=prev_id)
                    prev_enrolled = {cid for _, cid in await list_courses(semester_id=prev_id)}
                    if not request_is_current():
                        return
                    prev_open = [c for c in prev_open if c["sem_id"] not in prev_enrolled]
                    # Tag each item with its source semester's label, and only
                    # once there are two terms in play, so the grouping below
                    # can tell same-named modules from different semesters
                    # apart without cluttering the common single-semester case.
                    for c in open_courses:
                        c["_sem_label"] = current_label
                    for c in prev_open:
                        c["_sem_label"] = prev_label
                    open_courses = open_courses + prev_open
                except Exception as e:
                    # Best-effort - the current semester's results above are
                    # still shown even if the previous-semester scan fails.
                    logging.warning("_render_open_courses_for_semester: previous-semester scan failed: %s", e)
                    prev_label = None
                finally:
                    # The fetches above leave Stud.IP's shared session filter
                    # pinned to the previous semester - restore it to the one
                    # actually being browsed so it doesn't silently corrupt
                    # some unrelated later no-arg list_courses() call.
                    await _switch_semester_filter(session, semester_id)
    except Exception as e:
        # Stop the animation before this edits the same status_msg with the
        # error - otherwise a late animation tick can race with (or land
        # after) this edit and clobber it back to a loading frame.
        await _stop_loading_animation(stop_evt, anim_task)
        logging.error("_render_open_courses_for_semester: failed to fetch open courses: %s", e)
        if not request_is_current():
            return
        await _reply_or_edit(sender, f"❌ Error: {str(e)[:200]}", reply_markup=InlineKeyboardMarkup([]))
        return
    finally:
        await _stop_loading_animation(stop_evt, anim_task)

    if not request_is_current():
        return

    change_semester_row = InlineKeyboardButton("📆 Change Semester", callback_data="change_sem|enroll")
    toggle_label = f"{'✅' if scan_prev else '🔲'} Include Previous Semester"
    toggle_row = InlineKeyboardButton(toggle_label, callback_data=f"toggle_prev_sem_scan|{semester_id}")

    if not open_courses:
        await _reply_or_edit(
            sender,
            "ℹ️ No courses in your degree programme are currently open for enrolment in that semester" + (" (or the previous one)" if scan_prev and prev_label else "") + ".",
            reply_markup=InlineKeyboardMarkup([[toggle_row], [change_semester_row]]),
        )
        return

    # Group by (semester label, module) rather than just module - when the
    # previous semester is merged in, a module can share a name across both
    # terms, and these need to stay visually/functionally separate (distinct
    # headers) even though the course details underneath differ. _sem_label
    # is only set on items at all when two semesters were actually merged
    # (see above), so this is a no-op grouping-by-module-alone otherwise.
    grouped: dict[tuple, list] = {}
    for c in open_courses:
        grouped.setdefault((c.get("_sem_label"), c["module"]), []).append(c)

    # Circles first, then squares once a semester has more modules than
    # circle colors - same color on a module's header and every one of its
    # components ties them together at a glance.
    color_palette = ["🔴", "🟠", "🟡", "🟢", "🔵", "🟣", "⚫️", "⚪️", "🟤",
                      "🟥", "🟧", "🟨", "🟩", "🟦", "🟪", "⬛", "⬜", "🟫"]

    keyboard = []
    for i, ((sem_label, module_label), courses) in enumerate(grouped.items()):
        color = color_palette[i % len(color_palette)]
        # "Module:" distinguishes this header row (a non-tappable group label,
        # callback_data="course_noop") from the actual Lecture/Seminar/Exercise
        # buttons below it, which otherwise looked identical apart from lacking
        # a type prefix. The semester tag only shows when more than one term
        # is in play, to avoid clutter in the common single-semester case.
        header = f"{color} Module: {module_label[:48]}"
        if sem_label:
            header = f"{color} [{sem_label}] {module_label[:40]}"
        keyboard.append([InlineKeyboardButton(header, callback_data="course_noop")])
        for c in courses:
            keyboard.append([InlineKeyboardButton(
                f"{color} {c['type']}: {c['course'][:45]}",
                callback_data=f"course_enroll_ask|{c['sem_id']}",
            )])

    keyboard.append([toggle_row])
    keyboard.append([change_semester_row])

    count_text = f"📚 {len(open_courses)} course component(s) open for enrolment, grouped by module"
    count_text += f" (current + {prev_label} semester)." if prev_label else "."
    await _reply_or_edit(
        sender,
        f"{count_text}\n"
        "A module can require both a Lecture and a separate Seminar/Exercise - each is enrolled in individually. Tap one to enroll:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def _render_enrolled_courses_for_semester(sender, semester_id: str):
    """List a given semester's currently enrolled courses so the student can
    pick one to sign out of. Shared by handle_deenroll_semester_pick (explicit
    picker) and handle_browse_my_courses_for_deenroll (when a default
    semester is set, skipping the picker)."""
    sender_user = getattr(sender, "from_user", None)
    user_id = getattr(sender_user, "id", None) or current_user_id()

    def request_is_current() -> bool:
        return (user_id is not None and is_user_allowed(user_id)
                and db.private_context_is_current(user_id))

    # Explicitly clear the keyboard here: editing text alone leaves whatever
    # buttons were on the previous message (e.g. the prior semester's "Sign
    # out" rows) live and tappable during this network wait, which let an
    # impatient tap land on a stale "Sign out" button for the wrong course.
    status_msg = await _reply_or_edit(sender, "📚 Loading your enrolled courses for that semester...", reply_markup=InlineKeyboardMarkup([]))
    await _show_typing(sender)
    stop_evt, anim_task = _start_loading_animation(status_msg, "Loading your enrolled courses for that semester...")

    try:
        courses = await list_courses(semester_id=semester_id)
        if not request_is_current():
            return
    except Exception as e:
        # Stop before this edits the same status_msg with the error - see
        # the identical note in _render_open_courses_for_semester.
        await _stop_loading_animation(stop_evt, anim_task)
        logging.error("_render_enrolled_courses_for_semester: failed to fetch courses: %s", e)
        if not request_is_current():
            return
        await _reply_or_edit(sender, f"❌ Error: {str(e)[:200]}", reply_markup=InlineKeyboardMarkup([]))
        return
    finally:
        await _stop_loading_animation(stop_evt, anim_task)

    if not request_is_current():
        return

    change_semester_row = InlineKeyboardButton("📆 Change Semester", callback_data="change_sem|deenroll")

    if not courses:
        await _reply_or_edit(
            sender,
            "ℹ️ No enrolled courses found for that semester.",
            reply_markup=InlineKeyboardMarkup([[change_semester_row]]),
        )
        return

    # Best-effort: label each course by Lecture/Exercise/Seminar/etc. using the
    # same module scrape browse-courses uses. Only covers courses that belong
    # to one of the student's own degree-programme modules for that semester -
    # older/other courses (e.g. a language course) just show without a type
    # prefix rather than failing the whole list.
    type_map = {}
    try:
        session = await login_studip()
        type_map = await get_course_type_map(session, semester_id=semester_id)
        if not request_is_current():
            return
    except Exception as e:
        logging.warning("_render_enrolled_courses_for_semester: type lookup failed, showing list without types: %s", e)

    if not request_is_current():
        return

    keyboard = []
    for name, cid in courses:
        course_type = type_map.get(cid)
        label = f"🚪 [{course_type}] {name[:45]}" if course_type else f"🚪 {name[:55]}"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"course_deenroll_ask|{cid}")])
    keyboard.append([change_semester_row])
    await _reply_or_edit(
        sender,
        "📚 Your enrolled courses for that semester. Tap one to sign out of it:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
