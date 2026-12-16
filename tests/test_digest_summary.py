"""The admins' daily report is short: a verdict and only what needs them, in
plain sentences; the full digest waits behind its Details button."""

import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import run_handler, use_temp_db  # noqa: E402
use_temp_db()

from studip_session import StumsState  # noqa: E402
from unibot import diagnostics, state, system  # noqa: E402
from unibot.storage import update_general_cache  # noqa: E402

NOW = datetime(2026, 12, 15, 9, 0)


def _session(signed_in=True, **stums):
    jar = [{"domain": "elearning.uni-oldenburg.de"}] if signed_in else []
    return types.SimpleNamespace(session=types.SimpleNamespace(cookie_jar=jar), explicitly_logged_out=False,
                                 stums=StumsState(**stums))


class DigestSummaryTests(unittest.TestCase):
    def setUp(self):
        self.log = tempfile.NamedTemporaryFile("w", suffix=".log", delete=False)
        self.addCleanup(os.unlink, self.log.name)
        patches = [
            mock.patch.object(diagnostics, "backup_line", lambda: "💾 Database backup: ✅ x"),
            mock.patch.object(diagnostics, "offsite_backup_status", lambda: (True, "ok")),
            mock.patch.object(diagnostics, "restart_line", lambda: "🔄 No restarts in the last 24 h"),
            mock.patch.object(diagnostics, "worker_status", lambda: {"configured": False}),
            mock.patch.object(state, "user_sessions", {}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def summary(self, *log_lines):
        self.log.write("".join(f"2026-12-15 08:{i % 60:02d}:00 | {line}\n" for i, line in enumerate(log_lines)))
        self.log.flush()
        return "\n".join(diagnostics.digest_summary(NOW, [self.log.name]))

    def test_a_quiet_day_is_one_line(self):
        state.user_sessions[1] = _session()
        text = self.summary("WARNING | GWDG call failed: TimeoutError: ")  # unclassified warning: detail only
        self.assertIn("✅ Everything works.", text)
        self.assertIn("1 student signed in", text)
        self.assertNotIn("GWDG", text)

    def test_problems_become_plain_sentences(self):
        state.user_sessions[8312553602] = _session(needs_signin=time.time(), failing_since=time.time(),
                                                   blocked_until=time.time() + 600)
        state.user_sessions[7192285920] = _session()
        text = self.summary(
            *["ERROR | ❌ StuMS checks for 8312553602 failed: StuMS check delivery or fetch failed"] * 3,
            *["ERROR | ❌ Error in check_calendar_reminders: Connection refused by destination host"] * 2,
            "ERROR | ❌ Error in check_calendar_reminders: /users/abc/schedule: HTTP 401",
            *["WARNING | Calendar reminders failed for 1; continuing with other users: RuntimeError"] * 3,
            *["WARNING | Exception happened while polling for updates. (NetworkError: Bad Gateway)"] * 3,
            "ERROR | something nobody expected 42",
        )
        self.assertIn("⚠️ 2 things to look at:", text)
        self.assertIn("<code>8312553602</code> has to sign in to StuMS again", text)
        # a short outage and a refused session (told per student) are no calendar news
        self.assertNotIn("Calendar", text)
        self.assertNotIn("could not be reached", text)
        self.assertIn("1 other errors, most often: <code>something nobody expected #</code>", text)
        self.assertNotIn("Telegram", text)  # a few dropped polls are normal
        self.assertIn("2 students signed in, 1 of them needs to sign in again", text)

    def test_a_long_outage_and_other_calendar_failures_show_up(self):
        state.user_sessions[1] = _session()
        text = self.summary(
            *["ERROR | ❌ Error in check_calendar_reminders: Connection refused by destination host"] * 40,
            *["ERROR | is_html_logged_in check failed: Host unreachable"] * 25,
            *["ERROR | ❌ Error in check_calendar_reminders: KeyError: 'start'"] * 2,
            *["WARNING | Calendar reminders failed for 1; continuing with other users: RuntimeError"] * 67,
        )
        self.assertIn("🌐 The university could not be reached 65 times", text)
        self.assertIn("📅 Calendar reminders failed 2 times.", text)

    def test_failures_that_healed_are_a_note_not_a_warning(self):
        state.user_sessions[1] = _session()
        text = self.summary(
            *["WARNING | ⚠️ [Self-Healing] Silent SSO flow failed: Interactive login required"] * 4,
            *["WARNING | Failed to fetch files: [Errno 111] Couldn't connect to proxy 127.0.0.1:40000"] * 2,
        )
        self.assertIn("✅ Everything works.", text)
        self.assertIn("ℹ️ Fixed by itself: the background university sign-in failed 4 times; "
                      "every session works again now.", text)
        self.assertNotIn("proxy", text)  # a two-second proxy gap is no news

    def test_backup_trouble_shows_up(self):
        with mock.patch.object(diagnostics, "offsite_backup_status", lambda: (False, "the last upload failed")):
            text = self.summary()
        self.assertIn("☁️ Off-site backup: the last upload failed.", text)


class DetailsButtonTests(unittest.TestCase):
    def _tap(self):
        query = mock.MagicMock(data=diagnostics.DIGEST_DETAILS_CALLBACK)
        query.from_user.id = 9901
        query.answer = mock.AsyncMock()
        query.message.reply_text = mock.AsyncMock()
        update = mock.MagicMock(callback_query=query)
        with mock.patch.object(system, "is_user_admin", lambda uid: True), \
                mock.patch.object(system, "_admin_authority_is_current", lambda uid: True):
            run_handler(system.handle_admin_callbacks, update, None)
        return query.message.reply_text.await_args

    def test_it_shows_the_full_digest(self):
        update_general_cache({diagnostics.DIGEST_DETAILS_KEY: {"date": "2026-12-15", "text": "🩺 <b>Daily health digest</b>"}})
        self.addCleanup(update_general_cache, {diagnostics.DIGEST_DETAILS_KEY: None})
        call = self._tap()
        self.assertEqual(call.args[0], "🩺 <b>Daily health digest</b>")
        self.assertEqual(call.kwargs["parse_mode"], "HTML")

    def test_without_a_saved_digest_it_says_so(self):
        update_general_cache({diagnostics.DIGEST_DETAILS_KEY: None})
        self.assertIn("no longer kept", self._tap().args[0])


if __name__ == "__main__":
    unittest.main()
