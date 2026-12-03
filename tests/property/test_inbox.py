"""Properties of one chat's inbox across several sessions: order, visibility, and wake data."""

from uuid import UUID, uuid4

from hypothesis import given
from hypothesis import strategies as st
from support import JOINER, OWNER, clocked_store, open_session

from pigeon.db import token_hash
from pigeon.models import ActivityWatch, Finish, PigeonError, Submit

operations = st.lists(
    st.one_of(
        st.tuples(st.just("ask"), st.integers(0, 2), st.text(min_size=1, max_size=30)),
        st.tuples(st.just("take")),
        st.tuples(st.just("answer")),
        # A hosted relay has no sweeper, so a deadline can pass before anything expires it.
        st.tuples(st.just("wait"), st.sampled_from([10, 299, 301, 601, 7_201]), st.booleans()),
    ),
    max_size=20,
)


def leaves(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    else:
        yield value


def identifier_or_number(value) -> bool:
    if value is None or isinstance(value, int | float):
        return True
    try:
        UUID(value)
    except (TypeError, ValueError):
        return False
    return True


@given(operations)
def test_take_and_wake_follow_the_oldest_live_queued_request(ops):
    with clocked_store() as (store, clock):
        store.enroll(OWNER)
        token = store.enroll(JOINER)
        sessions = [open_session(store, OWNER, JOINER) for _ in range(3)]
        queued: list[tuple[str, float]] = []
        running: list[str] = []
        for op in ops:
            now = clock.now
            queued = [(message_id, deadline) for message_id, deadline in queued if deadline > now]
            if op[0] == "ask":
                inbox, conversation = sessions[op[1]]
                message_id = uuid4()
                try:
                    turn = store.submit(
                        inbox,
                        Submit(
                            message_id=message_id,
                            conversation_id=conversation,
                            to=JOINER,
                            message=op[2],
                        ),
                    )
                except PigeonError as exc:
                    assert exc.code == "turn_active"
                    continue
                queued.append((str(message_id), turn["deadline"]))
            elif op[0] == "take":
                turn = store.take(JOINER, uuid4())
                # A claimed request never hides a newer queued one.
                expected = queued[0][0] if queued else None
                assert (turn["request"]["id"] if turn else None) == expected
                if turn:
                    queued.pop(0)
                    running.append(expected)
            elif op[0] == "answer" and running:
                store.finish(
                    JOINER,
                    Finish(message_id=UUID(running.pop(0)), status="completed", content="ok"),
                )
            elif op[0] == "wait":
                clock.now += op[1]
                if op[2]:
                    store.expire()
            expected = queued[0][0] if queued and queued[0][1] > clock.now else None
            notice = store.next_message(JOINER)
            assert (notice["message_id"] if notice else None) == expected
            activity = store.watch_activity(JOINER, ActivityWatch(wait=0), token_hash(token))
            assert ((activity or {}).get("incoming") or {}).get("id") == expected
            # Wake metadata carries IDs and deadlines, never what the peer wrote.
            for payload in (notice, activity):
                assert set(payload or {}) <= {"message_id", "deadline", "incoming", "replies"}
                assert all(identifier_or_number(leaf) for leaf in leaves(payload))


@given(
    st.lists(st.sampled_from(["queued", "running", "completed", "cancelled"]), max_size=3),
    st.sampled_from([0, 299, 301, 601]),
)
def test_activity_watch_reports_a_sent_request_once_it_is_terminal_or_past_due(states, elapsed):
    with clocked_store() as (store, clock):
        token = store.enroll(OWNER)
        store.enroll(JOINER)
        asked = []
        for state in states:
            inbox, conversation = open_session(store, OWNER, JOINER)
            message_id = uuid4()
            store.submit(
                JOINER,
                Submit(message_id=message_id, conversation_id=conversation, to=inbox, message="q"),
            )
            if state != "queued":
                store.take(inbox, uuid4())
            if state == "completed":
                store.finish(inbox, Finish(message_id=message_id, status="completed", content="a"))
            if state == "cancelled":
                store.close(JOINER, conversation)
            asked.append(str(message_id))
        clock.now += elapsed
        with store.transaction(write=False) as db:
            rows = db.execute("SELECT id, status, deadline FROM turns").fetchall()
        done = {
            row["id"]
            for row in rows
            if row["status"] not in ("queued", "running") or row["deadline"] <= clock.now
        }
        frame = ActivityWatch(wait=0, replies=[UUID(item) for item in asked])
        activity = store.watch_activity(
            JOINER, frame, token_hash(store.enroll(JOINER, rotate=True))
        )
        reported = {row["id"] for row in (activity or {}).get("replies", [])}
        assert reported == done
        # The other chat never sees the joiner's requests as its own replies.
        other = store.watch_activity(OWNER, frame, token_hash(token))
        assert not (other or {}).get("replies")
