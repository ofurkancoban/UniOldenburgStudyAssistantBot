"""The /status "Weather & Location" button opens the weather view, not the
documents menu."""

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import run_handler, use_temp_db  # noqa: E402
use_temp_db()

from unibot import commute, db, menus  # noqa: E402

UID = 7301
SNAPSHOT = {"emoji": "🌧️", "location_name": "Oldenburg", "description": "light rain", "temp_min": 3.0,
            "temp_max": 7.0, "precip_chance": 80, "is_wet": True}


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class WeatherGroupTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(db.get_user_scope(UID).delete_private)

    def test_the_view_shows_place_forecast_and_location_button(self):
        with mock.patch.object(commute, "available", lambda: False):
            text, markup = menus._status_group_view("weather", UID, SNAPSHOT)
        self.assertIn("Weather &amp; Location", text)
        self.assertIn("Uni Oldenburg (default)", text)
        self.assertIn("light rain", text)
        self.assertNotIn("Immatrikulationsbescheinigung", text)
        callbacks = _callbacks(markup)
        self.assertIn("set_weather_location", callbacks)
        self.assertIn("outfit_menu", callbacks)
        self.assertNotIn("stums_doc|imma", callbacks)
        self.assertNotIn("settings|home", callbacks)

    def test_without_a_forecast_it_says_so(self):
        with mock.patch.object(commute, "available", lambda: False):
            text, _ = menus._status_group_view("weather", UID, None)
        self.assertIn("not available right now", text)

    def test_with_vbn_it_offers_the_home_address(self):
        with mock.patch.object(commute, "available", lambda: True):
            text, markup = menus._status_group_view("weather", UID, None)
            self.assertIn("Home: <i>not set", text)
            self.assertIn("settings|home", _callbacks(markup))
            commute.save_home_place(UID, {"label": "Hauptbahnhof Süd, Oldenburg", "lat": 53.14, "lon": 8.22})
            text, markup = menus._status_group_view("weather", UID, None)
        self.assertIn("Hauptbahnhof Süd, Oldenburg", text)
        self.assertIn("settings|homeoff", _callbacks(markup))

    def test_the_button_fetches_the_forecast(self):
        query = mock.MagicMock()
        query.data = "status_group|weather"
        query.from_user.id = UID
        query.answer = mock.AsyncMock()
        query.message.reply_text = mock.AsyncMock()
        update = mock.MagicMock(callback_query=query)
        with mock.patch.object(menus, "is_user_allowed", lambda uid: True), \
                mock.patch.object(menus, "get_weather_snapshot", mock.AsyncMock(return_value=SNAPSHOT)), \
                mock.patch.object(commute, "available", lambda: False):
            run_handler(menus.handle_status_group, update, None)
        text = query.message.reply_text.call_args.args[0]
        self.assertIn("Weather &amp; Location", text)
        self.assertIn("light rain", text)


if __name__ == "__main__":
    unittest.main()
