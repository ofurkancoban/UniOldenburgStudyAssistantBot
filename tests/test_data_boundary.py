"""Personal and shared data stay apart: per-student encryption, the private
data table, scoped sessions and personal-only senders."""

import asyncio
import json
import logging
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_as, run_handler, use_temp_db  # noqa: E402
use_temp_db()

import studip_vault  # noqa: E402
from unibot import db  # noqa: E402


def _raw(table: str, user_id: int, key_col: str, key: str) -> str:
    return db._connection().execute(
        f"SELECT encrypted_blob FROM {table} WHERE user_id = ? AND {key_col} = ?", (user_id, key),
    ).fetchone()[0]


class PerUserVaultTests(unittest.TestCase):
    def test_a_blob_only_opens_for_its_student(self):
        blob = studip_vault.encrypt_user_payload(11, {"grade": "1.3"})
        self.assertTrue(blob.startswith(studip_vault.USER_MAGIC))
        self.assertNotIn("1.3", blob)
        self.assertEqual(studip_vault.decrypt_user_payload(11, blob), {"grade": "1.3"})
        with self.assertLogs("StudIPVault", level=logging.ERROR):
            self.assertIsNone(studip_vault.decrypt_user_payload(12, blob))
        # a fresh salt per record: the same data never gives the same blob
        self.assertNotEqual(blob, studip_vault.encrypt_user_payload(11, {"grade": "1.3"}))

    def test_user_id_is_required(self):
        for bad in (None, "11", True):
            with self.assertRaises(ValueError):
                studip_vault.encrypt_user_payload(bad, {})
            with self.assertRaises(ValueError):
                db.get_user_scope(bad).save_private("exam_cache", {})
            with self.assertRaises(ValueError):
                db.get_user_scope(bad).private("exam_cache")

    def test_shared_key_credentials_move_to_the_students_key(self):
        legacy = studip_vault.encrypt_payload([{"name": "Seminar_Session", "value": "abc"}])
        with db._lock:
            db._connection().execute(
                "INSERT OR REPLACE INTO user_credentials (user_id, credential_type, encrypted_blob, updated_at) "
                "VALUES (?, ?, ?, 0)", (21, "cookies", legacy))
        self.assertEqual(db.get_user_scope(21).credential("cookies")[0]["value"], "abc")
        migrated = _raw("user_credentials", 21, "credential_type", "cookies")
        self.assertTrue(migrated.startswith(studip_vault.USER_MAGIC))
        self.assertEqual(db.get_user_scope(21).credential("cookies")[0]["value"], "abc")

    def test_a_row_copied_to_another_student_does_not_open(self):
        db.get_user_scope(31).save_credential("cookies", [{"value": "secret"}])
        stolen = _raw("user_credentials", 31, "credential_type", "cookies")
        with db._lock:
            db._connection().execute(
                "INSERT OR REPLACE INTO user_credentials (user_id, credential_type, encrypted_blob, updated_at) "
                "VALUES (?, ?, ?, 0)", (32, "cookies", stolen))
        with self.assertLogs("StudIPVault", level=logging.ERROR):
            self.assertIsNone(db.get_user_scope(32).credential("cookies"))


class PrivateStoreTests(unittest.TestCase):
    def test_exam_cache_is_private_and_encrypted(self):
        import exam_reminder as er
        er.save_exam_cache({"known_grades": {"MOD1": "1.3|passed"}}, user_id=41)
        self.assertFalse(db.exists(er.exam_cache_path(41)))  # not in the shared document store
        raw = _raw("user_private_data", 41, "kind", er.PRIVATE_EXAM_KIND)
        self.assertNotIn("1.3", raw)
        self.assertEqual(er.load_exam_cache(41)["known_grades"], {"MOD1": "1.3|passed"})
        self.assertEqual(er.load_exam_cache(4999)["known_grades"], {})  # another student sees nothing
        with er.exam_cache_user(41):
            self.assertEqual(er.load_exam_cache()["known_grades"], {"MOD1": "1.3|passed"})

    def test_per_user_document_moves_into_the_private_table(self):
        import exam_reminder as er
        db.save(er.exam_cache_path(43), {"known_grades": {"X": 1}})
        self.assertEqual(er.load_exam_cache(43)["known_grades"], {"X": 1})
        self.assertFalse(db.exists(er.exam_cache_path(43)))
        self.assertTrue(db.get_user_scope(43).has_private(er.PRIVATE_EXAM_KIND))

    def test_delete_private(self):
        db.get_user_scope(44).save_private("a", 1)
        db.get_user_scope(44).save_private("b", 2)
        db.get_user_scope(44).delete_private("a")
        self.assertEqual((db.get_user_scope(44).private("a"), db.get_user_scope(44).private("b")), (None, 2))
        db.get_user_scope(44).delete_private()
        self.assertFalse(db.get_user_scope(44).has_private("b"))


