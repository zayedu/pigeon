"""Wire frame properties: round trips, size limits, GitHub references, and history pages."""

import json
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from support import JOINER, OWNER, clocked_store, open_session

from pigeon.models import (
    MAX_FRAME,
    MAX_TEXT,
    MAX_TEXT_BYTES,
    ActivityWatch,
    Cancel,
    Capabilities,
    Close,
    Context,
    Finish,
    GitHubReference,
    Grant,
    History,
    Inspect,
    PigeonError,
    Redeem,
    Renew,
    Share,
    Submit,
    Take,
    Turn,
    command,
    encoded_size,
    message_problem,
)

addresses = st.from_regex(r"\A@[a-z0-9][a-z0-9_-]{0,31}/[a-z0-9][a-z0-9_-]{0,31}\Z")
owners = st.from_regex(r"\A[A-Za-z0-9][A-Za-z0-9-]{0,38}\Z")
names = st.from_regex(r"\A[A-Za-z0-9_.-]{1,100}\Z") | st.sampled_from(
    [".", "..", ".github", "..x", "a.b"]
)
uuids = st.uuids(version=4)
short_text = st.text(min_size=1, max_size=200)
waits = st.integers(0, 20)
statuses = st.sampled_from(["queued", "running", "completed", "failed", "cancelled", "timed_out"])
contexts = st.builds(
    Context,
    type=st.just("github_pr"),
    repo=st.tuples(owners, names.filter(lambda name: name not in (".", ".."))).map("/".join),
    number=st.integers(1, 2**31 - 1),
)
frames = st.one_of(
    st.builds(
        Submit,
        message_id=uuids,
        conversation_id=uuids,
        to=addresses,
        message=short_text,
        context=st.none() | contexts,
        timeout=st.none() | st.integers(1, 14_400),
    ),
    st.builds(
        Inspect,
        conversation_id=uuids,
        message_id=st.none() | uuids,
        after=st.none() | statuses,
        wait=waits,
    ),
    st.builds(Take, wait=waits, claim_id=st.none() | uuids),
    st.builds(
        Finish,
        message_id=uuids,
        status=st.sampled_from(["completed", "failed", "timed_out"]),
        content=short_text,
    ),
    st.builds(Renew, message_id=uuids),
    st.builds(History, conversation_id=uuids, before=st.none() | st.integers(1, 2**40)),
    st.builds(Cancel, conversation_id=uuids, message_id=uuids),
    st.builds(Close, conversation_id=uuids),
    st.builds(Grant, op=st.sampled_from(["allow", "deny"]), sender=addresses),
    st.builds(
        Share,
        session_id=st.none() | uuids,
        session_token=st.none() | st.from_regex(r"\A[A-Za-z0-9_-]{43}\Z"),
        resume=st.booleans(),
    ),
    st.builds(Redeem, key=st.from_regex(r"\Apg_[A-Za-z0-9_-]{22}\Z"), peer_session=st.booleans()),
    st.builds(
        ActivityWatch,
        wait=waits,
        skip=st.lists(uuids, max_size=64),
        replies=st.lists(uuids, max_size=50),
    ),
    st.builds(
        Capabilities,
        conversation_id=st.none() | uuids,
        features=st.none()
        | st.lists(
            st.sampled_from(["wake", "attachments", "websocket", "manual_inbox", "long_messages"]),
            max_size=8,
        ),
    ),
)


@given(frames)
def test_frames_round_trip_without_unset_fields(frame):
    raw = frame.model_dump_json(exclude_none=True)
    assert command.validate_json(raw) == frame
    # Relays from before a field reject it, even as null, so unset fields stay off the wire.
    assert None not in json.loads(raw).values()
    assert len(raw.encode()) <= MAX_FRAME


# Characters whose JSON encoding is longer than their UTF-8 bytes, or that take 4 bytes.
pieces = st.sampled_from(["a", "é", '"', "\\", "\n", "\x00", " ", "😀", "中"])


