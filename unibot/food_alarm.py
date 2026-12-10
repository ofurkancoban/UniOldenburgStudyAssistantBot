"""Food alarm: a message when a dish the student loves is on the Mensa plan.

A student picks dishes to watch (one-tap pizza and döner, or any word of
their own). The public Speiseplan of both canteens is read a few times a day
for the days it already shows (about a week and a half ahead); a matching
dish is announced once when it first appears, and on the day it is served a
short reminder comes in the morning. The student's diet and avoided
ingredients still apply, so a vegetarian watching pizza never hears about
salami pizza.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from datetime import date, datetime, time as dtime, timedelta
from typing import Callable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from studip_utils import TZ_BERLIN
from unibot import db, stagger
from unibot.auth import ACTIVE, acting_as, is_user_allowed, lifecycle_state
from unibot.mensa import (
    _fetch_speiseplan_html,
    _is_dish_hidden,
    _text_has_form,
    effective_food_filter,
    keyword_forms,
    parse_food_words,
    parse_speiseplan_meals,
)
from unibot.preferences import in_quiet_hours
from unibot.storage import personal_record, save_personal_record

FOOD_ALARM_RECORD = "food_alarm"  # {"words": [...], "sent": {"YYYY-MM-DD": {"announced": [...], "reminded": bool}}}
CANTEENS = {"2": "Mensa Uhlhornsweg", "3": "Mensa Wechloy"}
# One-tap dishes: the forms to look for in a dish name (the plan comes in English,
# German spellings are kept in case a name is not translated)
PRESETS = {
    "pizza": ("pizza",),
    "döner": ("döner", "doner", "kebab", "kebap", "dürüm"),
}
PRESET_LABELS = {"pizza": "🍕 Pizza", "döner": "🥙 Döner"}
WORD_ICONS = {"pizza": "🍕", "döner": "🥙"}
MAX_WORDS = 10
DAYS_AHEAD = 12  # the plan shows about a week and a half
SCAN_SECONDS = 3 * 3600  # the plan is read this often (it is public and the same for everyone)
SCAN_RETRY_SECONDS = 20 * 60  # after a scan that found no canteen at all
REMINDER_FROM = dtime(9, 0)  # the reminder on the day comes in this window
REMINDER_UNTIL = dtime(13, 30)  # later the Mensa is about to close

_scan: dict = {"at": 0.0, "days": {}}  # (canteen, day) -> list of meals


# ── the student's words ───────────────────────────────────────────────────────

def _record(user_id: int) -> dict:
    stored = personal_record(user_id, FOOD_ALARM_RECORD)
    record = stored if isinstance(stored, dict) else {}
    words = [w for w in record.get("words") or [] if isinstance(w, str)]
    stored_sent = record.get("sent")
    sent = dict(stored_sent) if isinstance(stored_sent, dict) else {}
    return {"words": words, "sent": sent}


def alarm_words(user_id: int) -> list[str]:
    return _record(user_id)["words"]


def _save(user_id: int, record: dict) -> None:
    save_personal_record(user_id, FOOD_ALARM_RECORD, record)


def _canonical(word: str) -> str:
    """"doner", "Döner" and "kebab" are all the döner preset."""
    lowered = word.strip().lower()
    for preset, forms in PRESETS.items():
        if lowered == preset or lowered in forms:
            return preset
    return lowered


def toggle_preset(user_id: int, preset: str) -> bool:
    """Turn a one-tap dish on or off; True when it is now watched."""
    record = _record(user_id)
    if preset in record["words"]:
        record["words"] = [w for w in record["words"] if w != preset]
        on = False
    else:
        record["words"] = [*record["words"], preset][-MAX_WORDS:]
        on = True
    _save(user_id, record)
    return on


def add_words(user_id: int, text: str) -> tuple[list[str], list[str], bool]:
    """(added, already watched, list full) for the dishes typed in `text`."""
    record = _record(user_id)
    added, known = [], []
    full = False
    for word in (_canonical(w) for w in parse_food_words(text)):
        if word in record["words"]:
            if word not in known:
                known.append(word)
            continue
        if len(record["words"]) >= MAX_WORDS:
            full = True
            break
        record["words"].append(word)
        added.append(word)
    if added:
        _save(user_id, record)
    return added, known, full


def _tag(word: str) -> str:
    return hashlib.sha1(word.encode("utf-8")).hexdigest()[:8]


def remove_data(index: int, word: str) -> str:
    """Callback data for removing one word: its place and a short hash, so a
    stale button can't remove a different word."""
    return f"food_alarm|rm|{index}:{_tag(word)}"


