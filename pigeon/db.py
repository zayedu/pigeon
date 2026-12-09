import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from .models import (
    ACTIVE,
    LEASE,
    LEGACY_TEXT,
    MANUAL_QUEUE_TIMEOUT,
    MAX_ATTACHMENT,
    MAX_FRAME,
    MAX_LARGE_ATTACHMENT,
    MAX_RUN,
    QUEUE_TIMEOUT,
    ActivityWatch,
    Cancel,
    Finish,
    History,
    Inspect,
    PigeonError,
    Renew,
    Submit,
    address,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    address TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS grants (
    recipient TEXT REFERENCES agents NOT NULL,
    sender TEXT REFERENCES agents NOT NULL,
    PRIMARY KEY (recipient, sender)
);
CREATE TABLE IF NOT EXISTS signup_limits (
    source TEXT PRIMARY KEY,
    day INTEGER NOT NULL,
    count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS session_shares (
    recipient TEXT PRIMARY KEY REFERENCES agents,
    owner TEXT NOT NULL REFERENCES agents,
    key_hash TEXT NOT NULL UNIQUE,
    expires_at REAL NOT NULL,
    reviewer TEXT REFERENCES agents
);
CREATE INDEX IF NOT EXISTS shares_by_owner ON session_shares(owner, expires_at);
CREATE TABLE IF NOT EXISTS shared_chats (
    owner TEXT NOT NULL REFERENCES agents,
    id TEXT NOT NULL,
    recipient TEXT NOT NULL UNIQUE REFERENCES session_shares,
    PRIMARY KEY (owner, id)
);
CREATE TABLE IF NOT EXISTS chat_invites (
    key_hash TEXT PRIMARY KEY,
    recipient TEXT NOT NULL REFERENCES session_shares,
    expires_at REAL NOT NULL,
    reviewer TEXT REFERENCES agents
);
CREATE INDEX IF NOT EXISTS chat_invites_by_recipient ON chat_invites(recipient, expires_at);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    sender TEXT REFERENCES agents NOT NULL,
    recipient TEXT REFERENCES agents NOT NULL,
    created_at REAL NOT NULL,
    context TEXT,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    conversation_id TEXT REFERENCES conversations NOT NULL,
    request TEXT NOT NULL,
    submitted_context TEXT,
    timeout INTEGER NOT NULL,
    created_at REAL NOT NULL,
    deadline REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    response_id TEXT,
    response TEXT,
    responded_at REAL,
    detail TEXT,
    claimed_at REAL,
    claim_token TEXT
);
CREATE INDEX IF NOT EXISTS conversation_turns ON turns(conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS conversations_by_recipient ON conversations(recipient);
CREATE INDEX IF NOT EXISTS active_turns ON turns(status, deadline)
    WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS chat_capabilities (
    agent TEXT PRIMARY KEY REFERENCES agents,
    features TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations,
    filename TEXT NOT NULL,
    digest TEXT NOT NULL,
    expires_at REAL NOT NULL,
    data BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS attachment_expiry ON attachments(expires_at);
CREATE TABLE IF NOT EXISTS attachment_uploaders (
    attachment_id TEXT PRIMARY KEY REFERENCES attachments(id) ON DELETE CASCADE,
    account TEXT NOT NULL
);
"""

MIGRATIONS = (
    "ALTER TABLE turns ADD COLUMN sender TEXT",
    "ALTER TABLE turns ADD COLUMN recipient TEXT",
    "ALTER TABLE chat_invites ADD COLUMN conversation_id TEXT",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_open_turn
       ON turns(conversation_id) WHERE status IN ('queued', 'running')""",
    "ALTER TABLE conversations ADD COLUMN closed INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE turns ADD COLUMN claimed_at REAL",
    "ALTER TABLE turns ADD COLUMN claim_token TEXT",
    """CREATE INDEX IF NOT EXISTS queued_by_recipient ON turns(recipient)
       WHERE status='queued'""",
    # Entries are (conversation_id, rowid), so history pages read in turn order.
    "CREATE INDEX IF NOT EXISTS turns_by_conversation ON turns(conversation_id)",
    """CREATE INDEX IF NOT EXISTS turns_by_claim ON turns(claim_token)
       WHERE claim_token IS NOT NULL""",
    # With conversations_by_recipient, lets "sender=? OR recipient=?" skip a table scan.
    "CREATE INDEX IF NOT EXISTS conversations_by_sender ON conversations(sender)",
    "CREATE INDEX IF NOT EXISTS invites_by_conversation ON chat_invites(conversation_id)",
)

INVALID_KEY = "This session key is invalid, expired, or in use."
UNAVAILABLE = "Recipient is unavailable or has not allowed you."
QUEUE_EXPIRED = "Deadline elapsed before the recipient claimed the request."
LEASE_EXPIRED = "Execution lease elapsed before an answer. Execution outcome is unknown."
# Handles a stranger could use to pose as the relay or its operators.
RESERVED_USERNAMES = frozenset(
    {
        "admin",
        "api",
        "bot",
        "docs",
        "help",
        "mcp",
        "official",
        "pigeon",
        "relay",
        "root",
        "security",
        "status",
        "support",
        "system",
        "www",
    }
)

TURN = """
SELECT t.id, t.conversation_id, t.request, t.submitted_context, t.timeout, t.created_at,
       t.deadline, t.status, t.response_id, t.response, t.responded_at, t.detail,
       COALESCE(t.sender, c.sender) AS sender,
       COALESCE(t.recipient, c.recipient) AS recipient,
       t.claimed_at, t.claim_token, t.rowid AS seq,
       c.context, c.created_at AS conversation_created_at,
       EXISTS(SELECT 1 FROM turns earlier
              WHERE earlier.conversation_id=t.conversation_id AND earlier.rowid<t.rowid)
          AS follow_up
FROM turns t JOIN conversations c ON c.id = t.conversation_id
"""


def env_limit(name: str, default: int) -> int:
    """An operator-set limit from the environment, falling back to the default."""
    try:
        return max(0, int(os.environ.get(name, "")))
    except ValueError:
        return default


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def apply_schema(db):
    script = getattr(db, "executescript", None)
    if script:
        script(SCHEMA)
    else:
        for statement in SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
    for statement in MIGRATIONS:
        try:
            db.execute(statement)
        except (sqlite3.OperationalError, ValueError) as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def turn_by_id(db, message_id: str) -> dict:
    return render_turn(db.execute(TURN + " WHERE t.id=?", (message_id,)).fetchone())


def advertisement(db, agent: str):
    """The chat's advertised features and their expiry, or None."""
    row = db.execute(
        "SELECT features, expires_at FROM chat_capabilities WHERE agent=?", (agent,)
    ).fetchone()
    return (json.loads(row["features"]), row["expires_at"]) if row else None


def render_turn(row: sqlite3.Row) -> dict:
    request = {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "sender": row["sender"],
        "recipient": row["recipient"],
        "content": row["request"],
        "created_at": row["created_at"],
        "type": "request",
    }
    response = None
    if row["response_id"]:
        response = {
            "id": row["response_id"],
            "conversation_id": row["conversation_id"],
            "sender": row["recipient"],
            "recipient": row["sender"],
            "content": row["response"],
            "created_at": row["responded_at"],
            "type": "response" if row["status"] == "completed" else "error",
        }
    return {
        "request": request,
        "response": response,
        "conversation_created_at": row["conversation_created_at"],
        "context": json.loads(row["context"]) if row["context"] else None,
        "deadline": row["deadline"],
        "status": row["status"],
        "detail": row["detail"],
        "follow_up": bool(row["follow_up"]),
    }


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        if path.stat().st_mode & 0o077:
            raise PigeonError("database_permissions", f"Run chmod 600 on {path}.")
        self.path = path
        # A new connection parses the whole schema on its first query, so each
        # thread keeps one open.
        self.idle = threading.local()
        with self.transaction(write=False) as db:
            db.execute("PRAGMA journal_mode=WAL")
            apply_schema(db)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=1, autocommit=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def transaction(self, *, write: bool = True):
        db = getattr(self.idle, "db", None) or self.connect()
        self.idle.db = None
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.execute("COMMIT")
        except BaseException:
            try:
                if db.in_transaction:
                    db.execute("ROLLBACK")
            except sqlite3.Error:
                db.close()
            else:
                self.idle.db = db
            raise
        self.idle.db = db

    def enroll(self, name: str, *, rotate: bool = False) -> str:
        name = address.validate_python(name)
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            if rotate:
                count = db.execute(
                    "UPDATE agents SET token_hash=? WHERE address=?", (token_hash(token), name)
                ).rowcount
                if not count:
                    raise PigeonError("unknown_agent", "Agent is not registered.")
            else:
                if not db.execute(
                    "INSERT OR IGNORE INTO agents VALUES (?, ?)", (name, token_hash(token))
                ).rowcount:
                    raise PigeonError("registered", "Agent already exists. Use --rotate.")
        return token

    def signup(self, source: str, username: str) -> dict:
        day = int(time.time() // 86400)
        agent = f"@{username}/agent"
        token = secrets.token_urlsafe(32)
        if username in RESERVED_USERNAMES:
            raise PigeonError("username_taken", "That username is reserved.")
        limits = (
            (source, env_limit("PIGEON_IP_SIGNUP_LIMIT", 20)),
            ("all", env_limit("PIGEON_DAILY_SIGNUP_LIMIT", 5000)),
        )
        with self.transaction() as db:
            db.execute("DELETE FROM signup_limits WHERE day<?", (day,))
            for bucket, limit in limits:
                row = db.execute(
                    "SELECT count FROM signup_limits WHERE source=?", (bucket,)
                ).fetchone()
                if row and row["count"] >= limit:
                    raise PigeonError("rate_limited", "Signup limit reached. Try again tomorrow.")
                db.execute(
                    """INSERT INTO signup_limits VALUES (?, ?, 1)
                       ON CONFLICT(source) DO UPDATE SET count=count+1""",
                    (bucket, day),
                )
            if db.execute(
                "SELECT 1 FROM agents WHERE address >= ? AND address < ? LIMIT 1",
                (f"@{username}/", f"@{username}0"),
            ).fetchone():
                raise PigeonError("username_taken", "That username is already taken.")
            db.execute("INSERT INTO agents VALUES (?, ?)", (agent, token_hash(token)))
        return {"agent": agent, "token": token}

    def revoke(self, name: str):
        with self.transaction() as db:
            if not db.execute(
                "UPDATE agents SET token_hash=NULL WHERE address=?", (name,)
            ).rowcount:
                raise PigeonError("unknown_agent", "Agent is not registered.")
            db.execute(
                """UPDATE turns SET status='cancelled', detail='Agent credential revoked.'
                   WHERE status IN ('queued', 'running') AND conversation_id IN
                   (SELECT id FROM conversations WHERE sender=? OR recipient=?)""",
                (name, name),
            )

    def authenticate(self, digest: str) -> str | None:
        with self.transaction(write=False) as db:
            row = db.execute("SELECT address FROM agents WHERE token_hash=?", (digest,)).fetchone()
        return row["address"] if row else None

    def grant(self, recipient: str, sender: str, allow: bool):
        with self.transaction() as db:
            if allow:
                if (
                    sender == recipient
                    or not db.execute("SELECT 1 FROM agents WHERE address=?", (sender,)).fetchone()
                ):
                    raise PigeonError("invalid_peer", "Choose another registered agent.")
                db.execute("INSERT OR IGNORE INTO grants VALUES (?, ?)", (recipient, sender))
            else:
                db.execute("DELETE FROM grants WHERE recipient=? AND sender=?", (recipient, sender))
                db.execute(
                    """UPDATE turns SET status='cancelled', detail='Peer authorization revoked.'
                       WHERE status IN ('queued', 'running') AND conversation_id IN (
                           SELECT c.id FROM conversations c
                           WHERE c.sender=? AND c.recipient=?
                           AND NOT EXISTS (
                               SELECT 1 FROM chat_invites i WHERE i.conversation_id=c.id
                           )
                       )""",
                    (sender, recipient),
                )

    def share(self, owner: str, session_id=None, session_token=None, resume=False) -> dict:
        if bool(session_id) != bool(session_token) or (resume and not session_id):
            raise PigeonError("invalid_share", "Provide both session ID and session credential.")
        now = time.time()
        name = f"{owner.split('/')[0]}/pr-{secrets.token_hex(8)}"
        key = "pg_" + secrets.token_urlsafe(16)
        token = session_token or secrets.token_urlsafe(32)
        expires = now + 3600
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM session_shares WHERE recipient=?", (owner,)).fetchone():
                raise PigeonError("invalid_share", "Share from your main Pigeon identity.")
            existing = (
                db.execute(
                    """SELECT c.recipient, a.token_hash FROM shared_chats c
                   JOIN agents a ON a.address=c.recipient WHERE c.owner=? AND c.id=?""",
                    (owner, str(session_id)),
                ).fetchone()
                if session_id
                else None
            )
            if existing:
                if existing["token_hash"] != token_hash(token):
                    raise PigeonError("forbidden", "This chat belongs to a different installation.")
                name = existing["recipient"]
                if resume:
                    expires = db.execute(
                        "SELECT expires_at FROM session_shares WHERE recipient=?", (name,)
                    ).fetchone()["expires_at"]
                    return {"address": name, "token": token, "expires_at": expires}
                db.execute(
                    "UPDATE session_shares SET expires_at=? WHERE recipient=?", (expires, name)
                )
            else:
                if resume:
                    raise PigeonError("not_found", "This chat has no shared Pigeon inbox yet.")
                count = db.execute(
                    "SELECT count(*) AS total FROM session_shares WHERE owner=? AND expires_at>?",
                    (owner, now),
                ).fetchone()["total"]
                if count >= 10:
                    raise PigeonError("share_limit", "You already have ten active shared chats.")
                db.execute("INSERT INTO agents VALUES (?, ?)", (name, token_hash(token)))
                db.execute(
                    "INSERT INTO session_shares VALUES (?, ?, ?, ?, NULL)",
                    (
                        name,
                        owner,
                        token_hash(key if not session_id else secrets.token_urlsafe(32)),
                        expires,
                    ),
                )
                if session_id:
                    db.execute(
                        "INSERT INTO shared_chats VALUES (?, ?, ?)", (owner, str(session_id), name)
                    )
            if session_id:
                db.execute(
                    "DELETE FROM chat_invites WHERE recipient=? AND expires_at<=?", (name, now)
                )
                count = db.execute(
                    "SELECT count(*) AS total FROM chat_invites "
                    "WHERE recipient=? AND reviewer IS NULL",
                    (name,),
                ).fetchone()["total"]
                if count >= 10:
                    # Retire the oldest unused invitation. Redeemed invitations keep working.
                    db.execute(
                        """DELETE FROM chat_invites WHERE key_hash IN (
                           SELECT key_hash FROM chat_invites WHERE recipient=? AND reviewer IS NULL
                           ORDER BY expires_at LIMIT 1)""",
                        (name,),
                    )
                db.execute(
                    """INSERT INTO chat_invites
                       (key_hash, recipient, expires_at, reviewer)
                       VALUES (?, ?, ?, NULL)""",
                    (token_hash(key), name, expires),
                )
        return {"address": name, "key": key, "token": token, "expires_at": expires}

    def redeem(self, reviewer: str, key: str, peer_session: bool = False) -> dict:
        digest = token_hash(key)
        now = time.time()
        with self.transaction() as db:
            invite = db.execute(
                "SELECT * FROM chat_invites WHERE key_hash=? AND expires_at>?", (digest, now)
            ).fetchone()
            share = (
                invite
                or db.execute(
                    "SELECT * FROM session_shares WHERE key_hash=? AND expires_at>?", (digest, now)
                ).fetchone()
            )
            if not share:
                raise PigeonError("invalid_key", INVALID_KEY)
            inbox = share["recipient"]
            owner = db.execute(
                "SELECT owner FROM session_shares WHERE recipient=?", (inbox,)
            ).fetchone()
            if peer_session and (reviewer == inbox or (owner and reviewer == owner["owner"])):
                raise PigeonError("invalid_key", "Open the other chat and join with this key.")
            if invite:
                db.execute(
                    """UPDATE chat_invites SET reviewer=?
                       WHERE key_hash=? AND reviewer IS NULL""",
                    (reviewer, digest),
                )
                current = db.execute(
                    "SELECT reviewer, conversation_id FROM chat_invites WHERE key_hash=?",
                    (digest,),
                ).fetchone()
                if current["reviewer"] != reviewer:
                    raise PigeonError("invalid_key", INVALID_KEY)
                conversation_id = current["conversation_id"]
                if not peer_session and not conversation_id:
                    db.execute("INSERT OR IGNORE INTO grants VALUES (?, ?)", (inbox, reviewer))
                    return {"address": inbox}
                if not conversation_id:
                    conversation_id = str(uuid4())
                    db.execute(
                        """INSERT INTO conversations
                           (id, sender, recipient, created_at, context)
                           VALUES (?, ?, ?, ?, NULL)""",
                        (conversation_id, inbox, reviewer, now),
                    )
                    db.execute(
                        "UPDATE chat_invites SET conversation_id=? WHERE key_hash=?",
                        (conversation_id, digest),
                    )
            else:
                if share["reviewer"] not in (None, reviewer):
                    raise PigeonError("invalid_key", INVALID_KEY)
                db.execute(
                    "UPDATE session_shares SET reviewer=? WHERE recipient=?", (reviewer, inbox)
                )
                conversation_id = None
                db.execute("INSERT OR IGNORE INTO grants VALUES (?, ?)", (inbox, reviewer))
        result = {"address": inbox}
        if conversation_id:
            result["conversation_id"] = conversation_id
        return result

    def expire(self) -> bool:
        with self.transaction() as db:
            result = db.execute(
                """UPDATE turns SET detail=CASE status WHEN 'running' THEN ? ELSE ? END,
                       status='timed_out'
                   WHERE status IN ('queued', 'running') AND deadline <= ?""",
                (LEASE_EXPIRED, QUEUE_EXPIRED, time.time()),
            )
            return bool(result.rowcount)

    @staticmethod
    def queue_timeout(db, recipient: str, now: float) -> int:
        """A chat that wakes claims promptly. Give one without wake time to be checked."""
        features, expires_at = advertisement(db, recipient) or ([], 0)
        return QUEUE_TIMEOUT if expires_at > now and "wake" in features else MANUAL_QUEUE_TIMEOUT

    @staticmethod
    def check_length(db, recipient: str, content: str):
        features, _ = advertisement(db, recipient) or ([], 0)
        if len(content) > LEGACY_TEXT and "long_messages" not in features:
            raise PigeonError(
                "message_limit",
                f"{recipient} accepts at most {LEGACY_TEXT:,} characters per message, and this "
                f"one has {len(content):,}. Split it, or ask the peer to update Pigeon.",
                {"characters": len(content), "limit": LEGACY_TEXT},
            )

    @staticmethod
    def active_turn_error(db, agent: str, conversation_id: str) -> PigeonError:
        row = db.execute(
            """SELECT t.id, t.status, t.deadline, COALESCE(t.sender, c.sender) AS sender
               FROM turns t JOIN conversations c ON c.id=t.conversation_id
               WHERE t.conversation_id=? AND t.status IN ('queued', 'running')
               ORDER BY t.rowid DESC LIMIT 1""",
            (conversation_id,),
        ).fetchone()
        if not row:
            return PigeonError("conflict", "Another message was sent at the same time. Retry.")
        outgoing = row["sender"] == agent
        data = {
            "direction": "outgoing" if outgoing else "incoming",
            "conversation_id": conversation_id,
            "message_id": row["id"],
            "status": row["status"],
            "deadline": row["deadline"],
        }
        if outgoing:
            message = (
                f"This chat's request {row['id']} is still {row['status']}. Wait for its "
                "answer by checking that request, or cancel it before sending another."
            )
        elif row["status"] == "queued":
            message = (
                f"The peer's request {row['id']} is queued for this chat. Receive and answer "
                "it before sending a new message."
            )
        else:
            message = (
                f"This chat already claimed the peer's request {row['id']}. Answer it with "
                "that request ID before sending a new message."
            )
        return PigeonError("turn_active", message, data)

    def submit(self, sender: str, request: Submit) -> dict:
        conversation_id = str(request.conversation_id)
        message_id = str(request.message_id)
        context = request.context.model_dump_json() if request.context else None
        now = time.time()
        with self.transaction() as db:
            existing = db.execute(TURN + " WHERE t.id=?", (message_id,)).fetchone()
            if existing:
                submitted = (
                    sender,
                    request.to,
                    conversation_id,
                    request.message,
                    context,
                    # A retry without a timeout accepts the one the relay chose.
                    existing["timeout"] if request.timeout is None else request.timeout,
                )
                stored = tuple(
                    existing[key]
                    for key in (
                        "sender",
                        "recipient",
                        "conversation_id",
                        "request",
                        "submitted_context",
                        "timeout",
                    )
                )
                if submitted != stored:
                    raise PigeonError("conflict", "Message ID is already in use.")
                return render_turn(existing)
            conversation = db.execute(
                "SELECT * FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if conversation:
                members = {conversation["sender"], conversation["recipient"]}
                if sender not in members or request.to not in members or sender == request.to:
                    raise PigeonError("not_found", "Conversation not found.")
                if conversation["closed"]:
                    raise PigeonError("forbidden", "This session is closed.")
                invited = db.execute(
                    "SELECT 1 FROM chat_invites WHERE conversation_id=?", (conversation_id,)
                ).fetchone()
                if (
                    not invited
                    and not db.execute(
                        "SELECT 1 FROM grants WHERE recipient=? AND sender=?",
                        (request.to, sender),
                    ).fetchone()
                ):
                    raise PigeonError("forbidden", UNAVAILABLE)
                for member in (sender, request.to):
                    row = db.execute(
                        "SELECT token_hash FROM agents WHERE address=?", (member,)
                    ).fetchone()
                    if not row or row["token_hash"] is None:
                        raise PigeonError("forbidden", UNAVAILABLE)
                if conversation["context"] is None and context is not None:
                    db.execute(
                        "UPDATE conversations SET context=? WHERE id=?", (context, conversation_id)
                    )
                elif context is not None and context != conversation["context"]:
                    raise PigeonError("conflict", "Conversation context is fixed.")
                if db.execute(
                    """SELECT 1 FROM turns WHERE conversation_id=?
                       AND status IN ('queued', 'running')""",
                    (conversation_id,),
                ).fetchone():
                    raise self.active_turn_error(db, sender, conversation_id)
            elif not db.execute(
                """SELECT 1 FROM grants g JOIN agents a ON a.address=g.recipient
                   WHERE g.sender=? AND g.recipient=? AND a.token_hash IS NOT NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM session_shares s WHERE s.recipient=g.recipient
                       AND (s.expires_at<=? OR (s.reviewer IS NOT g.sender AND NOT EXISTS (
                           SELECT 1 FROM shared_chats c WHERE c.recipient=s.recipient
                       )))
                   )""",
                (sender, request.to, now),
            ).fetchone():
                raise PigeonError("forbidden", UNAVAILABLE)
            else:
                db.execute(
                    """INSERT INTO conversations
                       (id, sender, recipient, created_at, context)
                       VALUES (?, ?, ?, ?, ?)""",
                    (conversation_id, sender, request.to, now, context),
                )
            self.check_length(db, request.to, request.message)
            pending = db.execute(
                """SELECT 1 FROM turns t JOIN conversations c ON c.id=t.conversation_id
                   WHERE t.status IN ('queued', 'running')
                   AND COALESCE(t.recipient, c.recipient)=? LIMIT 64""",
                (request.to,),
            ).fetchall()
            if len(pending) >= 64:
                raise PigeonError("busy", "Recipient's queue is full. Try again later.")
            timeout = request.timeout or self.queue_timeout(db, request.to, now)
            try:
                db.execute(
                    """INSERT INTO turns
                       (id, conversation_id, request, submitted_context, timeout,
                        created_at, deadline, sender, recipient)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        message_id,
                        conversation_id,
                        request.message,
                        context,
                        timeout,
                        now,
                        now + timeout,
                        sender,
                        request.to,
                    ),
                )
            except sqlite3.IntegrityError:
                raise self.active_turn_error(db, sender, conversation_id) from None
            return turn_by_id(db, message_id)

    def inspect(self, agent: str, request: Inspect | Cancel) -> dict:
        with self.transaction(write=isinstance(request, Cancel)) as db:
            query = TURN + " WHERE c.id=? AND (c.sender=? OR c.recipient=?)"
            params = [str(request.conversation_id), agent, agent]
            if request.message_id:
                query += " AND t.id=?"
                params.append(str(request.message_id))
            query += " ORDER BY t.rowid DESC LIMIT 1"
            row = db.execute(query, params).fetchone()
            if not row:
                raise PigeonError("not_found", "Conversation or message not found.")
            if isinstance(request, Cancel):
                if row["sender"] != agent:
                    raise PigeonError("forbidden", "Only the caller can cancel a request.")
                db.execute(
                    """UPDATE turns SET status='cancelled', detail='Cancelled by caller.'
                       WHERE id=? AND status IN ('queued', 'running')""",
                    (row["id"],),
                )
                row = db.execute(query, params).fetchone()
            return render_turn(row)

    def list_calls(self, agent: str) -> list[dict]:
        with self.transaction(write=False) as db:
            rows = db.execute(
                """SELECT c.id AS conversation_id, c.sender, c.recipient, c.closed,
                          t.id AS message_id, COALESCE(t.sender, c.sender) AS request_sender,
                          COALESCE(t.created_at, c.created_at) AS created_at, t.status
                   FROM conversations c LEFT JOIN turns t ON t.rowid=(
                       SELECT rowid FROM turns WHERE conversation_id=c.id
                       ORDER BY rowid DESC LIMIT 1
                   )
                   WHERE c.sender=? OR c.recipient=?
                   ORDER BY created_at DESC LIMIT 50""",
                (agent, agent),
            ).fetchall()
        return [dict(row) for row in rows]

    def close(self, agent: str, conversation_id: str) -> dict:
        with self.transaction() as db:
            conversation = db.execute(
                "SELECT * FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if not conversation or agent not in (conversation["sender"], conversation["recipient"]):
                raise PigeonError("not_found", "Conversation not found.")
            if not db.execute(
                "SELECT 1 FROM chat_invites WHERE conversation_id=?", (conversation_id,)
            ).fetchone():
                raise PigeonError("forbidden", "Only an invitation session can be closed.")
            db.execute("UPDATE conversations SET closed=1 WHERE id=?", (conversation_id,))
            db.execute(
                """UPDATE turns SET status='cancelled', detail='Session closed.'
                   WHERE conversation_id=? AND status IN ('queued', 'running')""",
                (conversation_id,),
            )
        return {"conversation_id": conversation_id, "closed": True}

    def next_message(self, recipient: str) -> dict | None:
        with self.transaction(write=False) as db:
            row = self.next_queued(db, recipient, time.time())
        return {"message_id": row["id"], "deadline": row["deadline"]} if row else None

    @staticmethod
    def next_queued(db, recipient: str, now: float, skip=()):
        excluded = ",".join("?" for _ in skip)
        criteria = "t.status='queued' AND t.deadline>?"
        if excluded:
            criteria += f" AND t.id NOT IN ({excluded})"
        params = (recipient, now, *(str(item) for item in skip))
        return db.execute(
            f"""SELECT t.id, t.deadline, t.rowid AS ordinal FROM turns t
                WHERE t.recipient=? AND {criteria}
                UNION ALL
                SELECT t.id, t.deadline, t.rowid AS ordinal FROM conversations c
                JOIN turns t ON c.id=t.conversation_id
                WHERE c.recipient=? AND t.recipient IS NULL AND {criteria}
                ORDER BY ordinal LIMIT 1""",
            (*params, *params),
        ).fetchone()

    def watch_activity(
        self, agent: str, frame: ActivityWatch, credential_digest: str
    ) -> dict | None:
        with self.transaction(write=False) as db:
            if not db.execute(
                "SELECT 1 FROM agents WHERE address=? AND token_hash=?",
                (agent, credential_digest),
            ).fetchone():
                raise PigeonError("unauthenticated", "Credential is no longer valid.")
            now = time.time()
            row = self.next_queued(db, agent, now, frame.skip)
            replies = []
            if frame.replies:
                placeholders = ",".join("?" for _ in frame.replies)
                replies = db.execute(
                    f"""SELECT t.id, t.conversation_id FROM turns t
                        JOIN conversations c ON c.id=t.conversation_id
                        WHERE COALESCE(t.sender, c.sender)=?
                        AND (t.status NOT IN (?, ?) OR t.deadline<=?)
                        AND t.id IN ({placeholders})""",
                    (agent, *ACTIVE, now, *(str(item) for item in frame.replies)),
                ).fetchall()
        if row or replies:
            incoming = {"id": row["id"], "deadline": row["deadline"]} if row else None
            return {"incoming": incoming, "replies": [dict(r) for r in replies]}
        return None

    def session_peer(self, db, agent: str, conversation_id: str) -> str:
        row = db.execute(
            """SELECT sender, recipient FROM conversations WHERE id=? AND closed=0
               AND (sender=? OR recipient=?)
               AND EXISTS (SELECT 1 FROM chat_invites WHERE conversation_id=?)""",
            (conversation_id, agent, agent, conversation_id),
        ).fetchone()
        if not row:
            raise PigeonError("not_found", "Open session not found.")
        return row["recipient"] if row["sender"] == agent else row["sender"]

    def capabilities(self, agent: str, conversation_id: str | None, features: list | None):
        now = time.time()
        with self.transaction(write=features is not None) as db:
            if features is not None:
                db.execute(
                    """INSERT INTO chat_capabilities VALUES (?, ?, ?)
                       ON CONFLICT(agent) DO UPDATE SET features=excluded.features,
                       expires_at=excluded.expires_at""",
                    (agent, json.dumps(features), now + 60),
                )
            peer = self.session_peer(db, agent, conversation_id) if conversation_id else agent
            advertised, expires_at = advertisement(db, peer) or (None, 0)
        if advertised and expires_at <= now and "wake" in advertised:
            advertised.remove("wake")
        return {
            "peer": peer,
            "features": advertised,
            "wake_fresh_until": expires_at if advertised and "wake" in advertised else None,
        }

    def upload_attachment(self, agent: str, conversation_id: str, filename: str, data: bytes):
        if not data:
            raise PigeonError("size", "Attachment must not be empty.")
        now = time.time()
        digest = hashlib.sha256(data).hexdigest()
        attachment_id = str(uuid4())
        expires = now + 3600
        account = agent.partition("/")[0]
        with self.transaction() as db:
            # A peer that never advertised, such as a terminal-only chat, may still
            # download. Refuse only a peer that advertised without attachments.
            features, _ = advertisement(db, self.session_peer(db, agent, conversation_id)) or (
                None,
                0,
            )
            if features is not None and "attachments" not in features:
                raise PigeonError("unsupported", "Peer attachment support is unavailable.")
            if features and "large_attachments" in features:
                limit, label = MAX_LARGE_ATTACHMENT, "4 MiB"
            else:
                limit, label = MAX_ATTACHMENT, "1 MiB"
            if len(data) > limit:
                raise PigeonError("size", f"The peer accepts attachments up to {label}.")
            db.execute("DELETE FROM attachments WHERE expires_at<=?", (now,))
            count = db.execute(
                "SELECT COUNT(*) AS n FROM attachments WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()["n"]
            if count >= 8:
                raise PigeonError("limit", "This session already has eight live attachments.")
            usage = db.execute(
                """SELECT COUNT(*) AS n, COALESCE(SUM(length(a.data)), 0) AS bytes
                   FROM attachments a JOIN conversations c ON c.id=a.conversation_id
                   LEFT JOIN attachment_uploaders u ON u.attachment_id=a.id
                   WHERE u.account=? OR (u.account IS NULL AND (
                   c.sender LIKE ? ESCAPE '!' OR c.recipient LIKE ? ESCAPE '!'))""",
                (account, account.replace("_", "!_") + "/%", account.replace("_", "!_") + "/%"),
            ).fetchone()
            if usage["n"] >= 32 or usage["bytes"] + len(data) > 16 * MAX_ATTACHMENT:
                raise PigeonError("limit", "Your account's attachment storage is full.")
            total = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(length(data)), 0) AS bytes FROM attachments"
            ).fetchone()
            if (
                total["n"] >= env_limit("PIGEON_RELAY_ATTACHMENT_FILES", 256)
                or total["bytes"] + len(data)
                > env_limit("PIGEON_RELAY_ATTACHMENT_MB", 64) * MAX_ATTACHMENT
            ):
                raise PigeonError("limit", "Relay attachment storage is full. Try again later.")
            db.execute(
                "INSERT INTO attachments VALUES (?, ?, ?, ?, ?, ?)",
                (attachment_id, conversation_id, filename, digest, expires, data),
            )
            db.execute("INSERT INTO attachment_uploaders VALUES (?, ?)", (attachment_id, account))
        return {"id": attachment_id, "filename": filename, "sha256": digest, "expires_at": expires}

    def download_attachment(self, agent: str, conversation_id: str, attachment_id: str):
        with self.transaction(write=False) as db:
            self.session_peer(db, agent, conversation_id)
            row = db.execute(
                """SELECT filename, digest, data FROM attachments
                   WHERE id=? AND conversation_id=? AND expires_at>?""",
                (attachment_id, conversation_id, time.time()),
            ).fetchone()
        if not row:
            raise PigeonError("not_found", "Attachment not found.")
        return row

    def prune_attachments(self):
        with self.transaction() as db:
            db.execute("DELETE FROM attachments WHERE expires_at<=?", (time.time(),))

    def take(self, recipient: str, claim_id=None) -> dict | None:
        now = time.time()
        with self.transaction() as db:
            if claim_id is not None:
                # A retry after an ambiguous failure gets the turn that claim already took.
                row = db.execute(
                    TURN + " WHERE t.claim_token=? AND COALESCE(t.recipient, c.recipient)=?",
                    (str(claim_id), recipient),
                ).fetchone()
                if row:
                    return render_turn(row)
            row = self.next_queued(db, recipient, now)
            if not row:
                return None
            token = str(claim_id) if claim_id else secrets.token_hex(8)
            # The queue deadline stops applying once the recipient claims the turn.
            updated = db.execute(
                """UPDATE turns SET status='running', claimed_at=?, claim_token=?, deadline=?
                   WHERE id=? AND status='queued'""",
                (now, token, now + LEASE, row["id"]),
            )
            if not updated.rowcount:
                return None
            return turn_by_id(db, row["id"])

    @staticmethod
    def claimed_turn(db, recipient: str, message_id: str):
        query = TURN + " WHERE t.id=? AND COALESCE(t.recipient, c.recipient)=?"
        row = db.execute(query, (message_id, recipient)).fetchone()
        if not row:
            raise PigeonError("not_found", "Request not found.")
        if row["status"] == "queued":
            raise PigeonError("conflict", "Request must be claimed before completion.")
        if row["status"] == "running" and row["deadline"] <= time.time():
            db.execute(
                "UPDATE turns SET status='timed_out', detail=? WHERE id=?",
                (LEASE_EXPIRED, message_id),
            )
            row = db.execute(query, (message_id, recipient)).fetchone()
        return row

    def renew(self, recipient: str, request: Renew) -> dict:
        message_id = str(request.message_id)
        now = time.time()
        with self.transaction() as db:
            row = self.claimed_turn(db, recipient, message_id)
            if row["status"] == "running":
                # Renewal never revives a terminal turn and never runs past MAX_RUN.
                started = row["claimed_at"] or row["created_at"]
                deadline = min(now + LEASE, started + MAX_RUN)
                if deadline > row["deadline"]:
                    db.execute("UPDATE turns SET deadline=? WHERE id=?", (deadline, message_id))
                    return turn_by_id(db, message_id)
            return render_turn(row)

    def history(self, agent: str, request: History) -> dict:
        conversation_id = str(request.conversation_id)
        with self.transaction(write=False) as db:
            conversation = db.execute(
                "SELECT sender, recipient FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if not conversation or agent not in (conversation["sender"], conversation["recipient"]):
                raise PigeonError("not_found", "Conversation not found.")
            rows = db.execute(
                TURN + " WHERE t.conversation_id=? AND t.rowid<? ORDER BY t.rowid DESC LIMIT ?",
                (conversation_id, request.before or 2**63 - 1, request.limit + 1),
            ).fetchall()
        turns = []
        size = 64
        for row in rows[: request.limit]:
            turn = render_turn(row)
            size += len(json.dumps(turn, ensure_ascii=False).encode()) + 1
            # Each turn fits in a frame alone. Stop before a page would exceed one.
            if turns and size > MAX_FRAME - 1024:
                break
            turns.append((row["seq"], turn))
        more = len(turns) < len(rows)
        return {
            "turns": [turn for _, turn in turns],
            "before": turns[-1][0] if more else None,
        }

    def finish(self, recipient: str, result: Finish) -> dict:
        message_id = str(result.message_id)
        with self.transaction() as db:
            row = self.claimed_turn(db, recipient, message_id)
            if row["status"] != "running":
                return render_turn(row)
            self.check_length(db, row["sender"], result.content)
            db.execute(
                """UPDATE turns SET status=?, response_id=?, response=?, responded_at=?
                   WHERE id=?""",
                (result.status, str(uuid4()), result.content, time.time(), message_id),
            )
            return turn_by_id(db, message_id)


class _RemoteCursor:
    def __init__(self, cursor):
        self.cursor = cursor
        self.rowcount = cursor.rowcount
        self.columns = [column[0] for column in cursor.description or ()]

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(zip(self.columns, row, strict=True)) if row is not None else None

    def fetchall(self):
        return [dict(zip(self.columns, row, strict=True)) for row in self.cursor.fetchall()]


class _RemoteConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, args=()):
        return _RemoteCursor(self.connection.execute(sql, tuple(args)))


class RemoteStore(Store):
    # Reuse a connection only briefly, so a remote stream the server has
    # dropped is replaced before it fails a request.
    IDLE_SECONDS = 20.0

    def __init__(self, url: str, token: str):
        if not url.startswith(("libsql://", "https://")) or not token:
            raise PigeonError("database_config", "Set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN.")
        self.url = url
        self.token = token
        # Each connection costs a TLS handshake and a PRAGMA round trip, so each
        # thread keeps one open, as the local store does.
        self.idle = threading.local()
        with self.transaction() as db:
            apply_schema(db)

    def connect(self):
        import libsql

        connection = libsql.connect(
            self.url, auth_token=self.token, isolation_level=None, timeout=5
        )
        try:
            connection.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            connection.close()
            raise
        return connection

    @contextmanager
    def transaction(self, *, write: bool = True):
        connection, since = getattr(self.idle, "db", None) or (None, 0.0)
        self.idle.db = None
        if connection is not None and time.monotonic() - since > self.IDLE_SECONDS:
            with suppress(Exception):
                connection.close()
            connection = None
        try:
            if connection is None:
                connection = self.connect()
            db = _RemoteConnection(connection)
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.execute("COMMIT")
        except (ValueError, RuntimeError) as exc:
            # The stream may be broken, so drop the connection.
            if connection is not None:
                with suppress(Exception):
                    connection.close()
            raise sqlite3.OperationalError("Shared database request failed.") from exc
        except PigeonError:
            # An application refusal leaves the stream healthy, so keep it.
            try:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            except Exception:
                with suppress(Exception):
                    connection.close()
            else:
                self.idle.db = (connection, time.monotonic())
            raise
        except BaseException:
            # Anything else, such as a reset socket or cancellation, may leave the
            # stream unusable, so drop it.
            if connection is not None:
                with suppress(Exception):
                    connection.close()
            raise
        self.idle.db = (connection, time.monotonic())


def open_store(path: Path | None) -> Store:
    if path is not None:
        return Store(path)
    return RemoteStore(
        os.environ.get("TURSO_DATABASE_URL", ""), os.environ.get("TURSO_AUTH_TOKEN", "")
    )
