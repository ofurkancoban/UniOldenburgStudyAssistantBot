"""A student gets at most VOICE_DAILY_LIMIT requested voice messages a day
(file summary, daily/weekly plan, spoken answers); administrators have no
limit, automatic voice is not counted, and the meal pick is text only."""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from datetime import date
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_as, run_handler, use_temp_db  # noqa: E402
use_temp_db()

from unibot import documents, mensa, morning, storage  # noqa: E402

STUDENT, ADMIN = 9761, 9762


def _sender():
    sender = mock.MagicMock()
    sender.reply_text = mock.AsyncMock()
    sender.reply_voice = mock.AsyncMock()
    return sender


class VoiceLimitTests(unittest.TestCase):
    def setUp(self):
        for uid in (STUDENT, ADMIN):
            activate_student(uid)
            storage.save_personal_record(uid, morning.VOICE_USAGE_RECORD, None)
        patches = [
            mock.patch.object(morning, "is_user_admin", lambda uid: uid == ADMIN),
            mock.patch.object(morning, "get_ai_personal_enabled", return_value=True),
            mock.patch.object(morning, "synthesize_speech", mock.AsyncMock(return_value=(b"pcm", 24000))),
            mock.patch.object(morning, "_pcm_to_ogg_voice", mock.AsyncMock(return_value=None)),
            mock.patch.object(morning, "aread_bytes", mock.AsyncMock(return_value=b"ogg")),
            mock.patch.object(morning, "_show_typing", mock.AsyncMock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        ogg = os.path.join(tempfile.gettempdir(), "voice_limit_test.ogg")

        def touch(*_a, **_k):
            with open(ogg, "wb") as fh:
                fh.write(b"x")
            return ogg
        morning._pcm_to_ogg_voice.side_effect = touch

    def _answer(self, uid):
        sender = _sender()
        run_as(uid, morning.send_text_and_voice(sender, "Your next exam is on Monday.", user_id=uid))
        return sender

    def test_two_voice_messages_then_text_with_a_note(self):
        for _ in range(morning.VOICE_DAILY_LIMIT):
            self.assertTrue(self._answer(STUDENT).reply_voice.await_count)
        morning.synthesize_speech.reset_mock()
        third = self._answer(STUDENT)
        third.reply_voice.assert_not_awaited()
        morning.synthesize_speech.assert_not_awaited()  # nothing is spent once the limit is reached
        self.assertIn(morning.VOICE_LIMIT_NOTE, third.reply_text.await_args.args[0])
        self.assertTrue(morning.voice_limit_reached(STUDENT))

    def test_the_limit_starts_again_the_next_day(self):
        storage.save_personal_record(STUDENT, morning.VOICE_USAGE_RECORD, {"date": "2026-12-07", "count": 5})
        with mock.patch.object(morning, "berlin_now", return_value=types.SimpleNamespace(date=lambda: date(2026, 12, 8))):
            self.assertFalse(morning.voice_limit_reached(STUDENT))

    def test_administrators_have_no_limit(self):
        for _ in range(morning.VOICE_DAILY_LIMIT + 2):
            self.assertTrue(self._answer(ADMIN).reply_voice.await_count)
        self.assertFalse(morning.voice_limit_reached(ADMIN))

    def test_daily_plan_over_the_limit_is_plain_text_without_ai(self):
        storage.save_personal_record(STUDENT, morning.VOICE_USAGE_RECORD,
                                     {"date": morning.berlin_now().date().isoformat(), "count": 2})
        sender = _sender()
        with mock.patch.object(morning, "build_ai_daily_plan_narration", mock.AsyncMock()) as narration:
            run_as(STUDENT, morning.send_daily_plan_voice(sender, [], morning.berlin_now().date(), user_id=STUDENT))
        narration.assert_not_awaited()
        sender.reply_voice.assert_not_awaited()
        self.assertIn(morning.VOICE_LIMIT_NOTE, sender.reply_text.await_args.args[0])

    def test_the_file_summary_is_refused_before_any_work(self):
        storage.save_personal_record(STUDENT, morning.VOICE_USAGE_RECORD,
                                     {"date": morning.berlin_now().date().isoformat(), "count": 2})
        query = mock.MagicMock()
        query.from_user = types.SimpleNamespace(id=STUDENT)
        query.data = "file_audio_sum|x"
        query.answer = mock.AsyncMock()
        update = types.SimpleNamespace(callback_query=query, effective_user=query.from_user)
        with mock.patch.object(documents, "login_studip", mock.AsyncMock()) as login:
            run_handler(documents.handle_file_audio_summary, update, mock.MagicMock())
        login.assert_not_awaited()
        self.assertIn("voice messages", query.answer.await_args.args[0])
        self.assertTrue(query.answer.await_args.kwargs.get("show_alert"))

    def test_automatic_morning_voice_is_not_counted(self):
        asyncio.run(morning._send_voice_to_users(mock.MagicMock(send_voice=mock.AsyncMock()), [STUDENT], "Good morning"))
        self.assertIsNone(storage.personal_record(STUDENT, morning.VOICE_USAGE_RECORD))


class MealPickTests(unittest.TestCase):
    def test_the_meal_pick_is_text_only(self):
        sender = _sender()
        sender.reply_photo = mock.AsyncMock()
        result = {"category": "COUNTER ONE", "dish": "Falafel Bowl", "reasoning": "Light and vegan.", "loc_id": "2"}
        with mock.patch.object(mensa, "fetch_dish_photo_url", mock.AsyncMock(return_value=None)):
            asyncio.run(mensa._deliver_food_recommendation(sender, result, user_id=STUDENT))
        sender.reply_voice.assert_not_awaited()
        self.assertEqual(sender.reply_text.await_args.args[0], "🍽️ Light and vegan.")


if __name__ == "__main__":
    unittest.main()
