"""Leave-home alert: a home address or stop is found on OpenStreetMap and
kept encrypted, VBN's journey planner gets only a rounded position, and the
alert comes once, LEAVE_ALERT_MINUTES before leaving for the day's first
class on campus."""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["BOT_LOG_FILE"] = os.path.join(tempfile.gettempdir(), "studip_bot_tests.log")
from tests.testenv import activate_student, run_handler, use_temp_db  # noqa: E402
use_temp_db()

from studip_utils import TZ_BERLIN  # noqa: E402
from unibot import commute, menus, preferences, settings_menu  # noqa: E402

UID = 9811
HOME = {"label": "Lindenstraße, Bürgerfelde, Oldenburg", "lat": 53.156789, "lon": 8.201234}


class FakeResponse:
    def __init__(self, status, payload):
        self.status, self.payload = status, payload

    async def json(self, content_type=None):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, status=200, payload=None):
        self.status, self.payload, self.calls = status, payload, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers})
        return FakeResponse(self.status, self.payload)


def _http(session):
    @asynccontextmanager
    async def shared_http():
        yield session
    return mock.patch.object(commute, "shared_http", shared_http)


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _at(hh, mm):
    return datetime(2026, 12, 9, hh, mm, tzinfo=TZ_BERLIN)


def _itinerary(leave, bus_dep, bus_arr, arrive, line="306", delay=0, real_time=False):
    return {"startTime": _ms(leave), "endTime": _ms(arrive), "legs": [
        {"mode": "WALK", "startTime": _ms(leave), "endTime": _ms(bus_dep), "from": {"name": "Origin"}, "to": {"name": "Lappan"}},
        {"mode": "BUS", "routeShortName": line, "headsign": "Universität", "startTime": _ms(bus_dep), "endTime": _ms(bus_arr),
         "from": {"name": "Lappan"}, "to": {"name": "Universität"}, "departureDelay": delay * 60, "realTime": real_time},
        {"mode": "WALK", "startTime": _ms(bus_arr), "endTime": _ms(arrive), "from": {"name": "Universität"}, "to": {"name": "Destination"}},
    ]}


def _event(hh, mm, location="A05 1-161", title="Applied Economics", **extra):
    return {"title": title, "start_dt": _at(hh, mm), "location": location, **extra}


class GeocodeTests(unittest.TestCase):
    def test_a_place_in_the_vbn_area_is_found(self):
        session = FakeSession(payload=[{"lat": "53.1408", "lon": "8.2141",
                                        "display_name": "Lappan, Innenstadt, Oldenburg, Niedersachsen, 26122, Deutschland"}])
        with _http(session), mock.patch.object(commute, "_NOMINATIM_GAP_SECONDS", 0):
            place = asyncio.run(commute.geocode_place("Lappan"))
        self.assertEqual(place, {"label": "Lappan, Innenstadt, Oldenburg", "lat": 53.1408, "lon": 8.2141})
        params = session.calls[0]["params"]
        self.assertEqual((params["bounded"], params["viewbox"]), ("1", commute.VBN_VIEWBOX))
        self.assertNotIn("@", session.calls[0]["headers"]["User-Agent"])  # no personal contact sent

    def test_the_label_names_the_place_street_and_town(self):
        result = {"name": "Hauptbahnhof Süd", "display_name": "Hauptbahnhof Süd, 12, Bahnhofsplatz, ...",
                  "address": {"road": "Bahnhofsplatz", "house_number": "12", "city": "Oldenburg"}}
        self.assertEqual(commute._short_label(result), "Hauptbahnhof Süd, Bahnhofsplatz 12, Oldenburg")
        self.assertEqual(commute._short_label({"name": "", "address": {"road": "Hauptstraße", "village": "Edewecht"}}),
                         "Hauptstraße, Edewecht")

    def test_nothing_found_or_failure_is_none(self):
        for session in (FakeSession(payload=[]), FakeSession(status=500)):
            with _http(session), mock.patch.object(commute, "_NOMINATIM_GAP_SECONDS", 0):
                self.assertIsNone(asyncio.run(commute.geocode_place("Nowhere street")))
        self.assertIsNone(asyncio.run(commute.geocode_place("ab")))


class PlanTripTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("VBN_API_KEY", "k-123"), ("VBN_OTP_URL", "http://vbn.test/plan")):
            patcher = mock.patch.object(commute, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_vbn_gets_a_rounded_position_and_the_key(self):
        late = _itinerary(_at(9, 20), _at(9, 25), _at(9, 45), _at(9, 50))
        early = _itinerary(_at(9, 0), _at(9, 5), _at(9, 25), _at(9, 30), line="310")
        too_late = _itinerary(_at(9, 30), _at(9, 35), _at(9, 55), _at(10, 0))
        session = FakeSession(payload={"plan": {"itineraries": [early, late, too_late]}})
        with _http(session):
            trip = asyncio.run(commute.plan_trip(HOME, commute.HAARENTOR, _at(9, 55)))
        call = session.calls[0]
        self.assertEqual(call["headers"], {"Authorization": "k-123"})
        self.assertEqual(call["params"]["fromPlace"], "53.157,8.201")
        self.assertEqual(call["params"]["toPlace"], "53.1472,8.181")
        self.assertEqual((call["params"]["date"], call["params"]["time"], call["params"]["arriveBy"]),
                         ("12-09-2026", "09:55", "true"))
        self.assertEqual(trip["leave_at"], _at(9, 20).isoformat())  # the latest one still in time
        self.assertEqual(trip["legs"][1]["line"], "306")

    def test_no_key_no_request(self):
        with mock.patch.object(commute, "VBN_API_KEY", ""):
            self.assertIsNone(asyncio.run(commute.plan_trip(HOME, commute.HAARENTOR, _at(9, 55))))

    def test_errors_are_none(self):
        for session in (FakeSession(status=401), FakeSession(payload={"error": {"msg": "no path"}})):
            with _http(session):
                self.assertIsNone(asyncio.run(commute.plan_trip(HOME, commute.WECHLOY, _at(9, 55))))


class FirstClassTests(unittest.TestCase):
    def setUp(self):
        activate_student(UID)
        preferences.set_pref(UID, "campus_anchor", "both")

    def test_the_room_says_the_campus(self):
        cls = commute.first_class([_event(12, 0, "W04 1-162"), _event(10, 0, "A05 1-161")], _at(7, 0), UID)
        self.assertEqual((cls["start"], cls["campus"]), (_at(10, 0), commute.HAARENTOR))
        cls = commute.first_class([_event(8, 15, "W02 1-148")], _at(7, 0), UID)
        self.assertEqual(cls["campus"], commute.WECHLOY)

    def test_cancelled_online_and_unknown_rooms(self):
        self.assertEqual(commute.first_class([_event(8, 0, is_cancelled=True), _event(12, 0, "W01 0-008")],
                                             _at(7, 0), UID)["start"], _at(12, 0))
        self.assertIsNone(commute.first_class([_event(8, 0, "Online (Zoom)")], _at(7, 0), UID))
        self.assertIsNone(commute.first_class([_event(8, 0, "")], _at(7, 0), UID))
        preferences.set_pref(UID, "campus_anchor", "wechloy")
        self.assertEqual(commute.first_class([_event(8, 0, "")], _at(7, 0), UID)["campus"], commute.WECHLOY)
        self.assertIsNone(commute.first_class([], _at(7, 0), UID))


class LeaveAlertTests(unittest.TestCase):
    def setUp(self):
        activate_student(UID)
        commute.save_home_place(UID, HOME)
        patcher = mock.patch.object(commute, "VBN_API_KEY", "k")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trip = {"leave_at": _at(9, 20).isoformat(), "arrive_at": _at(9, 50).isoformat(), "legs": [
            {"mode": "BUS", "line": "306", "headsign": "Universität", "from": "Lappan", "to": "Universität",
             "start": _at(9, 25).isoformat(), "end": _at(9, 45).isoformat(), "delay_min": 2, "real_time": True}]}
        self.plan = mock.AsyncMock(return_value=self.trip)
        patcher = mock.patch.object(commute, "plan_trip", self.plan)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = mock.MagicMock(send_message=mock.AsyncMock())
        self.events = [_event(10, 0)]

    def _pass(self, hh, mm, allowed=True):
        asyncio.run(commute.check_leave_alert(self.bot, UID, self.events, _at(hh, mm), lambda: allowed))

    def test_looked_up_ahead_then_one_alert_twenty_minutes_before_leaving(self):
        self._pass(6, 30)  # more than 3 h before the class
        self.plan.assert_not_awaited()
        self._pass(7, 30)
        self.plan.assert_awaited_once()
        self.assertEqual(self.plan.await_args.args[2], _at(9, 55))  # on campus 5 min early
        self._pass(8, 50)  # leave at 09:20, alert from 09:00
        self.bot.send_message.assert_not_awaited()
        self._pass(9, 1)
        self.assertEqual(self.plan.await_count, 2)  # looked up again for live delays
        text = self.bot.send_message.await_args.kwargs["text"]
        for part in ("Leave home at <b>09:20</b> (in 19 min)", "🚌 306 towards Universität: Lappan 09:25 (+2 min late)",
                     "Class at 10:00", "Campus Haarentor", "On campus about 09:50"):
            self.assertIn(part, text)
        self._pass(9, 2)
        self.bot.send_message.assert_awaited_once()

    def test_a_failed_lookup_waits_before_trying_again(self):
        self.plan.return_value = None
        self._pass(7, 30)
        self._pass(7, 40)
        self.plan.assert_awaited_once()
        self._pass(7, 46)
        self.assertEqual(self.plan.await_count, 2)

    def test_no_alert_for_a_bus_already_gone(self):
        self._pass(9, 30)
        self.bot.send_message.assert_not_awaited()

    def test_nothing_without_home_key_or_access(self):
        self._pass(9, 1, allowed=False)
        self.bot.send_message.assert_not_awaited()
        commute.clear_home_place(UID)
        self._pass(9, 1)
        with mock.patch.object(commute, "VBN_API_KEY", ""):
            commute.save_home_place(UID, HOME)
            self._pass(9, 1)
        self.bot.send_message.assert_not_awaited()

    def test_a_new_home_drops_todays_connection(self):
        self._pass(7, 30)
        commute.save_home_place(UID, {**HOME, "lat": 53.1})
        self._pass(7, 31)
        self.assertEqual(self.plan.await_count, 2)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        activate_student(UID)
        commute.clear_home_place(UID)

    def test_hidden_without_a_vbn_key(self):
        with mock.patch.object(commute, "VBN_API_KEY", ""):
            text, markup = settings_menu.life_view(UID)
        self.assertNotIn("Leave-home", text)
        self.assertNotIn("settings|home", [b.callback_data for row in markup.inline_keyboard for b in row])

    def test_set_and_remove_home(self):
        with mock.patch.object(commute, "VBN_API_KEY", "k"):
            text, markup = settings_menu.life_view(UID)
            self.assertIn("off (no home set)", text)
            query = mock.MagicMock(data="settings|home", from_user=types.SimpleNamespace(id=UID))
            query.answer = mock.AsyncMock()
            query.message.reply_text = mock.AsyncMock()
            context = types.SimpleNamespace(user_data={})
            run_handler(settings_menu.handle_settings,
                        types.SimpleNamespace(callback_query=query, effective_user=query.from_user), context)
            self.assertEqual(context.user_data["pending_step"], "home_place")

            message = mock.MagicMock(text="Lappan")
            message.reply_text = mock.AsyncMock()
            update = types.SimpleNamespace(message=message, effective_message=message,
                                           effective_user=types.SimpleNamespace(id=UID))
            with mock.patch.object(commute, "geocode_place", mock.AsyncMock(return_value=HOME)):
                run_handler(menus.handle_pending_step, update, context)
            self.assertNotIn("pending_step", context.user_data)
            self.assertEqual(commute.home_place(UID)["label"], HOME["label"])
            reply = message.reply_text.call_args
            self.assertNotIn("Daily life", reply.args[0])
            self.assertIn("Weather & Location", reply.args[0])
            buttons = [b.callback_data for row in reply.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertEqual(buttons, ["settings|home", "settings|homeoff"])
            text, _markup = settings_menu.life_view(UID)
            self.assertIn(HOME["label"], text)

            self.assertEqual(settings_menu.apply_action(UID, ["settings", "homeoff"]), "life")
            self.assertIsNone(commute.home_place(UID))

    def test_the_privacy_page_says_where_the_home_goes(self):
        from unibot import privacy
        self.assertNotIn("leave-home", privacy.privacy_view(UID)[0])
        commute.save_home_place(UID, HOME)
        self.assertIn("rounded to about 100 m", privacy.privacy_view(UID)[0])

    def test_an_unknown_place_keeps_asking(self):
        context = types.SimpleNamespace(user_data={"pending_step": "home_place"})
        message = mock.MagicMock(text="qwertzuiop")
        message.reply_text = mock.AsyncMock()
        update = types.SimpleNamespace(message=message, effective_message=message,
                                       effective_user=types.SimpleNamespace(id=UID))
        with mock.patch.object(commute, "geocode_place", mock.AsyncMock(return_value=None)):
            run_handler(menus.handle_pending_step, update, context)
        self.assertEqual(context.user_data["pending_step"], "home_place")
        self.assertIsNone(commute.home_place(UID))


if __name__ == "__main__":
    unittest.main()
