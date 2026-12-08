"""Tests for semester-fee due date formatting (DD/MM/YYYY) and the 'Remind me later'
milestone schedule (15, 7, 3, 2, 1 days before due date, stopped when paid)."""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_handler, use_temp_db  # noqa: E402
use_temp_db()

import exam_reminder as er  # noqa: E402
from studip_utils import TZ_BERLIN  # noqa: E402
from unibot import db, exams, preferences  # noqa: E402

OPEN_INVOICE = {
    "period": "Sommersemester 2027",
    "due_date": "02/15/2027",
    "purpose": "202716552697",
    "to_pay": "477.90 €",
    "credit": "0.00 €",
}


def _at(day: date, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ_BERLIN)


def _open_status(invoice=None) -> dict:
    return {
        "has_open_payments": True,
        "open_invoices": [dict(invoice or OPEN_INVOICE)],
        "paid_invoices": [],
        "status_banner": "",
    }


def _paid_status() -> dict:
    return {
        "has_open_payments": False,
        "open_invoices": [],
        "paid_invoices": [dict(OPEN_INVOICE, credit="477.90 €")],
        "status_banner": "",
    }


def _make_query(user_id: int, data: str, text_html: str = "<b>SEMESTER FEE DUE</b>"):
    msg = types.SimpleNamespace(text_html=text_html, text="SEMESTER FEE DUE")
    return types.SimpleNamespace(
        from_user=types.SimpleNamespace(id=user_id),
        data=data,
        message=msg,
        answer=mock.AsyncMock(),
        edit_message_text=mock.AsyncMock(),
        edit_message_reply_markup=mock.AsyncMock(),
    )


class TuitionDateFormattingTests(unittest.TestCase):
    def test_parses_us_german_iso_and_dmy_dates(self):
        self.assertEqual(er.parse_tuition_due_date("02/15/2027"), date(2027, 2, 15))
        self.assertEqual(er.parse_tuition_due_date("02/15/27"), date(2027, 2, 15))
        self.assertEqual(er.parse_tuition_due_date("15.02.2027"), date(2027, 2, 15))
        self.assertEqual(er.parse_tuition_due_date("2027-02-15"), date(2027, 2, 15))
        self.assertEqual(er.parse_tuition_due_date("15/02/2027"), date(2027, 2, 15))
        self.assertIsNone(er.parse_tuition_due_date(""))
        self.assertIsNone(er.parse_tuition_due_date("not-a-date"))

    def test_formats_due_date_as_dd_mm_yyyy(self):
        self.assertEqual(er.format_tuition_due_date("02/15/2027"), "15/02/2027")
        self.assertEqual(er.format_tuition_due_date("15.02.2027"), "15/02/2027")
        self.assertEqual(er.format_tuition_due_date("2027-02-15"), "15/02/2027")
        self.assertEqual(er.format_tuition_due_date("TBD"), "TBD")

    def test_tuition_status_screen_uses_dd_mm_yyyy(self):
        payload = {
            "has_open_payments": True,
            "open_invoices": [dict(OPEN_INVOICE)],
            "paid_invoices": [{
                "period": "Wintersemester 2026/27",
                "due_date": "08/15/2026",
                "purpose": "202612345678",
                "to_pay": "450.00 €",
                "credit": "450.00 €",
            }],
            "status_banner": "",
        }
        with mock.patch.object(exams, "get_tuition_status", mock.AsyncMock(return_value=payload)):
            text, _ = asyncio.run(exams.build_tuition_status_text(session=object(), user_id=9100))
        self.assertIn("15/02/2027", text)
        self.assertIn("15/08/2026", text)
        self.assertNotIn("02/15/2027", text)
        self.assertNotIn("08/15/2026", text)


