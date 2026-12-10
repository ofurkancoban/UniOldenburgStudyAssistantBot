"""Food alarm: a student watches dishes (one-tap pizza and döner, or own
words); a dish on either canteen's plan is announced once when it appears,
and on the day it is served a reminder comes in the morning. Their diet and
avoided ingredients still apply."""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from datetime import date, datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_as, run_handler, use_temp_db  # noqa: E402
use_temp_db()

from studip_utils import TZ_BERLIN  # noqa: E402
from unibot import db, food_alarm, menus, preferences  # noqa: E402

UID = 9471
TODAY = date(2026, 12, 14)  # a Monday


def _meal(name, codes="", price="2,50 €"):
    return {"name": name, "is_limited": False, "allergens_text": codes, "description": "", "price": price, "labels": []}


def _at(hour, minute=0, day=TODAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ_BERLIN)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


class Base(unittest.TestCase):
    def setUp(self):
        activate_student(UID)
        self.addCleanup(db.get_user_scope(UID).delete_private)
        saved = dict(food_alarm._scan)
        self.addCleanup(lambda: (food_alarm._scan.clear(), food_alarm._scan.update(saved)))
        food_alarm._scan.update({"at": 0.0, "days": {}})

    def plan(self, days):
        food_alarm._scan.update({"at": 1.0, "days": days})


class WordTests(Base):
    def test_matching(self):
        self.assertEqual(food_alarm.matching_words("Pizza Margherita", ["pizza"]), ["pizza"])
        self.assertEqual(food_alarm.matching_words("Doner kebab with fries", ["döner"]), ["döner"])
        self.assertEqual(food_alarm.matching_words("Chicken Dürüm, salad", ["döner"]), ["döner"])
        self.assertEqual(food_alarm.matching_words("Durum wheat pasta", ["döner"]), [])
        self.assertEqual(food_alarm.matching_words("Vegetable lasagne", ["lasagne"]), ["lasagne"])
        self.assertEqual(food_alarm.matching_words("Chicken schnitzel", ["pizza", "lasagne"]), [])

    def test_words_are_kept_once_and_spellings_of_döner_are_one(self):
        added, known, full = food_alarm.add_words(UID, "Döner, kebab, lasagne")
        self.assertEqual((added, known, full), (["döner", "lasagne"], ["döner"], False))
        self.assertTrue(food_alarm.toggle_preset(UID, "pizza"))
        self.assertEqual(food_alarm.alarm_words(UID), ["döner", "lasagne", "pizza"])
        self.assertFalse(food_alarm.toggle_preset(UID, "döner"))
        self.assertEqual(food_alarm.alarm_words(UID), ["lasagne", "pizza"])

    def test_the_list_has_a_limit(self):
        food_alarm.add_words(UID, ", ".join(f"dish{i}" for i in range(food_alarm.MAX_WORDS)))
        added, _known, full = food_alarm.add_words(UID, "burger")
        self.assertEqual((added, full), ([], True))

    def test_a_remove_button_only_removes_its_own_word(self):
        food_alarm.add_words(UID, "lasagne, burger")
        stale = food_alarm.remove_data(0, "lasagne").split("|")[2]
        self.assertEqual(food_alarm.remove_word(UID, stale), "lasagne")
        self.assertIsNone(food_alarm.remove_word(UID, stale))  # index 0 is burger now
        self.assertEqual(food_alarm.alarm_words(UID), ["burger"])


