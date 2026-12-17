"""Student profile and preferences engine.

One JSON document per student (the "preferences" private record in their
db.UserScope), validated against PREFERENCE_SCHEMA and merged over the
defaults, so a missing key always has a sane value. Everything that used to
be one global setting (previous semester, mensa food filter, morning time)
is per student here.
"""

import logging
import re
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Any, Optional

from studip_utils import TZ_BERLIN
from unibot import db
from unibot.config import PRIMARY_ADMIN_ID
from unibot.storage import (
    get_wardrobe_feature_enabled,
)

PREFS_KIND = "preferences"

EXAM_THRESHOLD_PRESETS = {
    # days before the exam, and the same-day heads-up hours before start (None: off)
    "standard": ([14, 7, 3, 1], 3),
    "relaxed": ([7, 3, 1], 3),
    "critical": ([3], None),
    "off": ([], None),
}
EXAM_THRESHOLD_LABELS = {
    "standard": "14, 7, 3, 1 days and 3 h before",
    "relaxed": "7, 3, 1 days and 3 h before",
    "critical": "only 3 days before",
    "off": "off",
}
TUITION_MODES = {
    "smart": "every 3 days, daily in the last 14 days",
    "weekly": "once a week",
    "daily_last7": "weekly, daily in the last 7 days",
    "off": "muted",
}
CAMPUS_ANCHORS = {"both": "Both (follow my classes)", "haarentor": "Haarentor", "wechloy": "Wechloy"}
DIETS = {
    "all": "Everything",
    "vegetarian": "Vegetarian",
    "vegan": "Vegan",
    "halal": "Halal / no pork",
    "fish": "Fish, no meat",
    "budget": "Budget (max 3.50 EUR)",
}
MORNING_SECTIONS = {
    "weather": "🌤️ Weather",
    "classes": "📅 Today's classes",
    "study": "🕒 Free time",
    "mensa": "🍽️ Mensa",
    "exams": "⏳ Exam countdown",
}
DELIVERY_MODES = {"instant": "Instant", "digest": "Evening digest at 18:00"}
FILE_DELIVERY = {
    "card": "Card with a download button",
    "upload": "Upload the file itself",
    "link": "Name and Stud.IP link only (saves mobile data)",
}
# Free time planning (schedule.plan_study_day): the student's own day and rules
FREE_STEP_MINUTES = 30
FREE_START_RANGE = (dtime(5, 0), dtime(12, 0))
FREE_END_RANGE = (dtime(13, 0), dtime(23, 30))
FREE_MIN_DAY_MINUTES = 120  # the planned day is at least this long
FREE_MIN_OPTIONS = (30, 45, 60, 90)  # shortest free window worth showing
FREE_REMINDER_OPTIONS = (0, 15, 30, 60)  # minutes before a window; 0: no reminder
LUNCH_OPTIONS = (0, 30, 45, 60)  # lunch break length; 0: none
BUSY_BLOCKS_MAX = 20
BUSY_LABEL_MAX = 30
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MORNING_EARLIEST = dtime(7, 0)
MORNING_LATEST = dtime(9, 30)
MORNING_STEP_MINUTES = 15
DIGEST_HOUR = 18
BUDGET_MAX_PRICE = 3.50

DEFAULTS: dict[str, Any] = {
    "watch_previous_semester": False,
    "scan_previous_semester": False,
    "exam_thresholds": "standard",
    "tuition_reminders": "smart",
    "campus_anchor": "both",
    "diet": "all",
    "food_avoid_codes": [],
    "food_avoid_keywords": [],
    "food_like_keywords": [],
    "morning_time": "07:00",
    "morning_sections": {key: True for key in MORNING_SECTIONS},
    "outfit": False,
    "outfit_evening": False,
    "outfit_midday": True,
    "quiet_hours": {"start": "23:00", "end": "08:00"},
    "delivery_mode": "instant",
    "file_delivery": "card",
    "free_day_start": "09:00",
    "free_day_end": "19:00",
    "free_min_minutes": 60,
    "free_reminder": 30,
    "free_weekends": False,
    "lunch_minutes": 45,
    # [{"days": [0..6], "start": "HH:MM", "end": "HH:MM", "label": str}]: never free time
    "busy_blocks": [],
}

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def morning_time_options() -> list[str]:
    options, at = [], datetime.combine(datetime(2000, 1, 1), MORNING_EARLIEST)
    while at.time() <= MORNING_LATEST:
        options.append(at.strftime("%H:%M"))
        at += timedelta(minutes=MORNING_STEP_MINUTES)
    return options


