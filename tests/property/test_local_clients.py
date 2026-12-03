"""Properties of the local client integrations: Cursor hooks and bindings, and the ACP launcher."""

import asyncio
import json
import os
import shutil
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.shared.memory import create_connected_server_and_client_session

from pigeon import cursor, mcp
from pigeon.acp import ACPClient, Prompts
from pigeon.config import Config
from pigeon.models import PigeonError
from pigeon.wake import WAKE_PROMPT

COMMAND = "/opt/pigeon/bin/pigeon --config /p.json cursor-hook"
STOP = "/opt/pigeon/bin/pigeon --config /p.json cursor-stop-hook"
conversations = st.from_regex(r"\A[A-Za-z0-9-]{1,128}\Z")
other_hooks = st.lists(
    st.fixed_dictionaries(
        {"command": st.sampled_from(["/usr/bin/mdm-audit", "lint", "notify cursor-hooks"])},
        optional={"matcher": st.sampled_from(["Shell", "^MCP:"]), "timeout": st.integers(1, 60)},
    ),
    max_size=3,
)
stale_pigeon_hooks = st.lists(
    st.sampled_from(
        [
            {"command": "/old/venv/bin/python -m pigeon.cli cursor-hook"},
            {"command": "/old/venv/bin/python -m pigeon.cli cursor-stop-hook", "loop_limit": 5},
        ]
    ),
    max_size=2,
)


@st.composite
def hook_files(draw):
    """Contents of a hooks.json that other tools and earlier Pigeon installs wrote."""
    if draw(st.integers(0, 5)) == 0:
        return None
    settings = {}
    if draw(st.booleans()):
        settings["version"] = 1
    if draw(st.booleans()):
        settings["managedBy"] = "mdm"
    hooks = {}
    for event in draw(st.lists(st.sampled_from(["preToolUse", "stop", "afterFileEdit"]))):
        hooks[event] = draw(st.permutations(draw(other_hooks) + draw(stale_pigeon_hooks)))
    if hooks or draw(st.booleans()):
        settings["hooks"] = hooks
    return settings


@contextmanager
def config_home():
    directory = Path(tempfile.mkdtemp(prefix="pigeon-hooks-"))
    try:
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory / "config")}):
            yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@given(hook_files(), st.sampled_from([0o600, 0o644, 0o640]), st.booleans())