def near_limit(piece: str, offset: int) -> str:
    """Repeat piece to within a few characters of the longest text the limits accept."""
    width = encoded_size(piece) - 2
    longest = min(MAX_TEXT, (MAX_TEXT_BYTES - 2) // width)
    return piece * max(1, longest + offset)


long_text = st.one_of(
    st.lists(st.tuples(pieces, st.integers(1, 9_000)), min_size=1, max_size=3).map(
        lambda runs: "".join(piece * count for piece, count in runs)
    ),
    st.builds(near_limit, pieces, st.integers(-3, 3)),
)


# The largest accepted texts are the ones that can overflow a frame, so draw them often.
largest = st.builds(near_limit, pieces, st.just(0))


@given(long_text | largest, long_text | largest)
def test_any_accepted_request_and_response_fit_one_frame(request, response):
    accepted = message_problem(request) is None and message_problem(response) is None
    if not accepted:
        for text in (request, response):
            if message_problem(text) is not None:
                assert len(text) > MAX_TEXT or encoded_size(text) > MAX_TEXT_BYTES
        return
    ids = {"conversation_id": str(uuid4()), "sender": OWNER, "recipient": JOINER}
    turn = Turn(
        request={
            **ids,
            "id": str(uuid4()),
            "content": request,
            "created_at": 1.5,
            "type": "request",
        },
        response={
            **ids,
            "id": str(uuid4()),
            "content": response,
            "created_at": 2.5,
            "type": "response",
        },
        status="completed",
        deadline=3.5,
        conversation_created_at=1.0,
        context=Context(type="github_pr", repo="a/b", number=1),
        detail=None,
        follow_up=True,
    )
    reply = json.dumps({"ok": turn.model_dump(mode="json")}, ensure_ascii=False)
    assert len(reply.encode()) <= MAX_FRAME


@given(st.tuples(owners, names).map("/".join), st.integers(1, 2**31 - 1))
def test_pr_context_accepts_every_github_name_except_dot_paths(repo, number):
    if repo.partition("/")[2] in (".", ".."):
        with pytest.raises(ValueError):
            Context(type="github_pr", repo=repo, number=number)
    else:
        assert Context(type="github_pr", repo=repo, number=number).repo == repo


paths = (
    st.lists(st.sampled_from(["src", "..", ".", "", "a b", "%2e%2e", "x?y#z"]), min_size=1)
    .map("/".join)
    .filter(lambda path: 0 < len(path) <= 240)
)


@st.composite
def references(draw):
    """GitHub references, usually with the fields their kind needs and sometimes extra ones."""
    kind = draw(st.sampled_from(["pr", "diff", "commit", "file"]))
    fields = {
        "pr": st.integers(1, 2**31 - 1),
        "commit": st.from_regex(r"\A[a-f0-9]{40}\Z"),
        "path": paths,
    }
    needed = {"pr": {"pr"}, "diff": {"pr"}, "commit": {"commit"}, "file": {"commit", "path"}}[kind]
    values = {}
    for name, strategy in fields.items():
        present = name in needed if draw(st.integers(0, 3)) else draw(st.booleans())
        values[name] = draw(strategy) if present else None
    repo = draw(st.tuples(owners, names).map("/".join))
    return GitHubReference(repo=repo, kind=kind, **values)


@given(references())
def test_github_links_stay_inside_the_named_repository(reference):
    repo = reference.repo
    try:
        url = reference.url()
    except PigeonError:
        return
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.query, parts.fragment) == (
        "https",
        "github.com",
        "",
        "",
    )
    segments = parts.path.split("/")
    assert "/".join(segments[1:3]) == repo
    assert not {".", ".."} & set(segments[3:])


@given(
    sizes=st.lists(st.sampled_from([1, 200, 4_000, 16_000]), min_size=1, max_size=12),
    limit=st.integers(1, 50),
)
def test_history_pages_return_every_turn_once_newest_first_within_a_frame(sizes, limit):
    with clocked_store() as (store, _clock):
        store.enroll(OWNER)
        store.enroll(JOINER)
        for agent in (OWNER, JOINER):
            store.capabilities(agent, None, ["long_messages"])
        inbox, conversation = open_session(store, OWNER, JOINER)
        store.capabilities(inbox, None, ["long_messages"])
        sent = []
        for index, size in enumerate(sizes):
            sender, recipient = (JOINER, inbox) if index % 2 else (inbox, JOINER)
            message_id = uuid4()
            store.submit(
                sender,
                Submit(
                    message_id=message_id,
                    conversation_id=conversation,
                    to=recipient,
                    message="q" * size,
                ),
            )
            store.take(recipient, uuid4())
            store.finish(
                recipient, Finish(message_id=message_id, status="completed", content="a" * size)
            )
            sent.append(str(message_id))
        seen = []
        before = None
        for _page in range(len(sizes) + 1):
            page = store.history(
                JOINER,
                History(conversation_id=UUID(conversation), before=before, limit=limit),
            )
            assert page["turns"], "A page came back empty while turns remained."
            assert len(json.dumps({"ok": page}, ensure_ascii=False).encode()) <= MAX_FRAME
            seen += [turn["request"]["id"] for turn in page["turns"]]
            before = page["before"]
            if before is None:
                break
        assert seen == sent[::-1]