class AlarmTests(Base):
    def run_check(self, now, bot):
        return run_as(UID, food_alarm.check_student(bot, UID, now, lambda: True))

    def test_announced_once_then_reminded_on_the_day(self):
        food_alarm.toggle_preset(UID, "pizza")
        thursday = date(2026, 12, 17)
        self.plan({("2", thursday): [_meal("Pizza Margherita"), _meal("Kale")],
                   ("3", thursday): [_meal("Doner kebab")]})
        bot = FakeBot()
        self.assertEqual(self.run_check(_at(10), bot), 1)
        text = bot.sent[0][1]
        self.assertIn("FOOD ALARM", text)
        self.assertIn("Thu, 17.12</b> (in 3 days)", text)
        self.assertIn("Pizza Margherita", text)
        self.assertIn("Mensa Uhlhornsweg", text)
        self.assertNotIn("Doner", text)  # not watched
        self.assertEqual(self.run_check(_at(11), bot), 0)  # once
        self.assertEqual(self.run_check(_at(8, day=thursday), bot), 0)  # before the reminder window
        self.assertEqual(self.run_check(_at(9, 30, day=thursday), bot), 1)
        self.assertIn("TODAY AT THE MENSA", bot.sent[-1][1])
        self.assertEqual(self.run_check(_at(10, day=thursday), bot), 0)

    def test_a_dish_for_today_comes_only_with_the_reminder(self):
        food_alarm.toggle_preset(UID, "döner")
        self.plan({("3", TODAY): [_meal("Doner kebab")]})
        bot = FakeBot()
        self.assertEqual(self.run_check(_at(7, 30), bot), 0)
        self.assertEqual(self.run_check(_at(9, 5), bot), 1)
        self.assertIn("Mensa Wechloy", bot.sent[0][1])
        late = FakeBot()
        db.get_user_scope(UID).delete_private()
        food_alarm.toggle_preset(UID, "döner")
        self.assertEqual(self.run_check(_at(14), late), 0)  # after lunch: no news

    def test_diet_and_avoided_words_apply(self):
        food_alarm.toggle_preset(UID, "pizza")
        preferences.set_pref(UID, "diet", "vegetarian")
        meat = sorted(preferences.MEAT_CODES_NO_FISH)[0]
        self.plan({("2", date(2026, 12, 16)): [_meal("Pizza Salami", codes=meat), _meal("Pizza Margherita", codes="Mi")]})
        bot = FakeBot()
        self.run_check(_at(10), bot)
        self.assertIn("Margherita", bot.sent[0][1])
        self.assertNotIn("Salami", bot.sent[0][1])

    def test_quiet_hours_and_night_hold_it_back(self):
        food_alarm.toggle_preset(UID, "pizza")
        self.plan({("2", date(2026, 12, 16)): [_meal("Pizza Margherita")]})
        bot = FakeBot()
        self.assertEqual(self.run_check(_at(2), bot), 0)
        preferences.set_pref(UID, "quiet_hours", {"start": "09:00", "end": "12:00"})
        self.assertEqual(self.run_check(_at(10), bot), 0)
        self.assertEqual(self.run_check(_at(12, 30), bot), 1)

    def test_a_stopped_student_gets_nothing(self):
        food_alarm.toggle_preset(UID, "pizza")
        self.plan({("2", date(2026, 12, 16)): [_meal("Pizza Margherita")]})
        bot = FakeBot()
        self.assertEqual(run_as(UID, food_alarm.check_student(bot, UID, _at(10), lambda: False)), 0)
        self.assertEqual(bot.sent, [])

    def test_past_days_are_pruned(self):
        food_alarm.toggle_preset(UID, "pizza")
        self.plan({("2", date(2026, 12, 16)): [_meal("Pizza Margherita")]})
        self.run_check(_at(10), FakeBot())
        self.plan({})
        self.run_check(_at(10, day=date(2026, 12, 21)), FakeBot())
        self.assertEqual(food_alarm._record(UID)["sent"], {})


class ScanTests(Base):
    def test_the_plan_is_read_for_weekdays_of_both_canteens_and_not_too_often(self):
        asked = []

        async def fetch(loc_id, day):
            asked.append((loc_id, day))
            return "<html>"

        with mock.patch.object(food_alarm, "_fetch_speiseplan_html", fetch), \
                mock.patch.object(food_alarm, "parse_speiseplan_meals", lambda page: [_meal("Pizza")]):
            self.assertTrue(asyncio.run(food_alarm.scan_menus(_at(8))))
            self.assertFalse(asyncio.run(food_alarm.scan_menus(_at(9))))
        self.assertTrue(all(day.isoweekday() <= 5 for _loc, day in asked))
        self.assertEqual({loc for loc, _day in asked}, {"2", "3"})
        self.assertEqual(len(asked), 2 * 10)  # Mon 14.12 to Fri 25.12 without the weekends

    def test_nobody_watching_means_no_scan(self):
        fetch = mock.AsyncMock()
        with mock.patch.object(food_alarm, "_fetch_speiseplan_html", fetch):
            self.assertEqual(asyncio.run(food_alarm.run_food_alarms(FakeBot(), [UID], _at(10))), 0)
        fetch.assert_not_awaited()

    def test_the_job_reaches_a_watching_student(self):
        food_alarm.toggle_preset(UID, "pizza")
        bot = FakeBot()
        with mock.patch.object(food_alarm, "_fetch_speiseplan_html", mock.AsyncMock(return_value="<html>")), \
                mock.patch.object(food_alarm, "parse_speiseplan_meals", lambda page: [_meal("Pizza Funghi")]), \
                mock.patch.object(food_alarm, "is_user_allowed", lambda uid: True):
            asyncio.run(food_alarm.run_food_alarms(bot, [UID], _at(10)))
        # the days ahead in one message, today's dish in the morning reminder
        self.assertEqual([chat for chat, _ in bot.sent], [UID, UID])
        self.assertIn("FOOD ALARM", bot.sent[0][1])
        self.assertIn("Pizza Funghi", bot.sent[0][1])
        self.assertIn("TODAY AT THE MENSA", bot.sent[1][1])


