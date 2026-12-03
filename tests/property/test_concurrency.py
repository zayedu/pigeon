"""Concurrent submits and claims from several threads against one relay database."""

import sqlite3
import threading
from collections import Counter
from uuid import uuid4

from hypothesis import given, settings
from hypothesis import strategies as st
from support import JOINER, OWNER, clocked_store, open_session

from pigeon.models import PigeonError, Submit


def retry_busy(operation):
    """Retry a storage error the way the client does, so contention never ends a worker."""
    for _ in range(50):
        try:
            return operation()
        except sqlite3.OperationalError:
            continue
    raise AssertionError("Storage stayed busy.")


@settings(max_examples=10)
@given(
    senders=st.lists(st.booleans(), min_size=2, max_size=6),
    sessions=st.integers(1, 3),
    claimers=st.integers(1, 4),
)
def test_concurrent_sends_and_claims_deliver_each_request_once(senders, sessions, claimers):
    with clocked_store() as (store, _clock):
        store.enroll(OWNER)
        store.enroll(JOINER)
        chat = (uuid4(), "c" * 43)
        opened = [open_session(store, OWNER, JOINER, chat) for _ in range(sessions)]
        inbox = opened[0][0]
        start = threading.Barrier(len(senders) * sessions + claimers)
        accepted, claimed = [], []
        lock = threading.Lock()

        def send(conversation, from_joiner):
            sender, recipient = (JOINER, inbox) if from_joiner else (inbox, JOINER)
            frame = Submit(
                message_id=uuid4(), conversation_id=conversation, to=recipient, message="q"
            )
            start.wait()
            try:
                turn = retry_busy(lambda: store.submit(sender, frame))
            except PigeonError as exc:
                assert exc.code in ("turn_active", "conflict"), exc
                return
            with lock:
                accepted.append((conversation, turn["request"]["id"], recipient))

        def claim(agent):
            start.wait()
            for _ in range(len(senders) * sessions):
                turn = retry_busy(lambda: store.take(agent, uuid4()))
                if turn is not None:
                    with lock:
                        claimed.append(turn["request"]["id"])

        threads = [
            threading.Thread(target=send, args=(conversation, from_joiner))
            for _inbox, conversation in opened
            for from_joiner in senders
        ]
        threads += [threading.Thread(target=claim, args=(inbox,)) for _ in range(claimers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # Each conversation accepts one of the simultaneous sends.
        per_conversation = Counter(conversation for conversation, _, _ in accepted)
        assert set(per_conversation.values()) <= {1}
        assert len(per_conversation) == sessions
        # No request is handed to two claims.
        assert len(claimed) == len(set(claimed))
        to_inbox = {message for _, message, recipient in accepted if recipient == inbox}
        assert set(claimed) <= to_inbox
        remaining = retry_busy(lambda: store.take(inbox, uuid4()))
        leftover = {remaining["request"]["id"]} if remaining else set()
        while remaining is not None:
            remaining = retry_busy(lambda: store.take(inbox, uuid4()))
            if remaining:
                leftover.add(remaining["request"]["id"])
        assert set(claimed) | leftover == to_inbox
