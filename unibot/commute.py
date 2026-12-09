"""Leave-home alert for the day's first class.

A student may save a home address or the name of their nearest bus stop.
It is turned into coordinates once (OpenStreetMap Nominatim) and kept in
their encrypted record. On a day with an in-person class, VBN's journey
planner (OpenTripPlanner) finds the latest connection that still gets them
there on time, and the bot says when to leave, LEAVE_ALERT_MINUTES ahead.

VBN serves its API over plain HTTP only, so the home position it receives
is rounded to about 100 m.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timedelta
from typing import Optional

import aiohttp

from studip_utils import TZ_BERLIN
from unibot.config import VBN_API_KEY, VBN_OTP_URL
from unibot.preferences import campus_anchor
from unibot.storage import personal_record, save_personal_record, shared_http
from unibot.study_day import CAMPUS_INFO, HAARENTOR, WECHLOY, campus_of

HOME_RECORD = "home_place"  # {"label", "lat", "lon"}
LEAVE_PLAN_RECORD = "leave_plan"  # today's first class, its connection and whether the alert went out

# Near the bus stops of each campus.
CAMPUS_COORDS = {HAARENTOR: (53.1472, 8.1810), WECHLOY: (53.1525, 8.1665)}

LEAVE_ALERT_MINUTES = 20  # the alert comes this long before the student must leave
ARRIVE_BUFFER_MINUTES = 5  # be on campus this long before the class starts
PLAN_LOOKAHEAD = timedelta(hours=3)  # look up the connection this long before the class
PLAN_RETRY = timedelta(minutes=15)  # after a failed look-up
REFRESH_BEFORE_ALERT = timedelta(minutes=5)  # a connection older than this is looked up again before the alert
LATE_GRACE = timedelta(minutes=3)  # no alert once the leave time is further behind than this
COORD_DECIMALS = 3  # about 100 m: what VBN gets of the home position

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = "UniOldenburgStudentAssistant/1.0 (Telegram bot)"
# VBN's area (Bremen, Oldenburg and the region around): addresses outside it can't be routed.
VBN_VIEWBOX = "7.0,53.95,9.7,52.35"
_NOMINATIM_GAP_SECONDS = 1.1  # Nominatim's usage policy: at most one request a second
_nominatim_lock = asyncio.Lock()
_nominatim_last = 0.0

ONLINE_WORDS = ("online", "virtual", "zoom", "teams", "webex", "bigbluebutton", "bbb", "stream")

TRANSIT_ICONS = {"BUS": "🚌", "TRAM": "🚋", "RAIL": "🚆", "SUBWAY": "🚇", "FERRY": "⛴️"}


def available() -> bool:
    return bool(VBN_API_KEY and VBN_OTP_URL)


# ── home ──────────────────────────────────────────────────────────────────────

def home_place(user_id: int) -> Optional[dict]:
    place = personal_record(user_id, HOME_RECORD)
    if isinstance(place, dict) and isinstance(place.get("lat"), (int, float)) and isinstance(place.get("lon"), (int, float)):
        return place
    return None


def save_home_place(user_id: int, place: dict) -> None:
    save_personal_record(user_id, HOME_RECORD, {"label": place["label"], "lat": place["lat"], "lon": place["lon"]})
    save_personal_record(user_id, LEAVE_PLAN_RECORD, None)  # today's connection came from the old place


def clear_home_place(user_id: int) -> None:
    save_personal_record(user_id, HOME_RECORD, None)
    save_personal_record(user_id, LEAVE_PLAN_RECORD, None)


def _short_label(result: dict) -> str:
    """'Hauptbahnhof Süd, Bahnhofsplatz 12, Oldenburg': the place's name, street with
    house number and town from Nominatim's address details (its display name
    puts the house number apart and leaves out the town)."""
    raw = result.get("address")
    address: dict = raw if isinstance(raw, dict) else {}
    street = " ".join(p for p in (address.get("road") or address.get("pedestrian") or "",
                                  address.get("house_number") or "") if p)
    town = next((address[k] for k in ("city", "town", "village", "municipality") if address.get(k)), "")
    parts = []
    for part in (result.get("name") or "", street, town):
        if part and part not in parts:
            parts.append(part)
    if not parts:
        parts = [p.strip() for p in (result.get("display_name") or "").split(",") if p.strip()][:3]
    return ", ".join(parts)[:120] or "your place"


async def geocode_place(text: str) -> Optional[dict]:
    """A street address or a stop name in VBN's area as {"label", "lat", "lon"}, or None."""
    global _nominatim_last
    query = " ".join((text or "").split())[:150]
    if len(query) < 3:
        return None
    params = {"q": query, "format": "jsonv2", "limit": "1", "countrycodes": "de",
              "viewbox": VBN_VIEWBOX, "bounded": "1", "addressdetails": "1"}
    try:
        async with _nominatim_lock:
            wait = _NOMINATIM_GAP_SECONDS - (time.monotonic() - _nominatim_last)
            if wait > 0:
                await asyncio.sleep(wait)
            _nominatim_last = time.monotonic()
            async with shared_http() as session:
                async with session.get(NOMINATIM_URL, params=params,
                                       headers={"User-Agent": NOMINATIM_USER_AGENT, "Accept-Language": "en"},
                                       timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        logging.warning("Place lookup failed with HTTP %s", resp.status)
                        return None
                    results = await resp.json(content_type=None)
    except Exception as e:
        logging.warning("Place lookup failed: %s: %s", type(e).__name__, e)
        return None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None
    try:
        best = results[0]
        return {"label": _short_label(best), "lat": float(best["lat"]), "lon": float(best["lon"])}
    except (KeyError, TypeError, ValueError):
        return None


# ── the day's first class ─────────────────────────────────────────────────────

def _is_online(location: Optional[str]) -> bool:
    lowered = (location or "").lower()
    return any(word in lowered for word in ONLINE_WORDS)


def first_class(events: list, now: datetime, user_id: int) -> Optional[dict]:
    """Today's first held class, if the student goes to campus for it:
    {"event", "start", "campus"}. The room says the campus; the campus picked
    in /settings counts only when the room doesn't. None when the first class
    is online or its campus is unknown (no trip to plan)."""
    today = [e for e in events if e.get("start_dt") and e["start_dt"].date() == now.date()
             and not e.get("is_cancelled") and e.get("title") and e["title"] != "Untitled"]
    if not today:
        return None
    event = min(today, key=lambda e: e["start_dt"])
    location = event.get("location")
    if _is_online(location):
        return None
    campus = campus_of(location) or campus_anchor(user_id)
    if campus not in CAMPUS_COORDS:
        return None
    return {"event": event, "start": event["start_dt"], "campus": campus}


# ── VBN journey planner ───────────────────────────────────────────────────────

def _ms_to_dt(value) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, TZ_BERLIN)


