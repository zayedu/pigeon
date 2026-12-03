"""Client retries against a relay store that loses replies, drops sockets, and stalls.

Each socket operation draws a fault. A lost reply means the store committed the
frame and the client never heard back, which is the hosted-storage failure the
claim IDs and message IDs exist for.
"""

import asyncio
import json
from unittest import mock
from uuid import UUID, uuid4

from hypothesis import given
from hypothesis import strategies as st
from support import JOINER, OWNER, clocked_store, open_session

from pigeon import client as client_module
from pigeon.client import Client
from pigeon.models import (
    Finish,
    Inspect,
    PigeonError,
    Share,
    Submit,
    Take,
    command,
)

FAULTS = ("ok", "busy", "lost_reply", "drop_before", "drop_after")
schedules = st.lists(st.sampled_from(FAULTS), max_size=8)


def within_budget(faults: list[str]) -> bool:
    """Whether the client's retry budget absorbs every fault in the schedule."""
    storage = sum(fault in ("busy", "lost_reply") for fault in faults)
    connection = sum(fault in ("drop_before", "drop_after") for fault in faults)
    return storage <= len(client_module.STORAGE_RETRIES) and connection <= len(
        client_module.CONNECT_RETRIES
    )


class Relay:
    """Serve frames from one agent straight into a store, failing as the schedule says."""

    def __init__(self, store, agent: str, faults: list[str]):
        self.store = store
        self.agent = agent
        self.faults = list(faults)
        self.received: list[dict] = []

    def socket(self):
        return Socket(self)

    def execute(self, raw: str):
        frame = command.validate_json(raw)
        self.received.append(json.loads(raw))
        match frame:
            case Submit():
                return self.store.submit(self.agent, frame)
            case Take():
                return self.store.take(self.agent, frame.claim_id)
            case Finish():
                return self.store.finish(self.agent, frame)
            case Inspect():
                return self.store.inspect(self.agent, frame)
            case Share():
                return self.store.share(
                    self.agent, frame.session_id, frame.session_token, frame.resume
                )
        raise AssertionError(f"Unexpected frame {raw}")

    def reply(self, raw: str):
        try:
            return {"ok": self.execute(raw)}
        except PigeonError as exc:
            return {"error": exc.code, "message": str(exc), "data": exc.data}


class Socket:
    def __init__(self, relay: Relay):
        self.relay = relay
        self.replies: list = []

    async def send(self, raw: str):
        fault = self.relay.faults.pop(0) if self.relay.faults else "ok"
        if fault == "drop_before":
            raise ConnectionResetError("dropped before the frame arrived")
        if fault == "busy":
            self.relay.received.append(json.loads(raw))
            self.replies.append({"error": "storage_unavailable", "message": "busy"})
            return
        response = self.relay.reply(raw)
        if fault == "lost_reply":
            response = {"error": "storage_unavailable", "message": "reply lost"}
        self.replies.append(ConnectionResetError() if fault == "drop_after" else response)

    async def recv(self):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply)

    async def close(self):
        pass


def run(relay: Relay, operation):
    async def go():
        async def reopen():
            return relay.socket()

        client = Client(relay.socket(), reopen)
        with (
            mock.patch.object(client_module, "STORAGE_RETRIES", (0.001,) * 3),
            mock.patch.object(client_module, "CONNECT_RETRIES", (0.001,) * 2),
        ):
            return await operation(client)

    return asyncio.run(go())


def turn_rows(store) -> list[dict]:
    with store.transaction(write=False) as db:
        return [dict(row) for row in db.execute("SELECT id, status, claim_token FROM turns")]


@given(faults=schedules, message=st.text(min_size=1, max_size=20))
def test_a_retried_submit_creates_exactly_the_one_turn_it_names(faults, message):
    with clocked_store() as (store, _clock):
        for agent in (OWNER, JOINER):
            store.enroll(agent)
        inbox, conversation = open_session(store, OWNER, JOINER)
        relay = Relay(store, JOINER, faults)
        frame = Submit(message_id=uuid4(), conversation_id=conversation, to=inbox, message=message)
        try:
            turn = run(relay, lambda client: client.turn(frame))
        except PigeonError as exc:
            assert exc.code in ("storage_unavailable", "connection")
            turn = None
        rows = turn_rows(store)
        assert len(rows) <= 1
        assert all(row["id"] == str(frame.message_id) for row in rows)
        if within_budget(faults):
            assert turn is not None, "A transient fault within the retry budget failed the call."
        if turn is not None:
            assert turn.request.id == frame.message_id and len(rows) == 1
        # Every attempt carries the same identity and payload.
        assert all(sent == relay.received[0] for sent in relay.received)
        # Unset optional fields stay off the wire, so relays from before them accept the frame.
        assert all(None not in sent.values() for sent in relay.received)


@given(faults=schedules, queued=st.integers(1, 3))
def test_a_retried_claim_takes_one_request_and_returns_that_one(faults, queued):
    with clocked_store() as (store, _clock):
        for agent in (OWNER, JOINER):
            store.enroll(agent)
        chat = (uuid4(), "c" * 43)
        for _ in range(queued):
            inbox, conversation = open_session(store, OWNER, JOINER, chat)
            store.submit(
                JOINER,
                Submit(message_id=uuid4(), conversation_id=conversation, to=inbox, message="q"),
            )
        relay = Relay(store, inbox, faults)
        claim_id = uuid4()
        try:
            turn = run(relay, lambda client: client.take(0, claim_id))
        except PigeonError as exc:
            assert exc.code in ("storage_unavailable", "connection")
            turn = None
        running = [row for row in turn_rows(store) if row["status"] == "running"]
        if within_budget(faults):
            assert turn is not None, "A transient fault within the retry budget lost the claim."
        assert len(running) <= 1, "One claim took several requests."
        if turn is not None:
            assert [row["id"] for row in running] == [str(turn.request.id)]
            assert running[0]["claim_token"] == str(claim_id)
        assert all(sent.get("claim_id") == str(claim_id) for sent in relay.received)


@given(
    faults=schedules,
    frame=st.sampled_from(
        [
            Take(wait=0),
            Share(session_id=UUID(int=1, version=4), session_token="t" * 43),
            Share(),
        ]
    ),
)
def test_frames_unsafe_to_repeat_reach_the_relay_at_most_once(faults, frame):
    with clocked_store() as (store, _clock):
        store.enroll(OWNER)
        relay = Relay(store, OWNER, faults)
        try:
            run(relay, lambda client: client.call(frame))
        except PigeonError:
            pass
        delivered = len(relay.received)
        assert delivered <= 1


@given(faults=st.lists(st.sampled_from(FAULTS[1:]), min_size=8, max_size=8))
def test_retries_end_after_a_bounded_number_of_attempts(faults):
    with clocked_store() as (store, _clock):
        store.enroll(OWNER)
        relay = Relay(store, OWNER, faults)
        sends = []
        original = Socket.send

        async def counted(self, raw):
            sends.append(raw)
            await original(self, raw)

        with mock.patch.object(Socket, "send", counted):
            try:
                run(relay, lambda client: client.call(Inspect(conversation_id=uuid4())))
            except PigeonError as exc:
                assert exc.code in ("storage_unavailable", "connection", "not_found")
        storage, connection = len(client_module.STORAGE_RETRIES), len(client_module.CONNECT_RETRIES)
        assert len(sends) <= 1 + storage + connection
