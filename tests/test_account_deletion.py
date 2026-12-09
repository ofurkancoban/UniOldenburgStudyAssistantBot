"""An administrator can delete a student's account with everything the bot
keeps about them, tasks included; the person can join again only with a
new invite code, and work still running for them can't bring the account
back."""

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

from unibot import db, storage, system  # noqa: E402
from tests.test_review_round_nine import StrictQuery  # noqa: E402

ADMIN, STUDENT = 9001, 6301


def _tap(data, actor=ADMIN):
    query = StrictQuery(data, actor)
    context = mock.MagicMock()
    context.bot.send_message = mock.AsyncMock()
    with mock.patch.object(db, "backup", lambda **_k: None):
        run_handler(system.handle_admin_callbacks,
                    types.SimpleNamespace(callback_query=query, effective_user=query.from_user), context)
    return query, context


class AccountDeletionTests(unittest.TestCase):
    def setUp(self):
        activate_student(STUDENT, courses={"c1": "Linear Algebra"})
        db.upsert_user(STUDENT, username="ada", full_name="Ada Lovelace")
        scope = db.get_user_scope(STUDENT)
        scope.add_task({"id": "t1", "text": "Submit sheet 3"})
        storage.save_personal_record(STUDENT, "voice_usage", {"date": "2026-12-08", "count": 1})
        db.update_user_activity(STUDENT, action="cmd:/start")
        patcher = mock.patch.object(system, "is_user_admin", side_effect=lambda uid: uid == ADMIN)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _row_counts(self):
        conn = db._connection()
        return {table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (STUDENT,)).fetchone()[0]
                for table, col in (("users", "telegram_id"), ("user_private_data", "user_id"),
                                   ("user_activity", "telegram_id"), ("user_courses", "user_id"),
                                   ("user_credentials", "user_id"))}

    def test_the_first_tap_only_asks(self):
        query, _ = _tap(f"admin_delete_user|{STUDENT}")
        self.assertIn("Delete Ada Lovelace (@ada)?", query.edits[-1])
        self.assertIsNotNone(db.get_user(STUDENT))

    def test_confirming_deletes_everything_and_tells_the_student(self):
        query, context = _tap(f"admin_delete_yes|{STUDENT}")
        self.assertEqual(set(self._row_counts().values()), {0})
        self.assertIn("was deleted", query.edits[-1])
        self.assertEqual(context.bot.send_message.await_args.kwargs["chat_id"], STUDENT)
        self.assertFalse(system.is_user_allowed(STUDENT))
        self.assertEqual(len(query.answers), 1)

    def test_running_work_cannot_recreate_the_account(self):
        _tap(f"admin_delete_yes|{STUDENT}")
        db.set_lifecycle(STUDENT, "inactive", "blocked the bot")
        self.assertIsNone(db.get_user(STUDENT))

    def test_a_new_invite_brings_them_back_with_nothing_old(self):
        _tap(f"admin_delete_yes|{STUDENT}")
        code = db.create_invite_token(ADMIN)
        ok, _msg = db.redeem_invite_token(code, STUDENT, full_name="Ada Lovelace", username="ada")
        self.assertTrue(ok)
        self.assertTrue(db.get_user(STUDENT)["is_active"])
        self.assertEqual(db.get_user_scope(STUDENT).tasks(), [])
        self.assertIsNone(storage.personal_record(STUDENT, "voice_usage"))
        self.assertEqual(db.get_user(STUDENT)["interaction_count"], 0)

    def test_protected_and_own_accounts_cannot_be_deleted(self):
        with mock.patch.object(system, "ADMIN_USER_IDS", {STUDENT}):
            query, _ = _tap(f"admin_delete_yes|{STUDENT}")
        self.assertEqual(query.answers, [("This account can't be deleted.", True)])
        db.upsert_user(ADMIN, role="admin", is_active=1)
        self.addCleanup(db.set_user_role, ADMIN, "user")  # other modules count the administrators
        query, _ = _tap(f"admin_delete_yes|{ADMIN}")
        self.assertEqual(query.answers, [("This account can't be deleted.", True)])
        self.assertIsNotNone(db.get_user(STUDENT))

    def test_only_administrators_can_delete(self):
        query, _ = _tap(f"admin_delete_yes|{STUDENT}", actor=6302)
        self.assertIn("Admin-only", query.answers[0][0])
        self.assertIsNotNone(db.get_user(STUDENT))

    def test_the_detail_view_offers_the_button(self):
        _text, keyboard = system._build_user_detail_view(STUDENT, ADMIN)
        datas = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertIn(f"admin_delete_user|{STUDENT}", datas)


if __name__ == "__main__":
    unittest.main()