def _parse_itinerary(itinerary: dict) -> Optional[dict]:
    legs = []
    for leg in itinerary.get("legs") or []:
        mode = str(leg.get("mode") or "")
        legs.append({
            "mode": mode,
            "line": str(leg.get("routeShortName") or leg.get("route") or "")[:20],
            "headsign": str(leg.get("headsign") or "")[:60],
            "from": str((leg.get("from") or {}).get("name") or "")[:60],
            "to": str((leg.get("to") or {}).get("name") or "")[:60],
            "start": _ms_to_dt(leg["startTime"]).isoformat(),
            "end": _ms_to_dt(leg["endTime"]).isoformat(),
            "delay_min": round(int(leg.get("departureDelay") or 0) / 60),
            "real_time": bool(leg.get("realTime")),
        })
    if not legs:
        return None
    return {"leave_at": _ms_to_dt(itinerary["startTime"]).isoformat(),
            "arrive_at": _ms_to_dt(itinerary["endTime"]).isoformat(), "legs": legs}


async def plan_trip(home: dict, campus: str, arrive_by: datetime) -> Optional[dict]:
    """The connection that leaves home latest and still arrives by `arrive_by`, or None."""
    if not available():
        return None
    lat, lon = round(home["lat"], COORD_DECIMALS), round(home["lon"], COORD_DECIMALS)
    to_lat, to_lon = CAMPUS_COORDS[campus]
    local = arrive_by.astimezone(TZ_BERLIN)
    params = {"fromPlace": f"{lat},{lon}", "toPlace": f"{to_lat},{to_lon}",
              "date": local.strftime("%m-%d-%Y"), "time": local.strftime("%H:%M"),
              "arriveBy": "true", "mode": "WALK,TRANSIT", "maxWalkDistance": "1500", "numItineraries": "3"}
    try:
        async with shared_http() as session:
            async with session.get(VBN_OTP_URL, params=params, headers={"Authorization": VBN_API_KEY},
                                   timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    logging.warning("VBN journey planner answered HTTP %s", resp.status)
                    return None
                data = await resp.json(content_type=None)
    except Exception as e:
        logging.warning("VBN journey planner failed: %s: %s", type(e).__name__, e)
        return None
    itineraries = ((data or {}).get("plan") or {}).get("itineraries") or []
    parsed = []
    for itinerary in itineraries:
        try:
            trip = _parse_itinerary(itinerary)
        except (KeyError, TypeError, ValueError):
            trip = None
        if trip and datetime.fromisoformat(trip["arrive_at"]) <= arrive_by + timedelta(minutes=1):
            parsed.append(trip)
    if not parsed:
        return None
    return max(parsed, key=lambda t: t["leave_at"])


# ── the alert ─────────────────────────────────────────────────────────────────

def _hm(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%H:%M")


def alert_text(cls: dict, trip: dict, now: datetime) -> str:
    event = cls["event"]
    leave_at = datetime.fromisoformat(trip["leave_at"])
    minutes = max(0, round((leave_at - now).total_seconds() / 60))
    when = f"in {minutes} min" if minutes else "now"
    lines = [
        "🚶 <b>TIME TO GET READY</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"📘 <b>{html.escape(event['title'])}</b>",
        f"🕒 Class at {cls['start']:%H:%M} · 📍 {html.escape(str(event.get('location') or ''))} "
        f"({CAMPUS_INFO[cls['campus']]['name']})",
        f"🏠 Leave home at <b>{_hm(trip['leave_at'])}</b> ({when})",
    ]
    for leg in trip["legs"]:
        if leg["mode"] in ("WALK", "BICYCLE"):
            continue
        icon = TRANSIT_ICONS.get(leg["mode"], "🚌")
        name = f"{icon} {html.escape(leg['line'])}".rstrip()
        towards = f" towards {html.escape(leg['headsign'])}" if leg["headsign"] else ""
        delay = ""
        if leg["real_time"]:
            delay = f" (+{leg['delay_min']} min late)" if leg["delay_min"] > 0 else " (on time)"
        lines.append(f"{name}{towards}: {html.escape(leg['from'])} {_hm(leg['start'])}{delay} "
                     f"→ {html.escape(leg['to'])} {_hm(leg['end'])}")
    if all(leg["mode"] == "WALK" for leg in trip["legs"]):
        lines.append("🚶 Walking is quickest from your place.")
    lines.append(f"🏁 On campus about {_hm(trip['arrive_at'])}")
    lines.append("━━━━━━━━━━━━━━━━━━")
    lines.append("<i>Connection from VBN (CC BY-SA 4.0).</i>")
    return "\n".join(lines)


async def check_leave_alert(bot, user_id: int, events: list, now: datetime, still_allowed) -> None:
    """Called on every calendar reminder pass (about every 30 s): look up
    the connection for today's first class, and send the alert when it is
    LEAVE_ALERT_MINUTES before leaving. `still_allowed()` rechecks access
    after every network call."""
    if not available():
        return
    home = home_place(user_id)
    if not home:
        return
    cls = first_class(events, now, user_id)
    if not cls or now >= cls["start"] or cls["start"] - now > PLAN_LOOKAHEAD:
        return
    key = f"{cls['start'].isoformat()}|{cls['campus']}"
    record = personal_record(user_id, LEAVE_PLAN_RECORD)
    record = dict(record) if isinstance(record, dict) and record.get("key") == key else {"key": key}
    if record.get("sent"):
        return
    arrive_by = cls["start"] - timedelta(minutes=ARRIVE_BUFFER_MINUTES)

    async def look_up() -> bool:
        record["tried_at"] = now.isoformat()
        trip = await plan_trip(home, cls["campus"], arrive_by)
        if not still_allowed():
            return False
        if trip:
            record["trip"], record["fetched_at"] = trip, now.isoformat()
        save_personal_record(user_id, LEAVE_PLAN_RECORD, record)
        return True

    trip = record.get("trip")
    if not trip:
        tried = record.get("tried_at")
        if tried and now - datetime.fromisoformat(tried) < PLAN_RETRY:
            return
        if not await look_up():
            return
        trip = record.get("trip")
        if not trip:
            return
    leave_at = datetime.fromisoformat(trip["leave_at"])
    if now < leave_at - timedelta(minutes=LEAVE_ALERT_MINUTES):
        return
    if now - datetime.fromisoformat(record["fetched_at"]) > REFRESH_BEFORE_ALERT:
        # live delays: look again right before telling them (the older connection stays if this fails)
        if not await look_up():
            return
        trip = record["trip"]
        leave_at = datetime.fromisoformat(trip["leave_at"])
        if now < leave_at - timedelta(minutes=LEAVE_ALERT_MINUTES):
            return
    if now - leave_at > LATE_GRACE:
        record["sent"] = True  # set too late today: no alert for a bus already gone
        save_personal_record(user_id, LEAVE_PLAN_RECORD, record)
        return
    if not still_allowed():
        return
    await bot.send_message(chat_id=user_id, text=alert_text(cls, trip, now), parse_mode="HTML")
    logging.info("🚶 Sent leave-home alert to %s", user_id)
    record["sent"] = True
    if still_allowed():
        save_personal_record(user_id, LEAVE_PLAN_RECORD, record)