class TuitionRemindLaterTests(unittest.TestCase):
    def _run_check(self, uid: int, day: date, status_payload: dict, hour: int = 10, force: bool = False):
        sent = []

        async def send(bot, text, parse_mode="HTML", reply_markup=None):
            sent.append((text, reply_markup))
            return True

        with db.private_write_context(uid), \
                er.exam_cache_user(uid), \
                mock.patch.object(er, "get_tuition_status", mock.AsyncMock(return_value=status_payload)), \
                mock.patch.object(er, "berlin_now", lambda: _at(day, hour=hour)):
            ok = asyncio.run(er.check_tuition_reminders(object(), None, send, force=force))
        return ok, sent

    def test_initial_alert_formats_date_and_attaches_remind_later_button(self):
        uid = 9101
        activate_student(uid)
        ok, sent = self._run_check(uid, date(2026, 12, 8), _open_status())
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        text, markup = sent[0]
        self.assertIn("15/02/2027", text)
        self.assertNotIn("02/15/2027", text)
        self.assertIn("(in 69 days)", text)
        self.assertIsNotNone(markup)
        button = markup.inline_keyboard[0][0]
        self.assertEqual(button.text, "⏰ Remind me later")
        self.assertEqual(button.callback_data, "tuition_remind_later|2027-02-15")

    def test_remind_later_schedules_15_7_3_2_1_days_before_due_date(self):
        uid = 9102
        activate_student(uid)
        due = date(2027, 2, 15)

        # Day 69: initial alert arrives
        _, sent = self._run_check(uid, date(2026, 12, 8), _open_status())
        self.assertEqual(len(sent), 1)

        # Student taps "Remind me later" on 2026-12-08
        query = _make_query(uid, "tuition_remind_later|2027-02-15", text_html=sent[0][0])
        update = types.SimpleNamespace(callback_query=query, effective_user=query.from_user)
        with mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            run_handler(exams.handle_tuition_remind_later, update, types.SimpleNamespace())
        query.answer.assert_awaited_once()
        self.assertIn("31/01/2027", query.answer.call_args.args[0])
        edited_text = query.edit_message_text.call_args.args[0]
        self.assertIn("15, 7, 3, 2 and 1 days before 15/02/2027", edited_text)
        self.assertIn("next: 31/01/2027", edited_text)
        self.assertIsNone(query.edit_message_text.call_args.kwargs["reply_markup"])

        # Walk every single day from 2026-12-09 through 2027-02-15
        fired_days_left = []
        buttons_on_days_left = {}
        day = date(2026, 12, 9)
        while day <= due:
            _, day_sent = self._run_check(uid, day, _open_status())
            if day_sent:
                days_left = (due - day).days
                fired_days_left.append(days_left)
                buttons_on_days_left[days_left] = day_sent[0][1] is not None
            day += timedelta(days=1)

        self.assertEqual(fired_days_left, [15, 7, 3, 2, 1])
        self.assertEqual(buttons_on_days_left, {15: True, 7: True, 3: True, 2: True, 1: False})

    def test_paid_before_milestone_sends_confirmation_and_stops_reminders(self):
        uid = 9103
        activate_student(uid)
        due = date(2027, 2, 15)

        self._run_check(uid, date(2026, 12, 8), _open_status())
        with db.private_write_context(uid), mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            res = er.activate_tuition_remind_later(uid, "2027-02-15")
        self.assertEqual(res["remaining_days"], [15, 7, 3, 2, 1])

        # Student pays 20 days before due date
        _, cleared = self._run_check(uid, due - timedelta(days=20), _paid_status())
        self.assertEqual(len(cleared), 1)
        self.assertIn("SEMESTER FEE PAYMENT RECEIVED", cleared[0][0])

        # On 15, 7, 3, 2, 1 days before due date: no due reminders are sent
        for days_left in (15, 7, 3, 2, 1):
            _, day_sent = self._run_check(uid, due - timedelta(days=days_left), _paid_status())
            self.assertEqual(day_sent, [], f"unexpected alert at {days_left} days left")

        # Tapping an old "Remind me later" button after paying shows already-paid notice
        query = _make_query(uid, "tuition_remind_later|2027-02-15")
        update = types.SimpleNamespace(callback_query=query, effective_user=query.from_user)
        run_handler(exams.handle_tuition_remind_later, update, types.SimpleNamespace())
        self.assertIn("already paid", query.answer.call_args.args[0].lower())

    def test_catches_up_once_if_a_milestone_day_was_missed_due_to_outage(self):
        uid = 9104
        activate_student(uid)
        due = date(2027, 2, 15)

        self._run_check(uid, date(2026, 12, 8), _open_status())
        with db.private_write_context(uid), mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            er.activate_tuition_remind_later(uid, "2027-02-15")

        # Skip day 15 completely (e.g. StuMS outage); check on day 14 catches up once
        _, sent14 = self._run_check(uid, due - timedelta(days=14), _open_status())
        self.assertEqual(len(sent14), 1)
        self.assertIn("(in 14 days)", sent14[0][0])

        # Day 13 stays quiet until day 7
        _, sent13 = self._run_check(uid, due - timedelta(days=13), _open_status())
        self.assertEqual(sent13, [])
        _, sent7 = self._run_check(uid, due - timedelta(days=7), _open_status())
        self.assertEqual(len(sent7), 1)

    def test_tapping_remind_later_on_milestone_advances_to_remaining_days(self):
        uid = 9105
        activate_student(uid)
        due = date(2027, 2, 15)

        self._run_check(uid, due - timedelta(days=15), _open_status())
        query = _make_query(uid, "tuition_remind_later|2027-02-15")
        update = types.SimpleNamespace(callback_query=query, effective_user=query.from_user)
        with mock.patch.object(er, "berlin_now", lambda: _at(due - timedelta(days=15))):
            run_handler(exams.handle_tuition_remind_later, update, types.SimpleNamespace())
        edited = query.edit_message_text.call_args.args[0]
        self.assertIn("7, 3, 2 and 1 days before 15/02/2027", edited)
        self.assertIn("next: 08/02/2027", edited)

    def test_new_semester_invoice_resets_remind_later_and_alerts_immediately(self):
        uid = 9106
        activate_student(uid)

        self._run_check(uid, date(2026, 12, 8), _open_status())
        with db.private_write_context(uid), mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            er.activate_tuition_remind_later(uid, "2027-02-15")

        next_sem = {
            "period": "Wintersemester 2027/28",
            "due_date": "08/15/2027",
            "purpose": "202799999999",
            "to_pay": "480.00 €",
            "credit": "0.00 €",
        }
        _, sent = self._run_check(uid, date(2026, 12, 9), _open_status(next_sem))
        self.assertEqual(len(sent), 1)
        self.assertIn("15/08/2027", sent[0][0])

    def test_muted_preference_suppresses_remind_later_milestones(self):
        uid = 9107
        activate_student(uid)
        due = date(2027, 2, 15)

        self._run_check(uid, date(2026, 12, 8), _open_status())
        with db.private_write_context(uid), mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            er.activate_tuition_remind_later(uid, "2027-02-15")
            preferences.set_pref(uid, "tuition_reminders", "off")

        _, sent = self._run_check(uid, due - timedelta(days=15), _open_status())
        self.assertEqual(sent, [])

    def test_delivery_failure_does_not_consume_milestone_and_retries(self):
        uid = 9108
        activate_student(uid)
        due = date(2027, 2, 15)

        self._run_check(uid, date(2026, 12, 8), _open_status())
        with db.private_write_context(uid), mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            er.activate_tuition_remind_later(uid, "2027-02-15")

        async def fail_send(bot, text, parse_mode="HTML", reply_markup=None):
            return False

        with db.private_write_context(uid), \
                er.exam_cache_user(uid), \
                mock.patch.object(er, "get_tuition_status", mock.AsyncMock(return_value=_open_status())), \
                mock.patch.object(er, "berlin_now", lambda: _at(due - timedelta(days=15))):
            ok = asyncio.run(er.check_tuition_reminders(object(), None, fail_send))
        self.assertFalse(ok)

        # Next attempt on the same day retries and succeeds
        ok2, sent = self._run_check(uid, due - timedelta(days=15), _open_status())
        self.assertTrue(ok2)
        self.assertEqual(len(sent), 1)

    def test_unauthorized_user_cannot_trigger_remind_later_callback(self):
        query = _make_query(999999, "tuition_remind_later|2027-02-15")
        update = types.SimpleNamespace(callback_query=query, effective_user=query.from_user)
        run_handler(exams.handle_tuition_remind_later, update, types.SimpleNamespace())
        self.assertIn("Access denied", query.answer.call_args.args[0])
        query.edit_message_text.assert_not_awaited()

    def test_nighttime_check_waits_until_morning_on_next_calendar_day(self):
        uid = 9109
        activate_student(uid)
        due = date(2027, 2, 15)

        self._run_check(uid, date(2026, 12, 8), _open_status())
        with db.private_write_context(uid), mock.patch.object(er, "berlin_now", lambda: _at(date(2026, 12, 8))):
            er.activate_tuition_remind_later(uid, "2027-02-15")

        # 02:00 on day 15 waits until 08:00 Berlin time
        _, night_sent = self._run_check(uid, due - timedelta(days=15), _open_status(), hour=2)
        self.assertEqual(night_sent, [])

        # 08:00 on day 15 sends the reminder
        _, morning_sent = self._run_check(uid, due - timedelta(days=15), _open_status(), hour=8)
        self.assertEqual(len(morning_sent), 1)


if __name__ == "__main__":
    unittest.main()