def remove_word(user_id: int, ref: str) -> Optional[str]:
    record = _record(user_id)
    match = re.fullmatch(r"(\d+):([0-9a-f]{8})", ref or "")
    if not match:
        return None
    index = int(match.group(1))
    if index >= len(record["words"]) or _tag(record["words"][index]) != match.group(2):
        return None
    word = record["words"].pop(index)
    _save(user_id, record)
    return word


# ── matching ──────────────────────────────────────────────────────────────────

def _forms(word: str) -> set[str]:
    return set(PRESETS.get(word, ())) | keyword_forms(word)


def matching_words(dish_name: str, words: list[str]) -> list[str]:
    text = (dish_name or "").lower()
    return [w for w in words if any(_text_has_form(text, form) for form in _forms(w))]


def _label(word: str) -> str:
    return PRESET_LABELS.get(word, word)


def _icon(words: list[str]) -> str:
    return next((WORD_ICONS[w] for w in words if w in WORD_ICONS), "🍽️")


def _key(loc_id: str, dish_name: str) -> str:
    name = re.sub(r"\s+", " ", dish_name.strip().lower())
    return f"{loc_id}|{name}"


def student_matches(user_id: int, today: date) -> list[dict]:
    """Dishes on the scanned plan, from today on, that this student watches and may eat."""
    words = alarm_words(user_id)
    if not words:
        return []
    food = effective_food_filter(user_id)
    found = []
    for (loc_id, day), meals in sorted(_scan["days"].items(), key=lambda item: (item[0][1], item[0][0])):
        if day < today:
            continue
        for meal in meals:
            hits = matching_words(meal["name"], words)
            if not hits or _is_dish_hidden(meal, food["avoid_codes"], food["avoid_keywords"]):
                continue
            found.append({"loc_id": loc_id, "day": day, "name": meal["name"], "price": meal.get("price") or "",
                          "words": hits, "key": _key(loc_id, meal["name"])})
    return found


# ── reading the plan ──────────────────────────────────────────────────────────

async def scan_menus(now: datetime, force: bool = False) -> bool:
    """Read both canteens' plans for the days ahead. True when a fresh scan ran."""
    age = time.time() - _scan["at"]
    if not force and (age < SCAN_SECONDS or (not _scan["days"] and age < SCAN_RETRY_SECONDS)):
        return False
    today = now.astimezone(TZ_BERLIN).date()
    days: dict = {}
    for offset in range(DAYS_AHEAD + 1):
        day = today + timedelta(days=offset)
        if day.isoweekday() > 5:
            continue  # the canteens are closed at the weekend
        for loc_id in CANTEENS:
            page = await _fetch_speiseplan_html(loc_id, day)
            if not page:
                continue
            try:
                meals = parse_speiseplan_meals(page)
            except Exception as e:
                logging.warning("Food alarm: the plan of %s on %s did not parse: %s", loc_id, day, e)
                continue
            if meals:
                days[(loc_id, day)] = meals
    _scan["at"] = time.time()
    if days:
        _scan["days"] = days
    else:
        logging.info("Food alarm: no canteen plan was readable")
    return True


# ── messages ──────────────────────────────────────────────────────────────────

def _relative(day: date, today: date) -> str:
    days = (day - today).days
    return "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"


