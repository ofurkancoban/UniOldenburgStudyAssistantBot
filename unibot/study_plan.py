"""Course listings for enrollment and the newest files of a course (the
catch-up buttons of a class reminder).

Part of the unibot package (split out of the former single-file studip_bot.py).
"""

import logging
import os
import re
import time
from datetime import datetime
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from fast_enroll import get_course_type_map, get_open_courses, get_semester_options

from unibot import db
from unibot import state
from unibot.preferences import get_pref
from unibot.storage import (
    link_cache,
    student_courses,
)
from unibot.formatting import _short_id
from unibot.telegram_ui import (
    _reply_or_edit,
    _show_typing,
    _start_loading_animation,
    _stop_loading_animation,
)
from unibot.auth import current_user_id, get_user_session, has_stored_login, is_user_allowed, login_studip
from unibot.studip_api import (
    _parse_file_date_v2,
    file_date_sort_key,
    is_shared_folder,
    _switch_semester_filter,
    list_courses,
    list_files,
)
from unibot.exams import STUDY_PLAN_SUPPORTED_EXTENSIONS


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


# A lecture's position in the course is read from its folder/filename
# ("20261013/Top_OLS.pdf", "AM_L3_Nash.pdf", "Lecture_04.pptx",
# "03_Intro.pdf") rather than from its upload timestamp - instructors
# routinely re-upload last year's whole deck at once, so timestamps say
# nothing about the order the material is taught in.
_LECTURE_NUMBER_RE = re.compile(
    r"(?:^|[^a-z])(?:l|lec|lecture|vl|vorlesung|week|woche|kapitel|chapter|ch|session|sitzung|unit|topic|part|teil)[\s_.-]*0*(\d{1,2})(?!\d)",
    re.IGNORECASE,
)
_LEADING_NUMBER_RE = re.compile(r"^0*(\d{1,2})(?!\d)[\s_.-]")
_DATED_FOLDER_RE = re.compile(r"^(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?:\D|$)")
_EXAM_FILE_RE = re.compile(r"klausur|exam(?!ple)|prüfung|pruefung|mock|past.?paper|sample.?question|answers|(?:^|[^a-z])q-?a(?:[^a-z]|$)|(?:^|[^a-z])test(?:[^a-z]|$)", re.IGNORECASE)
_EXERCISE_FILE_RE = re.compile(r"übung|uebung|exercise|tutorial|tutorium|(?:^|[^a-z])(?:sheet|blatt|solutions?|lösung|loesung)(?:[^a-z]|$)|assignment|problem.?set|quiz", re.IGNORECASE)
_ADMIN_FILE_RE = re.compile(r"syllabus|readme|(?:^|[^a-z])info(?:[^a-z]|$)|organi[sz]ation|orga\b|literatur|reading.?list|handbook|modul", re.IGNORECASE)


