"""Notices for a bot offered beyond the operator's friends: who runs it, what
passes through its login page, and the privacy notice behind /privacy."""

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_handler, use_temp_db  # noqa: E402
use_temp_db()

from telegram.error import TelegramError  # noqa: E402
from telegram.ext import ApplicationHandlerStop  # noqa: E402

from unibot import auth, privacy, state  # noqa: E402

UID = 7411


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class OperatorContactTests(unittest.TestCase):
    def setUp(self):
        saved = state.operator_contact
        self.addCleanup(setattr, state, "operator_contact", saved)
        state.operator_contact = None

    def test_the_setting_wins_then_the_admins_username_then_a_fallback(self):
        with mock.patch.object(auth, "OPERATOR_CONTACT", ""):
            self.assertEqual(auth.operator_contact(), auth.OPERATOR_FALLBACK)
            state.operator_contact = "@admin"
            self.assertEqual(auth.operator_contact(), "@admin")
        with mock.patch.object(auth, "OPERATOR_CONTACT", "help@example.org"):
            self.assertEqual(auth.operator_contact(), "help@example.org")

    def test_startup_learns_the_primary_admins_username(self):
        bot = mock.MagicMock()
        bot.get_chat = mock.AsyncMock(return_value=mock.MagicMock(username="runner"))
        with mock.patch.object(auth, "OPERATOR_CONTACT", ""), mock.patch.object(auth, "PRIMARY_ADMIN_ID", 9901):
            asyncio.run(auth._learn_operator_contact(bot))
        bot.get_chat.assert_awaited_once_with(9901)
        self.assertEqual(state.operator_contact, "@runner")

    def test_a_failed_lookup_or_a_set_contact_leaves_it_alone(self):
        bot = mock.MagicMock()
        bot.get_chat = mock.AsyncMock(side_effect=TelegramError("chat not found"))
        with mock.patch.object(auth, "OPERATOR_CONTACT", ""), mock.patch.object(auth, "PRIMARY_ADMIN_ID", 9901):
            asyncio.run(auth._learn_operator_contact(bot))
        self.assertIsNone(state.operator_contact)
        bot.get_chat.reset_mock()
        with mock.patch.object(auth, "OPERATOR_CONTACT", "@set"):
            asyncio.run(auth._learn_operator_contact(bot))
        bot.get_chat.assert_not_awaited()


class LoginNoticeTests(unittest.TestCase):
    def test_it_says_what_passes_through_and_whom_to_trust(self):
        with mock.patch.object(auth, "OPERATOR_CONTACT", "<b>@runner</b>"):
            text = auth.login_notice()
        self.assertIn("not run by or connected to the University of Oldenburg", text)
        self.assertIn("password pass through that server", text)
        self.assertIn("not stored or logged", text)
        self.assertIn("&lt;b&gt;@runner&lt;/b&gt;", text)  # the contact cannot break the HTML

    def test_the_login_button_comes_with_the_notice(self):
        activate_student(UID)
        target = mock.MagicMock()
        target.reply_text = mock.AsyncMock()
        server = mock.MagicMock()
        server.start = mock.AsyncMock()
        server.app_url.return_value = "https://login.example.org/app"
        with mock.patch.object(auth, "_get_login_server", lambda: server), \
                mock.patch.object(auth, "_login_public_url", lambda: "https://login.example.org"), \
                mock.patch.object(auth, "is_user_allowed", lambda uid: True):
            asyncio.run(auth._send_login_prompt(target, UID))
        target.reply_text.assert_awaited_once()
        call = target.reply_text.await_args
        self.assertIn("Before you sign in", call.args[0])
        self.assertEqual(call.kwargs["parse_mode"], "HTML")


class PrivacyNoticeTests(unittest.TestCase):
    def test_the_notice_names_the_operator_retention_and_rights(self):
        with mock.patch.object(auth, "OPERATOR_CONTACT", "@runner"):
            text = privacy.privacy_notice_text()
        for part in ("run by @runner", "never your password", "kept for 7 days", "GDPR", "OpenRouter",
                     "writing to @runner"):
            self.assertIn(part, text)
        self.assertLess(len(text), 4096)  # one Telegram message

    def test_the_privacy_screen_opens_it_and_leads_back(self):
        query = mock.MagicMock(data="privacy|notice")
        query.from_user.id = UID
        query.answer = mock.AsyncMock()
        query.edit_message_text = mock.AsyncMock()
        update = mock.MagicMock(callback_query=query)
        with mock.patch.object(privacy, "is_user_allowed", lambda uid: True):
            run_handler(privacy.handle_privacy, update, None)
        call = query.edit_message_text.await_args
        self.assertIn("Privacy notice", call.args[0])
        self.assertEqual(_callbacks(call.kwargs["reply_markup"]), ["privacy"])

    def _command(self, allowed):
        message = mock.MagicMock()
        message.reply_text = mock.AsyncMock()
        update = mock.MagicMock(message=message)
        update.effective_user.id = UID
        with mock.patch.object(privacy, "is_user_allowed", lambda uid: allowed), \
                mock.patch.object(privacy, "privacy_view", lambda uid: ("view", mock.sentinel.markup)):
            run_handler(privacy.privacy_command, update, None)
        return message.reply_text.await_args

    def test_privacy_command_shows_the_screen_to_students(self):
        call = self._command(True)
        self.assertEqual(call.args[0], "view")
        self.assertIs(call.kwargs["reply_markup"], mock.sentinel.markup)

    def test_the_command_does_nothing_for_an_account_without_access(self):
        call = self._command(False)
        self.assertIsNone(call)  # the gate answers those (see GateTests)


class GateTests(unittest.TestCase):
    STRANGER = 7412

    def setUp(self):
        auth._privacy_notice_sent.pop(self.STRANGER, None)
        self.addCleanup(auth._privacy_notice_sent.pop, self.STRANGER, None)

    def _send(self, text):
        update = mock.MagicMock(callback_query=None)
        update.effective_user = mock.MagicMock(id=self.STRANGER, is_bot=False)
        update.effective_chat.type = "private"
        update.effective_message.text = text
        update.effective_message.reply_text = mock.AsyncMock()
        with mock.patch.object(auth, "is_user_allowed", lambda uid: False), \
                mock.patch.object(auth, "_gate_reply_due", lambda uid: False):
            with self.assertRaises(ApplicationHandlerStop):
                asyncio.run(auth._authorization_gate(update, None))
        return update.effective_message.reply_text

    def test_anyone_may_read_the_notice_before_joining_even_after_the_invite_reply(self):
        reply = self._send("/privacy")
        self.assertIn("Privacy notice", reply.await_args.args[0])
        self.assertFalse(self._send("/privacy").await_count)  # not again within the interval


if __name__ == "__main__":
    unittest.main()
