"""Shared test helpers for the backend suite.

This module is intentionally NOT named ``test_*`` so ``unittest discover`` never
collects it as a test case.

It provides:
  * ``sys.path`` bootstrap so ``import app`` works no matter where the tests run.
  * ``flask_app`` / ``client()`` — the Flask app and a fresh test client.
  * ``FakeConn`` / ``FakeCursor`` — a tiny stand-in for a ``mysql.connector``
    connection so API tests run with **no real database**. Queries are recorded
    (for assertions) and result rows are served from queues you seed per test.
  * ``patch_db(...)`` — patches ``app.get_db_connection`` / ``app.is_db_available``
    for the duration of a test.
  * ``db_down()`` — makes every connection attempt fail, as when MySQL is
    unreachable, to exercise the mock fallback (reads) and 503 (writes).
  * ``patch_llm(...)`` — turns the LLM on for one test, with scripted replies.
    Otherwise it is off for the whole suite, whatever ``backend/.env`` says, so
    moderation uses its word list and no test can reach a real provider.
  * ``patch_mail(...)`` — turns mail on for one test, into a MemoryMailer. Mail is
    off for the suite too, so no test writes to an outbox or reaches an SMTP server.

Why a hand-rolled fake instead of MagicMock: the endpoints issue a small, ordered
sequence of ``execute``/``fetchone``/``fetchall`` calls, and several open more
than one cursor per request. A purpose-built double keeps each test readable —
seed the rows a request will read, then assert on the SQL/params it ran.
"""

import os
import sys
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import mysql.connector

