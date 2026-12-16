"""A request that got no answer at all (the university or the proxy to it was
briefly away) is a passing outage: a warning, not an error in the bot."""

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

import aiohttp
import python_socks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import use_temp_db  # noqa: E402
use_temp_db()

from stums_client import StumsLoginUnavailable  # noqa: E402
from studip_http import university_unreachable  # noqa: E402
from unibot import exams  # noqa: E402


class UnreachableTests(unittest.TestCase):
    def test_outages_are_recognised(self):
        for exc in (
            python_socks.ProxyConnectionError(111, "Couldn't connect to proxy 127.0.0.1:40000"),
            python_socks.ProxyError("Connection refused by destination host"),
            RuntimeError("Host unreachable"),
            aiohttp.ServerDisconnectedError(),
            asyncio.TimeoutError(),
            ConnectionResetError(),
        ):
            self.assertTrue(university_unreachable(exc), repr(exc))

    def test_real_errors_are_not(self):
        for exc in (KeyError("start"), RuntimeError("/users/x/schedule: HTTP 401"), ValueError("bad date")):
            self.assertFalse(university_unreachable(exc), repr(exc))


class ExamMenuTests(unittest.TestCase):
    def test_an_expired_sign_in_is_told_to_the_student_not_logged_as_an_error(self):
        message = mock.MagicMock()
        message.reply_text = mock.AsyncMock()
        expired = mock.AsyncMock(side_effect=StumsLoginUnavailable("StuMS needs a fresh university sign-in"))
        with mock.patch.object(exams, "personal_session", return_value=object()), \
                mock.patch.object(exams, "get_open_exam_registrations", expired), \
                mock.patch.object(exams.state, "login_server", None), \
                self.assertLogs(level="INFO") as logs:
            asyncio.run(exams.send_exam_registration_menu(message, 7701))
        self.assertIn("Sign in to StuMS again", message.reply_text.await_args.args[0])
        self.assertFalse([r for r in logs.records if r.levelname == "ERROR"])


if __name__ == "__main__":
    unittest.main()
