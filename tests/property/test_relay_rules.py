"""Relay rules for invitations, legacy grants, queue timeouts, and attachment quotas."""

import secrets
from uuid import uuid4

from hypothesis import given, settings
from hypothesis import strategies as st
from support import JOINER, OUTSIDER, OWNER, clocked_store, open_session

from pigeon.models import (
    MANUAL_QUEUE_TIMEOUT,
    MAX_ATTACHMENT,
    QUEUE_TIMEOUT,
    Finish,
    PigeonError,
    Submit,
)

OTHER = "@dave/agent"


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["owner", "inbox", JOINER, OUTSIDER, OTHER]),
            st.booleans(),
            st.sampled_from([0, 0, 1_800, 3_601]),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_an_invitation_binds_one_joiner_to_one_conversation(attempts):
    with clocked_store() as (store, clock):
        for agent in (OWNER, JOINER, OUTSIDER, OTHER):
            store.enroll(agent)
        shared = store.share(OWNER, uuid4(), secrets.token_urlsafe(32))
        inbox, expires = shared["address"], shared["expires_at"]
        names = {"owner": OWNER, "inbox": inbox}
        joiner = None
        conversation = None
        for who, peer_session, elapsed in attempts:
            clock.now += elapsed
            agent = names.get(who, who)
            try:
                joined = store.redeem(agent, shared["key"], peer_session)
            except PigeonError as exc:
                assert exc.code == "invalid_key"
                # Older clients redeem without peer_session, even from the sharing account.
                assert (
                    clock.now >= expires
                    or joiner not in (None, agent)
                    or (peer_session and agent in (OWNER, inbox))
                ), f"{agent} was refused a key it may redeem."
                continue
            assert clock.now < expires, "An expired invitation accepted a member."
            if peer_session:
                # The chat that shared the key, or its account, can never join it.
                assert agent not in (OWNER, inbox)
            assert joiner in (None, agent), f"{agent} joined after {joiner}."
            joiner = agent
            assert joined["address"] == inbox
            if "conversation_id" in joined:
                assert conversation in (None, joined["conversation_id"])
                conversation = joined["conversation_id"]
            elif conversation is not None:
                raise AssertionError("A repeated redeem lost the session's conversation.")


@given(
    st.lists(
        st.one_of(
            st.tuples(st.sampled_from(["allow", "deny"])),
            st.tuples(st.just("send")),
            st.tuples(st.just("answer")),
        ),
        max_size=12,
    )
)
def test_a_legacy_conversation_accepts_a_turn_only_while_the_grant_stands(ops):
    with clocked_store() as (store, _clock):
        for agent in (OWNER, JOINER):
            store.enroll(agent)
        conversation = uuid4()
        granted = False
        active = None
        for op in ops:
            if op[0] in ("allow", "deny"):
                store.grant(OWNER, JOINER, op[0] == "allow")
                granted = op[0] == "allow"
                if not granted:
                    active = None
                continue
            if op[0] == "answer":
                if active is not None:
                    store.take(OWNER, uuid4())
                    store.finish(OWNER, Finish(message_id=active, status="completed", content="a"))
                    active = None
                continue
            message_id = uuid4()
            frame = Submit(
                message_id=message_id, conversation_id=conversation, to=OWNER, message="q"
            )
            try:
                store.submit(JOINER, frame)
            except PigeonError as exc:
                assert not granted or active is not None, exc
                continue
            assert granted and active is None
            active = message_id
        with store.transaction(write=False) as db:
            live = db.execute(
                "SELECT COUNT(*) AS n FROM turns WHERE status IN ('queued', 'running')"
            ).fetchone()["n"]
        # Revoking the grant cancels the legacy turn it allowed.
        assert live == (1 if active is not None else 0)


@given(
    features=st.none() | st.lists(st.sampled_from(["wake", "attachments", "long_messages"])),
    age=st.sampled_from([0, 30, 59, 60, 61, 600]),
    timeout=st.none() | st.integers(1, 14_400),
)
def test_a_request_waits_longer_for_a_chat_that_cannot_wake(features, age, timeout):
    with clocked_store() as (store, clock):
        for agent in (OWNER, JOINER):
            store.enroll(agent)
        inbox, conversation = open_session(store, OWNER, JOINER)
        if features is not None:
            store.capabilities(inbox, None, features)
        clock.now += age
        frame = Submit(
            message_id=uuid4(),
            conversation_id=conversation,
            to=inbox,
            message="q",
            timeout=timeout,
        )
        turn = store.submit(JOINER, frame)
        wakes = features is not None and "wake" in features and age < 60
        chosen = timeout or (QUEUE_TIMEOUT if wakes else MANUAL_QUEUE_TIMEOUT)
        assert turn["deadline"] == clock.now + chosen
        # A retry that leaves the timeout unset accepts the one the relay chose.
        retry = frame.model_copy(update={"timeout": None})
        assert store.submit(JOINER, retry)["request"]["id"] == str(frame.message_id)


