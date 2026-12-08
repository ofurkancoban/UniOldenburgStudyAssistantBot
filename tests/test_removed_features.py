"""Study progress (/progress, /trackcourses) and the course material search
index were removed: their commands and old buttons get a short note, and
whatever they stored is deleted at startup."""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_handler, use_temp_db  # noqa: E402
use_temp_db()

from unibot import db, menus, storage  # noqa: E402

UID = 9711


class RemovedFeatureNoticeTests(unittest.TestCase):
    def test_the_command_gets_the_note_and_the_current_keyboard(self):
        message = mock.MagicMock()
        message.reply_text = mock.AsyncMock()
        update = types.SimpleNamespace(callback_query=None, effective_message=message, message=message,
                                       effective_user=types.SimpleNamespace(id=UID))
        run_handler(menus.removed_feature_notice, update, mock.MagicMock())
        self.assertEqual(message.reply_text.await_args.args[0], menus.REMOVED_FEATURE_TEXT)
        self.assertIn("reply_markup", message.reply_text.await_args.kwargs)

    def test_the_old_keyboard_button_reaches_the_note(self):
        message = mock.MagicMock()
        message.text = "📊 Progress"
        message.reply_text = mock.AsyncMock()
        update = types.SimpleNamespace(callback_query=None, effective_message=message, message=message,
                                       effective_user=types.SimpleNamespace(id=UID))
        with mock.patch.object(menus, "handle_pending_step", mock.AsyncMock(return_value=False)):
            run_handler(menus.handle_reply_buttons, update, mock.MagicMock(user_data={}))
        self.assertEqual(message.reply_text.await_args.args[0], menus.REMOVED_FEATURE_TEXT)

    def test_an_old_inline_button_gets_an_alert(self):
        query = mock.MagicMock()
        query.answer = mock.AsyncMock()
        update = types.SimpleNamespace(callback_query=query, effective_message=None,
                                       effective_user=types.SimpleNamespace(id=UID))
        run_handler(menus.removed_feature_notice, update, mock.MagicMock())
        query.answer.assert_awaited_once_with(menus.REMOVED_FEATURE_TEXT, show_alert=True)

    def test_the_keyboard_has_no_progress_button(self):
        from unibot.telegram_ui import MAIN_KEYBOARD_LABELS
        self.assertFalse(MAIN_KEYBOARD_LABELS & menus.REMOVED_BUTTONS)


class PurgeTests(unittest.TestCase):
    def test_stored_data_of_removed_features_is_deleted(self):
        activate_student(UID)
        for path in storage.REMOVED_FEATURE_DOCUMENTS:
            db.save(path, {"files": {"x": 1}})
        db.save(f"study_progress_{UID}.json", {"tracked": ["c1"]})
        for section in storage.REMOVED_FEATURE_RECORDS:
            storage.save_personal_record(UID, section, {"x": 1})
        storage.save_personal_record(UID, "task_outcomes", [{"kept": True}])
        cache = storage.load_general_cache()
        cache["weekly_study_plan_enabled"] = True
        cache["last_course_index"] = "2026-12-08"
        storage.save_general_cache(cache)

        self.assertGreater(storage.purge_removed_feature_data(), 0)

        for path in (*storage.REMOVED_FEATURE_DOCUMENTS, f"study_progress_{UID}.json"):
            self.assertFalse(db.exists(path), path)
        for section in storage.REMOVED_FEATURE_RECORDS:
            self.assertIsNone(storage.personal_record(UID, section), section)
        self.assertEqual(storage.personal_record(UID, "task_outcomes"), [{"kept": True}])  # other data stays
        cache = storage.load_general_cache()
        self.assertNotIn("weekly_study_plan_enabled", cache)
        self.assertNotIn("last_course_index", cache)
        self.assertEqual(storage.purge_removed_feature_data(), 0)  # nothing left the second time


if __name__ == "__main__":
    unittest.main()
