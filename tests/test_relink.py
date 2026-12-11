"""The login page's Relink signs in from scratch on a session of its own: the
saved session keeps working until the new sign-in is complete, and a relink
left halfway is dropped without signing the student out."""

import asyncio
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import run_as, use_temp_db  # noqa: E402
use_temp_db()

from aiohttp import web  # noqa: E402

import studip_login_server  # noqa: E402
import studip_session  # noqa: E402
from unibot import db  # noqa: E402

UID = 7451


class FakeSession:
    """Stands in for StudIPSession: built empty for a relink, like the real one."""

    def __init__(self, *args, cookie_file=None, user_id=None):
        self.user_id = user_id
        self.closed = False
        self.logout = mock.AsyncMock()
        self.last_interactive_activity = 0.0

    async def ensure_session(self):
        return None

    async def close(self):
        self.closed = True


class RelinkServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.saved = FakeSession(user_id=UID)
        self.server = studip_login_server.LoginServer(
            bot_token="1:x", host="127.0.0.1", session_provider=lambda uid: self.saved,
            is_allowed_callback=lambda uid: True)

    async def test_relink_keeps_the_saved_session_and_runs_on_its_own(self):
        sid = self.server._create_proxy_session(UID)
        request = types.SimpleNamespace(
            cookies={studip_login_server.PROXY_COOKIE: sid},
            query={"relogin": "1", "csrf": self.server._csrf_token(sid)})
        with mock.patch.object(self.server, "_proxy_session_is_current", lambda req, uid: True):
            with self.assertRaises(web.HTTPFound) as redirect:
                await self.server._bot_entry(request)
        self.assertIn("/dispatch.php/login", redirect.exception.location)
        self.saved.logout.assert_not_awaited()  # nobody is signed out
        fresh = await self.server._session_for(UID)
        self.assertIsNot(fresh, self.saved)
        self.assertIsNone(fresh.user_id)  # nothing of it is stored

    async def test_an_abandoned_relink_is_dropped_and_the_saved_session_is_used(self):
        fresh = await self.server._start_relink(UID, self.saved)
        self.assertIs(await self.server._session_for(UID), fresh)
        self.server._relinks[UID] = (fresh, time.time() - studip_login_server.RELINK_SECONDS - 1)
        self.assertIs(await self.server._session_for(UID), self.saved)
        self.assertTrue(fresh.closed)
        self.assertNotIn(UID, self.server._relinks)

    async def test_revoking_the_student_drops_the_relink(self):
        fresh = await self.server._start_relink(UID, self.saved)
        self.server.revoke_user(UID)
        await asyncio.sleep(0)
        self.assertNotIn(UID, self.server._relinks)
        self.assertTrue(fresh.closed)


class AdoptLoginTests(unittest.TestCase):
    def test_the_saved_session_takes_over_the_new_sign_in_and_stores_it(self):
        async def scenario():
            saved = studip_session.StudIPSession("", "", "", cookie_file=None, user_id=UID)
            fresh = studip_session.StudIPSession("", "", "", cookie_file=None, user_id=None)
            await saved.ensure_session()
            await fresh.ensure_session()
            try:
                saved._restore_cookie("Seminar_Session", "old", "elearning.uni-oldenburg.de", "/", True)
                saved.explicitly_logged_out = True
                saved.stums.needs_signin = saved.stums.blocked_until = time.time()
                fresh._restore_cookie("Seminar_Session", "new", "elearning.uni-oldenburg.de", "/", True)
                fresh._restore_cookie("JSESSIONID", "idp", "login.uni-oldenburg.de", "/nidp", True)
                await saved.adopt_login(fresh)
                return saved.cookie_entries(), saved
            finally:
                await saved.close()
                await fresh.close()

        self.addCleanup(db.get_user_scope(UID).delete_credentials)
        entries, saved = run_as(UID, scenario())
        values = {(e["domain"], e["key"]): e["value"] for e in entries}
        self.assertEqual(values, {("elearning.uni-oldenburg.de", "Seminar_Session"): "new",
                                  ("login.uni-oldenburg.de", "JSESSIONID"): "idp"})
        self.assertFalse(saved.explicitly_logged_out)
        self.assertEqual((saved.stums.needs_signin, saved.stums.blocked_until), (0.0, 0.0))
        stored = {(e["domain"], e["key"]): e["value"] for e in db.get_user_scope(UID).credential("cookies")}
        self.assertEqual(stored, values)


if __name__ == "__main__":
    unittest.main()
