"""Stateful properties of invitation sessions, driven against the relay store.

Two sessions share the joiner and the owner's account, so routing mistakes between
chats of one account show up. A third agent probes both sessions from outside.
"""

from uuid import UUID, uuid4

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from support import JOINER, OUTSIDER, OWNER, clocked_store, open_session

from pigeon.models import (
    ACTIVE,
    LEASE,
    MAX_RUN,
    Cancel,
    Finish,
    History,
    Inspect,
    PigeonError,
    Renew,
    Submit,
)

NEXT = {
    "queued": {"queued", "running", "cancelled", "timed_out"},
    "running": {"running", "completed", "failed", "cancelled", "timed_out"},
}
text = st.text(min_size=1, max_size=40)
# Indexes into Sessions.agents. Members of a session are drawn more often than outsiders.
agents = st.one_of(st.sampled_from([1, 3, 4]), st.integers(0, 4))


class Sessions(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.context = clocked_store()
        self.store, self.clock = self.context.__enter__()
        for agent in (OWNER, JOINER, OUTSIDER):
            self.store.enroll(agent)
        self.sessions = []
        for _ in range(2):
            inbox, conversation = open_session(self.store, OWNER, JOINER)
            self.sessions.append({"members": (inbox, JOINER), "id": conversation, "closed": False})
        self.agents = [OWNER, JOINER, OUTSIDER] + [s["members"][0] for s in self.sessions]
        # message ID -> what was submitted and every status observed for it.
        self.turns: dict[str, dict] = {}
        self.claims: dict[str, tuple[str, str]] = {}
        self.claim_tokens: dict[str, str] = {}

    def teardown(self):
        self.context.__exit__(None, None, None)

    def rows(self) -> dict[str, dict]:
        with self.store.transaction(write=False) as db:
            found = db.execute(
                "SELECT id, conversation_id, status, claim_token, claimed_at, deadline FROM turns"
            ).fetchall()
        return {row["id"]: dict(row) for row in found}

    def statuses(self) -> dict[str, str]:
        return {message_id: row["status"] for message_id, row in self.rows().items()}

    def row(self, message_id):
        return self.rows()[message_id]

    def observe(self, turn: dict):
        record = self.turns[turn["request"]["id"]]
        record["statuses"].append(turn["status"])

    def active(self, session, rows=None) -> str | None:
        rows = self.rows() if rows is None else rows
        found = [
            message_id
            for message_id, row in rows.items()
            if row["conversation_id"] == session["id"] and row["status"] in ACTIVE
        ]
        assert len(found) <= 1, "A conversation holds more than one active turn."
        return found[0] if found else None

    @rule(session=st.integers(0, 1), side=st.integers(0, 1), message=text)
    def submit(self, session, side, message):
        session = self.sessions[session]
        sender, recipient = session["members"][side], session["members"][1 - side]
        active = self.active(session)
        frame = Submit(
            message_id=uuid4(), conversation_id=session["id"], to=recipient, message=message
        )
        try:
            turn = self.store.submit(sender, frame)
        except PigeonError as exc:
            if session["closed"]:
                assert exc.code == "forbidden"
                return
            # Either member may send whenever no turn is active, even after the invite expired.
            assert active is not None, f"{sender} could not send into an idle session: {exc}"
            assert exc.code == "turn_active"
            active_sender = self.turns[active]["sender"]
            assert exc.data["message_id"] == active
            assert exc.data["direction"] == ("outgoing" if active_sender == sender else "incoming")
            return
        assert not session["closed"] and active is None
        assert turn["status"] == "queued"
        assert (turn["request"]["sender"], turn["request"]["recipient"]) == (sender, recipient)
        self.turns[str(frame.message_id)] = {
            "frame": frame,
            "sender": sender,
            "recipient": recipient,
            "session": session,
            "statuses": ["queued"],
        }

    @precondition(lambda self: self.turns)
    @rule(data=st.data(), same=st.booleans(), message=text)
    def resubmit(self, data, same, message):
        message_id = data.draw(st.sampled_from(list(self.turns)))
        record = self.turns[message_id]
        frame = record["frame"]
        if not same:
            if message == frame.message:
                return
            frame = frame.model_copy(update={"message": message})
        try:
            turn = self.store.submit(record["sender"], frame)
        except PigeonError as exc:
            assert not same and exc.code == "conflict"
            return
        # A retry with the original payload returns the original turn, never a new one.
        assert same and turn["request"]["id"] == message_id
        self.observe(turn)

    @rule(agent=agents, retry=st.booleans())
    def take(self, agent, retry):
        agent = self.agents[agent]
        previous = [c for c, (owner, _) in self.claims.items() if owner == agent]
        claim_id = previous[-1] if retry and previous else str(uuid4())
        expected = self.store.next_message(agent)
        turn = self.store.take(agent, UUID(claim_id))
        if claim_id in self.claims:
            # Retrying a claim returns the turn that claim took, whatever its state now.
            assert turn is not None and turn["request"]["id"] == self.claims[claim_id][1]
            self.observe(turn)
            return
        if turn is None:
            assert expected is None, "A queued request stayed hidden from take."
            return
        message_id = turn["request"]["id"]
        assert expected is not None and message_id == expected["message_id"]
        assert turn["status"] == "running"
        assert self.turns[message_id]["recipient"] == agent
        assert self.turns[message_id]["statuses"][-1] == "queued"
        self.claims[claim_id] = (agent, message_id)
        self.observe(turn)

    @precondition(lambda self: self.turns)
    @rule(data=st.data(), agent=agents, message=text)
    def finish(self, data, agent, message):
        message_id = data.draw(st.sampled_from(list(self.turns)))
        agent = self.agents[agent]
        record = self.turns[message_id]
        before = self.row(message_id)["status"]
        frame = Finish(message_id=UUID(message_id), status="completed", content=message)
        try:
            turn = self.store.finish(agent, frame)
        except PigeonError as exc:
            assert agent != record["recipient"] or before == "queued", exc
            return
        assert agent == record["recipient"]
        self.observe(turn)

    @precondition(lambda self: self.turns)
    @rule(data=st.data(), agent=agents)
    def cancel(self, data, agent):
        message_id = data.draw(st.sampled_from(list(self.turns)))
        agent = self.agents[agent]
        record = self.turns[message_id]
        frame = Cancel(conversation_id=record["session"]["id"], message_id=UUID(message_id))
        try:
            turn = self.store.inspect(agent, frame)
        except PigeonError:
            assert agent != record["sender"]
            return
        assert agent == record["sender"]
        self.observe(turn)

    @precondition(lambda self: self.turns)
    @rule(data=st.data(), agent=agents)
    def renew(self, data, agent):
        message_id = data.draw(st.sampled_from(list(self.turns)))
        agent = self.agents[agent]
        try:
            turn = self.store.renew(agent, Renew(message_id=UUID(message_id)))
        except PigeonError:
            return
        assert agent == self.turns[message_id]["recipient"]
        self.observe(turn)

    @rule(seconds=st.sampled_from([1, 60, 299, 301, LEASE, 3_601, 7_201]))
    def wait(self, seconds):
        self.clock.now += seconds
        self.store.expire()

    @rule(session=st.integers(0, 1), side=st.integers(0, 1))
    def close(self, session, side):
        session = self.sessions[session]
        self.store.close(session["members"][side], session["id"])
        session["closed"] = True

    @rule(agent=st.sampled_from([JOINER, OWNER]), allow=st.booleans())
    def change_grant(self, agent, allow):
        # A pairwise grant never touches an invitation session's turns.
        before = self.statuses()
        for session in self.sessions:
            inbox = session["members"][0]
            recipient, sender = (agent, inbox) if agent == JOINER else (inbox, JOINER)
            try:
                self.store.grant(recipient, sender, allow)
            except PigeonError:
                pass
        after = self.statuses()
        assert before == after

    @rule(session=st.integers(0, 1), outsider=st.sampled_from([OWNER, OUTSIDER, "other_inbox"]))
    def probe_from_outside(self, session, outsider):
        index = session
        session = self.sessions[index]
        if outsider == "other_inbox":
            # The owner's other chat uses the same account but is not in this session.
            outsider = self.sessions[1 - index]["members"][0]
        before = self.statuses()
        ids = [m for m, r in self.turns.items() if r["session"] is session] or [str(uuid4())]
        conversation = UUID(session["id"])
        attempts = [
            lambda: self.store.inspect(outsider, Inspect(conversation_id=conversation)),
            lambda: self.store.history(outsider, History(conversation_id=conversation)),
            lambda: self.store.close(outsider, session["id"]),
            lambda: self.store.capabilities(outsider, session["id"], None),
        ]
        for member in session["members"]:
            attempts.append(
                lambda member=member: self.store.submit(
                    outsider,
                    Submit(
                        message_id=uuid4(), conversation_id=conversation, to=member, message="x"
                    ),
                )
            )
        for message_id in ids:
            attempts += [
                lambda m=message_id: self.store.inspect(
                    outsider, Cancel(conversation_id=conversation, message_id=UUID(m))
                ),
                lambda m=message_id: self.store.finish(
                    outsider, Finish(message_id=UUID(m), status="completed", content="x")
                ),
                lambda m=message_id: self.store.renew(outsider, Renew(message_id=UUID(m))),
            ]
        for attempt in attempts:
            try:
                result = attempt()
            except PigeonError as exc:
                assert exc.code in ("not_found", "forbidden"), exc
            else:
                raise AssertionError(f"{outsider} reached session {session['id']}: {result}")
        claim_id = uuid4()
        taken = self.store.take(outsider, claim_id)
        assert taken is None or taken["request"]["conversation_id"] != session["id"]
        if taken is not None:
            self.claims[str(claim_id)] = (outsider, taken["request"]["id"])
            self.observe(taken)
        after = self.statuses()
        if taken is not None:
            after[taken["request"]["id"]] = before[taken["request"]["id"]]
        assert before == after

    @invariant()
    def store_holds_session_invariants(self):
        rows = self.rows()
        for session in self.sessions:
            self.active(session, rows)
        for message_id, record in self.turns.items():
            row = rows[message_id]
            record["statuses"].append(row["status"])
            for earlier, later in zip(record["statuses"], record["statuses"][1:], strict=False):
                assert later in NEXT.get(earlier, {earlier}), (
                    f"{message_id} went from {earlier} to {later}"
                )
            del record["statuses"][:-1]
            if row["claim_token"] is None:
                continue
            first = self.claim_tokens.setdefault(message_id, row["claim_token"])
            assert row["claim_token"] == first, f"{message_id} was claimed twice."
            if row["status"] in ACTIVE:
                assert row["deadline"] <= row["claimed_at"] + MAX_RUN


TestSessions = Sessions.TestCase
TestSessions.settings = settings(stateful_step_count=30)