def _valid_hhmm(value) -> bool:
    return isinstance(value, str) and bool(_HHMM.match(value))


def free_time_options(bounds: tuple[dtime, dtime]) -> list[str]:
    """HH:MM choices in FREE_STEP_MINUTES steps between the bounds."""
    options, at = [], datetime.combine(datetime(2000, 1, 1), bounds[0])
    while at.time() <= bounds[1] and at.date() == datetime(2000, 1, 1).date():
        options.append(at.strftime("%H:%M"))
        at += timedelta(minutes=FREE_STEP_MINUTES)
    return options


def _option(key: str, value, options) -> int:
    if isinstance(value, bool) or value not in options:
        raise ValueError(f"{key} must be one of {list(options)}")
    return int(value)


def _busy_block(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError("a busy time is a dict")
    days = value.get("days")
    if (not isinstance(days, list) or not days
            or any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6 for d in days)):
        raise ValueError("busy time days are weekday numbers 0 (Mon) to 6 (Sun)")
    start, end = value.get("start"), value.get("end")
    if not (_valid_hhmm(start) and _valid_hhmm(end)) or str(start) >= str(end):
        raise ValueError("a busy time runs from 'HH:MM' to a later 'HH:MM' on the same day")
    label = value.get("label")
    label = label.strip()[:BUSY_LABEL_MAX] if isinstance(label, str) else ""
    return {"days": sorted(set(days)), "start": start, "end": end, "label": label or "Busy"}


def validate(key: str, value) -> Any:
    """The value to store for `key`, or ValueError when it is not allowed."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown preference {key!r}")
    choices: dict[str, set] = {
        "exam_thresholds": set(EXAM_THRESHOLD_PRESETS), "tuition_reminders": set(TUITION_MODES),
        "campus_anchor": set(CAMPUS_ANCHORS), "diet": set(DIETS), "delivery_mode": set(DELIVERY_MODES),
        "file_delivery": set(FILE_DELIVERY),
    }
    if key in choices:
        if not isinstance(value, str) or value not in choices[key]:
            raise ValueError(f"{key} must be one of {sorted(choices[key])}")
        return value
    if key == "free_day_start":
        if value not in free_time_options(FREE_START_RANGE):
            raise ValueError("free_day_start is 05:00 to 12:00 in 30 minute steps")
        return value
    if key == "free_day_end":
        if value not in free_time_options(FREE_END_RANGE):
            raise ValueError("free_day_end is 13:00 to 23:30 in 30 minute steps")
        return value
    if key == "free_min_minutes":
        return _option(key, value, FREE_MIN_OPTIONS)
    if key == "free_reminder":
        return _option(key, value, FREE_REMINDER_OPTIONS)
    if key == "lunch_minutes":
        return _option(key, value, LUNCH_OPTIONS)
    if key == "busy_blocks":
        if not isinstance(value, list) or len(value) > BUSY_BLOCKS_MAX:
            raise ValueError(f"busy_blocks is a list of at most {BUSY_BLOCKS_MAX} busy times")
        return [_busy_block(block) for block in value]
    if key in ("watch_previous_semester", "scan_previous_semester", "outfit",
               "outfit_evening", "outfit_midday", "free_weekends"):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean")
        return value
    if key == "morning_time":
        if value != "off" and value not in morning_time_options():
            raise ValueError("morning_time is 'off' or 07:00 to 09:30 in 15 minute steps")
        return value
    if key == "morning_sections":
        if not isinstance(value, dict) or set(value) - set(MORNING_SECTIONS):
            raise ValueError("unknown morning section")
        if any(not isinstance(enabled, bool) for enabled in value.values()):
            raise ValueError("morning section settings must be booleans")
        return {k: value.get(k, True) for k in MORNING_SECTIONS}
    if key == "quiet_hours":
        if value is None:
            return None
        if not (isinstance(value, dict) and _valid_hhmm(value.get("start")) and _valid_hhmm(value.get("end"))
                and value["start"] != value["end"]):
            raise ValueError("quiet_hours is None or {'start': 'HH:MM', 'end': 'HH:MM'}")
        return {"start": value["start"], "end": value["end"]}
    if key in ("food_avoid_codes", "food_avoid_keywords", "food_like_keywords"):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{key} is a list of strings")
        return [v.strip() for v in value if v.strip()]
    raise ValueError(f"no validator for {key!r}")


# Settings that used to be one switch for the whole bot; the old value
# carries over to the primary admin, everyone else starts from the default.
_LEGACY_GLOBAL_SWITCHES = {
    "outfit": get_wardrobe_feature_enabled,
}


def _legacy_switches() -> dict:
    values = {}
    for key, getter in _LEGACY_GLOBAL_SWITCHES.items():
        try:
            values[key] = bool(getter())
        except Exception:
            logging.debug("No global %s setting to carry over", key, exc_info=True)
    return values


def _initial(user_id: int) -> dict:
    """First preferences of a student: the old global settings carry over to
    the account they were made for (the primary admin), so nothing changes
    for them; everyone else starts from the defaults."""
    prefs: dict = {}
    if user_id == PRIMARY_ADMIN_ID:
        # the previous-semester switches do not carry over: they start off for everyone
        prefs.update(_legacy_switches())
        try:
            if db.exists("food_preferences.json"):
                food = db.load("food_preferences.json") or {}
                prefs["food_avoid_codes"] = list(food.get("avoid_codes") or [])
                prefs["food_avoid_keywords"] = list(food.get("avoid_keywords") or [])
                # the old global recommendation always left out pork, alcohol and gelatine:
                # an account that had such a file keeps that, a fresh install starts with "all"
                prefs["diet"] = "halal"
        except Exception:
            logging.debug("No food preferences to carry over", exc_info=True)
    return prefs


def get_prefs(user_id: int) -> dict:
    """The student's preferences merged over DEFAULTS (always complete)."""
    scope = db.get_user_scope(user_id)
    stored = scope.private(PREFS_KIND)
    if stored is None:
        stored = _initial(user_id)
    elif not isinstance(stored, dict):
        logging.warning("Resetting malformed preferences for user %s", user_id)
        stored = _initial(user_id)
    elif user_id == PRIMARY_ADMIN_ID and any(k not in stored for k in _LEGACY_GLOBAL_SWITCHES):
        # preferences made before these switches became per student
        stored = {**_legacy_switches(), **stored}

    # Private records survive deployments and may contain older or malformed
    # JSON shapes. Validate every known field before handing it to callers so
    # one bad nested value cannot break a settings screen or watcher job.
    merged = {}
    for key, default in DEFAULTS.items():
        candidate = stored.get(key, default)
        try:
            merged[key] = validate(key, candidate)
        except (TypeError, ValueError):
            logging.warning("Resetting malformed preference %s for user %s", key, user_id)
            merged[key] = validate(key, default)
    if stored != merged:
        scope.save_private(PREFS_KIND, merged)
    return merged


