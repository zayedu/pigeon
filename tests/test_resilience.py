"""Dropped relay connections, hook repair cooldowns, chat tokens, and queue timeouts."""

import asyncio
import json
import secrets
import sys
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pigeon import cli, cursor
from pigeon.client import open_client
from pigeon.config import Config, chat_address, chat_share, save
from pigeon.mcp import create_mcp
from pigeon.models import (
    MANUAL_QUEUE_TIMEOUT,
    QUEUE_TIMEOUT,
    Capabilities,
    Finish,
    PigeonError,
    Ping,
    Redeem,
    Share,
    Submit,
    Take,
)

MDM_HOOK = {"command": "/usr/local/bin/mdm-audit", "matcher": "Shell"}


class Proxy:
    """A TCP proxy in front of the relay that can drop connections like an edge proxy."""

    def __init__(self, target: str):
        url = urlsplit(target)
        self.target = (url.hostname, url.port)
        self.accepted = 0
        # Close this many new connections before the WebSocket handshake.
        self.refuse = 0
        # Close this many new connections when the client sends its first frame.
        self.drop_first_frame = 0
        self.pipes: list[asyncio.StreamWriter] = []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self.sever()
        self.server.close()

    def sever(self):
        """Drop every open connection, as a proxy does to a long-lived socket."""
        for writer in self.pipes:
            writer.transport.abort()
        self.pipes.clear()

    async def handle(self, reader, writer):
        self.accepted += 1
        if self.refuse:
            self.refuse -= 1
            writer.transport.abort()
            return
        upstream_reader, upstream = await asyncio.open_connection(*self.target)
        self.pipes += [writer, upstream]
        drop = self.drop_first_frame > 0
        self.drop_first_frame -= drop
        replied = asyncio.Event()

        async def pump(source, sink, *, client):
            try:
                while data := await source.read(65536):
                    if client and drop and replied.is_set():
                        # The frame never reaches the relay.
                        self.sever()
                        return
                    sink.write(data)
                    await sink.drain()
                    if not client:
                        replied.set()
            except (ConnectionError, OSError):
                pass
            finally:
                sink.transport.abort()

        await asyncio.gather(
            pump(reader, upstream, client=True),
            pump(upstream_reader, writer, client=False),
        )


async def shared_inbox(relay):
    """Return (inbox token, inbox address, session id) for a chat the peer joined."""
    token = secrets.token_urlsafe(32)
    async with open_client(relay.url, relay.alice) as owner:
        shared = await owner.call(Share(session_id=uuid4(), session_token=token))
    async with open_client(relay.url, relay.bob) as peer:
        joined = await peer.call(Redeem(key=shared["key"], peer_session=True))
    return token, shared["address"], UUID(joined["conversation_id"])


def test_receive_survives_a_connection_dropped_mid_wait(relay):
    async def exchange():
        token, inbox, session = await shared_inbox(relay)
        async with asyncio.timeout(20), Proxy(relay.url) as proxy:
            async with open_client(proxy.url, token) as client:
                waiting = asyncio.create_task(client.receive(8, uuid4()))
                await asyncio.sleep(0.5)
                proxy.sever()
                await asyncio.sleep(0.5)
                async with open_client(relay.url, relay.bob) as peer:
                    asked = await peer.turn(
                        Submit(to=inbox, conversation_id=session, message_id=uuid4(), message="Q")
                    )
                claimed = await waiting
            assert claimed is not None and claimed.request.id == asked.request.id
            assert claimed.status == "running"
            assert proxy.accepted >= 2

    asyncio.run(exchange())


def test_cold_start_failures_are_retried_before_any_frame(relay):
    async def exchange():
        async with Proxy(relay.url) as proxy:
            proxy.refuse = 2
            async with open_client(proxy.url, relay.alice) as client:
                assert (await client.call(Ping()))["agent"] == "@alice/codex"
            assert proxy.accepted == 3
            proxy.refuse = 3
            with pytest.raises(PigeonError) as caught:
                async with open_client(proxy.url, relay.alice):
                    pass
            assert caught.value.code == "connection"

    asyncio.run(exchange())


