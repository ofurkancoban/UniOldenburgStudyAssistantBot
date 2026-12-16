"""The WhatsApp service heals itself: after a long outage its watchdog exits
with WA_SELF_RESTART_EXIT_CODE and the bot starts it again; that is logged as a
warning (an expected step), not as an error like a crash."""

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

from unibot import app, state  # noqa: E402


class SupervisorTests(unittest.TestCase):
    def _run(self, returncode):
        exited = mock.MagicMock(returncode=returncode)
        exited.poll.return_value = returncode
        saved = state.wa_process
        self.addCleanup(setattr, state, "wa_process", saved)
        state.wa_process = exited

        async def scenario():
            stop = asyncio.Event()

            def start():  # the restart: done once, then stop supervising
                state.wa_process = None
                stop.set()

            async def no_wait(awaitable, timeout):  # skip the backoff pause
                awaitable.close()
                raise asyncio.TimeoutError

            with mock.patch.object(app, "start_whatsapp_microservice", side_effect=start) as starter, \
                    mock.patch.object(app.asyncio, "wait_for", side_effect=no_wait), \
                    self.assertLogs(level="WARNING") as logs:
                await app._supervise_whatsapp_microservice(stop)
            return starter, logs

        return asyncio.run(scenario())

    def test_a_self_restart_is_a_warning_and_the_service_comes_back(self):
        starter, logs = self._run(app.WA_SELF_RESTART_EXIT_CODE)
        starter.assert_called_once()
        self.assertFalse([r for r in logs.records if r.levelname == "ERROR"])
        self.assertTrue(any("restarted itself" in r.getMessage() for r in logs.records))

    def test_a_crash_is_still_an_error(self):
        _starter, logs = self._run(1)
        self.assertTrue(any(r.levelname == "ERROR" and "exited with status 1" in r.getMessage()
                            for r in logs.records))


if __name__ == "__main__":
    unittest.main()
