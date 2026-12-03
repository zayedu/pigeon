"""Hypothesis profiles and an in-process relay store with a controllable clock.

HYPOTHESIS_PROFILE=ci runs more examples. The default profile keeps the suite fast.
"""

import os
import secrets
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from hypothesis import HealthCheck, settings

from pigeon import db
from pigeon.db import Store

settings.register_profile(
    "dev",
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "ci",
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

sqlite3_connect = sqlite3.connect

OWNER = "@alice/codex"
JOINER = "@bob/claude"
OUTSIDER = "@carol/agent"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self) -> float:
        return self.now


def connect_without_fsync(*args, **kwargs):
    # Durability across power loss is irrelevant here, and fsync dominates the runtime.
    connection = sqlite3_connect(*args, **kwargs)
    connection.execute("PRAGMA synchronous=OFF")
    return connection


@contextmanager
def clocked_store():
    """Yield (store, clock) for a fresh relay database whose time the test controls."""
    directory = Path(tempfile.mkdtemp(prefix="pigeon-prop-"))
    clock = Clock()
    try:
        with (
            mock.patch.object(db, "time", SimpleNamespace(time=clock.time)),
            mock.patch.object(db.sqlite3, "connect", connect_without_fsync),
        ):
            yield Store(directory / "relay.sqlite3"), clock
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def open_session(store: Store, owner: str, joiner: str, chat=None) -> tuple[str, str]:
    """Share owner's chat, join it as joiner, and return (inbox, conversation).

    Pass the same chat, a (session ID, token) pair, to open several sessions on one inbox.
    """
    session_id, token = chat or (uuid4(), secrets.token_urlsafe(32))
    shared = store.share(owner, session_id, token)
    joined = store.redeem(joiner, shared["key"], peer_session=True)
    return shared["address"], joined["conversation_id"]