def test_only_frames_safe_to_repeat_are_resent_after_a_drop(relay):
    async def exchange():
        token, inbox, session = await shared_inbox(relay)
        async with open_client(relay.url, relay.bob) as peer:
            await peer.turn(
                Submit(to=inbox, conversation_id=session, message_id=uuid4(), message="Q")
            )
        async with Proxy(relay.url) as proxy:
            # Without a claim ID, a resent take could claim a second request.
            proxy.drop_first_frame = 1
            async with open_client(proxy.url, token) as client:
                with pytest.raises(PigeonError) as caught:
                    await client.call(Take(wait=0))
            assert caught.value.code == "connection" and proxy.accepted == 1
            proxy.drop_first_frame = 1
            async with open_client(proxy.url, token) as client:
                claimed = await client.call(Take(wait=0, claim_id=uuid4()))
            assert claimed["status"] == "running" and proxy.accepted == 3

    asyncio.run(exchange())


@pytest.fixture
def cursor_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    hooks = tmp_path / ".cursor" / "hooks.json"
    hooks.parent.mkdir()
    cursor.load_key(create=True)
    return tmp_path, hooks


def bound(chat, tool, arguments=None):
    event = {
        "hook_event_name": "preToolUse",
        "tool_name": f"MCP:{tool}",
        "conversation_id": chat,
        "tool_input": arguments or {},
    }
    return cursor.hook(event)["updated_input"]


def test_hook_is_repaired_again_after_the_cooldown(relay, cursor_home, monkeypatch):
    home, hooks = cursor_home
    command = f"{sys.executable} -m pigeon.cli cursor-hook"
    monkeypatch.setattr(cursor, "REPAIR_COOLDOWN", 0.5)
    server = create_mcp(
        Config(relay=relay.url, agent="@alice/codex", token=relay.alice),
        cursor_chat=True,
        cursor_hook_command=command,
        profile=home / "profile.json",
    )

    def wipe():
        hooks.write_text(json.dumps({"version": 1, "hooks": {"preToolUse": [MDM_HOOK]}}))

    async def exchange():
        async with create_connected_server_and_client_session(server._mcp_server) as mcp:
            for _sync in range(3):
                wipe()
                repaired = await mcp.call_tool("pigeon_receive", {"wait": 0})
                assert repaired.isError and "Pigeon restored it" in repaired.content[0].text
                assert cursor.hook_installed(hooks)
                # A tool that removes it again at once wins until the cooldown passes.
                wipe()
                refused = await mcp.call_tool("pigeon_receive", {"wait": 0})
                assert "will not rewrite it now" in refused.content[0].text
                assert not cursor.hook_installed(hooks)
                await asyncio.sleep(0.6)

    asyncio.run(exchange())


def test_chat_token_identifies_its_chat_without_the_hook(relay, cursor_home):
    home, _hooks = cursor_home
    first, second = str(uuid4()), str(uuid4())
    server = create_mcp(
        Config(relay=relay.url, agent="@alice/codex", token=relay.alice),
        cursor_chat=True,
        profile=home / "profile.json",
    )

    async def exchange():
        async with create_connected_server_and_client_session(server._mcp_server) as mcp:
            shared = await mcp.call_tool("pigeon_share", bound(first, "pigeon_share"))
            token = shared.structuredContent["chat_token"]
            assert any(token in item.text for item in shared.content)
            other = await mcp.call_tool("pigeon_share", bound(second, "pigeon_share"))
            other_token = other.structuredContent["chat_token"]
            assert other_token != token
            async with open_client(relay.url, relay.bob) as peer:
                joined = await peer.call(
                    Redeem(key=shared.structuredContent["result"], peer_session=True)
                )
                await peer.turn(
                    Submit(
                        to=joined["address"],
                        conversation_id=UUID(joined["conversation_id"]),
                        message_id=uuid4(),
                        message="For the first chat",
                    )
                )

            status = await mcp.call_tool("pigeon_status", bound(first, "pigeon_status"))
            assert status.structuredContent["result"]["chat_token"] == token

            # The hook stopped running. Each token reaches only its own chat's inbox.
            unbound = await mcp.call_tool("pigeon_receive", {"wait": 0})
            assert unbound.isError and "chat_token" in unbound.content[0].text
            nothing = await mcp.call_tool("pigeon_receive", {"wait": 0, "chat_token": other_token})
            assert not nothing.isError and nothing.structuredContent["result"] is None
            got = await mcp.call_tool("pigeon_receive", {"wait": 0, "chat_token": token})
            assert got.structuredContent["result"]["request"]["content"] == "For the first chat"
            assert got.structuredContent["chat"] == f"cursor:{first}"
            answered = await mcp.call_tool(
                "pigeon_answer",
                {
                    "message_id": got.structuredContent["result"]["request"]["id"],
                    "message": "Done",
                    "chat_token": token,
                },
            )
            assert not answered.isError and answered.structuredContent["status"] == "completed"
            forged = await mcp.call_tool("pigeon_status", {"chat_token": "made-up"})
            assert forged.isError and "not one Pigeon issued" in forged.content[0].text

    asyncio.run(exchange())