def get_pref(user_id: Optional[int], key: str) -> Any:
    """One preference; the default when there is no student."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown preference {key!r}")
    if user_id is None:
        return DEFAULTS[key]
    try:
        return get_prefs(user_id)[key]
    except ValueError:
        raise
    except Exception:
        logging.warning("Preferences unavailable for a student; using the default for %s", key)
        return DEFAULTS[key]


def set_pref(user_id: int, key: str, value) -> Any:
    """Validate and store one preference; returns the stored value."""
    value = validate(key, value)
    scope = db.get_user_scope(user_id)
    stored = get_prefs(user_id)
    stored[key] = value
    scope.save_private(PREFS_KIND, stored)
    if scope.private(PREFS_KIND) != stored:
        raise RuntimeError(f"Preference {key!r} was not saved for this user")
    return value


def cycle_choice(user_id: int, key: str, choices) -> Any:
    """Move a choice preference to the next option."""
    order = list(choices)
    current = get_pref(user_id, key)
    nxt = order[(order.index(current) + 1) % len(order)] if current in order else order[0]
    return set_pref(user_id, key, nxt)


# ── derived answers ───────────────────────────────────────────────────────────

def exam_thresholds(user_id: Optional[int]) -> tuple[list[int], Optional[int]]:
    """(days before the exam, hours-before heads-up or None) for the student."""
    days, hours = EXAM_THRESHOLD_PRESETS[get_pref(user_id, "exam_thresholds")]
    return list(days), hours


def tuition_should_remind(mode: str, days_left: Optional[int], days_since_last: Optional[int],
                          first_time: bool) -> bool:
    """Whether to send an unpaid-fee reminder today (one a day at most)."""
    if mode == "off":
        return False
    if first_time:
        return True
    if days_since_last is not None and days_since_last < 1:
        return False
    if mode == "weekly":
        return days_since_last is None or days_since_last >= 7
    if mode == "daily_last7":
        if days_left is not None and days_left <= 7:
            return True
        return days_since_last is None or days_since_last >= 7
    # smart: daily in the last 14 days, else every 3 days
    if days_left is None or days_left <= 14:
        return True
    return days_since_last is None or days_since_last >= 3


def morning_send_time(user_id: int) -> Optional[dtime]:
    value = get_pref(user_id, "morning_time")
    if value == "off":
        return None
    hh, mm = value.split(":")
    return dtime(int(hh), int(mm))


def _t(value: str) -> dtime:
    hh, mm = value.split(":")
    return dtime(int(hh), int(mm))


def in_quiet_hours(user_id: Optional[int], now: datetime) -> bool:
    quiet = get_pref(user_id, "quiet_hours")
    if not quiet:
        return False
    start, end, at = _t(quiet["start"]), _t(quiet["end"]), now.astimezone(TZ_BERLIN).time()
    return start <= at < end if start < end else (at >= start or at < end)


def free_time_settings(user_id: Optional[int]) -> dict:
    """The student's free time rules with times as datetime.time (the defaults
    without a student, or when the preferences cannot be read)."""
    try:
        p = get_prefs(user_id) if user_id is not None else dict(DEFAULTS)
    except Exception:
        logging.warning("Preferences unavailable for a student; planning free time with the defaults")
        p = dict(DEFAULTS)
    start, end = _t(p["free_day_start"]), _t(p["free_day_end"])
    if (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute) < FREE_MIN_DAY_MINUTES:
        start, end = _t(DEFAULTS["free_day_start"]), _t(DEFAULTS["free_day_end"])
    return {
        "day_start": start,
        "day_end": end,
        "min_minutes": p["free_min_minutes"],
        "reminder": p["free_reminder"],
        "weekends": p["free_weekends"],
        "lunch_minutes": p["lunch_minutes"],
        "busy_blocks": [{**b, "start": _t(b["start"]), "end": _t(b["end"])} for b in p["busy_blocks"]],
    }


def format_days(days) -> str:
    """'Mon-Fri', 'Mon, Wed', 'Every day' for a list of weekday numbers."""
    days = sorted(set(days))
    if days == list(range(7)):
        return "Every day"
    runs: list[list[int]] = []
    for d in days:
        if runs and d == runs[-1][-1] + 1:
            runs[-1].append(d)
        else:
            runs.append([d])
    return ", ".join(WEEKDAY_NAMES[r[0]] if len(r) == 1 else
                     (f"{WEEKDAY_NAMES[r[0]]}, {WEEKDAY_NAMES[r[1]]}" if len(r) == 2 else
                      f"{WEEKDAY_NAMES[r[0]]}-{WEEKDAY_NAMES[r[-1]]}") for r in runs)


def format_busy_block(block: dict) -> str:
    return f"{format_days(block['days'])} {block['start']}-{block['end']} {block['label']}"


_DAY_WORDS = {
    "mon": [0], "monday": [0], "mo": [0], "montag": [0],
    "tue": [1], "tues": [1], "tuesday": [1], "di": [1], "dienstag": [1],
    "wed": [2], "wednesday": [2], "mi": [2], "mittwoch": [2],
    "thu": [3], "thur": [3], "thurs": [3], "thursday": [3], "do": [3], "donnerstag": [3],
    "fri": [4], "friday": [4], "fr": [4], "freitag": [4],
    "sat": [5], "saturday": [5], "sa": [5], "samstag": [5],
    "sun": [6], "sunday": [6], "so": [6], "sonntag": [6],
    "weekdays": [0, 1, 2, 3, 4], "weekday": [0, 1, 2, 3, 4], "workdays": [0, 1, 2, 3, 4],
    "weekend": [5, 6], "weekends": [5, 6],
    "daily": list(range(7)), "everyday": list(range(7)),
}
_TIME_RANGE = re.compile(
    r"(?<![\d:])(\d{1,2})(?:[:.](\d{2}))?\s*(?:-|\u2013|to|until|bis)\s*(\d{1,2})(?:[:.](\d{2}))?(?![\d:])",
    re.IGNORECASE)


def _hhmm(hour: str, minute: Optional[str]) -> str:
    h, m = int(hour), int(minute or 0)
    if h == 24 and m == 0:
        h, m = 23, 59
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("That time doesn't exist.")
    return f"{h:02d}:{m:02d}"


def parse_busy_block(text: str) -> dict:
    """A busy time from a message like 'Tue 14:00-18:00 Work', 'Mon, Wed 8-10 Gym'
    or 'Weekdays 17:30-19:00 Job'. ValueError with a message for the student."""
    text = " ".join((text or "").split())
    match = _TIME_RANGE.search(text)
    if not match:
        raise ValueError("I couldn't find a time like 14:00-18:00.")
    start, end = _hhmm(match.group(1), match.group(2)), _hhmm(match.group(3), match.group(4))
    if start >= end:
        raise ValueError("The end has to be later than the start (on the same day).")
    days: set[int] = set()
    words = re.split(r"[\s,;&/+]+|\band\b", text[:match.start()].lower().replace("every day", "everyday"))
    for word in filter(None, (w.strip(".") for w in words)):
        span = word.split("-")
        if len(span) == 2 and span[0] in _DAY_WORDS and span[1] in _DAY_WORDS:
            a, b = _DAY_WORDS[span[0]][0], _DAY_WORDS[span[1]][0]
            days.update(range(a, b + 1) if a <= b else [*range(a, 7), *range(0, b + 1)])
        elif word in _DAY_WORDS:
            days.update(_DAY_WORDS[word])
        else:
            raise ValueError(f"\"{word}\" isn't a day I know. Use Mon, Tue, ... Sun, Weekdays or Every day.")
    if not days:
        raise ValueError("Which day? Start with a day, like Tue or Weekdays.")
    label = text[match.end():].strip(" -:,")
    return _busy_block({"days": sorted(days), "start": start, "end": end, "label": label})


def add_busy_block(user_id: int, block: dict) -> list:
    blocks = list(get_pref(user_id, "busy_blocks"))
    if len(blocks) >= BUSY_BLOCKS_MAX:
        raise ValueError(f"You already have {BUSY_BLOCKS_MAX} busy times. Remove one first.")
    if block in blocks:
        return blocks
    return set_pref(user_id, "busy_blocks", blocks + [block])


def campus_anchor(user_id: Optional[int]) -> Optional[str]:
    """The campus to assume when the classes don't say (None: follow them)."""
    anchor = get_pref(user_id, "campus_anchor")
    return None if anchor == "both" else anchor