def test_hook_install_keeps_other_hooks_and_is_idempotent(settings, mode, with_stop):
    with config_home() as home:
        path = home / "hooks.json"
        if settings is not None:
            path.write_text(json.dumps(settings))
            path.chmod(mode)
        stop = STOP if with_stop else None
        cursor.register_hook(path, COMMAND, stop)
        written = json.loads(path.read_text())
        if settings is not None:
            assert path.stat().st_mode & 0o777 == mode
            for key, value in settings.items():
                if key != "hooks":
                    assert written[key] == value
        before = (settings or {}).get("hooks", {})
        wanted = {
            "preToolUse": (
                cursor.hook_entry(COMMAND),
                lambda item: cursor.runs(item, "cursor-hook"),
            )
        }
        if stop:
            wanted["stop"] = (
                cursor.stop_entry(STOP),
                lambda item: cursor.runs(item, "cursor-stop-hook"),
            )
        for event, entries in written["hooks"].items():
            if event not in wanted:
                assert entries == before[event]
                continue
            entry, ours = wanted[event]
            # Other tools' hooks stay in order, and exactly one current Pigeon hook follows them.
            assert entries == [item for item in before.get(event, []) if not ours(item)] + [entry]
        assert set(wanted) <= set(written["hooks"])
        assert cursor.hook_installed(path)
        if stop:
            assert cursor.stop_hook_installed(path)
        snapshot = (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
        cursor.register_hook(path, COMMAND, stop)
        assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == snapshot


@given(
    st.sampled_from(["{", "[]", '{"hooks": []}', '{"hooks": {"preToolUse": {}}}', '"text"']),
    st.booleans(),
)
def test_hook_install_leaves_a_file_it_cannot_read_untouched(raw, with_stop):
    with config_home() as home:
        path = home / "hooks.json"
        path.write_text(raw)
        with pytest.raises(PigeonError):
            cursor.register_hook(path, COMMAND, STOP if with_stop else None)
        assert path.read_text() == raw


@given(
    conversation=conversations,
    supplied=st.none() | st.text(max_size=80),
    arguments=st.dictionaries(st.sampled_from(["message", "wait", "peer"]), st.text(max_size=20)),
)
def test_hook_binding_names_the_calling_chat_whatever_the_agent_supplied(
    conversation, supplied, arguments
):
    with config_home():
        tool_input = dict(arguments)
        if supplied is not None:
            tool_input[cursor.FIELD] = supplied
        event = {
            "hook_event_name": "preToolUse",
            "tool_name": "MCP:pigeon_ask",
            "conversation_id": conversation,
            "tool_input": tool_input,
        }
        updated = cursor.hook(event)["updated_input"]
        assert cursor.verify(updated[cursor.FIELD]) == conversation
        assert {k: v for k, v in updated.items() if k != cursor.FIELD} == arguments
        if supplied is not None and supplied != updated[cursor.FIELD]:
            with pytest.raises(PigeonError):
                cursor.verify(supplied)


@given(conversations, conversations, st.integers(0, 63), st.sampled_from("0123456789abcdef"))
def test_a_binding_verifies_only_for_the_chat_it_was_signed_for(chat, other, index, digit):
    with config_home():
        key = cursor.load_key(create=True)
        binding = cursor.sign(chat, key)
        assert cursor.verify(binding) == chat
        signature = binding.rpartition(".")[2]
        tampered = signature[:index] + digit + signature[index + 1 :]
        forgeries = {f"{other}.{signature}", f"{chat}.{tampered}", chat, signature}
        forgeries.discard(binding)
        for forged in forgeries:
            if forged == cursor.sign(other, key):
                continue
            with pytest.raises(PigeonError):
                cursor.verify(forged)


@given(st.lists(conversations, min_size=1, max_size=6), st.text(min_size=1, max_size=30))
def test_chat_tokens_are_stable_per_chat_and_identify_only_their_chat(chats, guess):
    with mock.patch.dict(mcp.chat_tokens, clear=True):
        chats = [f"cursor:{chat}" for chat in chats]
        issued = {chat: mcp.token_field(chat)["chat_token"] for chat in chats}
        for chat in chats:
            assert mcp.token_field(chat)["chat_token"] == issued[chat]
        assert len(set(issued.values())) == len(set(chats))
        for chat, token in issued.items():
            mcp.bind(None, token)
            assert mcp.bound_chat.get() == chat
        if guess not in issued.values():
            mcp.bind(None, guess)
            assert isinstance(mcp.bound_chat.get(), PigeonError)
        assert mcp.token_field("codex:thread") == {}


@given(
    st.lists(
        st.one_of(
            st.just(("wake",)),
            st.tuples(st.just("put"), st.text(min_size=1, max_size=5)),
            st.just(("get",)),
        ),
        max_size=30,
    )
)
def test_wakes_coalesce_without_losing_a_wake_or_a_user_prompt(ops):
    async def run():
        prompts = Prompts()
        typed, delivered = [], []
        # A wake is owed when one arrived after the last wake turn started.
        owed = False
        for op in ops:
            if op[0] == "wake":
                prompts.wake()
                owed = True
            elif op[0] == "put":
                await prompts.put(op[1])
                typed.append(op[1])
            elif not prompts.queue.empty():
                prompt = await prompts.get()
                if prompt == WAKE_PROMPT:
                    owed = False
                else:
                    delivered.append(prompt)
            waiting = list(prompts.queue._queue)
            assert waiting.count(Prompts.WAKE) <= 1, "Several wake turns are queued."
            assert (Prompts.WAKE in waiting) == owed, "A wake was lost or invented."
        while not prompts.queue.empty():
            prompt = await prompts.get()
            if prompt != WAKE_PROMPT:
                delivered.append(prompt)
        assert delivered == typed

    asyncio.run(run())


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


@given(
    st.lists(st.tuples(st.sampled_from(["s1", "s2"]), st.integers(1, 3)), max_size=8),
    st.lists(st.sampled_from(["1", "2", "3", "", "x", "10"]), max_size=10),
)
def test_each_permission_request_is_answered_once_in_arrival_order(requests, lines):
    def permission(request_id, session, options):
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session,
                "toolCall": {"title": f"tool {request_id}"},
                "options": [{"optionId": f"o{n}", "name": f"O{n}"} for n in range(options)],
            },
        }

    async def run():
        process = FakeProcess(
            [permission(i, session, options) for i, (session, options) in enumerate(requests)]
        )
        client = ACPClient(process, "Cursor")
        client.session_id = "s1"
        with suppress(PigeonError):
            await client.read()
        ours = [(i, options) for i, (session, options) in enumerate(requests) if session == "s1"]
        refused = [frame["id"] for frame in process.stdin.frames]
        assert refused == [i for i, (session, _) in enumerate(requests) if session != "s1"]
        prompts = Prompts()
        for line in lines:
            await client.handle_line(line, prompts)
        answers = process.stdin.frames[len(refused) :]
        answered = len(answers)
        assert [frame["id"] for frame in answers] == [i for i, _ in ours[:answered]]
        for (_, options), line, frame in zip(ours, lines, answers, strict=False):
            outcome = frame["result"]["outcome"]
            if line.isdecimal() and 1 <= int(line) <= options:
                assert outcome == {"outcome": "selected", "optionId": f"o{int(line) - 1}"}
            else:
                assert outcome == {"outcome": "cancelled"}
        # Lines after the last approval go to the agent as prompts.
        assert answered == min(len(ours), len(lines))
        extra = [line for line in lines[answered:] if line and line != "/exit"]
        received = []
        while not prompts.queue.empty():
            received.append(await prompts.get())
        assert received == extra

    asyncio.run(run())