class ScreenTests(Base):
    def _query(self, data):
        query = mock.MagicMock(data=data, from_user=types.SimpleNamespace(id=UID))
        query.answer = mock.AsyncMock()
        query.edit_message_text = mock.AsyncMock()
        query.message.reply_text = mock.AsyncMock()
        return query

    def test_toggle_add_and_remove_from_the_screen(self):
        context = types.SimpleNamespace(user_data={})
        with mock.patch.object(food_alarm, "is_user_allowed", lambda uid: True):
            query = self._query("food_alarm")
            run_handler(food_alarm.handle_food_alarm, types.SimpleNamespace(callback_query=query), context)
            text, markup = query.message.reply_text.call_args.args[0], query.message.reply_text.call_args.kwargs["reply_markup"]
            self.assertIn("Nothing watched yet", text)
            callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
            self.assertIn("food_alarm|t|pizza", callbacks)
            self.assertIn("food_alarm|t|döner", callbacks)
            self.assertTrue(all(len(c.encode()) <= 64 for c in callbacks))

            query = self._query("food_alarm|t|pizza")
            run_handler(food_alarm.handle_food_alarm, types.SimpleNamespace(callback_query=query), context)
            self.assertIn("✅ 🍕 Pizza", str(query.edit_message_text.call_args))

            query = self._query("food_alarm|add")
            run_handler(food_alarm.handle_food_alarm, types.SimpleNamespace(callback_query=query), context)
            self.assertEqual(context.user_data["pending_step"], "food_alarm_add")

        message = mock.MagicMock(text="lasagne")
        message.reply_text = mock.AsyncMock()
        update = types.SimpleNamespace(message=message, effective_message=message,
                                       effective_user=types.SimpleNamespace(id=UID))
        run_handler(menus.handle_pending_step, update, context)
        self.assertNotIn("pending_step", context.user_data)
        self.assertEqual(food_alarm.alarm_words(UID), ["pizza", "lasagne"])
        self.assertIn("Watching now: lasagne", message.reply_text.call_args_list[0].args[0])

        _text, markup = food_alarm.view(UID)
        remove = [b.callback_data for row in markup.inline_keyboard for b in row if b.text == "🗑️ lasagne"][0]
        with mock.patch.object(food_alarm, "is_user_allowed", lambda uid: True):
            run_handler(food_alarm.handle_food_alarm,
                        types.SimpleNamespace(callback_query=self._query(remove)), context)
        self.assertEqual(food_alarm.alarm_words(UID), ["pizza"])

    def test_the_screen_lists_what_is_on_the_plan(self):
        food_alarm.toggle_preset(UID, "pizza")
        self.plan({("3", date(2026, 12, 16)): [_meal("Pizza Hawaii")]})
        text, _ = food_alarm.view(UID, today=TODAY)
        self.assertIn("On the plan:", text)
        self.assertIn("Wed 16.12 · Pizza Hawaii (Wechloy)", text)

    def test_the_mensa_menus_offer_it(self):
        from unibot import mensa
        for markup in (mensa.speiseplan_menu_keyboard("3", TODAY), mensa.get_menu_navigation_keyboard()):
            self.assertIn("food_alarm", [b.callback_data for row in markup.inline_keyboard for b in row])


if __name__ == "__main__":
    unittest.main()
