"""AI tokens are counted per feature and provider, shown on the admin
dashboard and in the daily digest, and every AI call names its feature."""

import ast
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import use_temp_db  # noqa: E402
use_temp_db()

from unibot import ai, storage  # noqa: E402

DAY = date(2026, 12, 8)


class AiUsageTests(unittest.TestCase):
    def setUp(self):
        storage.update_general_cache({storage.AI_USAGE_KEY: {}})

    def test_a_gwdg_answer_counts_its_tokens_for_the_feature(self):
        answer = {"choices": [{"message": {"content": "hi"}}],
                  "usage": {"prompt_tokens": 1200, "completion_tokens": 300}}
        with mock.patch.object(ai, "GWDG_API_KEY", "k"), \
                mock.patch.object(ai, "_post_gwdg_chat", mock.AsyncMock(return_value=(200, answer, {}))):
            text = asyncio.run(ai._call_gwdg_chat([{"role": "user", "content": "x"}], "m", feature="audio_summary"))
        self.assertEqual(text, "hi")
        summary = storage.ai_usage_summary(1)
        self.assertEqual(summary["features"]["audio_summary"], {"in": 1200, "out": 300, "calls": 1})
        self.assertEqual(summary["providers"]["gwdg"]["calls"], 1)

    def test_a_failed_call_counts_nothing(self):
        with mock.patch.object(ai, "GWDG_API_KEY", "k"), \
                mock.patch.object(ai, "_post_gwdg_chat", mock.AsyncMock(return_value=(500, None, {}))):
            asyncio.run(ai._call_gwdg_chat([], "m", feature="voice_answer"))
        self.assertEqual(storage.ai_usage_summary(1)["features"], {})

    def test_summary_ranks_features_and_keeps_only_recent_days(self):
        storage.record_ai_usage("meal_pick", "gwdg", 100, 10, today=DAY - timedelta(days=40))  # pruned by later writes
        storage.record_ai_usage("voice_answer", "openrouter", 2000, 500, today=DAY - timedelta(days=1))
        storage.record_ai_usage("audio_summary", "gwdg", 9000, 1000, today=DAY)
        storage.record_speech_usage(tts_chars=1500, today=DAY)
        storage.record_speech_usage(transcriptions=1, today=DAY)
        lines = ai.ai_usage_lines(days=7, today=DAY)
        self.assertEqual(lines[0], "Total: 12.5k tokens (GWDG 10.0k, OpenRouter 2.5k)")
        self.assertEqual(lines[1], "🎧 Audio summary: 10.0k (80%), 1 calls")
        self.assertEqual(lines[2], "💬 Spoken answers: 2.5k (20%), 1 calls")
        self.assertIn("1 voice messages (1.5k characters), 1 transcriptions", lines[-1])
        stored = storage.load_general_cache()[storage.AI_USAGE_KEY]
        self.assertNotIn((DAY - timedelta(days=40)).isoformat(), stored)
        self.assertEqual(ai.ai_usage_lines(days=1, today=DAY - timedelta(days=1))[1], "💬 Spoken answers: 2.5k (100%), 1 calls")

    def test_digest_line_reports_yesterday(self):
        self.assertIsNone(ai.ai_usage_digest_line(today=DAY))
        storage.record_ai_usage("outfit_pick", "gwdg", 800, 200, today=DAY - timedelta(days=1))
        self.assertEqual(ai.ai_usage_digest_line(today=DAY),
                         "🧮 AI usage yesterday: Total: 1.0k tokens (GWDG 1.0k); 👔 Outfit pick: 1.0k (100%), 1 calls")

    def test_the_admin_dashboard_shows_the_usage(self):
        from unibot import system
        storage.record_ai_usage("voice_intent", "gwdg", 50, 5)
        text, _ = system._build_admin_overview_view()
        self.assertIn("AI Usage (last 7 days)", text)
        self.assertIn("🎙️ Voice commands", text)

    def test_every_ai_call_names_its_feature(self):
        missing, unlabeled = [], []
        for name in sorted(os.listdir(os.path.join(ROOT, "unibot"))):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(ROOT, "unibot", name), encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("_call_openrouter", "_call_gwdg_chat")
                        and not any(k.arg == "feature" for k in node.keywords)):
                    missing.append(f"{name}:{node.lineno}")
                for k in getattr(node, "keywords", []):
                    if (k.arg == "feature" and isinstance(k.value, ast.Constant)
                            and k.value.value not in ai.AI_FEATURE_LABELS):
                        unlabeled.append(k.value.value)
        # inside ai.py the wrapper hands its own `feature` on to the providers
        self.assertEqual(missing, [])
        self.assertEqual(unlabeled, [])  # each feature has a dashboard label


if __name__ == "__main__":
    unittest.main()