def _dish_line(match: dict) -> str:
    price = f" · {html.escape(match['price'])}" if match["price"] else ""
    return (f"{_icon(match['words'])} <b>{html.escape(match['name'])}</b>\n"
            f"    {CANTEENS[match['loc_id']]}{price}")


def announcement_text(matches: list[dict], today: date) -> str:
    lines = ["⏰ <b>FOOD ALARM</b>", "━━━━━━━━━━━━━━━━━━"]
    for day in sorted({m["day"] for m in matches}):
        lines.append(f"📅 <b>{day:%a, %d.%m}</b> ({_relative(day, today)})")
        lines.extend(_dish_line(m) for m in matches if m["day"] == day)
        lines.append("")
    return "\n".join(lines).rstrip()


def reminder_text(matches: list[dict]) -> str:
    lines = ["⏰ <b>TODAY AT THE MENSA</b>", "━━━━━━━━━━━━━━━━━━"]
    lines.extend(_dish_line(m) for m in matches)
    return "\n".join(lines)


SETTINGS_MARKUP = InlineKeyboardMarkup([[InlineKeyboardButton("⏰ Food alarm settings", callback_data="food_alarm")]])


async def check_student(bot, user_id: int, now: datetime, still_allowed: Callable[[], bool]) -> int:
    """Send this student what is due: new dishes on the plan, and on the day
    the morning reminder. Runs in the student's data context (acting_as), so a
    deletion while it sends stops it. Returns how many messages went out."""
    now = now.astimezone(TZ_BERLIN)
    today = now.date()
    matches = student_matches(user_id, today)
    stored = _record(user_id)["sent"]
    sent = {day: entry for day, entry in stored.items() if day >= today.isoformat()}  # past days pruned

    def save() -> None:
        if db.private_context_is_current(user_id):
            record = _record(user_id)  # the words may have changed while sending
            record["sent"] = sent
            _save(user_id, record)

    if not matches:
        if sent != stored:
            save()
        return 0
    if stagger.is_night(now) or in_quiet_hours(user_id, now):
        return 0

    def entry(day: date) -> dict:
        return sent.setdefault(day.isoformat(), {"announced": [], "reminded": False})

    new = [m for m in matches if m["key"] not in entry(m["day"])["announced"]]
    # today's dishes come only with the morning reminder (after it they are no news)
    news = [m for m in new if m["day"] != today]
    todays = [m for m in matches if m["day"] == today]
    remind = bool(todays) and REMINDER_FROM <= now.time() < REMINDER_UNTIL and not entry(today)["reminded"]
    messages = 0
    if news:
        if not still_allowed():
            return 0
        await bot.send_message(chat_id=user_id, text=announcement_text(news, today), parse_mode="HTML",
                               reply_markup=SETTINGS_MARKUP)
        messages += 1
    for m in new:
        entry(m["day"])["announced"].append(m["key"])
    save()  # before the next message, so a failure there never repeats this one
    if remind and still_allowed():
        await bot.send_message(chat_id=user_id, text=reminder_text(todays), parse_mode="HTML",
                               reply_markup=SETTINGS_MARKUP)
        entry(today)["reminded"] = True
        messages += 1
        save()
    return messages


async def run_food_alarms(bot, user_ids: list[int], now: datetime) -> int:
    """The watcher's job: refresh the plan when due and check every student
    who watches a dish. Returns how many messages went out."""
    watching = [uid for uid in user_ids if alarm_words(uid)]
    if not watching:
        return 0
    await scan_menus(now)
    if not _scan["days"]:
        return 0
    total = 0
    for uid in watching:
        def allowed(uid=uid) -> bool:
            return (db.private_context_is_current(uid) and is_user_allowed(uid)
                    and lifecycle_state(uid) == ACTIVE)
        with acting_as(uid):
            if not allowed():
                continue
            try:
                total += await check_student(bot, uid, now, allowed)
            except TelegramError as e:
                logging.warning("Food alarm could not reach %s: %s", uid, e)
            except Exception:
                logging.warning("Food alarm failed for %s", uid, exc_info=True)
    return total


