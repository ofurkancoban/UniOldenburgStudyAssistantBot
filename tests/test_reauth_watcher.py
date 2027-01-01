"""A student who has to sign in again is left alone: their session does not
try to renew itself (it cannot without the password), and when it was the
watcher's, the course scans move to another session."""

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, use_temp_db  # noqa: E402
use_temp_db()

import studip_session  # noqa: E402
from unibot import auth, db, state  # noqa: E402

ADMIN, OTHER = 7461, 7462


class RenewalGateTests(unittest.TestCase):
    def test_only_an_active_students_session_renews_itself(self):
        activate_student(ADMIN)
        self.assertTrue(auth._renewal_allowed(ADMIN))
        db.set_lifecycle(ADMIN, auth.NEEDS_REAUTH, "test")
        self.addCleanup(db.set_lifecycle, ADMIN, auth.ACTIVE, "test")
        self.assertFalse(auth._renewal_allowed(ADMIN))
        self.assertTrue(auth._renewal_allowed(7469))  # not registered: the unbound watcher

    def test_a_blocked_renewal_never_reaches_the_university(self):
        sess = studip_session.StudIPSession("", "", "", cookie_file=None, user_id=ADMIN)
        sess._run_sso_flow = mock.AsyncMock()
        with mock.patch.object(studip_session, "RENEWAL_GATE", lambda uid: False):
            self.assertFalse(asyncio.run(sess.heal_session()))
        sess._run_sso_flow.assert_not_awaited()
        self.assertIs(studip_session.RENEWAL_GATE, auth._renewal_allowed)  # the app installs the gate


class WatcherHandOverTests(unittest.TestCase):
    def setUp(self):
        saved = (state.global_session, dict(state.user_sessions), state.courses_map)
        self.addCleanup(self._restore, saved)
        activate_student(ADMIN)
        self.addCleanup(db.set_lifecycle, ADMIN, auth.ACTIVE, "test")
        auth._renewal_failures.pop(ADMIN, None)
        self.mine, self.other = mock.MagicMock(user_id=ADMIN), mock.MagicMock(user_id=OTHER)
        state.user_sessions[ADMIN] = self.mine
        state.global_session = self.mine
        state.courses_map = {"c1": "Course of the old watcher"}

    @staticmethod
    def _restore(saved):
        state.global_session, sessions, state.courses_map = saved
        state.user_sessions.clear()
        state.user_sessions.update(sessions)

    def test_the_watcher_moves_off_a_session_that_has_to_sign_in_again(self):
        with mock.patch.object(auth, "pick_watcher_session", return_value=self.other) as pick:
            for _ in range(auth.REAUTH_AFTER_FAILURES):
                auth._on_login_state(ADMIN, False)
        self.assertEqual(auth.lifecycle_state(ADMIN), auth.NEEDS_REAUTH)
        pick.assert_called_once_with(exclude=ADMIN)
        self.assertIs(state.global_session, self.other)
        self.assertEqual(state.courses_map, {})  # the next watcher builds its own

    def test_another_students_expiry_leaves_the_watcher_alone(self):
        state.global_session = self.other
        with mock.patch.object(auth, "pick_watcher_session") as pick:
            for _ in range(auth.REAUTH_AFTER_FAILURES):
                auth._on_login_state(ADMIN, False)
        pick.assert_not_called()
        self.assertIs(state.global_session, self.other)

    def _all_admins_expire(self):
        """The only admin's session expires: the watcher falls back to an unbound one."""
        allow = mock.patch.multiple(auth, _admin_candidates=lambda: [ADMIN], is_user_allowed=lambda uid: True)
        allow.start()
        self.addCleanup(allow.stop)
        no_oauth = mock.patch.object(auth.studip_oauth, "oauth_enabled", return_value=False)
        no_oauth.start()
        self.addCleanup(no_oauth.stop)
        self.mine.explicitly_logged_out = False
        for _ in range(auth.REAUTH_AFTER_FAILURES):
            auth._on_login_state(ADMIN, False)
        self.assertIsNone(state.global_session.user_id)

    def test_the_watcher_returns_to_an_admin_who_signs_in_again(self):
        self._all_admins_expire()
        with mock.patch.object(auth, "has_stored_login", return_value=True):
            self.assertIsNot(auth.get_user_session(), self.mine)  # still signed out
            auth._on_login_state(ADMIN, True)
            self.assertIs(auth.get_user_session(), self.mine)
        self.assertIs(state.global_session, self.mine)

    def test_a_watcher_without_a_login_never_asks_the_university(self):
        from unibot import watcher
        self._all_admins_expire()
        with mock.patch.object(watcher, "login_studip", mock.AsyncMock()) as login:
            self.assertIsNone(asyncio.run(watcher._admin_watcher_session()))
        login.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
