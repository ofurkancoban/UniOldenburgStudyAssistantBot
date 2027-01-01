"""One throwaway database directory per test run, removed when the run ends
(every test module used to leave its own directory behind in /tmp)."""

import atexit
import os
import shutil
import socket
import sys
import tempfile
import unittest


_LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1", "0.0.0.0", "::"}
_guarded = False


def _isolate_tests() -> None:
    """No test reaches another machine, and none inherits the sessions or the
    host cooldowns an earlier test left behind (the result then depended on
    the order, and a slow university failed the CI run)."""
    global _guarded
    if _guarded:
        return
    _guarded = True
    real_getaddrinfo, real_connect, real_run = socket.getaddrinfo, socket.socket.connect, unittest.TestCase.run

    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else (host or "")
        if name not in _LOCAL_HOSTS:
            raise socket.gaierror(socket.EAI_NONAME, f"tests may not use the network ({name})")
        return real_getaddrinfo(host, *args, **kwargs)

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in _LOCAL_HOSTS:
            raise ConnectionRefusedError(f"tests may not use the network ({address[0]})")
        return real_connect(self, address)

    def run(self, result=None):
        state, http = sys.modules.get("unibot.state"), sys.modules.get("studip_http")
        saved = (state.global_session, dict(state.user_sessions)) if state else None
        if http:
            http.THROTTLE._cooldown_until.clear()
            http.THROTTLE._failures.clear()
        try:
            return real_run(self, result)
        finally:
            if state and saved:
                state.global_session = saved[0]
                state.user_sessions.clear()
                state.user_sessions.update(saved[1])

    setattr(socket, "getaddrinfo", getaddrinfo)  # noqa: B010
    setattr(socket.socket, "connect", connect)  # noqa: B010
    setattr(unittest.TestCase, "run", run)  # noqa: B010


def use_temp_db() -> None:
    _isolate_tests()
    if os.environ.get("BOT_DB_FILE"):
        return
    directory = tempfile.mkdtemp(prefix="unibot-tests-")
    os.environ["BOT_DB_FILE"] = os.path.join(directory, "bot_data.sqlite3")
    atexit.register(shutil.rmtree, directory, True)


_UNSET = object()


def run_handler(handler, update, context=_UNSET, *args, **kwargs):
    """Call a handler with the same user scope as Telegram's authorization gate.

    Authorization and lifecycle remain real or explicitly mocked by the test;
    this helper only supplies the request's identity and deletion generation.
    """
    import asyncio
    from unibot.auth import acting_as

    query = getattr(update, "callback_query", None)
    uid = getattr(getattr(query, "from_user", None), "id", None)
    if not isinstance(uid, int):
        uid = getattr(getattr(update, "effective_user", None), "id", None)
    if not isinstance(uid, int) or isinstance(uid, bool):
        raise ValueError("handler test must provide a real Telegram user id")
    with acting_as(uid):
        return asyncio.run(handler(update, *args, **kwargs) if context is _UNSET
                           else handler(update, context, *args, **kwargs))


def activate_student(uid, courses=None):
    """Explicit fixture for a registered student with active background jobs."""
    from unibot import db
    db.upsert_user(uid, is_active=1)
    db.set_lifecycle(uid, "active", "test fixture")
    if courses is not None:
        db.get_user_scope(uid).sync_courses(courses)


def run_as(uid, awaitable):
    """Run a personal operation in its owner's request/deletion context."""
    import asyncio
    from unibot.auth import acting_as
    with acting_as(uid):
        return asyncio.run(awaitable)