# ── settings screen ───────────────────────────────────────────────────────────

ADD_PROMPT = ("⏰ Which dish should I watch for? Send one or more, separated by commas "
              "(for example: lasagne, burger, falafel). /cancel to stop.")


def view(user_id: int, today: Optional[date] = None) -> tuple[str, InlineKeyboardMarkup]:
    words = alarm_words(user_id)
    lines = ["⏰ <b>Food Alarm</b>", "",
             "Get a message as soon as a dish you love shows up on the plan of Mensa Uhlhornsweg or Wechloy "
             f"(it shows about {DAYS_AHEAD - 3} to {DAYS_AHEAD} days ahead), and a reminder on the morning it is served.",
             ""]
    if words:
        lines.append("Watching: " + ", ".join(html.escape(_label(w)) for w in words))
    else:
        lines.append("<i>Nothing watched yet. Tap a dish below or add your own.</i>")
    if words and _scan["days"]:
        upcoming = student_matches(user_id, today or datetime.now(TZ_BERLIN).date())
        if upcoming:
            lines += ["", "<b>On the plan:</b>"]
            lines += [f"{_icon(m['words'])} {m['day']:%a %d.%m} · {html.escape(m['name'])} "
                      f"({CANTEENS[m['loc_id']].removeprefix('Mensa ')})" for m in upcoming[:8]]
    lines += ["", "<i>Your diet and avoided ingredients still apply.</i>"]
    rows = [[InlineKeyboardButton(f"{'✅' if preset in words else '🔲'} {PRESET_LABELS[preset]}",
                                  callback_data=f"food_alarm|t|{preset}") for preset in PRESETS]]
    if len(words) < MAX_WORDS:
        rows.append([InlineKeyboardButton("➕ Add a dish", callback_data="food_alarm|add")])
    for index, word in enumerate(words):
        if word not in PRESETS:
            rows.append([InlineKeyboardButton(f"🗑️ {word}", callback_data=remove_data(index, word))])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def handle_food_alarm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """food_alarm opens the screen; food_alarm|t|<preset> toggles a one-tap
    dish, food_alarm|add asks for words, food_alarm|rm|<ref> removes one."""
    query = update.callback_query
    user_id = query.from_user.id
    if not is_user_allowed(user_id):
        await query.answer("Not authorized.")
        return
    parts = (query.data or "").split("|")
    action = parts[1] if len(parts) > 1 else ""
    if action == "add":
        await query.answer()
        if len(alarm_words(user_id)) >= MAX_WORDS:
            return
        if context.user_data is not None:
            context.user_data["pending_step"] = "food_alarm_add"
        await query.message.reply_text(ADD_PROMPT)
        return
    if action == "t" and len(parts) > 2 and parts[2] in PRESETS:
        on = toggle_preset(user_id, parts[2])
        await query.answer(f"{PRESET_LABELS[parts[2]]} {'on' if on else 'off'}")
    elif action == "rm" and len(parts) > 2:
        removed = remove_word(user_id, parts[2])
        await query.answer(f"Removed {removed}" if removed else "Already removed")
    else:
        await query.answer()
    text, markup = view(user_id)
    if action:
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            return
        except TelegramError:
            pass
    await query.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def added_reply(added: list[str], known: list[str], full: bool) -> str:
    if not added and not known:
        return "🤷 I didn't find a dish in that. Send words like: lasagne, burger."
    parts = []
    if added:
        parts.append(f"⏰ Watching now: {', '.join(_label(w) for w in added)}.")
    if known:
        parts.append(f"Already watched: {', '.join(_label(w) for w in known)}.")
    if full:
        parts.append(f"The list is full ({MAX_WORDS} dishes), remove one first.")
    return " ".join(parts)
