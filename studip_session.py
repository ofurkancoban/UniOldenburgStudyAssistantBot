import asyncio
import base64
import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import math
import os
import random
import struct
import time
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from typing import Callable, Optional
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp
from yarl import URL

import studip_oauth
from studip_http import (
    DEFAULT_TIMEOUT,
    THROTTLE,
    UNI_HOSTS,
    UniResponse,
    make_uni_connector,
    parse_retry_after,
    rewrite_headers,
    to_timeout,
    uni_proxy_url,
    user_agent,
)
from studip_sso import SsoFlowMixin, _describe_page  # noqa: F401 - _describe_page re-exported
from studip_utils import redact_url, route_proxy_url, unroute_proxy_url

# Called with (user_id, ok) when a student's session is confirmed signed in
# (ok=True) or a silent renewal failed (ok=False); the bot uses it for the
# user lifecycle (active / needs_reauth). Listeners must not raise.
LOGIN_STATE_LISTENERS: list = []
# Whether a session may renew its login silently (set by the app: not for a
# student who has to sign in again, or who stopped the bot). Without the
# password the renewal cannot succeed, so it would only knock on the
# university login every few minutes. None allows every session.
RENEWAL_GATE: Optional[Callable[[int], bool]] = None


def _read_json_file(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _report_login_state(user_id, ok: bool) -> None:
    if not user_id:
        return
    for listener in list(LOGIN_STATE_LISTENERS):
        try:
            listener(user_id, ok)
        except Exception:
            logging.debug("Login state listener failed", exc_info=True)

_REDIRECT_CODES = {301, 302, 303, 307, 308}
_cookie_auth_only = contextvars.ContextVar("studip_cookie_auth_only", default=False)


@contextlib.contextmanager
def cookie_auth_only():
    """Use the logged-in cookie session without attaching an OAuth bearer token.

    A JSON:API request can fall back to cookies when the OAuth server has
    issued a token the API still rejects. The override is task-local so it
    cannot affect another user's concurrent request.
    """
    token = _cookie_auth_only.set(True)
    try:
        yield
    finally:
        _cookie_auth_only.reset(token)


def _secure_university_url(url: str) -> str:
    """Keep requests to university hosts on HTTPS, including every redirect."""
    parsed = URL(url)
    if parsed.scheme == "http" and (parsed.host or "").lower() in UNI_HOSTS:
        if parsed.port == 80:
            parsed = parsed.with_port(None)
        return str(parsed.with_scheme("https"))
    return str(parsed)


def _url_origin(url: str) -> tuple[str, Optional[str], Optional[int]]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


class SessionCheckUnavailable(RuntimeError):
    """Stud.IP could not be checked, so authentication state is unknown."""




# Hosts the deployed worker refused (an older worker.js without that host in
# its allow-list, or a wrong secret): sent directly until the time stored here.
_WORKER_REFUSED: dict[str, float] = {}
WORKER_REFUSAL_RETRY_SECONDS = 3600


async def _worker_refusal(resp) -> str:
    """Why the worker itself (not the university) refused a request, or ""."""
    if resp.status not in (401, 403):
        return ""
    if resp.headers.get("X-Proxy-Upstream"):
        return ""  # this is the university's auth/permission response
    if resp.headers.get("X-Proxy-Error"):
        return resp.headers["X-Proxy-Error"]
    if "text/plain" not in resp.headers.get("Content-Type", "text/plain"):
        return ""
    try:
        body = (await resp.text())[:120]
    except Exception:
        logging.debug("Worker error body unreadable", exc_info=True)
        return ""
    if body.startswith("Forbidden: host") or body.strip() == "Unauthorized":
        return body.strip()
    return ""


# Backup path: while the worker itself is down (unreachable, timing out, or
# answering with a Cloudflare platform error such as the daily request limit),
# requests go directly to the university and the worker is retried later.
# The pause doubles with every failure in a row, up to WORKER_DOWN_MAX_SECONDS.
WORKER_DOWN_MIN_SECONDS = 120
WORKER_DOWN_MAX_SECONDS = 1800
_WORKER_HEALTH = {"down_until": 0.0, "failures": 0, "failovers": 0}


def _worker_failure(resp) -> str:
    """Why a worker response is the worker's own failure (not the university's), or ""."""
    error = resp.headers.get("X-Proxy-Error", "")
    if error == "upstream":
        return "the worker could not reach the university"
    if error or resp.headers.get("X-Proxy-Upstream"):
        return ""
    if resp.status == 429 or resp.status >= 500:
        return f"Cloudflare answered HTTP {resp.status}"
    return ""


# Cloudflare's free plan answers 100,000 Worker requests a day (counted in UTC) and then
# stops answering until midnight UTC. Every request that goes through the Worker is
# counted here, so /healthcheck and the daily digest can show how close that is.
WORKER_USAGE_PATH = "worker_usage.json"
WORKER_USAGE_SAVE_EVERY = 50
WORKER_USAGE_WARN_AT = (0.7, 0.9)
_WORKER_USAGE: dict = {"day": "", "count": 0, "saved": 0, "warned": []}


def worker_daily_limit() -> int:
    try:
        return max(1, int(os.getenv("CLOUDFLARE_WORKER_DAILY_LIMIT", "").strip() or 100_000))
    except ValueError:
        return 100_000


def _utc_day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _worker_usage_today() -> dict:
    """The counter for today (UTC); a new day, or the first use after a restart,
    starts from what was saved for today."""
    today = _utc_day()
    if _WORKER_USAGE["day"] != today:
        count = 0
        try:
            from unibot import db
            saved = db.load(WORKER_USAGE_PATH) if db.exists(WORKER_USAGE_PATH) else {}
            if isinstance(saved, dict) and saved.get("day") == today:
                count = int(saved.get("count") or 0)
        except Exception:
            logging.debug("Worker usage record unreadable", exc_info=True)
        _WORKER_USAGE.update(day=today, count=count, saved=count, warned=[])
    return _WORKER_USAGE


def count_worker_request() -> None:
    """One more request went to the Worker (a redirect hop or a retry is one too)."""
    usage = _worker_usage_today()
    usage["count"] += 1
    limit = worker_daily_limit()
    for share in WORKER_USAGE_WARN_AT:
        if usage["count"] >= limit * share and share not in usage["warned"]:
            usage["warned"].append(share)
            logging.warning("Cloudflare Worker: %s of %s free requests used today (UTC); it stops answering at the limit "
                            "until 00:00 UTC", usage["count"], limit)
    if usage["count"] - usage["saved"] >= WORKER_USAGE_SAVE_EVERY:
        try:
            from unibot import db
            db.save(WORKER_USAGE_PATH, {"day": usage["day"], "count": usage["count"]})
            usage["saved"] = usage["count"]
        except Exception:
            logging.debug("Worker usage not saved", exc_info=True)


def worker_status() -> dict:
    """The worker's routing state for /healthcheck."""
    url = _worker_url()
    now = time.time()
    return {
        "configured": bool(url) and not uni_proxy_url(),  # a university proxy replaces the Worker
        "down_for": max(0.0, _WORKER_HEALTH["down_until"] - now),
        "failovers": _WORKER_HEALTH.get("failovers", 0),
        "refused_hosts": sorted(h for h, until in _WORKER_REFUSED.items() if until > now),
        "requests_today": _worker_usage_today()["count"],
        "daily_limit": worker_daily_limit(),
    }


def _worker_available() -> bool:
    return time.time() >= _WORKER_HEALTH["down_until"]


def _mark_worker_down(logger, reason: str) -> None:
    failures = _WORKER_HEALTH["failures"] + 1
    pause = min(WORKER_DOWN_MAX_SECONDS, WORKER_DOWN_MIN_SECONDS * 2 ** (failures - 1))
    _WORKER_HEALTH.update(failures=failures, down_until=time.time() + pause,
                          failovers=_WORKER_HEALTH.get("failovers", 0) + 1)
    logger.warning("Cloudflare Worker unavailable (%s); sending requests directly for %s min.",
                   reason, max(1, pause // 60))


def _mark_worker_up(logger) -> None:
    if _WORKER_HEALTH["failures"]:
        logger.info("Cloudflare Worker reachable again; routing requests through it.")
    _WORKER_HEALTH.update(failures=0, down_until=0.0)  # "failovers" keeps counting


def _worker_url() -> str:
    return os.getenv("CLOUDFLARE_WORKER_URL", "").strip().rstrip("/")

# Wait this long after the 1st, 2nd, 3rd, 4th+ failed password/TOTP login in a
# row before the next automatic attempt. Without it every button tap and
# watcher cycle re-sent the password, which can get the account locked by
# NetIQ after a password change.
LOGIN_BACKOFF_SECONDS = (60, 300, 900, 3600)
# A positive HTML login check is trusted for this long, so handlers don't
# download a whole Stud.IP page before doing any actual work.
LOGIN_CHECK_CACHE_SECONDS = 60

# StuMS (HISinOne) flags accounts that poll it too often, so keep_alive touches
# it far less aggressively than the NetIQ IDP: at most once per this interval,
# and never when a real StuMS scan refreshed the session within the same window.
# The IDP is kept warm every cycle regardless, which makes the on-demand SSO
# handoff cheap, so letting the StuMS cookie lapse between touches costs little.
STUMS_KEEPALIVE_SECONDS = 30 * 60


@dataclass
class StumsState:
    """One account's StuMS sign-in, kept on its StudIPSession.

    verified_at   when StuMS last confirmed this session as signed in (0: never)
    referer       a StuMS page to send as Referer (the JSF app needs one)
    blocked_until background StuMS checks pause until then after a refused
                  login; an interactive sign-in clears it
    failing_since when automatic sign-in started failing (0: it works)
    needs_signin  when the university login itself asked for the password:
                  the SSO session is over (it lasts about 30 days), so no
                  automatic retry can help until the student signs in again
    """
    verified_at: float = 0.0
    referer: Optional[str] = None
    blocked_until: float = 0.0
    failing_since: float = 0.0
    needs_signin: float = 0.0
    _lock: Optional[asyncio.Lock] = field(default=None, repr=False)
    _lock_loop: object = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {"verified_at": self.verified_at, "referer": self.referer, "blocked_until": self.blocked_until,
                "failing_since": self.failing_since, "needs_signin": self.needs_signin}

    @classmethod
    def from_dict(cls, data: dict) -> "StumsState":
        if not isinstance(data, dict):
            return cls()

        def timestamp(key: str) -> float:
            value = data.get(key, 0.0)
            if isinstance(value, bool):
                return 0.0
            try:
                parsed = float(value or 0.0)
            except (TypeError, ValueError, OverflowError):
                return 0.0
            return parsed if math.isfinite(parsed) and parsed >= 0 else 0.0

        referer = data.get("referer")
        if not isinstance(referer, str) or not referer.startswith("https://stums.uni-oldenburg.de/"):
            referer = None
        return cls(verified_at=timestamp("verified_at"), referer=referer,
                   blocked_until=timestamp("blocked_until"), failing_since=timestamp("failing_since"),
                   needs_signin=timestamp("needs_signin"))

    def lock(self) -> asyncio.Lock:
        """One StuMS sign-in at a time for this account (bound to the running loop)."""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock


_KNOWN_COOKIE_ATTRIBUTES = {"expires", "path", "comment", "domain", "max-age", "secure", "httponly", "version",
                            "samesite"}


def _strip_unknown_cookie_flags(header: str) -> str:
    """Drop Set-Cookie attributes SimpleCookie does not know (e.g. Partitioned).

    SimpleCookie silently discards the whole cookie when it meets one, which
    would lose a session cookie."""
    parts = header.split(";")
    kept = [parts[0]]
    for part in parts[1:]:
        if part.strip().split("=", 1)[0].strip().lower() in _KNOWN_COOKIE_ATTRIBUTES:
            kept.append(part)
    return ";".join(kept)


class StudIPSession(SsoFlowMixin):
    """
    An async, robust, 100% browser-less session handler for Stud.IP.
    Using aiohttp for high performance and non-blocking operation in bots.
    """
    
    def __init__(self, username, password, totp_secret, cookie_file="studip_cookies.json", totp_code=None, user_id=None):
        self.username = username
        self.password = password
        self.totp_secret = totp_secret
        # A pre-generated 6-digit code (typed by the user in the /login form).
        # Used once, then cleared - the secret-based generator takes over.
        self.totp_code = totp_code
        self.cookie_file = cookie_file
        self.user_id = user_id
        self.session = None
        # Cookie-less twin of `session` for requests sent through the
        # Cloudflare Worker: their cookies are managed by hand (see request()).
        self._proxy_http: Optional[aiohttp.ClientSession] = None
        self._ensure_lock: Optional[asyncio.Lock] = None
        self._ensure_lock_loop = None
        self.headers = {
            'User-Agent': user_agent(),
            'Accept-Encoding': 'gzip, deflate',
        }
        self.logger = logging.getLogger("StudIPSession")
        self._lock = asyncio.Lock()
        self.last_interactive_activity = 0.0
        self.explicitly_logged_out = False
        self.login_failures = 0
        self.login_blocked_until = 0.0
        self._logged_in_until = 0.0
        # This account's StuMS sign-in (verification, Referer, background pause)
        self.stums = StumsState()
        # the Stud.IP session cookie seen at the last login, to spot a new login
        self.last_seen_studip_cookie: Optional[str] = None

    def reset_login_backoff(self) -> None:
        """Forget earlier failed logins (after a successful interactive login)."""
        self.login_failures = 0
        self.login_blocked_until = 0.0
        self.stums.blocked_until = 0.0
        self.stums.failing_since = 0.0
        self.stums.needs_signin = 0.0

    def invalidate_login_cache(self) -> None:
        self._logged_in_until = 0.0

    def _record_login_failure(self) -> None:
        self.login_failures += 1
        delay = LOGIN_BACKOFF_SECONDS[min(self.login_failures, len(LOGIN_BACKOFF_SECONDS)) - 1]
        self.login_blocked_until = time.time() + delay
        self.logger.warning(
            "Automatic login failed %sx in a row - next attempt in %s min", self.login_failures, delay // 60
        )

    async def __aenter__(self):
        await self.ensure_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    @property
    def _client(self) -> aiohttp.ClientSession:
        """The open aiohttp session; callers run after ensure_session()."""
        if self.session is None:
            raise RuntimeError("HTTP session is not open (call ensure_session first)")
        return self.session

    async def ensure_session(self):
        loop = asyncio.get_running_loop()
        if self._ensure_lock is None or self._ensure_lock_loop is not loop:
            self._ensure_lock = asyncio.Lock()
            self._ensure_lock_loop = loop
        async with self._ensure_lock:
            # Requests can arrive together on the first use, or just after a
            # session was closed. Recheck under the lock so only one pair of
            # aiohttp sessions is created and cookie restoration runs once.
            if self.session is None or self.session.closed:
                self.session = aiohttp.ClientSession(
                    headers=self.headers,
                    cookie_jar=aiohttp.CookieJar(unsafe=True),
                    connector=make_uni_connector(limit=20, limit_per_host=6),
                    timeout=DEFAULT_TIMEOUT,
                )
                await self.load_cookies()
            if self._proxy_http is None or self._proxy_http.closed:
                self._proxy_http = aiohttp.ClientSession(
                    headers=self.headers,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    connector=aiohttp.TCPConnector(limit=20, limit_per_host=8, ttl_dns_cache=300),
                    timeout=DEFAULT_TIMEOUT,
                )

    def _get_totp_token(self):
        if self.totp_code:
            code, self.totp_code = self.totp_code, None  # one-shot
            return code
        if not self.totp_secret:
            return ""
        try:
            secret = self.totp_secret.replace(' ', '').upper()
            key = base64.b32decode(secret)
            msg = struct.pack(">Q", int(time.time()) // 30)
            h = hmac.new(key, msg, hashlib.sha1).digest()
            o = h[19] & 15
            h = (struct.unpack(">I", h[o:o+4])[0] & 0x7fffffff) % 1000000
            return "{:06d}".format(h)
        except Exception:
            logging.warning("TOTP code generation failed (check TOTP_SECRET)", exc_info=True)
            return ""

    # ── HTTP transport ────────────────────────────────────────────────────
    # Every request of this session goes through `request()`: redirects are
    # followed hop by hop, so each hop is throttled, carries exactly the
    # cookies the browser would send to that host and path, and stores the
    # cookies it receives under the real university host. With the optional
    # Cloudflare Worker this keeps one cookie jar per real host instead of
    # mixing every host's JSESSIONID under the worker's hostname.

    def _via_worker(self, host: str) -> bool:
        if uni_proxy_url() or not _worker_url() or host not in UNI_HOSTS or not _worker_available():
            return False
        if host == "stums.uni-oldenburg.de" and os.environ.get("STUMS_VIA_WORKER", "").lower() not in ("1", "true", "yes"):
            # StuMS answers "Login notwendig" (403) to a session created through the Worker, while the
            # same sign-in made directly from the server works; StuMS has no block against the server IP.
            return False
        return time.time() >= _WORKER_REFUSED.get(host, 0.0)

    def _store_proxied_cookies(self, resp, real_url: str) -> None:
        """Store cookies a Worker-proxied response carried, under the real host."""
        encoded = resp.headers.get("X-Upstream-Set-Cookie-Json")
        raw = []
        if encoded:
            try:
                decoded = json.loads(unquote(encoded))
                if isinstance(decoded, list) and all(isinstance(item, str) for item in decoded):
                    raw = decoded
            except (TypeError, ValueError):
                self.logger.warning("Could not decode proxied cookies from %s", redact_url(real_url))
        if not raw:
            # Older Worker deployments use repeated custom headers. Keep
            # accepting them during rollout, then fall back to legacy rewritten
            # Set-Cookie headers if talking to an older worker still in flight.
            raw = resp.headers.getall("X-Upstream-Set-Cookie", [])
        if not raw:
            # Older worker deployments pass a rewritten Set-Cookie (Domain removed)
            raw = resp.headers.getall("Set-Cookie", [])
        for header in raw:
            jar_entry = SimpleCookie()
            try:
                jar_entry.load(_strip_unknown_cookie_flags(header))
            except CookieError:
                self.logger.warning("Dropped an unparsable cookie from %s (name %r)", redact_url(real_url),
                                    header.split("=", 1)[0].strip()[:40])
                continue
            if jar_entry:
                self._client.cookie_jar.update_cookies(jar_entry, response_url=URL(real_url))
            else:
                self.logger.warning("Dropped an empty cookie parse from %s (name %r)", redact_url(real_url),
                                    header.split("=", 1)[0].strip()[:40])

    async def _send_once(self, method: str, url: str, headers: dict, body: dict, timeout, extra: dict):
        host = (urlsplit(url).hostname or "").lower()
        hdrs = dict(headers)
        # Without an open worker session (worker configured after start) go direct.
        if self._via_worker(host) and self._proxy_http is not None:
            # The worker's hostname differs from the target, so aiohttp would
            # not attach the target's cookies itself: send them explicitly,
            # matched against the full URL (path-scoped cookies included).
            cookies = self._client.cookie_jar.filter_cookies(URL(url))
            if cookies:
                injected = "; ".join(f"{k}={m.value}" for k, m in cookies.items())
                existing = hdrs.pop("Cookie", None) or hdrs.pop("cookie", None)
                hdrs["Cookie"] = f"{existing}; {injected}" if existing else injected
            routed, hdrs = route_proxy_url(url, hdrs)
            http: aiohttp.ClientSession = self._proxy_http
        else:
            routed, http = url, self._client
        via_worker = http is self._proxy_http
        if via_worker:
            count_worker_request()
        worker_error = None
        async with THROTTLE.slot(host):
            try:
                resp = await http.request(
                    method, routed, headers=hdrs or None, allow_redirects=False,
                    timeout=timeout or DEFAULT_TIMEOUT, **body, **extra,
                )
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
                if not via_worker:
                    THROTTLE.report(host, failed=True)
                    raise
                worker_error = exc
        if worker_error is not None:
            _mark_worker_down(self.logger, worker_error.__class__.__name__)
            # Release the worker request's host slot before the direct retry.
            # Otherwise a wave of failed worker requests can hold every slot
            # while all of them wait to acquire another slot for failover.
            # A request that never reached the worker is safe to resend; after
            # a timeout a POST may already have been delivered.
            if method in ("GET", "HEAD") or isinstance(worker_error, aiohttp.ClientConnectorError):
                return await self._send_once(method, url, headers, body, timeout, extra)
            raise worker_error
        if via_worker:
            failure = _worker_failure(resp)
            if failure:
                resp.release()
                _mark_worker_down(self.logger, failure)
                if method in ("GET", "HEAD"):
                    return await self._send_once(method, url, headers, body, timeout, extra)
                raise aiohttp.ClientConnectionError(f"Cloudflare Worker failed: {failure}")
            _mark_worker_up(self.logger)
        if via_worker:
            reason = await _worker_refusal(resp)
            if reason:
                resp.release()
                _WORKER_REFUSED[host] = time.time() + WORKER_REFUSAL_RETRY_SECONDS
                self.logger.warning(
                    "Cloudflare Worker refused %s (%s); sending it directly for %s min. "
                    "Redeploy cloudflare_worker/worker.js to route it through the worker again.",
                    host, reason[:80], WORKER_REFUSAL_RETRY_SECONDS // 60,
                )
                return await self._send_once(method, url, headers, body, timeout, extra)
        THROTTLE.report(host, resp.status, parse_retry_after(resp.headers.get("Retry-After")))
        if via_worker:
            self._store_proxied_cookies(resp, url)
        return resp

    async def request(self, method: str, url, *, allow_redirects: bool = True, max_redirects: int = 20,
                      headers: dict | None = None, params=None, data=None, json=None, timeout=None,
                      **extra) -> UniResponse:
        """Send a request (following redirects manually) and return a UniResponse."""
        await self.ensure_session()
        method = method.upper()
        url = _secure_university_url(unroute_proxy_url(str(url)))
        if params:
            url = str(URL(url).extend_query(params))
        req_headers = dict(headers or {})
        req_headers.update(await self._bearer_headers(url))
        body = {k: v for k, v in (("data", data), ("json", json)) if v is not None}
        timeout = to_timeout(timeout)
        history: list[str] = []
        current = url
        for _hop in range(max_redirects + 1):
            resp = await self._send_with_retry(method, current, req_headers, body, timeout, extra)
            location = resp.headers.get("Location")
            real_location = _secure_university_url(unroute_proxy_url(urljoin(current, location))) if location else None
            if not allow_redirects or resp.status not in _REDIRECT_CODES or not real_location:
                headers_out = None
                if location or self._via_worker((urlsplit(current).hostname or "").lower()):
                    headers_out = rewrite_headers(resp.headers, real_location)
                return UniResponse(resp, current, headers=headers_out, history=history)
            resp.release()
            history.append(current)
            if resp.status == 303 or (resp.status in (301, 302) and method == "POST"):
                if method != "HEAD":
                    method = "GET"
                body = {}
                for key in [k for k in req_headers if k.lower() in ("content-type", "content-length")]:
                    req_headers.pop(key, None)
            if _url_origin(real_location) != _url_origin(current):
                # Browser-like credential boundary: don't carry explicit
                # bearer or Cookie headers across scheme, host, or port.
                for key in [k for k in req_headers if k.lower() in ("authorization", "cookie")]:
                    req_headers.pop(key, None)
            current = real_location
        raise RuntimeError(f"Too many redirects for {redact_url(url)}")

    async def _send_with_retry(self, method, url, headers, body, timeout, extra):
        """Idempotent requests get two quiet retries on network errors or 502/504."""
        attempts = 3 if method in ("GET", "HEAD") else 1
        for attempt in range(1, attempts + 1):
            try:
                resp = await self._send_once(method, url, headers, body, timeout, extra)
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
                if attempt == attempts:
                    raise
                self.logger.debug("Retrying %s after %s", redact_url(url), exc.__class__.__name__)
            else:
                if resp.status not in (502, 504) or attempt == attempts:
                    return resp
                resp.release()
            await asyncio.sleep(1.5 * attempt + random.uniform(0, 1.0))
        raise RuntimeError("unreachable")

    class _RequestContext:
        """`async with session._s_get(url) as r:` support."""

        def __init__(self, session_obj, method: str, url, kwargs):
            self._args = (session_obj, method, url, kwargs)
            self._resp = None

        async def __aenter__(self):
            session_obj, method, url, kwargs = self._args
            self._resp = await session_obj.request(method, url, **kwargs)
            return self._resp

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            if self._resp is not None:
                self._resp.release()

    def _s_get(self, url, **kwargs):
        return self._RequestContext(self, "GET", url, kwargs)

    def _s_post(self, url, **kwargs):
        return self._RequestContext(self, "POST", url, kwargs)

    def save_stums_state(self) -> None:
        """Keep the StuMS sign-in state across restarts (stored with the login,
        so a logout removes it). The retry pause after a refused login thus
        survives a restart too."""
        if not getattr(self, "user_id", None) or self.explicitly_logged_out:
            return
        try:
            from unibot import db
            db.get_user_scope(self.user_id).save_credential("stums_state", self.stums.to_dict())
        except Exception as exc:
            self.logger.debug("StuMS state not saved for user %s: %s", self.user_id, exc)

    def _load_stums_state(self) -> None:
        try:
            from unibot import db
            data = db.get_user_scope(self.user_id).credential("stums_state")
        except Exception as exc:
            self.logger.debug("StuMS state not loaded for user %s: %s", self.user_id, exc)
            return
        if isinstance(data, dict):
            self.stums = StumsState.from_dict(data)

    def cookie_entries(self) -> list:
        """The cookie jar as stored entries (key, value, domain, path, host_only)."""
        jar = self._client.cookie_jar
        host_only = getattr(jar, "_host_only_cookies", None)
        worker_host = (urlsplit(_worker_url()).hostname or "").lower() if _worker_url() else ""
        entries = []
        seen = set()
        for cookie in jar:
            dom = (cookie["domain"] or "elearning.uni-oldenburg.de").lower()
            if worker_host and dom.lstrip(".") == worker_host:
                continue  # never persist cookies scoped to the proxy itself
            item_key = (cookie.key, dom, cookie["path"] or "/")
            if item_key in seen:
                continue
            seen.add(item_key)
            entries.append({
                "key": cookie.key,
                "value": cookie.value,
                "domain": dom,
                "path": cookie["path"] or "/",
                "host_only": (dom, cookie.key) in host_only if host_only is not None else True,
            })
        return entries

    async def adopt_login(self, other: "StudIPSession") -> None:
        """Take over the sign-in another session made (the login page's
        relink runs on a session of its own, so the saved one keeps working
        until the new sign-in is complete): its cookies replace this jar, the
        login backoff and StuMS pause end, and the result is saved."""
        await self.ensure_session()
        entries = other.cookie_entries()
        self._client.cookie_jar.clear()
        for entry in entries:
            try:
                self._restore_cookie(entry["key"], entry["value"], entry["domain"].lstrip("."),
                                     entry["path"], bool(entry["host_only"]))
            except (CookieError, ValueError):
                self.logger.debug("Skipping unrestorable cookie %s", entry["key"])
        self.stums = StumsState(verified_at=other.stums.verified_at, referer=other.stums.referer)
        self.explicitly_logged_out = False
        self.reset_login_backoff()
        self.invalidate_login_cache()
        await self.save_cookies()

    async def save_cookies(self):
        # Keep-alive and SSO work can finish around logout. Once logout has
        # marked this session closed, no late save may recreate its deleted
        # cookies or StuMS state in the credential store.
        if self.explicitly_logged_out:
            return
        self.save_stums_state()
        if not self.session:
            return
        entries = self.cookie_entries()
        if getattr(self, "user_id", None):
            # A user's login lives only in the encrypted credentials table; a
            # cookie file from before is removed once the database has it.
            try:
                from unibot import db
                db.get_user_scope(self.user_id).save_credential("cookies", entries)
                self.logger.debug("Encrypted cookies saved to DB for user %s", self.user_id)
            except Exception as exc:
                self.logger.error("Failed to save cookies to DB for user %s: %s", self.user_id, exc)
                return
            self._remove_cookie_files()
            return

        if self.cookie_file:
            try:
                from studip_vault import write_vault_file
                write_vault_file(self.cookie_file, entries, mode=0o600)
                self.logger.debug("Encrypted cookies saved to %s (mode 0600)", self.cookie_file)
            except Exception as exc:
                self.logger.error("Failed to save encrypted cookies to %s: %s", self.cookie_file, exc)

    def _remove_cookie_files(self) -> None:
        paths = {self.cookie_file, f"studip_cookies_{self.user_id}.json"} - {None, "", "studip_cookies.json"}
        for path in paths:
            for candidate in (path, f"{path}.tmp"):
                try:
                    if os.path.exists(candidate):
                        os.remove(candidate)
                        self.logger.info("Removed %s: the login now lives in the database", candidate)
                except OSError:
                    self.logger.debug("Could not remove %s", candidate, exc_info=True)

    def _restore_cookie(self, key: str, val: str, dom: str, path: str, host_only: bool) -> None:
        morsel_holder = SimpleCookie()
        morsel_holder[key] = val
        morsel = morsel_holder[key]
        morsel["path"] = path or "/"
        if not host_only:
            morsel["domain"] = dom
        self._client.cookie_jar.update_cookies(morsel_holder, response_url=URL(f"https://{dom}/"))

    async def load_cookies(self):
        data = None
        migrate_to_db = False
        if getattr(self, "user_id", None):
            try:
                from unibot import db
                data = db.get_user_scope(self.user_id).credential("cookies")
                if data:
                    self.logger.info("Encrypted cookies loaded from DB for user %s", self.user_id)
                # StuMS retry/verification state is stored in its own
                # credential and must be restored even when the cookie jar is
                # empty (for example after an expired session).
                self._load_stums_state()
            except Exception as exc:
                self.logger.warning("Failed to load cookies from DB for user %s: %s", self.user_id, exc)

        if data is None and self.cookie_file and os.path.exists(self.cookie_file):
            try:
                from studip_vault import read_vault_file
                data = await asyncio.to_thread(read_vault_file, self.cookie_file, True)
                if data is None:
                    data = await asyncio.to_thread(_read_json_file, self.cookie_file)
                if data:
                    self.logger.info("Encrypted cookies loaded from %s", self.cookie_file)
                    migrate_to_db = bool(getattr(self, "user_id", None))
            except Exception as e:
                self.logger.error("Failed to load cookies: %s", e)

        if self.session and data:
            worker_host = (urlsplit(_worker_url()).hostname or "").lower() if _worker_url() else ""
            try:
                if isinstance(data, list):
                    for entry in data:
                        key = entry.get("key")
                        val = entry.get("value")
                        dom = (entry.get("domain") or "elearning.uni-oldenburg.de").lstrip(".").lower()
                        if key is None or val is None or (worker_host and dom == worker_host):
                            continue
                        host_only = entry.get("host_only")
                        if host_only is None:
                            # older files: a bare parent domain can only be a domain cookie
                            host_only = dom.count(".") > 1
                        try:
                            self._restore_cookie(key, val, dom, entry.get("path") or "/", bool(host_only))
                        except (CookieError, ValueError):
                            self.logger.debug("Skipping unrestorable cookie %s", key)
                elif isinstance(data, dict):
                    for key, val in data.items():
                        if key in ("JSESSIONID", "UrnNovellNidpClusterMemberId", "_PA_SDK_SSO_") or key.startswith("x-oidp-"):
                            dom = "idp.uni-oldenburg.de"
                        else:
                            dom = "elearning.uni-oldenburg.de"
                        try:
                            self._restore_cookie(key, val, dom, "/", True)
                        except (CookieError, ValueError):
                            self.logger.debug("Skipping unrestorable cookie %s", key)
                if migrate_to_db:
                    await self.save_cookies()  # into the database, then the file goes
                return True
            except Exception as e:
                self.logger.error("Failed to apply cookies to session: %s", e)
        return False

    async def is_html_logged_in(self, use_cache: bool = True) -> bool:
        """Check if the browser-less HTML cookie session is currently authenticated.

        A positive result is cached for LOGIN_CHECK_CACHE_SECONDS; a negative
        result is cached for 15 seconds to avoid spamming the server."""
        now = time.time()
        if use_cache and now < self._logged_in_until:
            return True
        if use_cache and now < getattr(self, "_logged_out_until", 0.0):
            return False
        result = await self._check_html_logged_in()
        if result:
            self._logged_in_until = now + LOGIN_CHECK_CACHE_SECONDS
            self._logged_out_until = 0.0
            _report_login_state(getattr(self, "user_id", None), True)
        else:
            self._logged_in_until = 0.0
            self._logged_out_until = now + 15.0  # 15s negative cache
        return result

    async def _check_html_logged_in(self) -> bool:
        await self.ensure_session()
        try:
            async with self._s_get("https://elearning.uni-oldenburg.de/dispatch.php/start", allow_redirects=True) as r:
                text = await r.text()
                url = str(r.url)
                status = r.status

                # An authorization response means the cookie is no longer
                # accepted. Other non-success responses do not establish
                # whether the user is signed in; do not turn outages into
                # an SSO/password retry.
                if status in (401, 403):
                    return False
                if status != 200:
                    raise SessionCheckUnavailable(f"Stud.IP session check answered HTTP {status}")

                is_guest = '"username":"nobody"' in text or '"me":{"username":"nobody"}' in text
                is_login_page = "/dispatch.php/login" in url or "index.php?again=yes" in url

                has_logout = "logout" in text.lower()
                has_sidebar = "sidebar-widget" in text
                has_my_courses = "/dispatch.php/my_courses" in text
                has_user_id = "STUDIP.USER_ID" in text

                if (has_logout or has_sidebar or has_my_courses or has_user_id) and not is_guest and not is_login_page:
                    self.logger.debug("is_html_logged_in: True (markers found at %s)", redact_url(url))
                    return True

                self.logger.info("is_html_logged_in: False (markers missing or Guest state at %s)", redact_url(url))
                return False
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise SessionCheckUnavailable(f"Stud.IP session check failed: {type(e).__name__}") from e
        except Exception as e:
            if getattr(e, "quiet", False) or isinstance(e, SessionCheckUnavailable):
                raise
            log = self.logger.debug if getattr(e, "quiet", False) else self.logger.error
            log("is_html_logged_in check failed: %s", e)
            return False

    async def heal_session(self) -> bool:
        """Attempt self-healing silent SSO renewal using stored NetIQ SSO cookies."""
        async with self._lock:
            return await self._heal_session_unlocked()

    async def _heal_session_unlocked(self) -> bool:
        if self.explicitly_logged_out or (time.time() - self.last_interactive_activity < 180):
            return False
        owner = getattr(self, "user_id", None)
        if owner and RENEWAL_GATE is not None and not RENEWAL_GATE(owner):
            return False
        # Throttle healing attempts: don't hammer NetIQ SSO if it failed in the last 60 seconds
        now = time.time()
        if now - getattr(self, "_last_heal_attempt", 0.0) < 60.0:
            return False
        self._last_heal_attempt = now

        has_cookies = False
        if getattr(self, "user_id", None):
            try:
                from unibot import db
                has_cookies = bool(db.get_user_scope(self.user_id).credential("cookies"))
            except Exception:
                logging.debug("Ignored a non-critical error", exc_info=True)
        if not has_cookies and (not self.cookie_file or not os.path.exists(self.cookie_file)):
            return False

        self.logger.info("🔧 [Self-Healing] Attempting silent SSO renewal using warm NetIQ cookies...")
        await self.ensure_session()
        elearn = "https://elearning.uni-oldenburg.de"
        login_link_cancel = f"{elearn}/dispatch.php/login?again=yes&sso=oidc&cancel_login=1"
        try:
            await self._run_sso_flow(login_link_cancel, referer=f"{elearn}/dispatch.php/my_courses")
            if await self.is_html_logged_in(use_cache=False):
                self.explicitly_logged_out = False
                await self.save_cookies()
                self.logger.info("✅ [Self-Healing] Session successfully healed and restored!")
                return True
            else:
                self.logger.warning("⚠️ [Self-Healing] Silent SSO flow finished but login markers missing.")
                _report_login_state(getattr(self, "user_id", None), False)
                return False
        except Exception as exc:
            if (isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, SessionCheckUnavailable))
                    or getattr(exc, "quiet", False)):
                # A transient failure says nothing about whether the login
                # expired. Leave the lifecycle state and retry backoff alone.
                raise
            self.logger.warning("⚠️ [Self-Healing] Silent SSO flow failed: %s", exc)
            _report_login_state(getattr(self, "user_id", None), False)
            return False

    async def is_logged_in(self, allow_oauth: bool = True, _lock_held: bool = False) -> bool:
        """Check if authenticated (via HTML cookie, automatic self-healing, or OAuth2)."""
        if await self.is_html_logged_in():
            return True

        # Automatic self-healing: if HTML session dropped, silently renew via warm NetIQ cookies
        has_file = bool(self.cookie_file and os.path.exists(self.cookie_file))
        if has_file or getattr(self, "user_id", None):
            healed = await self._heal_session_unlocked() if _lock_held else await self.heal_session()
            if healed:
                return True

        use_oauth = studip_oauth.oauth_enabled()
        if allow_oauth and use_oauth:
            try:
                token = await studip_oauth.get_access_token(user_id=getattr(self, "user_id", None))
                if token:
                    return True
            except Exception as exc:
                self.logger.warning("OAuth check failed: %s", exc)
        return False

    async def login(self, force=False):
        async with self._lock:
            await self.ensure_session()
            if not force and (
                self.explicitly_logged_out
                or (time.time() - self.last_interactive_activity < 180)
            ):
                return await self.is_logged_in(_lock_held=True)

            if not force and await self.is_html_logged_in():
                self.logger.info("Session already logged in.")
                self.explicitly_logged_out = False
                return True

            has_headless_creds = bool(
                self.username and self.password and (self.totp_secret or self.totp_code)
            )
            use_oauth = studip_oauth.oauth_enabled()
            if not has_headless_creds:
                # login() already owns the session lock. Call the internal
                # method directly here; external heal_session() callers must
                # always wait for that lock instead of racing this SSO flow.
                if await self._heal_session_unlocked():
                    return True
                if not force and use_oauth:
                    try:
                        if await studip_oauth.get_access_token(user_id=getattr(self, "user_id", None)):
                            return True
                    except Exception:
                        logging.debug("OAuth token not available", exc_info=True)
                return False

            if not force and time.time() < self.login_blocked_until:
                self.logger.info(
                    "Skipping automatic login: backing off after %s failure(s) for another %ss", self.login_failures, int(self.login_blocked_until - time.time())
                )
                return False

            self.logger.info("Starting fresh async browser-less login (NetIQ optimized)...")

            elearn = "https://elearning.uni-oldenburg.de"
            start_url = f"{elearn}/dispatch.php/my_courses"
            login_link_cancel = f"{elearn}/dispatch.php/login?again=yes&sso=oidc&cancel_login=1"

            # 1. Prime the session before triggering the login flow.
            try:
                async with self._s_get(start_url):
                    pass
            except Exception as exc:  # priming is best-effort; the SSO flow decides
                self.logger.debug("Login priming request failed: %s", exc)
            try:
                await self._run_sso_flow(login_link_cancel, referer=start_url)
                self.explicitly_logged_out = False
                self.reset_login_backoff()
                self._logged_in_until = time.time() + LOGIN_CHECK_CACHE_SECONDS
                await self.save_cookies()
                self.logger.info("✅ Login successful.")
                return True
            except Exception as e:
                self.logger.warning("SSO login flow did not complete: %s", e)
                transient = (
                    isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError, SessionCheckUnavailable))
                    or getattr(e, "quiet", False)
                )
                if transient:
                    self.logger.debug("Transient SSO failure did not increase the credential retry backoff")
                else:
                    self._record_login_failure()
                if not force and use_oauth:
                    try:
                        if await studip_oauth.get_access_token(user_id=getattr(self, "user_id", None)):
                            self.logger.info("Using active OAuth2 token session.")
                            return True
                    except Exception:
                        logging.debug("OAuth token not available", exc_info=True)
                return False

    async def keep_alive(self) -> None:
        """Keep Stud.IP web session and NetIQ IDP cookies warm; heal session if needed."""
        if self.explicitly_logged_out or (time.time() - self.last_interactive_activity < 180):
            return
        use_oauth = studip_oauth.oauth_enabled()
        has_cookies = False
        if getattr(self, "user_id", None):
            try:
                from unibot import db
                has_cookies = bool(db.get_user_scope(self.user_id).credential("cookies"))
            except Exception:
                logging.debug("Ignored a non-critical error", exc_info=True)
        has_file = bool(self.cookie_file and os.path.exists(self.cookie_file))
        if not has_cookies and not has_file and (not use_oauth or studip_oauth.load_tokens(getattr(self, "user_id", None)) is None):
            return
        await self.ensure_session()
        if use_oauth:
            try:
                await studip_oauth.get_access_token(user_id=getattr(self, "user_id", None))
            except Exception as exc:
                self.logger.debug("OAuth keep-alive skipped: %s", exc)

        keepalive_urls = [
            "https://login.uni-oldenburg.de/nidp/app",
            "https://auth.uni-oldenburg.de/osp/a/TOP/auth/app/",
        ]
        stums_start = "https://stums.uni-oldenburg.de/qisserver/pages/cs/sys/portal/hisinoneStartPage.faces"
        # Touch StuMS only when this user has a StuMS session to keep warm
        # (without one the request would just open an anonymous session) and
        # then only rarely: StuMS bans accounts that poll it too often, so it is
        # kept warm at most once per STUMS_KEEPALIVE_SECONDS. A real StuMS scan
        # already refreshes stums.verified_at, so a recent scan stands in for a
        # keep-alive touch and no extra request is made. The NetIQ IDP above is
        # still warmed every cycle, so a lapsed StuMS cookie is re-established by
        # a cheap on-demand SSO handoff at the next scan, not by polling here.
        now = time.time()
        if self._client.cookie_jar.filter_cookies(URL(stums_start)):
            last_stums_touch = max(getattr(self, "_last_stums_keepalive", 0.0),
                                   getattr(self.stums, "verified_at", 0.0) or 0.0)
            if now - last_stums_touch >= STUMS_KEEPALIVE_SECONDS:
                keepalive_urls.append(stums_start)
                self._last_stums_keepalive = now
        for sso_url in keepalive_urls:
            try:
                async with self._s_get(sso_url, allow_redirects=True, timeout=15) as _:
                    pass
            except Exception as exc:
                self.logger.debug("SSO keep-alive skipped for %s: %s", redact_url(sso_url), exc)

        try:
            # keep-alive must really touch Stud.IP, so never answer from cache
            if not await self.is_html_logged_in(use_cache=False):
                # Silently heal session using warm NetIQ cookies
                await self.heal_session()
            else:
                await self.save_cookies()
        except Exception as exc:
            self.logger.debug("Web session keep-alive renewal skipped: %s", exc)

    async def logout(self) -> None:
        """Terminate Stud.IP + NetIQ SSO sessions, clear cookies and OAuth2 tokens."""
        async with self._lock:
            self.explicitly_logged_out = True
            self.invalidate_login_cache()
            self.stums = StumsState()
            self.reset_login_backoff()
            self.username = ""
            self.password = ""
            self.totp_secret = ""
            self.totp_code = None
            if self.session and not self.session.closed:
                for url in (
                    "https://elearning.uni-oldenburg.de/dispatch.php/logout",
                    "https://auth.uni-oldenburg.de/osp/a/TOP/auth/app/logout",
                    "https://login.uni-oldenburg.de/nidp/app/logout",
                ):
                    try:
                        async with self._s_get(url, allow_redirects=True, timeout=10) as _:
                            pass
                    except Exception as exc:
                        self.logger.debug("Upstream logout request skipped for %s: %s", redact_url(url), exc)
                self._client.cookie_jar.clear()

            if getattr(self, "user_id", None):
                try:
                    from unibot import db
                    db.get_user_scope(self.user_id).delete_credentials()
                except Exception as exc:
                    self.logger.warning("Could not delete credentials for user %s: %s", self.user_id, exc)

            if self.cookie_file:
                for path in (self.cookie_file, f"{self.cookie_file}.tmp"):
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except OSError as exc:
                        self.logger.warning("Could not remove %s: %s", path, exc)

            studip_oauth.clear_tokens(getattr(self, "user_id", None))
            self.logger.info("🚪 Stud.IP session, SSO cookies, and OAuth2 tokens cleared.")



    async def _bearer_headers(self, url: str) -> dict:
        """OAuth bearer header for JSON:API requests (only if USE_STUDIP_OAUTH is enabled).

        Stud.IP's JSON:API accepts session cookies directly; OAuth tokens are only
        used when USE_STUDIP_OAUTH is explicitly enabled.
        """
        if _cookie_auth_only.get():
            return {}
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return {}
        if (parsed.scheme.lower() != "https" or port not in (None, 443)
                or (parsed.hostname or "").lower() != "elearning.uni-oldenburg.de"
                or not parsed.path.startswith("/jsonapi.php/")):
            return {}
        use_oauth = studip_oauth.oauth_enabled()
        if not use_oauth:
            return {}
        try:
            token = await studip_oauth.get_access_token(user_id=getattr(self, "user_id", None))
        except Exception as exc:  # never let a token problem break a request
            self.logger.warning("OAuth token unavailable: %s", exc)
            return {}
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _merged_headers(self, url: str, extra: dict | None) -> dict | None:
        headers = dict(extra or {})
        headers.update(await self._bearer_headers(url))
        return headers or None

    async def get(self, url, **kwargs) -> UniResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs) -> UniResponse:
        return await self.request("POST", url, **kwargs)

    async def close(self):
        self.save_stums_state()
        closed = False
        for http in (self.session, getattr(self, "_proxy_http", None)):
            if http is not None and not http.closed:
                await http.close()
                closed = True
        if closed:
            self.logger.info("Session closed.")