class ScopedSessionTests(unittest.TestCase):
    def test_personal_session_never_falls_back(self):
        from unibot import auth
        with self.assertRaises(ValueError):
            auth.personal_session(None)
        sentinel = object()
        with mock.patch.object(auth, "get_user_session", lambda uid: sentinel if uid == 5 else None):
            self.assertIs(auth.personal_session(5), sentinel)

    def test_personal_session_refuses_another_accounts_session(self):
        from unibot import auth
        foreign = mock.MagicMock(user_id=1)  # e.g. an admin's watcher session
        with mock.patch.object(auth, "get_user_session", lambda uid: foreign):
            with self.assertRaises(PermissionError):
                auth.personal_session(5)
        with mock.patch.object(auth, "get_user_session", lambda uid: None):
            with self.assertRaises(PermissionError):
                auth.personal_session(5)
        own = mock.MagicMock(user_id=5)
        with mock.patch.object(auth, "get_user_session", lambda uid: own):
            self.assertIs(auth.personal_session(5), own)

    def test_no_student_path_falls_back_to_the_watcher_session(self):
        # A student without a session must never be served with the watcher
        # (an administrator's Stud.IP account).
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("schedule", "menus", "study_plan", "monitoring_alerts"):
            with open(os.path.join(root, "unibot", f"{name}.py"), encoding="utf-8") as fh:
                self.assertNotIn("or state.global_session", fh.read(), name)

    def test_activity_stream_never_uses_another_accounts_session(self):
        from unibot import auth, schedule
        foreign = mock.MagicMock(user_id=1)
        message = mock.MagicMock()
        message.reply_text = mock.AsyncMock()
        update = mock.MagicMock()
        update.effective_user.id = 5
        update.message = message
        fetch = mock.AsyncMock(return_value=[])
        with mock.patch.object(schedule, "is_user_allowed", return_value=True), \
                mock.patch.object(auth, "get_user_session", lambda uid: foreign), \
                mock.patch.object(schedule, "_start_loading_animation", return_value=(None, None)), \
                mock.patch.object(schedule, "_stop_loading_animation", mock.AsyncMock()), \
                mock.patch.object(schedule, "fetch_activity_stream_api", fetch):
            run_handler(schedule.activity_command, update, mock.MagicMock())
        fetch.assert_not_awaited()

    def test_documents_use_the_tapping_students_session(self):
        from unibot import exams
        used = []

        async def download(session, key):
            used.append(session)
            return b"%PDF", "doc.pdf"

        query = mock.MagicMock()
        query.from_user.id = 77
        query.data = "stums_doc|imma"
        query.answer = mock.AsyncMock()
        query.message.reply_text = mock.AsyncMock()
        seen = []
        query.message.reply_document = mock.AsyncMock(side_effect=lambda **kw: seen.append(kw["document"].getvalue()))
        update = mock.MagicMock(callback_query=query)
        own = object()
        with mock.patch.object(exams, "is_user_allowed", lambda uid: True), \
                mock.patch.object(exams, "personal_session", lambda uid: own if uid == 77 else None), \
                mock.patch.object(exams, "download_stums_document", download), \
                mock.patch.object(exams, "_start_loading_animation", lambda *a: (None, None)), \
                mock.patch.object(exams, "_stop_loading_animation", mock.AsyncMock()):
            run_handler(exams.handle_stums_doc_download, update, mock.MagicMock())
        self.assertEqual(used, [own])
        sent = query.message.reply_document.call_args.kwargs["document"]
        self.assertEqual(seen, [b"%PDF"])  # streamed from memory, no file on disk
        self.assertTrue(sent.closed)  # and the buffer is closed right after sending


