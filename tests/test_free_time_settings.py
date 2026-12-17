"""Each student plans their own free time: the planned day, the shortest
window, reminders, weekends, the lunch break and recurring busy times."""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from datetime import date, datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_handler, use_temp_db  # noqa: E402
use_temp_db()

from studip_utils import TZ_BERLIN  # noqa: E402
from unibot import menus, schedule, settings_menu  # noqa: E402
from unibot import preferences as prefs  # noqa: E402

UID = 7801
WED, SAT = date(2026, 11, 4), date(2026, 11, 7)


def _at(day, hm):
    h, m = map(int, hm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=TZ_BERLIN)


def _event(start, end, title="Lecture", day=WED):
    return {"date_key": day, "start_dt": _at(day, start), "end_dt": _at(day, end), "title": title,
            "location": "A05 1-161", "course_id": "c1", "is_cancelled": False}


def _spans(entries):
    return [(e["start_dt"].strftime("%H:%M"), e["end_dt"].strftime("%H:%M")) for e in entries]


class BusyTimeParserTests(unittest.TestCase):
    def test_the_usual_ways_of_writing_it(self):
        cases = {
            "Tue 14:00-18:00 Work": "Tue 14:00-18:00 Work",
            "Mon, Wed 8-10 Gym": "Mon, Wed 08:00-10:00 Gym",
            "Weekdays 17:30-19:00 Job": "Mon-Fri 17:30-19:00 Job",
            "every day 7.30 to 8.15": "Every day 07:30-08:15 Busy",
            "Di 9-12 Nebenjob": "Tue 09:00-12:00 Nebenjob",
            "Sat-Sun 10:00-14:00": "Sat, Sun 10:00-14:00 Busy",
        }
        for text, shown in cases.items():
            self.assertEqual(prefs.format_busy_block(prefs.parse_busy_block(text)), shown, text)

    def test_what_it_refuses_says_why(self):
        for text, reason in (("xyz 9-10", "isn't a day"), ("Tue 18-14", "later than the start"),
                             ("Tue work", "couldn't find a time"), ("14:00-15:00 Gym", "Which day")):
            with self.assertRaises(ValueError) as caught:
                prefs.parse_busy_block(text)
            self.assertIn(reason, str(caught.exception), text)

    def test_stored_busy_times_are_checked(self):
        with self.assertRaises(ValueError):
            prefs.validate("busy_blocks", [{"days": [7], "start": "09:00", "end": "10:00", "label": "x"}])
        with self.assertRaises(ValueError):
            prefs.validate("free_min_minutes", True)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        activate_student(UID)
        self.addCleanup(lambda: [prefs.set_pref(UID, k, v) for k, v in prefs.DEFAULTS.items()
                                 if k.startswith(("free_", "lunch_", "busy_"))])

    def plan(self, events, day=WED, **kw):
        return schedule.plan_study_day(events, day, user_id=UID, **kw)

    def test_the_planned_day_is_the_students(self):
        prefs.set_pref(UID, "free_day_start", "08:00")
        prefs.set_pref(UID, "free_day_end", "22:00")
        prefs.set_pref(UID, "lunch_minutes", 0)
        plan = self.plan([_event("10:00", "12:00")])
        self.assertEqual(_spans(plan["windows"]), [("08:00", "10:00"), ("12:00", "22:00")])
        self.assertIsNone(plan["lunch"])

    def test_the_shortest_window_is_the_students(self):
        events = [_event("09:00", "10:00"), _event("10:45", "12:00"), _event("13:00", "19:00")]
        prefs.set_pref(UID, "lunch_minutes", 0)
        self.assertEqual(_spans(self.plan(events)["windows"]), [("12:00", "13:00")])
        prefs.set_pref(UID, "free_min_minutes", 45)
        self.assertEqual(_spans(self.plan(events)["windows"]), [("10:00", "10:45"), ("12:00", "13:00")])

    def test_busy_times_are_never_free_and_lunch_avoids_them(self):
        prefs.add_busy_block(UID, prefs.parse_busy_block("Wed 11:30-13:00 Work"))
        prefs.add_busy_block(UID, prefs.parse_busy_block("Tue 09:00-19:00 Other day"))
        plan = self.plan([])
        self.assertEqual(_spans([plan["lunch"]]), [("13:00", "13:45")])
        self.assertEqual(_spans(plan["windows"]), [("09:00", "11:30"), ("13:45", "19:00")])
        self.assertEqual(plan["windows"][0]["description"], "before Work")

    def test_weekends_only_when_planned(self):
        self.assertEqual(self.plan([], day=SAT), {"windows": [], "lunch": None})
        prefs.set_pref(UID, "free_weekends", True)
        plan = self.plan([], day=SAT)
        self.assertEqual(_spans(plan["windows"]), [("09:00", "12:00"), ("12:45", "19:00")])
        week = schedule.find_weekly_study_gaps([], date(2026, 11, 2))
        self.assertEqual(len(week), 10)  # acting as no student: the defaults, Mon-Fri

    def test_the_lunch_length_is_the_students(self):
        prefs.set_pref(UID, "lunch_minutes", 60)
        self.assertEqual(_spans([self.plan([])["lunch"]]), [("12:00", "13:00")])

    def _reminders_at(self, now):
        bot = mock.MagicMock()
        bot.send_message = mock.AsyncMock()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        with mock.patch.object(schedule, "get_calendar_events",
                               mock.AsyncMock(return_value=[_event("10:00", "12:00", day=date(2026, 11, 2))])), \
                mock.patch.object(schedule, "load_reminders_cache", return_value={}), \
                mock.patch.object(schedule, "save_reminders_cache"), \
                mock.patch.object(schedule, "datetime", Clock):
            asyncio.run(schedule.check_calendar_reminders(bot, chat_id=UID, silent=True))
        return [c.kwargs["text"] for c in bot.send_message.await_args_list if "FREE TIME" in c.kwargs["text"]]

    def test_the_reminder_lead_is_the_students(self):
        self.assertEqual(len(self._reminders_at(_at(WED, "08:30"))), 1)  # 30 min before 09:00
        prefs.set_pref(UID, "free_reminder", 60)
        self.assertEqual(self._reminders_at(_at(WED, "08:30")), [])
        self.assertEqual(len(self._reminders_at(_at(WED, "08:00"))), 1)
        prefs.set_pref(UID, "free_reminder", 0)
        self.assertEqual(self._reminders_at(_at(WED, "08:30")), [])


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        activate_student(UID)
        self.addCleanup(lambda: [prefs.set_pref(UID, k, v) for k, v in prefs.DEFAULTS.items()
                                 if k.startswith(("free_", "lunch_", "busy_"))])

    def tap(self, *parts):
        return settings_menu.apply_action(UID, ["settings", *parts])

    def test_buttons_change_the_plan(self):
        self.assertEqual(self.tap("fs", "earlier"), "free")
        self.assertEqual(self.tap("fe", "later"), "free")
        self.tap("cycle", "free_min_minutes")
        self.tap("cycle", "free_reminder")
        self.tap("flip", "free_weekends")
        self.tap("cycle", "lunch_minutes")
        p = prefs.get_prefs(UID)
        self.assertEqual((p["free_day_start"], p["free_day_end"]), ("08:30", "19:30"))
        self.assertEqual((p["free_min_minutes"], p["free_reminder"], p["free_weekends"], p["lunch_minutes"]),
                         (90, 60, True, 60))
        text, _markup = settings_menu.free_time_view(UID)
        self.assertIn("Planned day: <b>08:30 to 19:30</b>", text)

    def test_the_planned_day_stays_two_hours_long(self):
        prefs.set_pref(UID, "free_day_start", "12:00")
        prefs.set_pref(UID, "free_day_end", "14:00")
        with self.assertRaises(ValueError):
            self.tap("fe", "earlier")
        self.assertEqual(prefs.get_pref(UID, "free_day_end"), "14:00")

    def test_add_and_remove_a_busy_time(self):
        query = mock.MagicMock(data="settings|busyadd", from_user=types.SimpleNamespace(id=UID))
        query.answer = mock.AsyncMock()
        query.message.reply_text = mock.AsyncMock()
        context = types.SimpleNamespace(user_data={})
        run_handler(settings_menu.handle_settings,
                    types.SimpleNamespace(callback_query=query, effective_user=query.from_user), context)
        self.assertEqual(context.user_data["pending_step"], "busy_block")

        def send(text):
            message = mock.MagicMock(text=text)
            message.reply_text = mock.AsyncMock()
            update = types.SimpleNamespace(message=message, effective_message=message,
                                           effective_user=types.SimpleNamespace(id=UID))
            run_handler(menus.handle_pending_step, update, context)
            return message.reply_text.await_args_list

        replies = send("Someday 9-10")
        self.assertIn("isn't a day I know", replies[0].args[0])
        self.assertEqual(context.user_data["pending_step"], "busy_block")  # one more try
        replies = send("Weekdays 17:30-19:00 Job")
        self.assertNotIn("pending_step", context.user_data)
        self.assertIn("Saved: Mon-Fri 17:30-19:00 Job", replies[0].args[0])
        self.assertIn("Busy times", replies[1].args[0])
        self.assertEqual(len(prefs.get_pref(UID, "busy_blocks")), 1)

        self.assertEqual(self.tap("busydel", "0"), "free")
        self.assertEqual(prefs.get_pref(UID, "busy_blocks"), [])


if __name__ == "__main__":
    unittest.main()
