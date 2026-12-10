"""Sessions Stud.IP cancels for a lecture-free period (the Christmas break)
are not announced one by one as they come into view, a single class called
off still is, and every session alert says how far away its date is."""

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import use_temp_db  # noqa: E402
use_temp_db()

from studip_utils import TZ_BERLIN  # noqa: E402
from unibot import course_registry, monitoring, schedule, state  # noqa: E402

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=TZ_BERLIN)


def _session(sid, day, cancelled, hour=10):
    return {"id": sid, "attributes": {"start": f"2026-12-{day:02d}T{hour:02d}:00:00+01:00",
                                      "end": f"2026-12-{day:02d}T{hour + 2:02d}:00:00+01:00",
                                      "is-cancelled": cancelled, "location": "A1"}}


def _events(cid, *sessions):
    return schedule._course_session_events(cid, cid, list(sessions), NOW)


class BreakDaysTests(unittest.TestCase):
    def test_a_run_of_cancelled_days_across_courses_is_a_break(self):
        days = schedule._break_days({
            "a": _events("a", _session("a1", 15, False), _session("a2", 18, True), _session("a3", 22, True)),
            "b": _events("b", _session("b1", 16, False), _session("b2", 23, True)),
            "c": _events("c", _session("c1", 24, True)),
        })
        self.assertEqual({d.day for d in days}, {18, 22, 23, 24})  # Fri 18 to Tue 22 skips a weekend and a Monday

    def test_one_course_called_off_is_not_a_break(self):
        days = schedule._break_days({
            "a": _events("a", _session("a1", 15, True), _session("a2", 16, True)),
            "b": _events("b", _session("b1", 17, False)),
        })
        self.assertEqual(days, set())

    def test_far_apart_cancellations_of_two_courses_are_not_a_break(self):
        days = schedule._break_days({
            "a": _events("a", _session("a1", 12, True)),
            "b": _events("b", _session("b1", 20, True)),
        })
        self.assertEqual(days, set())

    def test_a_held_session_in_between_ends_the_run(self):
        days = schedule._break_days({
            "a": _events("a", _session("a1", 15, True), _session("a2", 17, True)),
            "b": _events("b", _session("b1", 16, False)),
        })
        self.assertEqual(days, set())


class RelativeDayTests(unittest.TestCase):
    def test_labels(self):
        today = date(2026, 12, 10)
        self.assertEqual(schedule._relative_day(date(2026, 12, 10), today), " (today)")
        self.assertEqual(schedule._relative_day(date(2026, 12, 11), today), " (tomorrow)")
        self.assertEqual(schedule._relative_day(date(2026, 12, 24), today), " (in 14 days)")
        self.assertEqual(schedule._relative_day(date(2026, 12, 9), today), "")

    def test_the_alert_shows_it_but_the_state_keeps_the_bare_date(self):
        ev = _events("a", _session("a1", 24, True))[0]
        state_: dict = {}
        alerts, _ = schedule._diff_course_events([ev], state_, NOW)
        self.assertIn("Thu, 24.12.2026 (in 14 days)", alerts[0])
        self.assertEqual(state_["a1"]["date"], "Thu, 24.12.2026")
        # the label alone is no reschedule
        self.assertEqual(schedule._diff_course_events([ev], state_, NOW)[0], [])


class BreakAlertTests(unittest.TestCase):
    def test_break_sessions_are_recorded_silently(self):
        feeds = {"a": [_session("a1", 15, False)], "b": [_session("b1", 16, False)]}
        cache: dict = {}
        sent: list = []

        async def get_all(path, session=None, **kwargs):
            return feeds[path.split("/")[2]], None

        async def scan(cid, primary, fetch, area=None):
            return await fetch(primary), primary

        async def fan_out(bot, cid, kind, text, title, **kwargs):
            sent.append((cid, text))
            return {}

        plan = [("Course A", "a", "s"), ("Course B", "b", "s")]
        with mock.patch.object(monitoring, "watched_courses", mock.AsyncMock(return_value=plan)), \
                mock.patch.object(course_registry, "scan_with_failover", scan), \
                mock.patch.object(course_registry, "fan_out", fan_out), \
                mock.patch.object(schedule, "studip_api_get_all", get_all), \
                mock.patch.object(schedule, "load_general_cache", lambda: dict(cache)), \
                mock.patch.object(schedule, "save_general_cache", lambda d: cache.update(d)), \
                mock.patch.object(state, "course_members", {"a": {1}, "b": {2}}):
            def run():
                asyncio.run(schedule.check_course_session_changes(None, now=NOW, force=True))
            run()  # baseline
            # the break comes into view: every session cancelled in advance
            feeds["a"] += [_session("a2", 22, True)]
            feeds["b"] += [_session("b2", 23, True), _session("b3", 24, True, hour=14)]
            run()
            self.assertEqual(sent, [])
            # a class that was known and then called off is still news
            feeds["a"][0] = _session("a1", 15, True)
            run()
            self.assertEqual([cid for cid, _ in sent], ["a"])
            self.assertIn("CANCELLED", sent[0][1])
            self.assertIn("(in 5 days)", sent[0][1])
            # so is a break session that takes place after all
            feeds["b"][1] = _session("b2", 23, False)
            run()
            self.assertEqual([cid for cid, _ in sent], ["a", "b"])
            self.assertIn("RESTORED", sent[1][1])


if __name__ == "__main__":
    unittest.main()
