"""Tests for interactive TTS retry/timeout and audio summary fallback notice."""

import asyncio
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

from unibot import ai, documents, morning, storage  # noqa: E402


class InteractiveTTSTests(unittest.TestCase):
    def test_synthesize_speech_retries_once_with_60s_timeout_by_default(self):
        seen_timeouts = []

        async def flaky_tts(text, timeout=30, can_send=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                return None
            return b"\x00\x00", 24000

        with mock.patch.object(ai, "_synthesize_speech_once", flaky_tts), \
                mock.patch.object(ai, "use_ai_budget", return_value=True), \
                mock.patch.object(ai, "TTS_INTERACTIVE_RETRY_PAUSE_SECONDS", 0):
            res = asyncio.run(ai.synthesize_speech("hello world"))

        self.assertEqual(res, (b"\x00\x00", 24000))
        self.assertEqual(seen_timeouts, [60, 60])

    def test_audio_summary_shows_note_when_voice_fails(self):
        uid = 9150
        activate_student(uid, {"c1": "Advanced Microeconomics"})
        storage.set_ai_personal_enabled(uid, True)
        self.addCleanup(storage.set_ai_personal_enabled, uid, False)
        entry = {
            "cid": "c1",
            "name": "AM_L11_StaticBayesian.pdf",
            "course": "Advanced Microeconomics",
            "url": "https://elearning.uni-oldenburg.de/file/1",
            "ts": 9_999_999_999,
            "user_id": uid,
        }
        status_msg = mock.AsyncMock()
        chat = types.SimpleNamespace(send_action=mock.AsyncMock())
        query = types.SimpleNamespace(
            from_user=types.SimpleNamespace(id=uid),
            data="file_audio_sum|aud1",
            message=types.SimpleNamespace(reply_text=mock.AsyncMock(return_value=status_msg), chat=chat),
            answer=mock.AsyncMock(),
        )
        class _Resp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Session:
            async def get(self, url):
                return _Resp()

        with mock.patch.dict(documents.link_cache, {"aud1": entry}), \
                mock.patch.object(documents, "login_studip", mock.AsyncMock(return_value=_Session())), \
                mock.patch.object(documents, "read_response_limited", mock.AsyncMock(return_value=b"%PDF-1.4")), \
                mock.patch.object(documents, "extract_text_from_file_async", mock.AsyncMock(return_value="A" * 120)), \
                mock.patch.object(documents, "_call_openrouter", mock.AsyncMock(return_value="Bayesian games summary.")), \
                mock.patch.object(documents, "_start_loading_animation", lambda *a: (None, None)), \
                mock.patch.object(documents, "_stop_loading_animation", mock.AsyncMock()), \
                mock.patch.object(morning, "_try_send_voice", mock.AsyncMock(return_value=False)):
            run_handler(documents.handle_file_audio_summary, types.SimpleNamespace(callback_query=query), None)

        chat.send_action.assert_awaited_once_with("record_voice")
        final_text = status_msg.edit_text.call_args_list[-1].args[0]
        self.assertIn("Bayesian games summary.", final_text)
        self.assertIn("Audio narration is temporarily unavailable", final_text)


if __name__ == "__main__":
    unittest.main()