def _folder_date(folder: Optional[str]):
    m = _DATED_FOLDER_RE.match(folder or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def classify_lecture_file(filename: str, folder: Optional[str] = None) -> tuple:
    """Return (kind, lecture_number) for a course file, where kind is one of
    "exam" (past papers, used for exam prep), "exercise", "lecture",
    "admin" (syllabus/README sheets, never scheduled) or "other"."""
    stem = os.path.splitext(filename)[0]
    if _EXAM_FILE_RE.search(stem) or _EXAM_FILE_RE.search(folder or ""):
        return "exam", None
    if _EXERCISE_FILE_RE.search(stem):
        return "exercise", None
    m = _LECTURE_NUMBER_RE.search(stem) or _LEADING_NUMBER_RE.search(stem)
    if m:
        return "lecture", int(m.group(1))
    if _ADMIN_FILE_RE.search(stem):
        return "admin", None
    return "other", None


# File kinds the catch-up buttons offer (slides, recordings, problem sets).
_VIDEO_EXTENSIONS = (".webm", ".mp4", ".m4v", ".mov", ".mkv")
# Side material is skipped; problem-set and project folders are kept.
_WORKLOAD_SKIPPED_FOLDER_RE = re.compile(r"^(books?|literat\w*|readings?|r ?markdown|syllabus|src|code|data|labs?|solutions?|videos?|pyblp|sample_questions|exam_preparation)$", re.IGNORECASE)
_PROBLEM_SET_FOLDER_RE = re.compile(r"^(ps|problem.?sets?|exercises?|übung\w*|uebung\w*|homework|assignments?)$", re.IGNORECASE)
_PROJECT_FOLDER_RE = re.compile(r"^(ep|projects?|projekt\w*)$", re.IGNORECASE)
_PROBLEM_SET_NAME_RE = re.compile(r"^ps[_\s-]|problem.?set|(?:^|[^a-z])(?:sheet|blatt|homework|assignment)(?:[^a-z]|$)", re.IGNORECASE)
_PROJECT_NAME_RE = re.compile(r"^ep[_\s-]|project|projekt", re.IGNORECASE)


def classify_workload_file(name: str, folder_path: Optional[str]) -> Optional[str]:
    """"slides", "video", "readme", "quiz", "problem_set", "project",
    "past_paper", or None for anything else (data files, solutions, papers
    that sit next to a project brief)."""
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    parts = folder_path.split("/") if folder_path else []
    if ext in _VIDEO_EXTENSIONS:
        return "video"
    if stem.lower().startswith("readme"):
        return "readme" if ext in (".pdf", ".html", ".txt", ".md") else None
    if ext not in STUDY_PLAN_SUPPORTED_EXTENSIONS:
        return None
    if "quiz" in stem.lower():
        return "quiz"
    if any(_PROBLEM_SET_FOLDER_RE.match(p) for p in parts) or _PROBLEM_SET_NAME_RE.search(stem):
        return "problem_set"
    if any(_PROJECT_FOLDER_RE.match(p) for p in parts):
        return "project" if _PROJECT_NAME_RE.search(stem) else None
    if _PROJECT_NAME_RE.search(stem) and parts and _folder_date(parts[0]):
        return "project"
    kind, _ = classify_lecture_file(name, parts[-1] if parts else None)
    if kind == "exam":
        return "past_paper"
    if kind in ("lecture", "other"):
        return "slides"
    return None


async def _list_course_files_deep(cid, session=None) -> list:
    """A course's files at the top level and one folder down, plus the
    problem-set/project subfolders inside weekly dated folders
    ("20261013/PS/PS_BaseR.pdf"), read with `session` (the acting user's
    when None)."""
    out: list[tuple[Optional[str], dict]] = []  # (dated folder or None, file)
    for item in await list_files(cid, session=session):
        if item.get("type") == "file":
            out.append((None, item))
            continue
        if (item.get("type") != "folder" or not item.get("url") or not is_shared_folder(item)
                or _WORKLOAD_SKIPPED_FOLDER_RE.match(item.get("name", ""))):
            continue
        try:
            sub = await list_files(cid, item["url"], session=session)
        except Exception as e:
            raise RuntimeError(f"Could not list course folder {item.get('name')!r}") from e
        for s in sub:
            if s.get("type") == "file":
                out.append((item["name"], s))
            elif (
                s.get("type") == "folder" and s.get("url") and is_shared_folder(s) and _folder_date(item["name"])
                and (_PROBLEM_SET_FOLDER_RE.match(s.get("name", "")) or _PROJECT_FOLDER_RE.match(s.get("name", "")))
            ):
                try:
                    out.extend((f"{item['name']}/{s['name']}", f) for f in await list_files(cid, s["url"], session=session) if f.get("type") == "file")
                except Exception as e:
                    raise RuntimeError(f"Could not list course folder {item['name']!r}/{s.get('name')!r}") from e
    return out


# ── course file quick buttons (used for tight campus-switch catch-up) ─────────
STUDY_PACK_KINDS = ("problem_set", "slides")  # newest file of each kind is offered


def pick_study_pack_files(files: list, kinds: tuple[str, ...] = STUDY_PACK_KINDS) -> list[dict]:
    """The newest file of each of `kinds` among a course's (folder, item)
    files, in the order of `kinds` (default: problem set, then slides)."""
    newest: dict[str, tuple[float, dict]] = {}
    for folder, item in files:
        kind = classify_workload_file(item.get("name") or "", folder)
        if kind not in kinds or not item.get("url"):
            continue
        dt = _parse_file_date_v2(item.get("modified"), item.get("modified_iso"))
        ts = file_date_sort_key(dt)
        if kind not in newest or ts > newest[kind][0]:
            newest[kind] = (ts, {**item, "kind": kind})
    return [newest[k][1] for k in kinds if k in newest]


_FILE_KIND_ICONS = {"problem_set": "📝", "slides": "📊", "video": "🎥"}


# "Applied Economics - Exercise A", "Advanced Microeconomics UE1", "Statistics Tutorial 2"
_COMPANION_SUFFIX_RE = re.compile(
    r"\s*(?:[-:,]\s*)?(?:exercises?|übung(?:en)?|uebung(?:en)?|tutorials?|tutorium|ue)\b.*$|\s+ue\d+\b.*$",
    re.IGNORECASE)


def companion_courses(cid: str, courses: dict) -> list[str]:
    """For an exercise or tutorial course, the lecture course(s) it belongs
    to among the student's courses (same name without the suffix); the
    slides and recordings usually live there."""
    name = courses.get(cid) or ""
    base = _COMPANION_SUFFIX_RE.sub("", name).strip()
    if not base or base == name.strip():
        return []
    return [other for other, other_name in courses.items() if other != cid and (other_name or "").strip() == base]


async def course_file_buttons(cid: str, course_name: str, user_id: int,
                              kinds: tuple[str, ...] = STUDY_PACK_KINDS) -> list[list[InlineKeyboardButton]]:
    """Download buttons (the file|<sid> handler) for the newest file of each
    kind in a course, falling back to its lecture course when an exercise
    course has none; [] when nothing is found or the listing fails."""
    own = get_user_session(user_id)
    if not has_stored_login(own):
        return []  # listed with the student's own login only, never someone else's
    courses = (student_courses(user_id) if user_id else state.courses_map)
    picked: list[dict] = []
    for source in [cid, *companion_courses(cid, courses)]:
        try:
            picked = pick_study_pack_files(await _list_course_files_deep(source, session=own), kinds)
        except Exception as e:
            logging.warning("Course files: listing failed for %s: %s", source, e)
            continue
        if picked:
            cid = source
            break
    buttons = []
    for item in picked:
        sid = _short_id()
        link_cache[sid] = {"cid": cid, "name": item["name"], "course": course_name, "url": item.get("url"),
                           "ts": time.time(), "user_id": user_id}
        icon = _FILE_KIND_ICONS.get(item["kind"], "📄")
        buttons.append([InlineKeyboardButton(f"{icon} {item['name'][:40]}", callback_data=f"file|{sid}")])
    return buttons


CATCH_UP_KINDS = ("video", "slides")


async def build_catch_up_buttons(event: dict, user_id: int) -> Optional[InlineKeyboardMarkup]:
    """For a class the student reaches late (a tight campus switch): the
    newest recording and slides of that course, to catch up on the start."""
    cid = event.get("course_id")
    if not cid:
        return None
    courses = (student_courses(user_id) if user_id else state.courses_map)
    buttons = await course_file_buttons(cid, courses.get(cid) or event.get("title") or "your course", user_id, CATCH_UP_KINDS)
    return InlineKeyboardMarkup(buttons) if buttons else None