# Mensa codes (see mensa.ALLERGEN_CODE_NAMES)
PORK_CODES = {"S", "Sch", "Su"}
MEAT_CODES_NO_FISH = PORK_CODES | {"G", "R", "L", "W"}
FISH_CODES = {"F", "Fi"}
ANIMAL_BY_PRODUCT_CODES = {"RG", "SG", "KL"}  # gelatine and calf rennet
VEGAN_EXTRA_CODES = {"Ei", "Mi"}


def diet_filter(diet: str) -> dict:
    """{"avoid_codes", "avoid_keywords", "max_price"} for a diet."""
    if diet == "vegetarian":
        codes = MEAT_CODES_NO_FISH | FISH_CODES | ANIMAL_BY_PRODUCT_CODES
        return {"avoid_codes": codes, "avoid_keywords": set(), "max_price": None}
    if diet == "vegan":
        codes = MEAT_CODES_NO_FISH | FISH_CODES | ANIMAL_BY_PRODUCT_CODES | VEGAN_EXTRA_CODES
        return {"avoid_codes": codes, "avoid_keywords": {"honig", "honey"}, "max_price": None}
    if diet == "halal":
        return {"avoid_codes": PORK_CODES | {"A", "RG", "SG"}, "avoid_keywords": {"wine", "wein"}, "max_price": None}
    if diet == "fish":
        return {"avoid_codes": MEAT_CODES_NO_FISH | ANIMAL_BY_PRODUCT_CODES, "avoid_keywords": set(), "max_price": None}
    if diet == "budget":
        return {"avoid_codes": set(), "avoid_keywords": set(), "max_price": BUDGET_MAX_PRICE}
    return {"avoid_codes": set(), "avoid_keywords": set(), "max_price": None}


def food_filter(user_id: Optional[int]) -> dict:
    """The student's diet plus their own avoided codes and keywords."""
    prefs = get_prefs(user_id) if user_id is not None else dict(DEFAULTS)
    base = diet_filter(prefs["diet"])
    return {
        "diet": prefs["diet"],
        "avoid_codes": set(base["avoid_codes"]) | set(prefs["food_avoid_codes"]),
        "avoid_keywords": {k.lower() for k in base["avoid_keywords"]} | {k.lower() for k in prefs["food_avoid_keywords"]},
        "like_keywords": [k.lower() for k in prefs["food_like_keywords"]],
        "max_price": base["max_price"],
    }
