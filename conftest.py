"""Provision a throwaway PostgreSQL for the test suite.

The tests recreate the ``public`` schema, so they must never run against a
real database. If ``TEST_DATABASE_URL`` is already set (for example in CI),
it is used as-is; otherwise a temporary pgserver cluster is started and
``spy_test`` is created in it.
"""

import atexit
import os
import tempfile

import psycopg

_SERVER = None


def _provision() -> None:
    global _SERVER
    if os.environ.get("TEST_DATABASE_URL"):
        return
    try:
        import pgserver
    except ImportError as exc:  # pragma: no cover - only without requirements-dev
        raise RuntimeError(
            "TEST_DATABASE_URL is not set and pgserver is not installed. "
            "Install requirements-dev.txt or export TEST_DATABASE_URL."
        ) from exc
    root = tempfile.mkdtemp(prefix="spy-pg-")
    _SERVER = pgserver.get_server(root, cleanup_mode=None)
    atexit.register(_SERVER.cleanup)
    uri = _SERVER.get_uri()
    with psycopg.connect(uri, autocommit=True) as con:
        con.execute("create database spy_test")
    os.environ["TEST_DATABASE_URL"] = uri.replace("/postgres?", "/spy_test?")


_provision()
