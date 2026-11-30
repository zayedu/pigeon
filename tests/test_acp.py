import asyncio
import json
import os
import secrets
import subprocess
import sys
from contextlib import suppress
from uuid import UUID, uuid4

from pigeon.acp import ACPClient, Prompts
from pigeon.client import open_client
from pigeon.models import ListCalls, PigeonError, Share, Submit
from pigeon.wake import WAKE_PROMPT


class FakeStdin:
    def __init__(self):
        self.frames: list[dict] = []

    def write(self, data: bytes):
        self.frames.extend(json.loads(line) for line in data.splitlines())

    async def drain(self):
        pass


class FakeProcess:
    def __init__(self, lines: list[dict]):
        self.stdin = FakeStdin()
        self.stdout = asyncio.StreamReader()
        for line in lines:
            self.stdout.feed_data(json.dumps(line).encode() + b"\n")
        self.stdout.feed_eof()


def permission(request_id: int, title: str, session: str = "s1") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "session/request_permission",
        "params": {
            "sessionId": session,
            "toolCall": {"title": title},
            "options": [
                {"optionId": "allow", "name": "Allow"},
                {"optionId": "reject", "name": "Reject"},
            ],
        },
    }


def update(kind: str, **fields) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": "s1", "update": {"sessionUpdate": kind, **fields}},
    }


def test_parallel_permission_requests_are_answered_in_order(capsys):
    async def exchange():
        process = FakeProcess(
            [
                permission(7, "Read notes.md"),
                permission(8, "Run tests"),
                permission(9, "Other session", session="s2"),
            ]
        )
        client = ACPClient(process, "Cursor")
        client.session_id = "s1"
        with suppress(PigeonError):
            await client.read()
        out = capsys.readouterr().out
        assert "permission for Read notes.md." in out
        assert "(Queued: permission for Run tests.)" in out
        # Only a request for another session is refused.
        [refused] = process.stdin.frames
        assert refused["id"] == 9 and refused["error"]["code"] == -32601

        prompts = Prompts()
        assert await client.handle_line("1", prompts)
        assert "requests permission for Run tests." in capsys.readouterr().out
        assert await client.handle_line("2", prompts)
        answers = {frame["id"]: frame["result"]["outcome"] for frame in process.stdin.frames[1:]}
        assert answers == {
            7: {"outcome": "selected", "optionId": "allow"},
            8: {"outcome": "selected", "optionId": "reject"},
        }
        # With no approval pending, a line is a prompt again.
        assert await client.handle_line("hello", prompts)
        assert await prompts.get() == "hello"
        assert not await client.handle_line("/exit", prompts)

    asyncio.run(exchange())


def test_tool_calls_print_progress(capsys):
    async def exchange():
        process = FakeProcess(
            [
                update("tool_call", toolCallId="t1", title="Search the repository"),
                update("tool_call_update", toolCallId="t1", status="completed"),
                update("agent_message_chunk", content={"type": "text", "text": "Done."}),
            ]
        )
        client = ACPClient(process, "Cursor")
        client.session_id = "s1"
        with suppress(PigeonError):
            await client.read()
        out = capsys.readouterr().out
        assert "[tool] Search the repository" in out and out.endswith("Done.")

    asyncio.run(exchange())


def test_wakes_coalesce_until_the_wake_turn_starts():
    async def exchange():
        prompts = Prompts()
        assert prompts.wake()
        assert not prompts.wake()
        await prompts.put("user question")
        assert not prompts.wake()
        assert await prompts.get() == WAKE_PROMPT
        # An event during the wake turn may follow the agent's inbox check.
        assert prompts.wake()
        assert await prompts.get() == "user question"
        assert await prompts.get() == WAKE_PROMPT
        assert prompts.queue.empty()

    asyncio.run(exchange())


def pigeon(profile, *args, **kwargs):
    return subprocess.Popen(
        [sys.executable, "-m", "pigeon.cli", "--config", str(profile), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ,
        **kwargs,
    )


def test_watch_prints_one_content_free_line_when_a_question_arrives(relay, tmp_path):
    profile = tmp_path / "alice.json"
    login = pigeon(profile, "login", relay.url, "--token-stdin", stdin=subprocess.PIPE)
    login.communicate(relay.alice, timeout=30)
    chat = f"cursor:{uuid4()}"
    token = secrets.token_urlsafe(32)

    async def open_peer():
        async with open_client(relay.url, relay.bob) as owner:
            shared = await owner.call(Share(session_id=uuid4(), session_token=token))
        return shared

    shared = asyncio.run(open_peer())
    connect = pigeon(profile, "connect", shared["key"], "--chat", chat)
    joined = json.loads(connect.communicate(timeout=30)[0])

    idle = pigeon(profile, "watch", "--chat", chat, "--timeout", "2")
    assert idle.communicate(timeout=30)[0].startswith("PIGEON_IDLE")

    watcher = pigeon(profile, "watch", "--chat", chat)

    async def ask():
        await asyncio.sleep(2)
        async with open_client(relay.url, token) as peer:
            [session] = await peer.call(ListCalls())
            await peer.turn(
                Submit(
                    to=session["recipient"],
                    conversation_id=UUID(joined["conversation_id"]),
                    message_id=uuid4(),
                    message="Secret question text",
                )
            )

    asyncio.run(ask())
    out, _err = watcher.communicate(timeout=30)
    assert watcher.returncode == 0
    [line] = out.splitlines()
    assert line == f'PIGEON_WAKE {{"chat": "{chat}"}}'
    assert "Secret" not in out