def test_queue_timeout_follows_the_recipients_wake_support(relay):
    async def exchange():
        token, inbox, session = await shared_inbox(relay)
        async with open_client(relay.url, relay.bob) as peer:
            message_id = uuid4()
            frame = Submit(to=inbox, conversation_id=session, message_id=message_id, message="Q")
            manual = await peer.turn(frame)
            assert manual.deadline - manual.request.created_at == pytest.approx(
                MANUAL_QUEUE_TIMEOUT, abs=1
            )
            # A retry of the same message keeps the relay's choice.
            assert (await peer.turn(frame)).deadline == manual.deadline
        async with open_client(relay.url, token) as chat:
            await chat.take(0, uuid4())
            await chat.call(Capabilities(features=["manual_inbox", "wake"]))
            await chat.call(Finish(message_id=message_id, status="completed", content="A"))
        async with open_client(relay.url, relay.bob) as peer:
            woken = await peer.turn(
                Submit(to=inbox, conversation_id=session, message_id=uuid4(), message="Q2")
            )
            assert woken.deadline - woken.request.created_at == pytest.approx(QUEUE_TIMEOUT, abs=1)

    asyncio.run(exchange())


def test_empty_receive_reports_a_request_that_expired_unclaimed(relay, cursor_home):
    home, _hooks = cursor_home
    chat = str(uuid4())
    server = create_mcp(
        Config(relay=relay.url, agent="@alice/codex", token=relay.alice),
        cursor_chat=True,
        profile=home / "profile.json",
    )

    async def exchange():
        async with create_connected_server_and_client_session(server._mcp_server) as mcp:
            shared = await mcp.call_tool("pigeon_share", bound(chat, "pigeon_share"))
            async with open_client(relay.url, relay.bob) as peer:
                joined = await peer.call(
                    Redeem(key=shared.structuredContent["result"], peer_session=True)
                )
                asked = await peer.turn(
                    Submit(
                        to=joined["address"],
                        conversation_id=UUID(joined["conversation_id"]),
                        message_id=uuid4(),
                        message="Are you there?",
                        timeout=1,
                    )
                )
            await asyncio.sleep(2.5)
            receive = bound(chat, "pigeon_receive", {"wait": 0})
            empty = await mcp.call_tool("pigeon_receive", receive)
            assert empty.structuredContent["result"] is None
            [missed] = empty.structuredContent["missed"]
            assert missed["message_id"] == str(asked.request.id)
            assert "before the recipient claimed" in missed["detail"]
            again = await mcp.call_tool("pigeon_receive", receive)
            assert "missed" not in again.structuredContent

    asyncio.run(exchange())


def test_chat_cli_reuses_the_recorded_inbox_address(relay, tmp_path, monkeypatch):
    profile = tmp_path / "alice.json"
    config = Config(relay=relay.url, agent="@alice/codex", token=relay.alice)
    save(profile, config)
    chat = f"cursor:{uuid4()}"
    first = cli.inspect_profile(profile, chat, create=True)
    assert chat_address(profile, config, chat) == first.agent
    assert first.token == chat_share(profile, config, chat).session_token

    calls = []
    original = cli.rpc

    async def counting(*args):
        calls.append(args)
        return await original(*args)

    monkeypatch.setattr(cli, "rpc", counting)
    again = cli.inspect_profile(profile, chat)
    assert again == first and calls == []

    async def check():
        async with open_client(again.relay, again.token) as inbox:
            assert (await inbox.call(Ping()))["agent"] == first.agent

    asyncio.run(check())