class PersonalSenderTests(unittest.TestCase):
    def setUp(self):
        activate_student(9)

    def test_single_account_alerts_reach_only_that_student(self):
        from unibot import watcher
        sent = []

        class Bot:
            async def send_message(self, chat_id, **kwargs):
                sent.append(chat_id)

        sess = mock.MagicMock(user_id=9)
        self.assertEqual(watcher._single_account_owner(sess), 9)
        run_as(9, watcher._user_sender(9)(Bot(), "🎓 Grade: 1.3"))
        self.assertEqual(sent, [9])

    def test_grade_notifications_are_not_logged(self):
        import exam_reminder as er
        with open(er.__file__, encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("Notified: grade result for", source)


class PrivacyScreenTests(unittest.TestCase):
    def setUp(self):
        for uid in (502, 503):
            activate_student(uid)
        from unibot import privacy, storage
        self.privacy, self.storage = privacy, storage
        self.cache = {}
        self.patches = [
            mock.patch.object(storage, "load_general_cache", lambda: self.cache),
            mock.patch.object(storage, "save_general_cache", lambda d: self.cache.update(d)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_view_shows_the_students_own_times(self):
        from datetime import datetime
        from unibot import stagger
        now = datetime(2026, 11, 9, 10, 0, tzinfo=self.privacy.TZ_BERLIN)
        text, markup = self.privacy.privacy_view(501, now)
        self.assertIn(stagger.describe_slots(501, now.date(), False), text)
        self.assertIn("2 a day", text)
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertEqual(data, ["privacy|check", "privacy|ai_personal", "privacy|ai", "privacy|notice", "privacy|export", "privacy|delete"])

    def test_check_now_is_rate_limited_and_needs_a_login(self):
        runs = []

        async def checks(bot, session, send):
            runs.append(session)
            return True

        own = mock.MagicMock()
        with mock.patch.object(self.privacy, "personal_session", lambda uid: own), \
                mock.patch.object(self.privacy, "has_stored_login", lambda s: True), \
                mock.patch.object(self.privacy, "_run_stums_checks", checks), \
                mock.patch.object(self.privacy, "mark_personal_check", lambda uid: None):
            first = run_as(502, self.privacy.run_manual_check(None, 502))
            second = run_as(502, self.privacy.run_manual_check(None, 502))
        self.assertTrue(first.startswith("✅"))
        self.assertTrue(second.startswith("⏳"))
        self.assertEqual(runs, [own])
        with mock.patch.object(self.privacy, "personal_session", lambda uid: own), \
                mock.patch.object(self.privacy, "has_stored_login", lambda s: False):
            self.assertIn("Sign in", run_as(503, self.privacy.run_manual_check(None, 503)))

    def test_ai_grades_are_opt_in(self):
        self.assertFalse(self.storage.get_ai_grades_enabled(504))
        self.storage.set_ai_grades_enabled(504, True)
        self.assertTrue(self.storage.get_ai_grades_enabled(504))

    def test_assistant_context_leaves_grades_out_without_opt_in(self):
        from unibot import voice
        fetched = []

        async def grades(session):
            fetched.append(session)
            return []

        async def login(user_id=None):
            return object()

        async def empty(*a, **k):
            return []

        with mock.patch.object(voice, "login_studip", login), \
                mock.patch.object(voice, "get_grades", grades), \
                mock.patch.object(voice, "get_registered_exam_schedule", empty), \
                mock.patch.object(voice, "get_ai_grades_enabled", lambda uid: False), \
                mock.patch.object(voice, "get_ai_personal_enabled", lambda uid: True), \
                mock.patch.object(voice, "get_calendar_events", empty), \
                mock.patch.object(voice, "get_weather_snapshot", mock.AsyncMock(return_value=None)), \
                mock.patch.object(voice, "user_tasks", lambda uid: []):
            context = asyncio.run(voice.build_qa_context(user_id=505))
        self.assertEqual(fetched, [])
        self.assertIn("Transcript: not shared with the assistant", context)

    def test_delete_my_data(self):
        import exam_reminder as er
        from unibot import exams
        uid = 506
        er.save_exam_cache({"known_grades": {"M": "1.0"}}, user_id=uid)
        db.get_user_scope(uid).sync_courses({"c1"})
        self.cache.update({"study_blocks": {str(uid): {"1": {}}, "9": {"1": {}}}, "ai_grades": {str(uid): True}})
        db.save(self.storage.GENERAL_CACHE_PATH, self.cache)
        self.storage.set_travel_mode(uid, "bus")  # a personal record
        exams.exam_action_cache["s1"] = {"user_id": uid}
        exams.exam_action_cache["s2"] = {"user_id": 9}
        logged_out = []

        async def logout(user_id=None):
            logged_out.append(user_id)

        with mock.patch.object(self.privacy, "_perform_logout", logout):
            asyncio.run(self.privacy.delete_personal_data(uid))
        self.cache = db.load(self.storage.GENERAL_CACHE_PATH)
        self.assertEqual(logged_out, [uid])
        self.assertFalse(db.get_user_scope(uid).has_private(er.PRIVATE_EXAM_KIND))
        self.assertEqual(db.get_user_scope(uid).course_ids(), [])
        self.assertNotIn(str(uid), self.cache["study_blocks"])
        self.assertIn("9", self.cache["study_blocks"])  # other students untouched
        self.assertEqual(self.storage.get_travel_mode(uid), "bike")  # the record is gone too
        self.assertNotIn("s1", exams.exam_action_cache)
        self.assertIn("s2", exams.exam_action_cache)
        exams.exam_action_cache.pop("s2", None)

    def test_delete_asks_first(self):
        query = mock.MagicMock()
        query.from_user.id = 507
        query.data = "privacy|delete"
        query.answer = mock.AsyncMock()
        query.edit_message_text = mock.AsyncMock()
        update = mock.MagicMock(callback_query=query)
        deleted = []

        async def delete(uid):
            deleted.append(uid)

        with mock.patch.object(self.privacy, "is_user_allowed", lambda uid: True), \
                mock.patch.object(self.privacy, "delete_personal_data", delete):
            run_handler(self.privacy.handle_privacy, update, mock.MagicMock())
            self.assertEqual(deleted, [])
            self.assertIn("cannot be undone", query.edit_message_text.call_args.args[0])
            query.data = "privacy|delete_yes"
            run_handler(self.privacy.handle_privacy, update, mock.MagicMock())
        self.assertEqual(deleted, [507])


class PrivacyDigestTests(unittest.TestCase):
    def test_digest_line_has_counts_only(self):
        from datetime import datetime
        from unibot import watcher
        db.get_user_scope(601).save_credential("cookies", [{"value": "x"}])
        watcher.mark_personal_check(601, ts=datetime(2026, 11, 9, 9).timestamp())
        with mock.patch.object(watcher.db, "get_all_users", lambda: [{"telegram_id": 601}, {"telegram_id": 602}]):
            line = watcher._privacy_digest_line(datetime(2026, 11, 9, 12, tzinfo=watcher.TZ_BERLIN))
        self.assertIn("logins under per-student keys", line)
        self.assertIn("1 students checked in 24 h", line)
        self.assertNotIn("601", line)


class UserScopeTests(unittest.TestCase):
    PER_USER_TABLES = ("user_credentials", "user_private_data", "user_courses")
    PRIVATE_FUNCS = ("_save_user_credential", "_load_user_credential", "_delete_user_credentials",
                     "_save_private", "_load_private", "_has_private", "_delete_private",
                     "_sync_user_courses", "_user_course_ids", "_get_course_prefs", "_set_course_pref")

    def _sources(self):
        import glob
        files = glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "unibot", "*.py"))
        for path in files:
            if os.path.basename(path) == "db.py" and os.path.basename(os.path.dirname(path)) == "unibot":
                continue
            with open(path, encoding="utf-8") as fh:
                yield os.path.relpath(path, ROOT), fh.read()

    def test_no_code_outside_db_reads_per_student_tables_directly(self):
        import re
        for rel, src in self._sources():
            for table in self.PER_USER_TABLES:
                self.assertIsNone(re.search(rf"\b(FROM|INTO|UPDATE|JOIN)\s+{table}\b", src),
                                  f"{rel} queries {table} directly; use db.get_user_scope(user_id)")
            self.assertNotIn("_connection", src, f"{rel} opens the database connection itself")
            for func in self.PRIVATE_FUNCS:
                self.assertNotIn(f"db.{func}(", src, f"{rel} bypasses the UserScope with {func}")

    def test_there_is_no_all_tasks_or_all_grades_reader(self):
        from unibot import storage
        for name in ("load_tasks", "save_tasks", "get_tasks", "get_grades", "load_user_credential",
                     "save_user_credential", "load_private", "save_private"):
            self.assertFalse(hasattr(db, name), f"db.{name} would read without a user scope")
        self.assertFalse(hasattr(storage, "load_tasks"))

    def test_scope_needs_a_student_and_filters_by_itself(self):
        for bad in (None, "7", 1.5, True):
            with self.assertRaises(ValueError):
                db.get_user_scope(bad)
        a, b = db.get_user_scope(701), db.get_user_scope(702)
        a.save_tasks([{"id": "x", "text": "mine"}])
        b.save_tasks([{"id": "y", "text": "theirs", "user_id": 702}])
        self.assertEqual([t["id"] for t in a.tasks()], ["x"])
        self.assertEqual(a.tasks()[0]["user_id"], 701)  # the scope stamps its owner
        with self.assertRaises(ValueError):
            a.save_tasks([{"id": "z", "user_id": 702}])  # another student's task never lands here
        self.assertEqual([t["id"] for t in a.remove_tasks({"x", "y"})], ["x"])
        self.assertEqual([t["id"] for t in b.tasks()], ["y"])
        self.assertIn(702, db.private_owner_ids(db.TASKS_KIND))

    def test_scope_grades_and_credentials(self):
        scope = db.get_user_scope(703)
        scope.save_private("exam_cache", {"known_grades": {"MOD": "1.7|passed"}})
        self.assertEqual(scope.grades(), {"MOD": "1.7|passed"})
        self.assertEqual(db.get_user_scope(704).grades(), {})
        scope.save_credential("oauth_tokens", {"refresh_token": "r"})
        self.assertEqual(scope.credential("oauth_tokens"), {"refresh_token": "r"})
        self.assertIsNone(db.get_user_scope(704).credential("oauth_tokens"))

    def test_shared_task_list_moves_into_each_owners_scope(self):
        with db._lock:
            db._write(db._key(db.LEGACY_TASKS_DOC), json.dumps([
                {"id": "s1", "user_id": 711, "text": "a"},
                {"id": "s2", "user_id": 712, "text": "b"},
                {"id": "s3", "text": "ownerless"},
            ]))
        with mock.patch("unibot.config.PRIMARY_ADMIN_ID", 711):
            owners = db.task_owner_ids()
        self.assertTrue({711, 712} <= set(owners))
        self.assertEqual(sorted(t["id"] for t in db.get_user_scope(711).tasks()), ["s1", "s3"])
        self.assertEqual([t["id"] for t in db.get_user_scope(712).tasks()], ["s2"])
        self.assertIsNone(db._row(db._key(db.LEGACY_TASKS_DOC)))

    def test_hkdf_keys_differ_per_student(self):
        salt = b"0" * 16
        self.assertNotEqual(studip_vault._user_key(1, salt), studip_vault._user_key(2, salt))
        self.assertEqual(studip_vault._user_key(1, salt), studip_vault._user_key(1, salt))


if __name__ == "__main__":
    unittest.main()
