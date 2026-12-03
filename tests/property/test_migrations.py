"""A database written before turns recorded their own direction keeps working after upgrade."""

import sqlite3
from uuid import UUID, uuid4

from hypothesis import given
from hypothesis import strategies as st
from support import JOINER, OWNER, clocked_store

from pigeon.db import Store
from pigeon.models import Finish, Inspect, PigeonError

# The relay schema before turns gained sender, recipient, claim, and closed columns.
BEFORE = """
CREATE TABLE agents (address TEXT PRIMARY KEY, token_hash TEXT UNIQUE);
CREATE TABLE grants (
    recipient TEXT NOT NULL, sender TEXT NOT NULL, PRIMARY KEY (recipient, sender)
);
CREATE TABLE signup_limits (source TEXT PRIMARY KEY, day INTEGER, count INTEGER);
CREATE TABLE session_shares (
    recipient TEXT PRIMARY KEY, owner TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
    expires_at REAL NOT NULL, reviewer TEXT
);
CREATE TABLE shared_chats (
    owner TEXT NOT NULL, id TEXT NOT NULL, recipient TEXT NOT NULL UNIQUE,
    PRIMARY KEY (owner, id)
);
CREATE TABLE chat_invites (
    key_hash TEXT PRIMARY KEY, recipient TEXT NOT NULL, expires_at REAL NOT NULL, reviewer TEXT
);
CREATE TABLE conversations (
    id TEXT PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT NOT NULL,
    created_at REAL NOT NULL, context TEXT
);
CREATE TABLE turns (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, request TEXT NOT NULL,
    submitted_context TEXT, timeout INTEGER NOT NULL, created_at REAL NOT NULL,
    deadline REAL NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
    response_id TEXT, response TEXT, responded_at REAL, detail TEXT
);
"""

legacy_turns = st.lists(
    st.tuples(
        st.booleans(),
        st.sampled_from(["queued", "running", "completed", "failed", "cancelled", "timed_out"]),
        st.text(min_size=1, max_size=20),
    ),
    min_size=1,
    max_size=6,
)


@given(legacy_turns)
def test_legacy_turns_keep_their_direction_status_and_owner(turns):
    with clocked_store() as (store, clock):
        path = store.path.with_name("before.sqlite3")
        rows = []
        with sqlite3.connect(path) as db:
            db.executescript(BEFORE)
            db.execute("INSERT INTO agents VALUES (?, 'a'), (?, 'b')", (OWNER, JOINER))
            for owner_sends, status, text in turns:
                sender, recipient = (OWNER, JOINER) if owner_sends else (JOINER, OWNER)
                conversation, message = str(uuid4()), str(uuid4())
                db.execute(
                    "INSERT INTO conversations VALUES (?, ?, ?, ?, NULL)",
                    (conversation, sender, recipient, clock.now),
                )
                db.execute(
                    """INSERT INTO turns
                       (id, conversation_id, request, timeout, created_at, deadline, status)
                       VALUES (?, ?, ?, 30, ?, ?, ?)""",
                    (message, conversation, text, clock.now, clock.now + 600, status),
                )
                rows.append((conversation, message, sender, recipient, status, text))
        path.chmod(0o600)
        Store(path)
        upgraded = Store(path)
        for conversation, message, sender, recipient, status, text in rows:
            for reader in (sender, recipient):
                frame = Inspect(conversation_id=conversation, message_id=message)
                turn = upgraded.inspect(reader, frame)
                assert (turn["request"]["sender"], turn["request"]["recipient"]) == (
                    sender,
                    recipient,
                )
                assert (turn["status"], turn["request"]["content"]) == (status, text)
        # The recipient recorded on the conversation still receives and answers the request.
        for agent in (OWNER, JOINER):
            queued = [r for r in rows if r[3] == agent and r[4] == "queued"]
            for _conversation, message, *_ in queued:
                taken = upgraded.take(agent, uuid4())
                assert taken is not None and taken["request"]["id"] == message
            assert upgraded.take(agent, uuid4()) is None
        for _conversation, message, sender, recipient, status, _text in rows:
            if status not in ("queued", "running"):
                continue
            answer = Finish(message_id=UUID(message), status="completed", content="a")
            try:
                upgraded.finish(sender, answer)
            except PigeonError as exc:
                assert exc.code == "not_found"
            else:
                raise AssertionError("The sender of a legacy request finished it.")
            assert upgraded.finish(recipient, answer)["status"] == "completed"
