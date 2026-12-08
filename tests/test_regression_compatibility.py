"""Compatibility at persistent Telegram and background-job boundaries."""

import unittest
from datetime import datetime
from unittest import mock

from tests.testenv import use_temp_db

use_temp_db()

from unibot import auth, db, watcher  # noqa: E402


class WatcherRetryCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_naive_clock_and_legacy_retry_timestamp(self):
        cache = {"job_retry_after": "2026-11-12T12:00:00"}
        work = mock.AsyncMock()
        with mock.patch.object(watcher, "load_general_cache", side_effect=lambda: dict(cache)), \
                mock.patch.object(watcher, "save_general_cache", side_effect=lambda value: cache.update(value)), \
                mock.patch.object(watcher, "berlin_now", return_value=datetime(2026, 11, 12, 11)):
            await watcher._run_once_per_period("job", "today", "Job", "", work)
            work.assert_not_awaited()
            with mock.patch.object(watcher, "berlin_now", return_value=datetime(2026, 11, 12, 13)):
                await watcher._run_once_per_period("job", "today", "Job", "", work)
            work.assert_awaited_once()
            self.assertEqual(cache["job"], "today")

    async def test_missing_and_revoked_contexts_remain_rejected(self):
        with db.private_write_context(None):
            self.assertFalse(db.private_context_is_current(901))
        with auth.acting_as(901):
            self.assertTrue(db.private_context_is_current(901))
            db.begin_private_deletion(901)
            try:
                self.assertFalse(db.private_context_is_current(901))
            finally:
                db.finish_private_deletion(901)