KIB = 1024
OWNERS = ("@a_b/one", "@a_b/two", "@axb/one")


@settings(max_examples=20)
@given(
    uploads=st.lists(
        st.tuples(st.sampled_from(OWNERS), st.sampled_from([1, 256 * KIB, MAX_ATTACHMENT])),
        max_size=12,
    ),
    prior=st.tuples(st.integers(0, 16), st.integers(0, 16)),
)
def test_attachment_quotas_count_each_account_exactly(uploads, prior):
    """Account "@a_b" must not be charged for "@axb", whose name matches it as a LIKE pattern."""
    with clocked_store() as (store, _clock):
        store.enroll(JOINER)
        store.capabilities(JOINER, None, ["attachments"])
        chats = {}
        for owner in OWNERS:
            store.enroll(owner)
            inbox, conversation = open_session(store, owner, JOINER)
            store.capabilities(inbox, None, ["attachments"])
            chats[owner] = (inbox, conversation)
        # Earlier uploads in other sessions. "@axb" has rows from a relay that predates
        # uploader records, which count for both members of their session.
        stored = {}
        for (owner, recorded), count in zip(
            (("@a_b/one", True), ("@axb/one", False)), prior, strict=True
        ):
            _inbox, archive = open_session(store, owner, JOINER)
            with store.transaction() as db:
                for _ in range(count):
                    attachment = str(uuid4())
                    db.execute(
                        "INSERT INTO attachments VALUES (?, ?, 'old.bin', '', ?, ?)",
                        (attachment, archive, 2e9, b"x" * MAX_ATTACHMENT),
                    )
                    if recorded:
                        db.execute(
                            "INSERT INTO attachment_uploaders VALUES (?, ?)",
                            (attachment, owner.partition("/")[0]),
                        )
            stored[owner.partition("/")[0]] = [MAX_ATTACHMENT] * count
        sessions = dict.fromkeys(OWNERS, 0)
        for owner, size in uploads:
            inbox, conversation = chats[owner]
            used = stored[owner.partition("/")[0]]
            try:
                store.upload_attachment(inbox, conversation, "f.bin", b"x" * size)
            except PigeonError as exc:
                assert exc.code == "limit"
                assert (
                    sessions[owner] >= 8
                    or len(used) >= 32
                    or sum(used) + size > 16 * MAX_ATTACHMENT
                ), "An upload within every quota was refused."
                continue
            used.append(size)
            sessions[owner] += 1
            assert sessions[owner] <= 8
            assert sum(used) <= 16 * MAX_ATTACHMENT


@given(
    st.lists(
        st.tuples(
            st.integers(0, 2),
            st.sampled_from(["share", "share", "resume"]),
            st.booleans(),
            st.sampled_from([0, 0, 1_800, 3_601]),
        ),
        min_size=1,
        max_size=16,
    )
)
def test_a_chat_keeps_one_inbox_across_shares_resumes_and_expiry(ops):
    with clocked_store() as (store, clock):
        store.enroll(OWNER)
        store.enroll(JOINER)
        chats = [(uuid4(), secrets.token_urlsafe(32)) for _ in range(3)]
        inboxes: dict[int, str] = {}
        newest_key = None
        for chat, action, own_token, elapsed in ops:
            clock.now += elapsed
            session_id, token = chats[chat]
            if not own_token:
                token = secrets.token_urlsafe(32)
            try:
                shared = store.share(OWNER, session_id, token, action == "resume")
            except PigeonError as exc:
                if chat not in inboxes:
                    assert action == "resume" and exc.code == "not_found"
                else:
                    # Another installation cannot take over this chat's inbox.
                    assert not own_token and exc.code == "forbidden"
                continue
            assert own_token or chat not in inboxes
            if chat not in inboxes:
                chats[chat] = (session_id, token)
            assert inboxes.setdefault(chat, shared["address"]) == shared["address"]
            if action == "share":
                newest_key = shared["key"], shared["expires_at"]
        assert len(set(inboxes.values())) == len(inboxes)
        if newest_key is not None and clock.now < newest_key[1]:
            # The newest key works even after earlier keys for the chat were retired.
            joined = store.redeem(JOINER, newest_key[0], peer_session=True)
            assert joined["address"] in inboxes.values()
