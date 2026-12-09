import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from stat import S_IMODE
from uuid import UUID, uuid4

import pytest
from conftest import ALICE, BOB
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from websockets.asyncio.server import unix_serve

from pigeon.client import open_client
from pigeon.config import Config
from pigeon.mcp import LeasedTurn
from pigeon.models import (
    LEASE,
    Cancel,
    Context,
    Finish,
    Inspect,
    PigeonError,
    Redeem,
    Share,
    Submit,
    Take,
    Watch,
)
from pigeon.wake import WAKE_PROMPT, listen, native_codex_wake


def cli(config, *args):
    return [sys.executable, "-m", "pigeon.cli", "--config", str(config), *args]


def run_cli(config, *args, token=None):
    return subprocess.run(
        cli(config, *args), input=token, text=True, capture_output=True, check=True, timeout=10
    )


def test_failed_wake_leaves_the_request_queued(relay):
    async def exchange():
        token = secrets.token_urlsafe(32)
        attempted = asyncio.Event()

        async def fail():
            attempted.set()
            raise OSError("notify failed")

        async with open_client(relay.url, relay.alice) as owner:
            shared = await owner.call(Share(session_id=uuid4(), session_token=token))
        async with open_client(relay.url, relay.bob) as reviewer:
            target = await reviewer.call(Redeem(key=shared["key"], peer_session=True))
            await reviewer.turn(
                Submit(
                    to=target["address"],
                    conversation_id=target["conversation_id"],
                    message_id=uuid4(),
                    message="Still queued after a failed wake.",
                )
            )
        config = Config(relay=relay.url, token=token, agent=shared["address"])
        diagnostics = {}
        task = asyncio.create_task(listen(config, fail, diagnostics=diagnostics))
        await asyncio.wait_for(attempted.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert diagnostics["last_notification"]["state"] == "failed"
        async with open_client(relay.url, token) as inbox:
            pending = await inbox.call(Watch(wait=0))
            assert pending["message_id"]
            claimed = await inbox.call(Take(wait=0))
            assert claimed["status"] == "running"
            assert claimed["request"]["content"] == "Still queued after a failed wake."

    asyncio.run(exchange())


@pytest.mark.parametrize("claim", [False, True])
def test_scoped_wake_retries_dropped_notifications_with_a_budget(relay, monkeypatch, claim):
    monkeypatch.setattr("pigeon.wake.ACTIVITY_WAIT", 1)
    monkeypatch.setattr("pigeon.wake.WAKE_RETRY_DELAYS", (0.05, 0.1))

    async def exchange():
        token = secrets.token_urlsafe(32)
        async with (
            asyncio.timeout(8),
            open_client(relay.url, relay.alice) as owner,
            open_client(relay.url, relay.bob) as peer,
        ):
            shared = await owner.call(Share(session_id=uuid4(), session_token=token))
            joined = await peer.call(Redeem(key=shared["key"], peer_session=True))
            await peer.ask(
                shared["address"], "wake", conversation_id=UUID(joined["conversation_id"]), wait=0
            )
            config = Config(relay=relay.url, token=token, agent=shared["address"])
            notifications = asyncio.Queue()
            attempts = {}

            async def notify():
                notifications.put_nowait(asyncio.get_running_loop().time())

            def start():
                return asyncio.create_task(
                    listen(config, notify, features=["activity_watch"], attempts=attempts)
                )

            watcher = start()
            try:
                first = await notifications.get()
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                watcher = start()
                second = await notifications.get()
                assert second - first >= 0.05
                if claim:
                    async with open_client(relay.url, token) as receiver:
                        assert (await receiver.call(Take(wait=0)))["status"] == "running"
                else:
                    assert await notifications.get() - second >= 0.1
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(notifications.get(), 1.2)
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    asyncio.run(exchange())


def test_cli_daemon_and_stdio_mcp(relay, tmp_path):
    alice, bob = (tmp_path / name for name in ("alice.json", "bob.json"))
    run_cli(alice, "login", relay.url, "--token-stdin", token=relay.alice)
    run_cli(bob, "login", relay.url, "--token-stdin", token=relay.bob)
    assert S_IMODE(bob.stat().st_mode) == 0o600
    run_cli(alice, "expose", "--agent", "echo")
    run_cli(alice, "allow", BOB)
    daemon = subprocess.Popen(cli(alice, "daemon", "run"))

    async def exchange():
        executable, *args = cli(bob, "mcp")
        async with (
            asyncio.timeout(15),
            stdio_client(StdioServerParameters(command=executable, args=args)) as (read, write),
            ClientSession(read, write) as mcp,
        ):
            await mcp.initialize()
            tools = {tool.name: tool.annotations for tool in (await mcp.list_tools()).tools}
            # Read-only checks carry hints so clients need not prompt for them.
            for name in ("pigeon_status", "pigeon_history", "pigeon_capabilities"):
                assert tools[name].readOnlyHint and tools[name].idempotentHint
            for name in ("pigeon_cancel", "pigeon_close", "pigeon_upload"):
                assert tools[name].readOnlyHint is False and tools[name].destructiveHint
            for name in ("pigeon_ask", "pigeon_receive", "pigeon_answer", "pigeon_share"):
                assert tools[name].readOnlyHint is False
                assert tools[name].destructiveHint is False
            assert all(hints.openWorldHint for hints in tools.values())
            assert set(tools) == {
                "pigeon_ask",
                "pigeon_reply",
                "pigeon_status",
                "pigeon_cancel",
                "pigeon_close",
                "pigeon_connect",
                "pigeon_share",
                "pigeon_receive",
                "pigeon_answer",
                "pigeon_capabilities",
                "pigeon_upload",
                "pigeon_download",
                "pigeon_history",
                "pigeon_extend",
            }

            refused = await mcp.call_tool("pigeon_ask", {"to": ALICE, "message": "Why cache?"})
            assert refused.isError
            assert "cannot identify this chat" in refused.content[0].text
            source = tmp_path / "private.txt"
            source.write_text("synthetic private content")
            rejected = await mcp.call_tool(
                "pigeon_upload", {"conversation_id": str(uuid4()), "path": str(source)}
            )
            # A chat Pigeon cannot identify shares nothing.
            assert rejected.isError and "cannot identify this chat" in rejected.content[0].text
            assert "synthetic private content" not in rejected.content[0].text
            target = tmp_path / "injected.txt"
            rejected = await mcp.call_tool(
                "pigeon_download",
                {
                    "conversation_id": str(uuid4()),
                    "attachment_id": str(uuid4()),
                    "destination": str(target),
                },
            )
            assert rejected.isError and not target.exists()

            async with open_client(relay.url, relay.bob) as caller:
                first = await caller.ask(
                    ALICE,
                    "Why cache?",
                    context=Context(type="github_pr", repo="alice/project", number=42),
                )
                assert first.response.content == "First turn: Why cache?"
                follow_up = await caller.ask(
                    ALICE, "For how long?", conversation_id=first.request.conversation_id
                )
                assert follow_up.response.content == "Follow-up: For how long?"
                assert follow_up.context == first.context
                daemon.terminate()
                assert daemon.wait(timeout=5) == 0
                queued = await caller.turn(
                    Submit(to=ALICE, message="cancel", conversation_id=uuid4(), message_id=uuid4())
                )
                cancelled = await caller.call(
                    Cancel(
                        conversation_id=queued.request.conversation_id,
                        message_id=queued.request.id,
                    )
                )
                assert cancelled["status"] == "cancelled"

    try:
        asyncio.run(exchange())
    finally:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait()


def test_invite_and_session_reply(relay, tmp_path):
    receiver = tmp_path / "review.json"
    invite = run_cli(
        receiver, "relay", "invite", "@alice/pr-42", relay.url, "--db", str(relay.store.path)
    ).stdout.strip()
    fake = tmp_path / "claude"
    fake.write_text(
        '#!/bin/sh\n[ "$1" = "--mcp-config" ] && [ "$3" = "--resume" ] && [ "$#" = 3 ]\n'
    )
    fake.chmod(0o700)
    subprocess.run(
        cli(receiver, "join", "claude", "--session", "--allow", BOB),
        env=os.environ | {"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
        input=invite + "\n",
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert S_IMODE(receiver.stat().st_mode) == 0o600

    async def exchange():
        executable, *args = cli(receiver, "mcp", "--session")
        async with (
            asyncio.timeout(10),
            stdio_client(StdioServerParameters(command=executable, args=args)) as (read, write),
            ClientSession(read, write) as mcp,
            open_client(relay.url, relay.bob) as caller,
        ):
            await mcp.initialize()
            request = Submit(
                to="@alice/pr-42",
                message="Why did you remove the cache?",
                conversation_id=uuid4(),
                message_id=uuid4(),
            )
            await caller.turn(request)
            received = await mcp.call_tool("pigeon_receive", {})
            assert not received.isError
            turn = LeasedTurn.model_validate(received.structuredContent["result"])
            assert turn.request.content == request.message
            # The lease shows as a countdown, since a model cannot read the clock.
            remaining = received.structuredContent["result"]["seconds_remaining"]
            assert LEASE - 30 <= remaining <= LEASE
            assert f'"seconds_remaining":{remaining}' in received.content[0].text

            unrelated = await mcp.call_tool(
                "pigeon_answer", {"message_id": str(uuid4()), "message": "Wrong request"}
            )
            assert unrelated.isError

            answer = "The cache outlived the session."
            replied = await mcp.call_tool(
                "pigeon_answer", {"message_id": str(request.message_id), "message": answer}
            )
            assert not replied.isError
            assert replied.structuredContent["seconds_remaining"] is None
            completed = await caller.turn(Inspect(conversation_id=request.conversation_id))
            assert completed.status == "completed"
            assert completed.response.content == answer

    asyncio.run(exchange())


def test_session_key_between_two_chats_with_the_same_profile(relay, tmp_path):
    from contextlib import AsyncExitStack

    profile = tmp_path / "shared.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)
    executable, *args = cli(profile, "mcp")

    async def exchange():
        async with asyncio.timeout(15), AsyncExitStack() as stack:
            chats = []
            for _ in range(2):
                streams = await stack.enter_async_context(
                    stdio_client(
                        StdioServerParameters(
                            command=executable,
                            args=args,
                            env={
                                "CLAUDE_CODE_SESSION_ID": f"chat-{len(chats)}",
                                "XDG_DATA_HOME": str(tmp_path / "data"),
                            },
                        )
                    )
                )
                client = await stack.enter_async_context(ClientSession(*streams))
                await client.initialize()
                chats.append(client)
            owner, reviewer = chats
            shared = await owner.call_tool("pigeon_share", {})
            key = shared.structuredContent["result"]
            connected = await reviewer.call_tool("pigeon_connect", {"key": key})
            destination = connected.structuredContent["result"]
            async with open_client(relay.url, relay.bob) as stranger:
                with pytest.raises(PigeonError, match="in use"):
                    await stranger.call(Redeem(key=key, peer_session=True))

            async with asyncio.TaskGroup() as tasks:
                question = tasks.create_task(
                    reviewer.call_tool("pigeon_ask", {"to": destination, "message": "Why cache?"})
                )
                received = await owner.call_tool("pigeon_receive", {})
                turn = LeasedTurn.model_validate(received.structuredContent["result"])
                assert turn.request.content == "Why cache?"
                answer = await owner.call_tool(
                    "pigeon_answer",
                    {"message_id": str(turn.request.id), "message": "To save time."},
                )
                assert not answer.isError
            assert LeasedTurn.model_validate(
                question.result().structuredContent
            ).response.content == ("To save time.")

            # Files over 1 MiB go through when both chats advertise large attachments.
            source = tmp_path / "trace.bin"
            data = secrets.token_bytes(2 * 1024 * 1024)
            source.write_bytes(data)
            relative = await reviewer.call_tool("pigeon_upload", {"path": "trace.bin"})
            assert relative.isError and "absolute path" in relative.content[0].text
            uploaded = await reviewer.call_tool(
                "pigeon_upload", {"path": str(source), "message": "Here is the trace."}
            )
            assert not uploaded.isError, uploaded.content[0].text
            record = json.loads(uploaded.content[0].text)
            assert record["bytes"] == len(data) and record["status"] == "queued"
            received = await owner.call_tool("pigeon_receive", {"wait": 5})
            content = received.structuredContent["result"]["request"]["content"]
            assert content == f"Here is the trace.\n\n{record['block']}"

            wrong = await owner.call_tool(
                "pigeon_download", {"attachment_id": record["id"], "sha256": "0" * 64}
            )
            assert wrong.isError and "integrity" in wrong.content[0].text
            saved = await owner.call_tool(
                "pigeon_download", {"attachment_id": record["id"], "sha256": record["sha256"]}
            )
            assert not saved.isError, saved.content[0].text
            path = Path(json.loads(saved.content[0].text)["path"])
            # Downloads land read-only in Pigeon's private folder, never a chosen path.
            assert path.is_relative_to(tmp_path / "data" / "pigeon" / "downloads")
            assert path.name == "trace.bin" and path.read_bytes() == data
            assert S_IMODE(path.stat().st_mode) == 0o400
            assert S_IMODE(path.parent.stat().st_mode) == 0o700
            again = await owner.call_tool(
                "pigeon_download", {"attachment_id": record["id"], "sha256": record["sha256"]}
            )
            assert again.isError and "already saved" in again.content[0].text

    asyncio.run(exchange())


def test_chat_can_reinvite_and_answer_after_mcp_restart(relay, tmp_path):
    profile = tmp_path / "owner.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)
    executable, *args = cli(profile, "mcp")
    params = StdioServerParameters(
        command=executable, args=args, env={"CLAUDE_CODE_SESSION_ID": str(uuid4())}
    )

    async def exchange():
        async with asyncio.timeout(12), open_client(relay.url, relay.bob) as reviewer:
            async with stdio_client(params) as streams, ClientSession(*streams) as owner:
                await owner.initialize()
                first = (await owner.call_tool("pigeon_share", {})).structuredContent["result"]
                async with open_client(relay.url, relay.alice) as owner_account:
                    with pytest.raises(PigeonError, match="other chat"):
                        await owner_account.call(Redeem(key=first, peer_session=True))
                second = (await owner.call_tool("pigeon_share", {})).structuredContent["result"]
                assert second != first
                target = await reviewer.call(Redeem(key=second, peer_session=True))
                assert target == await reviewer.call(Redeem(key=second, peer_session=True))
                question = await reviewer.turn(
                    Submit(
                        to=target["address"],
                        conversation_id=target["conversation_id"],
                        message_id=uuid4(),
                        message="Can you still answer after reconnecting?",
                    )
                )
                claimed = await owner.call_tool("pigeon_receive", {"wait": 0})
                assert claimed.structuredContent["result"]["status"] == "running"

            async with stdio_client(params) as streams, ClientSession(*streams) as owner:
                await owner.initialize()
                restored = await owner.call_tool("pigeon_receive", {"wait": 0})
                assert restored.structuredContent == {"result": None}
                answer = await owner.call_tool(
                    "pigeon_answer",
                    {
                        "message_id": str(question.request.id),
                        "message": "Yes.",
                    },
                )
                assert not answer.isError
                assert (
                    await reviewer.turn(Inspect(conversation_id=question.request.conversation_id))
                ).response.content == "Yes."

    asyncio.run(exchange())


def test_setup_creates_named_profile_without_invite(relay, tmp_path):
    from pigeon.config import load

    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\n[ "$2" = "add" ]\n')
    fake.chmod(0o700)
    env = os.environ | {
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "CLAUDE_CONFIG_DIR": str(tmp_path / "claude-config"),
    }
    profile = tmp_path / "william.json"
    args = ("setup", "claude", "--username", "William", "--relay", relay.url)
    subprocess.run(cli(profile, *args), env=env, check=True, capture_output=True, timeout=10)
    config = load(profile)
    assert config.agent == "@william/agent"
    assert S_IMODE(profile.stat().st_mode) == 0o600
    skill = tmp_path / "claude-config" / "skills" / "pigeon" / "SKILL.md"
    assert "pigeon_receive" in skill.read_text()
    collision = subprocess.run(
        cli(tmp_path / "other.json", *args), env=env, capture_output=True, text=True, timeout=10
    )
    assert collision.returncode == 1
    assert "username is taken" in collision.stderr


def test_refresh_skills_updates_managed_copy_and_preserves_local_edits(tmp_path, monkeypatch):
    import hashlib

    from pigeon.cli import install_skill, refresh_skills

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    claude_root = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_root))
    install_skill("codex")
    install_skill("claude")
    skill = tmp_path / ".agents" / "skills" / "pigeon" / "SKILL.md"
    edited = claude_root / "skills" / "pigeon" / "SKILL.md"
    current = skill.read_bytes()
    old = b"Previous bundled skill."
    skill.write_bytes(old)
    skill.with_name(".pigeon-skill.sha256").write_text(hashlib.sha256(old).hexdigest())
    edited.write_text("My local instructions.")

    refresh_skills()

    assert skill.read_bytes() == current
    assert edited.read_text() == "My local instructions."


def test_antigravity_setup_and_resume_use_chat_scoped_mcp(relay, tmp_path):
    import json

    fake = tmp_path / "agy"
    fake.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path
assert sys.argv[1:] == ["acp"]
for line in sys.stdin:
    frame = json.loads(line)
    if frame["method"] == "session/resume":
        session_file = Path(frame["params"]["mcpServers"][0]["args"][-1])
        assert session_file.with_suffix(".sock").is_socket()
        Path({str(tmp_path / "resume.json")!r}).write_text(json.dumps(frame["params"]))
    print(json.dumps({{"jsonrpc": "2.0", "id": frame["id"], "result": {{}}}}), flush=True)
"""
    )
    fake.chmod(0o700)
    env = os.environ | {
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "HOME": str(tmp_path),
    }
    profile = tmp_path / "agy.json"
    subprocess.run(
        cli(profile, "setup", "antigravity", "--username", "agy", "--relay", relay.url),
        env=env,
        check=True,
        capture_output=True,
        timeout=10,
    )
    assert (tmp_path / ".gemini/antigravity-cli/skills/pigeon/SKILL.md").is_file()
    session_id = str(uuid4())
    completed = subprocess.run(
        cli(profile, "antigravity", session_id),
        env=env,
        input="/exit\n",
        text=True,
        check=True,
        capture_output=True,
        timeout=10,
    )
    assert session_id in completed.stdout
    registration = json.loads((tmp_path / "resume.json").read_text())
    assert registration["sessionId"] == session_id
    args = registration["mcpServers"][0]["args"]
    assert args[-2] == "--antigravity-session-file"
    assert str(profile) in args


def test_antigravity_inboxes_are_distinct_and_resumable(relay, tmp_path):
    profile = tmp_path / "agy.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)
    first, second = tmp_path / "first.session", tmp_path / "second.session"
    first.write_text(str(uuid4()))
    second.write_text(str(uuid4()))

    async def share(session_file):
        executable, *args = cli(profile, "mcp", "--antigravity-session-file", str(session_file))
        async with (
            stdio_client(StdioServerParameters(command=executable, args=args)) as streams,
            ClientSession(*streams) as mcp,
            open_client(relay.url, relay.bob) as peer,
        ):
            await mcp.initialize()
            shared = await mcp.call_tool("pigeon_share", {})
            assert "unavailable" in shared.content[1].text
            joined = await peer.call(
                Redeem(key=shared.structuredContent["result"], peer_session=True)
            )
            return joined["address"]

    first_address = asyncio.run(share(first))
    assert asyncio.run(share(second)) != first_address
    assert asyncio.run(share(first)) == first_address
    chat = f"antigravity:{first.read_text()}"
    result = run_cli(profile, "status", "--chat", chat)
    assert first_address in result.stdout


def test_antigravity_mcp_notifies_its_launcher_without_manual_receive(relay, tmp_path):
    from tempfile import TemporaryDirectory

    profile = tmp_path / "agy.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)

    async def exchange(root):
        session_file = root / "wake.session"
        session_file.write_text(str(uuid4()))
        woke = asyncio.Event()

        async def notify(_reader, writer):
            writer.write(b"1")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            woke.set()

        command, *args = cli(profile, "mcp", "--antigravity-session-file", str(session_file))
        async with (
            asyncio.timeout(8),
            await asyncio.start_unix_server(notify, path=session_file.with_suffix(".sock")),
            stdio_client(StdioServerParameters(command=command, args=args)) as streams,
            ClientSession(*streams) as mcp,
            open_client(relay.url, relay.bob) as peer,
        ):
            await mcp.initialize()
            share = await mcp.call_tool("pigeon_share", {})
            assert share.structuredContent["wake"]["attached"]
            joined = await peer.call(
                Redeem(key=share.structuredContent["result"], peer_session=True)
            )
            await peer.ask(
                joined["address"],
                "Wake agy",
                conversation_id=UUID(joined["conversation_id"]),
                wait=0,
            )
            await woke.wait()

    with TemporaryDirectory(prefix="pigeon-agy-test-", dir="/tmp") as directory:
        asyncio.run(exchange(Path(directory)))


def test_shared_chat_wakes_without_calling_receive(relay, tmp_path):

    profile = tmp_path / "owner.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)
    binary = tmp_path / "codex"
    wake_log = tmp_path / "wake.log"
    binary.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{wake_log}"\n')
    binary.chmod(0o700)
    thread = str(uuid4())
    endpoint = f"unix://{tmp_path / 'codex.sock'}"
    executable, *args = cli(
        profile,
        "mcp",
        "--codex-thread",
        thread,
        "--codex-bin",
        str(binary),
        "--codex-endpoint",
        endpoint,
    )

    async def exchange():
        async with (
            asyncio.timeout(10),
            stdio_client(StdioServerParameters(command=executable, args=args)) as streams,
            ClientSession(*streams) as owner,
            open_client(relay.url, relay.bob) as reviewer,
        ):
            await owner.initialize()
            share = await owner.call_tool("pigeon_share", {})
            assert share.structuredContent["wake"]["attached"] is True
            target = await reviewer.call(
                Redeem(key=share.structuredContent["result"], peer_session=True)
            )
            question = await reviewer.turn(
                Submit(
                    to=target["address"],
                    conversation_id=target["conversation_id"],
                    message_id=uuid4(),
                    message="Why is this private detail here?",
                )
            )
            while not wake_log.exists() or len(wake_log.read_text().splitlines()) < 7:
                await asyncio.sleep(0.05)
            wake_args = wake_log.read_text().splitlines()
            assert wake_args[:6] == ["queue", "--remote", endpoint, "--thread", thread, "--message"]
            assert question.request.content not in wake_args[6]
            while True:
                status = await owner.call_tool("pigeon_status", {})
                wake = status.structuredContent["result"]["wake"]
                assert wake["attached"]
                if wake["last_notification"]["state"] == "sent":
                    break
                await asyncio.sleep(0.05)
            await owner.call_tool("pigeon_share", {})
            status = await owner.call_tool("pigeon_status", {})
            assert (
                status.structuredContent["result"]["wake"]["last_notification"]
                == (wake["last_notification"])
            )
            assert (
                await reviewer.turn(Inspect(conversation_id=question.request.conversation_id))
            ).status == "queued"
            received = await owner.call_tool("pigeon_receive", {"wait": 0})
            assert LeasedTurn.model_validate(received.structuredContent["result"]).request.id == (
                question.request.id
            )

    asyncio.run(exchange())


def test_native_codex_wake_requires_loaded_thread(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    socket = home / "app-server-control" / "app-server-control.sock"
    socket.parent.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    binary = tmp_path / "codex-cli"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    monkeypatch.setattr("pigeon.wake.shutil.which", lambda _: str(binary))
    thread = str(uuid4())

    async def app_server(connection):
        request = json.loads(await connection.recv())
        assert request["method"] == "initialize"
        await connection.send(json.dumps({"id": request["id"], "result": {}}))
        assert json.loads(await connection.recv())["method"] == "initialized"
        request = json.loads(await connection.recv())
        assert request["method"] == "thread/loaded/list"
        await connection.send(json.dumps({"id": request["id"], "result": {"data": [thread]}}))

    async def check():
        # Use a short alias for macOS Unix socket path limits.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            endpoint = Path(directory) / "codex.sock"
            socket.symlink_to(endpoint)
            async with unix_serve(app_server, str(endpoint)):
                assert await native_codex_wake({"thread_id": str(uuid4())}) is None
                wake = await native_codex_wake({"thread_id": thread})
                assert wake is not None
                await wake()

    asyncio.run(check())


def test_native_claude_wake_uses_the_sharing_sessions_inbox(relay, tmp_path, monkeypatch):
    profile = tmp_path / "owner.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)

    async def exchange(socket):
        received = asyncio.Queue()

        async def inbox(reader, writer):
            async for line in reader:
                received.put_nowait(json.loads(line))
            writer.close()
            await writer.wait_closed()

        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", socket)
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "local-test-token")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-owner")
        executable, *args = cli(profile, "mcp")
        params = StdioServerParameters(
            command=executable,
            args=args,
            env={
                key: os.environ[key]
                for key in (
                    "CLAUDE_CODE_MESSAGING_SOCKET",
                    "CLAUDE_CODE_MESSAGING_TOKEN",
                    "CLAUDE_CODE_SESSION_ID",
                )
            },
        )
        async with (
            asyncio.timeout(10),
            await asyncio.start_unix_server(inbox, path=socket),
            stdio_client(params) as streams,
            ClientSession(*streams) as owner,
            open_client(relay.url, relay.bob) as reviewer,
        ):
            await owner.initialize()
            share = await owner.call_tool("pigeon_share", {})
            assert "wake listener is attached" in share.content[1].text
            target = await reviewer.call(
                Redeem(key=share.structuredContent["result"], peer_session=True)
            )
            question = await reviewer.turn(
                Submit(
                    to=target["address"],
                    conversation_id=target["conversation_id"],
                    message_id=uuid4(),
                    message="Reviewer content stays in the relay.",
                )
            )
            assert await received.get() == {"type": "auth", "token": "local-test-token"}
            event = await received.get()
            assert event["type"] == event["message"]["role"] == "user"
            assert event["message"]["content"].startswith(WAKE_PROMPT + "\n")
            assert "Reviewer content" not in event["message"]["content"]
            await owner.call_tool("pigeon_receive", {"wait": 0})
            answer = await owner.call_tool(
                "pigeon_answer",
                {"message_id": str(question.request.id), "message": "Received."},
            )
            assert not answer.isError
            reply_task = asyncio.create_task(
                owner.call_tool(
                    "pigeon_reply",
                    {"conversation_id": str(question.request.conversation_id), "message": "Bump"},
                )
            )
            claimed = None
            for _ in range(40):
                claimed = await reviewer.call(Take(wait=0))
                if claimed:
                    break
                await asyncio.sleep(0.05)
            assert claimed is not None
            await reviewer.call(
                Finish(message_id=claimed["request"]["id"], status="completed", content="Noted.")
            )
            reply = await reply_task
            assert not reply.isError
            await reviewer.turn(
                Submit(
                    to=target["address"],
                    conversation_id=question.request.conversation_id,
                    message_id=uuid4(),
                    message="A second question.",
                )
            )
            assert (await received.get())["type"] == "auth"
            follow_up = await received.get()
            assert follow_up["message"]["content"].startswith(WAKE_PROMPT + "\n")
            assert follow_up["message"]["content"] != event["message"]["content"]

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        asyncio.run(exchange(str(Path(directory) / "claude.sock")))


def test_claude_channel_wakes_the_sharing_session(relay, tmp_path):
    profile = tmp_path / "owner.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)

    async def exchange():
        proc = await asyncio.create_subprocess_exec(
            *cli(profile, "mcp", "--claude-channel"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=os.environ | {"CLAUDE_CODE_SESSION_ID": "channel-owner"},
        )

        async def send(message):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            await proc.stdin.drain()

        try:
            async with asyncio.timeout(10), open_client(relay.url, relay.bob) as reviewer:
                await send(
                    {
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "clientInfo": {"name": "test", "version": "1"},
                            "capabilities": {},
                        },
                    }
                )
                initialized = json.loads(await proc.stdout.readline())
                assert initialized["result"]["capabilities"]["experimental"] == {
                    "claude/channel": {}
                }
                await send({"method": "notifications/initialized"})
                await send({"id": 2, "method": "tools/call", "params": {"name": "pigeon_share"}})
                share = json.loads(await proc.stdout.readline())
                key = share["result"]["structuredContent"]["result"]
                target = await reviewer.call(Redeem(key=key, peer_session=True))
                question = await reviewer.turn(
                    Submit(
                        to=target["address"],
                        conversation_id=target["conversation_id"],
                        message_id=uuid4(),
                        message="The reviewer text stays in the relay.",
                    )
                )
                assert json.loads(await proc.stdout.readline()) == {
                    "jsonrpc": "2.0",
                    "method": "notifications/claude/channel",
                    "params": {"content": WAKE_PROMPT},
                }
                assert (
                    await reviewer.turn(Inspect(conversation_id=question.request.conversation_id))
                ).status == "queued"
        finally:
            proc.stdin.close()
            async with asyncio.timeout(5):
                await proc.wait()

    asyncio.run(exchange())


def test_cursor_setup_preserves_existing_servers(relay, tmp_path):
    import json

    cursor = tmp_path / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    other = {"url": "https://example.test/mcp"}
    cursor.write_text(json.dumps({"mcpServers": {"other": other}}))
    audit = {"command": "./audit.sh", "matcher": "Shell"}
    hooks = cursor.with_name("hooks.json")
    hooks.write_text(json.dumps({"version": 1, "hooks": {"preToolUse": [audit]}}))
    config_home = tmp_path / "config"
    profile = config_home / "pigeon" / "config.json"
    env = os.environ | {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(config_home)}
    env.pop("PIGEON_CONFIG", None)
    args = ("setup", "cursor", "--username", "reviewer", "--relay", relay.url)
    for _ in range(2):
        subprocess.run(
            [sys.executable, "-m", "pigeon.cli", *args],
            env=env,
            check=True,
            capture_output=True,
            timeout=10,
        )
    skill = tmp_path / ".agents" / "skills" / "pigeon" / "SKILL.md"
    assert "pigeon_connect" in skill.read_text()
    servers = json.loads(cursor.read_text())["mcpServers"]
    assert servers["other"] == other
    assert servers["pigeon-relay"]["args"][-4:] == ["--config", str(profile), "mcp", "--cursor"]
    entries = json.loads(hooks.read_text())["hooks"]["preToolUse"]
    assert entries[0] == audit
    assert entries[1]["command"].endswith(" cursor-hook") and entries[1]["failClosed"]
    assert len(entries) == 2
    assert S_IMODE((config_home / "pigeon" / "cursor-hook.key").stat().st_mode) == 0o600


def test_setup_reuses_legacy_hosted_profile(tmp_path):
    import json

    from pigeon.cli import HOSTED_RELAY
    from pigeon.config import Config, save

    config_home = tmp_path / "config"
    profile = config_home / "pigeon" / "hosted-codex.json"
    save(profile, Config(agent="@owner/codex", relay=HOSTED_RELAY, token="a" * 43))
    env = os.environ | {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(config_home)}
    env.pop("PIGEON_CONFIG", None)
    result = subprocess.run(
        [sys.executable, "-m", "pigeon.cli", "setup", "cursor"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert "Using your Pigeon account @owner." in result.stdout
    assert not profile.with_name("config.json").exists()
    settings = json.loads((tmp_path / ".cursor" / "mcp.json").read_text())
    assert settings["mcpServers"]["pigeon-relay"]["args"][-4:] == [
        "--config",
        str(profile),
        "mcp",
        "--cursor",
    ]


def test_two_chats_alternate_follow_ups_and_keep_separate_sessions(relay, tmp_path):
    profile = tmp_path / "owner.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)
    executable, *args = cli(profile, "mcp")
    alice_env = {"CLAUDE_CODE_SESSION_ID": "alice-chat"}
    bob_env = {"CLAUDE_CODE_SESSION_ID": "bob-chat"}
    stranger_env = {"CLAUDE_CODE_SESSION_ID": "stranger-chat"}

    async def open_chat(stack, env):
        streams = await stack.enter_async_context(
            stdio_client(StdioServerParameters(command=executable, args=args, env=env))
        )
        client = await stack.enter_async_context(ClientSession(*streams))
        await client.initialize()
        return client

    async def run():
        from contextlib import AsyncExitStack

        async with asyncio.timeout(20), AsyncExitStack() as stack:
            alice = await open_chat(stack, alice_env)
            bob = await open_chat(stack, bob_env)
            stranger = await open_chat(stack, stranger_env)
            first_key = (await alice.call_tool("pigeon_share", {})).structuredContent["result"]
            await bob.call_tool("pigeon_connect", {"key": first_key})

            async def exchange_turn(sender, receiver, tool, text, reply):
                async with asyncio.TaskGroup() as tasks:
                    pending = tasks.create_task(sender.call_tool(tool, {"message": text}))
                    received = await receiver.call_tool("pigeon_receive", {})
                    assert not received.isError, received.content
                    turn = LeasedTurn.model_validate(received.structuredContent["result"])
                    answered = await receiver.call_tool(
                        "pigeon_answer",
                        {"message_id": str(turn.request.id), "message": reply},
                    )
                    assert not answered.isError, answered.content
                response = pending.result()
                assert not response.isError, response.content
                return LeasedTurn.model_validate(response.structuredContent)

            first = await exchange_turn(
                alice, bob, "pigeon_ask", "Can you review the cache?", "Yes."
            )
            second = await exchange_turn(bob, alice, "pigeon_reply", "Which file?", "cache.py")
            third = await exchange_turn(
                alice, bob, "pigeon_reply", "Does the test cover expiry?", "It does."
            )
            unknown = await alice.call_tool(
                "pigeon_ask", {"to": "@alice/agent", "message": "Start another thread?"}
            )
            assert unknown.isError
            assert "no matching session" in unknown.content[0].text
            assert first.request.conversation_id == second.request.conversation_id
            assert third.request.conversation_id == first.request.conversation_id

            second_key = (await alice.call_tool("pigeon_share", {})).structuredContent["result"]
            assert second_key != first_key
            await bob.call_tool("pigeon_connect", {"key": second_key})
            listed = await bob.call_tool("pigeon_status", {})
            body = listed.structuredContent
            sessions = body.get("result", body)["sessions"]
            assert len(sessions) == 2
            ambiguous = await bob.call_tool("pigeon_ask", {"message": "Which session?"})
            assert ambiguous.isError
            assert "several sessions" in ambiguous.content[0].text
            closed = await bob.call_tool(
                "pigeon_close", {"conversation_id": str(first.request.conversation_id)}
            )
            assert not closed.isError
            async with asyncio.TaskGroup() as tasks:
                ask = tasks.create_task(bob.call_tool("pigeon_ask", {"message": "Still open?"}))
                received = await alice.call_tool("pigeon_receive", {})
                request = received.structuredContent["result"]["request"]
                assert request["conversation_id"] != str(first.request.conversation_id)
                await alice.call_tool(
                    "pigeon_answer", {"message_id": request["id"], "message": "Yes."}
                )
            assert not ask.result().isError
            denied = await stranger.call_tool(
                "pigeon_status", {"conversation_id": str(first.request.conversation_id)}
            )
            assert denied.isError
            conversation_id = first.request.conversation_id

        async with (
            asyncio.timeout(10),
            stdio_client(
                StdioServerParameters(command=executable, args=args, env=alice_env)
            ) as streams,
            ClientSession(*streams) as alice,
        ):
            await alice.initialize()
            restored = await alice.call_tool("pigeon_status", {})
            body = restored.structuredContent
            ids = {row["conversation_id"] for row in body.get("result", body)["sessions"]}
            assert str(conversation_id) in ids

    asyncio.run(run())


def test_deny_describes_the_grant(relay, tmp_path):
    profile = tmp_path / "alice.json"
    run_cli(profile, "login", relay.url, "--token-stdin", token=relay.alice)
    completed = subprocess.run(
        cli(profile, "deny", BOB), text=True, capture_output=True, check=True, timeout=10
    )
    assert (
        completed.stdout.strip() == f"Revoked the grant for {BOB}. Invitation sessions stay open."
    )


def test_two_chats_receive_without_blocking_each_other(relay):
    import contextvars
    from contextlib import asynccontextmanager

    from mcp.server.fastmcp import FastMCP

    import pigeon.mcp as mcp_module
    from pigeon.config import Config
    from pigeon.mcp import register_session_tools

    async def exchange():
        accounts = []
        async with open_client(relay.url, relay.alice) as owner:
            for index in range(2):
                token = secrets.token_urlsafe(32)
                shared = await owner.call(Share(session_id=uuid4(), session_token=token))
                accounts.append((f"chat-{index}", token, shared))
        async with open_client(relay.url, relay.bob) as joiner:
            for _name, _token, shared in accounts:
                joined = await joiner.call(Redeem(key=shared["key"], peer_session=True))
                await joiner.turn(
                    Submit(
                        to=joined["address"],
                        conversation_id=joined["conversation_id"],
                        message_id=uuid4(),
                        message="Waiting",
                    )
                )
        configs = {
            name: Config(relay=relay.url, token=token, agent=shared["address"])
            for name, token, shared in accounts
        }
        chat = contextvars.ContextVar("chat")
        server = FastMCP("pigeon-test")

        async def restore(_ctx):
            return configs[chat.get()]

        register_session_tools(
            server, lambda: None, restore=restore, chat_of=lambda _ctx: chat.get()
        )
        entered = []
        release = asyncio.Event()
        real_open = mcp_module.open_client

        @asynccontextmanager
        async def wrapped(url, token):
            async with real_open(url, token) as client:
                entered.append(token)
                if len(entered) == 2:
                    release.set()
                else:
                    await asyncio.wait_for(release.wait(), 2)
                yield client

        mcp_module.open_client = wrapped
        try:

            async def receive(name):
                chat.set(name)
                return await server._tool_manager.call_tool("pigeon_receive", {"wait": 0})

            await asyncio.gather(receive("chat-0"), receive("chat-1"))
        finally:
            mcp_module.open_client = real_open
        assert len(entered) == 2

    asyncio.run(exchange())
