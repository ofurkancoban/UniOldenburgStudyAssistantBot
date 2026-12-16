"""A course area Stud.IP refuses (HTTP 403/404: no access, or the area is
switched off) is not held against the student's session, is left alone for a
while once every member was refused, and a refused course's dates count as
none instead of failing the calendar reminders every half minute."""

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import use_temp_db  # noqa: E402
use_temp_db()

from unibot import course_registry as registry, schedule  # noqa: E402
from unibot.studip_api import StudipApiError, access_denied  # noqa: E402

CID = "course-refused"


class Session:
    def __init__(self, uid):
        self.user_id = uid


class RefusedAreaTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = Session(7601), Session(7602)
        patches = [mock.patch.object(registry, "_session_active", lambda uid: True),
                   mock.patch.object(registry, "has_course_access", lambda uid, cid: True),
                   mock.patch.object(registry, "has_stored_login", lambda sess: True)]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        registry.set_candidates(CID, [(7601, self.a), (7602, self.b)])
        self.addCleanup(lambda: (registry._candidates.pop(CID, None), registry._failed_at.clear(),
                                 registry._closed_until.clear(), registry._closed_since.clear(),
                                 registry._save_closed()))

    def scan(self, fetch, area="files"):
        return asyncio.run(registry.scan_with_failover(CID, self.a, fetch, area=area))

    def test_access_denied(self):
        self.assertTrue(access_denied(StudipApiError("x: HTTP 403", status=403)))
        self.assertTrue(access_denied(StudipApiError("x: HTTP 404", status=404)))
        self.assertFalse(access_denied(StudipApiError("x: HTTP 500", status=500)))
        self.assertFalse(access_denied(RuntimeError("proxy down")))

    def test_a_refused_area_does_not_mark_the_session_failed_and_is_left_alone(self):
        calls = []

        async def refused(sess):
            calls.append(sess)
            raise StudipApiError("files: HTTP 403", status=403)

        with self.assertRaises(StudipApiError):
            self.scan(refused)
        self.assertEqual(calls, [self.a, self.b])  # every member was asked
        self.assertEqual(registry._failed_at, {})  # nobody's session counts as broken
        with self.assertRaises(registry.AreaClosed):
            self.scan(refused)
        self.assertEqual(len(calls), 2)  # not asked again
        self.assertTrue(registry.AreaClosed.quiet)
        # another area of the same course is still read
        self.assertEqual(self.scan(mock.AsyncMock(return_value="forum"), area="forum"), ("forum", self.a))

    def test_it_is_read_again_later_or_when_a_new_member_joins(self):
        async def refused(sess):
            raise StudipApiError("files: HTTP 403", status=403)

        with self.assertRaises(StudipApiError):
            self.scan(refused)
        registry._closed_until[(CID, "files")] = 0.0  # the wait is over
        self.assertEqual(self.scan(mock.AsyncMock(return_value=[]))[0], [])
        self.assertNotIn((CID, "files"), registry._closed_until)
        with self.assertRaises(StudipApiError):
            self.scan(refused)
        registry.set_candidates(CID, [(7601, self.a), (7602, self.b)])  # same members: still closed
        self.assertIn((CID, "files"), registry._closed_until)
        c = Session(7603)
        registry.set_candidates(CID, [(7601, self.a), (7602, self.b), (7603, c)])
        # asked again at once, still known as refused since the first time
        self.assertEqual(registry._closed_until[(CID, "files")], 0.0)
        self.assertIn((CID, "files"), registry._closed_since)

    def test_a_refusal_after_a_restart_or_a_new_member_is_no_news(self):
        async def refused(sess):
            raise StudipApiError("files: HTTP 403", status=403)

        with self.assertLogs(level="INFO") as logs, self.assertRaises(StudipApiError):
            self.scan(refused)
        self.assertTrue(any(r.levelname == "WARNING" and "refused to every member" in r.getMessage()
                            for r in logs.records))
        until = registry._closed_until[(CID, "files")]
        # a restart: the members are registered again from nothing
        registry._candidates.pop(CID)
        registry.set_candidates(CID, [(7601, self.a), (7602, self.b)])
        self.assertEqual(registry._closed_until[(CID, "files")], until)
        # a member signs in again: asked once more, and refused quietly
        registry.set_candidates(CID, [(7601, self.a), (7602, self.b), (7603, Session(7603))])
        with self.assertLogs(level="INFO") as logs, self.assertRaises(StudipApiError):
            self.scan(refused)
        self.assertFalse([r for r in logs.records if r.levelname == "WARNING"])

    def test_other_failures_still_count_and_do_not_close_the_area(self):
        async def broken(sess):
            raise StudipApiError("files: HTTP 500", status=500)

        with self.assertRaises(StudipApiError):
            self.scan(broken)
        self.assertIn(7601, registry._failed_at)
        self.assertEqual(registry._closed_until, {})

    def test_a_mix_of_refusal_and_failure_does_not_close_it(self):
        async def mixed(sess):
            if sess is self.a:
                raise StudipApiError("files: HTTP 403", status=403)
            raise OSError("proxy down")

        with self.assertRaises(OSError):
            self.scan(mixed)
        self.assertEqual(registry._closed_until, {})
        self.assertNotIn(7601, registry._failed_at)
        self.assertIn(7602, registry._failed_at)

    def test_only_the_first_refusal_is_a_warning_and_a_restart_remembers_it(self):
        async def refused(sess):
            raise StudipApiError("files: HTTP 403", status=403)

        with self.assertLogs(level="INFO") as logs, self.assertRaises(StudipApiError):
            self.scan(refused)
        self.assertTrue(any(r.levelname == "WARNING" and "refused to every member" in r.getMessage()
                            for r in logs.records))
        # a restart: memory is empty, the saved state is read back
        registry._closed_until.clear()
        registry._closed_since.clear()
        with mock.patch.object(registry, "_closed_loaded", False):
            with self.assertRaises(registry.AreaClosed):
                self.scan(refused)  # still closed, nobody asked
            registry._closed_until[(CID, "files")] = 0.0  # the wait is over
            with self.assertLogs(level="INFO") as logs, self.assertRaises(StudipApiError):
                self.scan(refused)
        closing = [r for r in logs.records if "refused to every member" in r.getMessage()]
        self.assertEqual([r.levelname for r in closing], ["INFO"])  # known: no second warning
        registry._closed_until[(CID, "files")] = 0.0
        self.assertEqual(self.scan(mock.AsyncMock(return_value=[]))[0], [])
        self.assertNotIn((CID, "files"), registry._closed_since)  # open again: a new refusal warns again


class RefusedDatesTests(unittest.TestCase):
    def tearDown(self):
        schedule._COURSE_EVENTS_REFUSED.clear()

    def test_refused_dates_count_as_none_for_a_while(self):
        refused = StudipApiError("/courses/x/events: HTTP 403", status=403)
        self.assertTrue(schedule._note_events_refused(7611, "x", refused))
        self.assertTrue(schedule._events_refused(7611, "x"))
        self.assertFalse(schedule._events_refused(7612, "x"))  # per student
        self.assertFalse(schedule._note_events_refused(7611, "y", OSError("host unreachable")))
        self.assertFalse(schedule._events_refused(7611, "y"))
        self.assertFalse(schedule._note_events_refused(None, "z", refused))


if __name__ == "__main__":
    unittest.main()