# ── Make ``import app`` work regardless of CWD / how the tests are launched ──────
_TESTS_DIR  = Path(__file__).resolve().parent
_BACKEND_DIR = _TESTS_DIR.parent
for _p in (_BACKEND_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app  # noqa: E402  (must follow the sys.path bootstrap above)
from llm import LLMService, MemoryUsageStore  # noqa: E402
from llm_support import ScriptedProvider  # noqa: E402
from mailer import MemoryMailer  # noqa: E402

flask_app = app.app

# The LLM is off for the suite (LLM_PROVIDER in backend/.env is ignored here): a
# test that needs it turns it on with patch_llm().
app.llm_service = None
app.moderator = app.moderation.Moderator(None)
# Mail is off for the suite as well (MAIL_PROVIDER in backend/.env is ignored):
# patch_mail() turns it on.
app.mail_service = None
app.reset_base_url = None
# No DNS lookups in the suite: the email check is syntax only here.
os.environ["EMAIL_CHECK_DNS"] = "0"
# The session cookie is not Secure for the suite (SESSION_COOKIE_SECURE in .env is
# ignored): a test that needs it patches app.SESSION_COOKIE_SECURE.
app.SESSION_COOKIE_SECURE = False


def client():
    """A fresh Flask test client."""
    return flask_app.test_client()


def _norm(sql):
    """Collapse whitespace/newlines so substring matching on multi-line SQL works."""
    return " ".join(sql.split()).lower()


class FakeCursor:
    """Records executed statements and serves queued rows from its connection.

    All cursors created from the same ``FakeConn`` share that connection's
    ``executed`` log and result queues, so a request that opens two cursors is
    handled transparently.
    """

    def __init__(self, conn):
        self._conn = conn

    # mysql.connector cursors accept ``execute(sql)`` or ``execute(sql, params)``.
    def execute(self, sql, params=None):
        self._conn.executed.append((sql, params))
        for needle, error in self._conn.raise_on.items():
            if needle in _norm(sql):
                raise error

    def executemany(self, sql, seq_params):
        self._conn.executed.append((sql, list(seq_params)))

    def fetchone(self):
        if self._conn.fetchone_results:
            return self._conn.fetchone_results.popleft()
        return None

    def fetchall(self):
        if self._conn.fetchall_results:
            return self._conn.fetchall_results.popleft()
        return []

    @property
    def lastrowid(self):
        return self._conn.lastrowid

    def close(self):
        self._conn.cursors_closed += 1

    # Support ``with conn.cursor() as cur:`` if a future endpoint uses it.
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class FakeConn:
    """Stand-in for a ``mysql.connector`` connection.

    Seed the rows a request will read:
      * ``fetchone`` — list of values returned by successive ``fetchone()`` calls
        (``None`` once exhausted, i.e. "no row").
      * ``fetchall`` — list of lists returned by successive ``fetchall()`` calls
        (``[]`` once exhausted).
      * ``lastrowid`` — value reported after an INSERT.
      * ``raise_on`` — ``{sql needle: exception}``: a statement whose normalized SQL
        contains the (lower-case) needle is recorded, then raises the exception,
        like a duplicate key or a foreign-key error from MySQL.

    Then assert on what ran via ``ran()`` / ``find()`` / ``executed``.
    """

    def __init__(self, fetchone=None, fetchall=None, lastrowid=1, raise_on=None):
        self.executed = []                       # list[(sql, params)]
        self.raise_on = dict(raise_on or {})
        self.fetchone_results = deque(fetchone or [])
        self.fetchall_results = deque(fetchall or [])
        self.lastrowid = lastrowid
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.cursors_closed = 0
        self.last_dictionary = None

    def cursor(self, dictionary=False, **_kwargs):
        self.last_dictionary = dictionary
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    # ── assertion helpers ──────────────────────────────────────────────────────
    def find(self, needle):
        """All (sql, params) whose normalized SQL contains ``needle`` (case-insensitive)."""
        n = needle.lower()
        return [(sql, params) for sql, params in self.executed if n in _norm(sql)]

    def ran(self, needle):
        """True if any executed statement contains ``needle``."""
        return bool(self.find(needle))

    def params_for(self, needle):
        """Params of the first statement matching ``needle`` (or None)."""
        matches = self.find(needle)
        return matches[0][1] if matches else None


@contextmanager
def patch_db(conn, *, db_available=True):
    """Patch the DB seam so endpoints use ``conn`` and see the given availability.

    Usage::

        conn = FakeConn(fetchone=[user_row])
        with patch_db(conn):
            resp = client().get("/api/me")
    """
    with patch.object(app, "get_db_connection", return_value=conn), \
         patch.object(app, "is_db_available", return_value=db_available):
        yield conn


@contextmanager
def db_down():
    """Patch the DB seam so every connection attempt fails like an unreachable MySQL.

    Usage::

        with db_down():
            resp = client().get("/api/articles")   # served from mock_data
    """
    error = mysql.connector.errors.InterfaceError("2003: Can't connect to MySQL server")
    with patch.object(app, "get_db_connection", side_effect=error), \
         patch.object(app, "is_db_available", return_value=False):
        yield


@contextmanager
def patch_llm(*replies, daily_limit=100, store=None):
    """Turn the LLM on for a test: ``app.llm_service`` answers ``replies`` in order
    (a string is returned, an exception raised) and logs to a MemoryUsageStore, and
    ``app.moderator`` uses it, with an empty cache. Yields the service:
    ``service.provider.calls`` holds each (prompt, system) and
    ``service.store.records`` each usage row.

    Usage::

        with patch_db(conn), patch_llm('{"toxic": false, "category": "none"}') as llm:
            resp = client().post("/api/articles/1/comments", json={...})
        self.assertEqual(len(llm.provider.calls), 1)
    """
    service = LLMService(ScriptedProvider(*replies),
                         store if store is not None else MemoryUsageStore(),
                         daily_limit=daily_limit)
    with patch.object(app, "llm_service", service), \
         patch.object(app, "moderator", app.moderation.Moderator(service)):
        yield service


@contextmanager
def patch_mail(mailer=None, base_url="http://localhost:5173"):
    """Turn mail on for a test: ``app.mail_service`` is ``mailer`` (default a new
    MemoryMailer, whose ``sent`` holds each Mail) and the links in mails start with
    ``base_url``. Yields the mailer.

    Usage::

        with patch_db(conn), patch_mail() as mail:
            resp = client().post("/api/password/forgot", json={"email": "ada@example.com"})
        self.assertEqual(len(mail.sent), 1)
    """
    mailer = mailer if mailer is not None else MemoryMailer()
    with patch.object(app, "mail_service", mailer), \
         patch.object(app, "reset_base_url", base_url):
        yield mailer