@settings(max_examples=15)
@given(st.lists(st.tuples(st.booleans(), st.sampled_from([0, 30, 59, 60, 61, 600])), max_size=6))
def test_a_removed_hook_is_restored_at_most_once_per_cooldown(events):
    clock = [0.0]
    with config_home() as home:
        hooks = home / ".cursor" / "hooks.json"
        hooks.parent.mkdir()
        cursor.register_hook(hooks, COMMAND)
        server = mcp.create_mcp(
            Config(relay="ws://127.0.0.1:9", agent="@alice/codex", token="t" * 43),
            cursor_chat=True,
            cursor_hook_command=COMMAND,
            profile=home / "profile.json",
        )

        async def run():
            last_repair = None
            async with create_connected_server_and_client_session(server._mcp_server) as session:
                for wipe, elapsed in events:
                    clock[0] += elapsed
                    if wipe:
                        hooks.write_text(json.dumps({"version": 1, "hooks": {"preToolUse": []}}))
                    installed = cursor.hook_installed(hooks)
                    result = await session.call_tool("pigeon_receive", {"wait": 0})
                    text = result.content[0].text
                    assert result.isError
                    if installed:
                        assert "did not run for this call" in text
                    elif last_repair is None or clock[0] - last_repair >= cursor.REPAIR_COOLDOWN:
                        # A periodic device-management sync is repaired every time.
                        assert "Pigeon restored it" in text
                        last_repair = clock[0]
                    else:
                        assert "will not rewrite it now" in text
                    assert cursor.hook_installed(hooks) == ("will not rewrite" not in text)

        with (
            mock.patch.dict(os.environ, {"HOME": str(home)}),
            mock.patch.object(
                mcp, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
            ),
        ):
            asyncio.run(run())
