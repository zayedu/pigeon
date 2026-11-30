"""Cursor editor wake: the stop hook watches a Pigeon chat and starts a turn on activity."""

import asyncio
import json
import secrets
import subprocess
import sys
import time
from uuid import UUID, uuid4

import pytest

from pigeon import cli, cursor
from pigeon.client import open_client
from pigeon.config import Config, save
from pigeon.models import Finish, Redeem, Share, Submit
from pigeon.wake import WAKE_PROMPT

MDM_HOOK = {"command": "/usr/local/bin/mdm-audit", "matcher": "Shell"}


@pytest.fixture
def cursor_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    hooks = tmp_path / ".cursor" / "hooks.json"
    hooks.parent.mkdir()
    return tmp_path, hooks


def stop_event(conversation: str, **fields) -> dict:
    return {
        "hook_event_name": "stop",
        "conversation_id": conversation,
        "status": "completed",
        "loop_count": 0,
    } | fields


def test_setup_installs_both_hooks_and_repair_restores_them(cursor_home):
    _home, hooks = cursor_home
    hooks.write_text(json.dumps({"version": 1, "hooks": {"stop": [MDM_HOOK]}}))
    command, stop = "/bin/pigeon cursor-hook", "/bin/pigeon --config /p.json cursor-stop-hook"
    for _ in range(2):
        cursor.register_hook(hooks, command, stop)
    settings = json.loads(hooks.read_text())["hooks"]
    assert settings["preToolUse"] == [cursor.hook_entry(command)]
    assert settings["stop"] == [MDM_HOOK, cursor.stop_entry(stop)]
    assert settings["stop"][1]["loop_limit"] is None
    assert cursor.stop_hook_installed(hooks)

    # A new install path replaces Pigeon's entries instead of adding more.
    cursor.register_hook(hooks, "/new/pigeon cursor-hook", "/new/pigeon cursor-stop-hook")
    settings = json.loads(hooks.read_text())["hooks"]
    assert len(settings["preToolUse"]) == 1 and len(settings["stop"]) == 2

    # A device-management sync wipes the file. Repair restores both hooks.
    hooks.write_text(json.dumps({"version": 1, "hooks": {"preToolUse": [MDM_HOOK]}}))
    error = cursor.missing_binding(command, may_repair=True, stop_command=stop)
    assert error.code == "hook_restored"
    assert cursor.hook_installed(hooks) and cursor.stop_hook_installed(hooks)


def cursor_chat(relay, tmp_path):
    """A Cursor chat with a Pigeon inbox that joined a session the peer shared."""
    profile = tmp_path / "alice.json"
    config = Config(relay=relay.url, agent="@alice/codex", token=relay.alice)
    save(profile, config)
    conversation = str(uuid4())
    inbox = cli.inspect_profile(profile, f"cursor:{conversation}", create=True)
    peer_token = secrets.token_urlsafe(32)

    async def join():
        async with open_client(relay.url, relay.bob) as owner:
            shared = await owner.call(Share(session_id=uuid4(), session_token=peer_token))
        async with open_client(inbox.relay, inbox.token) as chat:
            joined = await chat.call(Redeem(key=shared["key"], peer_session=True))
        return UUID(joined["conversation_id"])

    return profile, conversation, inbox, peer_token, asyncio.run(join())


async def ask(relay, peer_token, inbox, session, text="Question"):
    async with open_client(relay.url, peer_token) as peer:
        turn = await peer.turn(
            Submit(to=inbox.agent, conversation_id=session, message_id=uuid4(), message=text)
        )
    return turn.request.id


def test_stop_hook_wakes_a_pigeon_chat_once_per_request(relay, tmp_path, cursor_home):
    profile, conversation, inbox, peer_token, session = cursor_chat(relay, tmp_path)

    async def exchange():
        async with asyncio.timeout(40):
            hook = asyncio.create_task(cursor.stop_wake(stop_event(conversation), profile))
            await asyncio.sleep(1.5)
            assert not hook.done()
            await ask(relay, peer_token, inbox, session)
            assert await hook == {"followup_message": WAKE_PROMPT}

            # The wake turn did not claim the request. The next turn's hook does not
            # wake again for it, so a chat that cannot answer is not woken in a loop.
            again = await cursor.stop_wake(
                stop_event(conversation, loop_count=1), profile, watch_for=3
            )
            assert again == {}

            # A different request wakes the chat again.
            async with open_client(inbox.relay, inbox.token) as chat:
                claimed = await chat.take(0, uuid4())
                await chat.call(
                    Finish(message_id=claimed.request.id, status="completed", content="A")
                )
            hook = asyncio.create_task(cursor.stop_wake(stop_event(conversation), profile))
            await asyncio.sleep(1.5)
            await ask(relay, peer_token, inbox, session, "Second question")
            assert await hook == {"followup_message": WAKE_PROMPT}

    asyncio.run(exchange())


def test_newer_turn_replaces_the_waiting_hook(relay, tmp_path, cursor_home):
    profile, conversation, inbox, peer_token, session = cursor_chat(relay, tmp_path)

    async def exchange():
        async with asyncio.timeout(40):
            older = asyncio.create_task(cursor.stop_wake(stop_event(conversation), profile))
            await asyncio.sleep(1.5)
            # The user typed, and that turn ended too.
            newer = asyncio.create_task(cursor.stop_wake(stop_event(conversation), profile))
            assert await older == {}
            await ask(relay, peer_token, inbox, session)
            assert await newer == {"followup_message": WAKE_PROMPT}

    asyncio.run(exchange())


def test_stop_hook_ignores_other_chats_and_turns(relay, tmp_path, cursor_home):
    profile, conversation, _inbox, _peer, _session = cursor_chat(relay, tmp_path)

    async def check():
        started = time.monotonic()
        # An ordinary Cursor chat has no Pigeon inbox and returns at once.
        assert await cursor.stop_wake(stop_event(str(uuid4())), profile) == {}
        assert time.monotonic() - started < 1
        for event in (
            stop_event(conversation, status="aborted"),
            stop_event(conversation, hook_event_name="preToolUse"),
            stop_event("../../etc"),
        ):
            assert await cursor.stop_wake(event, profile, watch_for=1) == {}

    asyncio.run(check())

    no_session = tmp_path / "solo"
    no_session.mkdir()
    solo = no_session / "alice.json"
    save(solo, Config(relay=relay.url, agent="@alice/codex", token=relay.alice))
    lonely = str(uuid4())
    cli.inspect_profile(solo, f"cursor:{lonely}", create=True)
    # An inbox with no open session has nothing to wait for.
    assert asyncio.run(cursor.stop_wake(stop_event(lonely), solo)) == {}


def test_stop_hook_command_never_disturbs_cursor(relay, tmp_path):
    profile = tmp_path / "alice.json"
    save(profile, Config(relay=relay.url, agent="@alice/codex", token=relay.alice))
    for payload in ("not json", json.dumps(stop_event(str(uuid4())))):
        result = subprocess.run(
            [sys.executable, "-m", "pigeon.cli", "--config", str(profile), "cursor-stop-hook"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0 and json.loads(result.stdout) == {}
