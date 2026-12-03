"""Bind Cursor tool calls to the Cursor conversation that made them.

Cursor does not tell MCP servers which chat called a tool. Its preToolUse hook
does receive the conversation ID and can rewrite the tool input, so Pigeon's
hook adds a binding signed with a local key. The MCP server accepts only a
binding with a valid signature. The hook overwrites any binding the agent wrote.
"""

import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from .errors import PigeonError
from .files import config_lock, default_config, write_atomic

FIELD = "chat_binding"
TOOL_PREFIX = "MCP:pigeon_"
CONVERSATION = re.compile(r"[A-Za-z0-9-]{1,128}")
UNBOUND = (
    "Pigeon cannot identify this Cursor chat. Run pigeon setup cursor, reload Cursor, "
    "and retry. Pigeon will not use your account instead."
)
FORGED = (
    "This call's chat_binding was not signed by Pigeon's Cursor hook on this machine. "
    "Leave chat_binding unset. The hook fills it in."
)
# Recovery for a request already claimed when the hook stops running.
CLAIMED = (
    " To finish a request this chat already claimed, pass the claim token from "
    "pigeon_receive to pigeon_answer or pigeon_extend."
)
# Error codes for a call that arrived without a binding. A claim token can still
# authorize finishing that chat's claimed request.
UNBOUND_CODES = frozenset({"chat_unbound", "hook_restored", "hook_removed"})
# Seconds after a repair during which Pigeon will not rewrite hooks.json again. A tool
# that keeps removing the hook wins, while a periodic device-management sync is repaired.
REPAIR_COOLDOWN = 60.0
# Seconds Cursor lets the stop hook run. The hook watches for Pigeon activity for most of
# it, so a Pigeon chat can be woken for up to an hour after each turn.
STOP_TIMEOUT = 3600
STOP_WATCH = STOP_TIMEOUT - 60
# Recovery for any call while the hook is not running.
TOKEN = " If a Pigeon result in this chat gave a chat token, retry with chat_token set to it."


def hooks_path() -> Path:
    return Path.home() / ".cursor" / "hooks.json"


def missing_binding(
    command: str | None, *, may_repair: bool, stop_command: str | None = None
) -> PigeonError:
    """Explain a call without a binding, restoring a removed hook if allowed."""
    path = hooks_path()
    if hook_installed(path):
        return PigeonError(
            "chat_unbound",
            "Pigeon's Cursor hook is installed but did not run for this call. "
            "Reload Cursor, then retry." + TOKEN + CLAIMED,
        )
    if command is None or not may_repair:
        # Rewriting a file another tool keeps resetting would only fight that tool.
        return PigeonError(
            "hook_removed",
            f"Pigeon's hook was removed from {path} again within a minute of Pigeon "
            "restoring it, so Pigeon will not rewrite it now. If a device-management tool "
            "manages that file, ask its owner to allow Pigeon's preToolUse hook." + TOKEN + CLAIMED,
        )
    try:
        register_hook(path, command, stop_command)
    except PigeonError as exc:
        return PigeonError(
            "hook_removed",
            f"Pigeon's hook is missing from {path} and could not be restored: {exc} "
            "Run pigeon setup cursor." + TOKEN + CLAIMED,
        )
    return PigeonError(
        "hook_restored",
        f"Something removed Pigeon's hook from {path}. Pigeon restored it and kept your "
        "other hooks. Retry. Cursor's editor applies the hook at once. The Cursor CLI "
        "needs a new session." + TOKEN + CLAIMED,
    )


def key_path() -> Path:
    return default_config().parent / "cursor-hook.key"


def load_key(*, create: bool) -> bytes | None:
    path = key_path()
    if create and not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Several hooks can start at once. Publish a complete key with a link,
        # which fails if another hook already did, so no reader sees a partial file.
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cursor-hook-") as handle:
            handle.write(os.urandom(32))
            handle.flush()
            os.fsync(handle.fileno())
            with suppress(FileExistsError):
                os.link(handle.name, path)
    try:
        with path.open("rb") as handle:
            if os.fstat(handle.fileno()).st_mode & 0o077:
                raise PigeonError("config_permissions", f"Run chmod 600 on {path}.")
            key = handle.read()
    except FileNotFoundError:
        return None
    return key if len(key) == 32 else None


def sign(conversation_id: str, key: bytes) -> str:
    digest = hmac.new(key, conversation_id.encode(), hashlib.sha256).hexdigest()
    return f"{conversation_id}.{digest}"


def verify(binding: str) -> str:
    conversation_id, _, _ = binding.rpartition(".")
    key = load_key(create=False)
    if (
        key is None
        or not CONVERSATION.fullmatch(conversation_id)
        or not hmac.compare_digest(sign(conversation_id, key), binding)
    ):
        raise PigeonError("chat_binding_invalid", FORGED)
    return conversation_id


def hook(event: dict) -> dict:
    """Answer one Cursor preToolUse event."""
    tool = event.get("tool_name")
    if event.get("hook_event_name") != "preToolUse" or not (
        isinstance(tool, str) and tool.startswith(TOOL_PREFIX)
    ):
        return {"permission": "allow"}
    conversation_id = event.get("conversation_id")
    arguments = event.get("tool_input")
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(conversation_id, str) or not CONVERSATION.fullmatch(conversation_id):
        return {"permission": "deny", "agent_message": UNBOUND, "user_message": UNBOUND}
    key = load_key(create=True)
    if key is None:
        raise PigeonError("chat_binding", f"Pigeon's Cursor key at {key_path()} is unreadable.")
    arguments = dict(arguments or {})
    arguments[FIELD] = sign(conversation_id, key)
    # Allow only continues to Cursor's own MCP approval. It does not approve the call.
    return {"permission": "allow", "updated_input": arguments}


def run_hook() -> int:
    """Answer the preToolUse event on stdin. Load nothing beyond the standard library."""
    try:
        result = hook(json.load(sys.stdin))
    except (PigeonError, ValueError) as exc:
        reason = f"Pigeon's Cursor hook failed: {exc}"
        result = {"permission": "deny", "agent_message": reason, "user_message": reason}
    print(json.dumps(result))
    return 0


def hook_entry(command: str) -> dict:
    return {
        "command": command,
        "matcher": "^" + TOOL_PREFIX,
        "failClosed": True,
        "timeout": 15,
    }


def stop_entry(command: str) -> dict:
    # Each turn's hook decides for itself whether to wake again, so Cursor needs no cap.
    return {"command": command, "loop_limit": None, "timeout": STOP_TIMEOUT}


def register_hook(path: Path, command: str, stop_command: str | None = None):
    """Install Pigeon's preToolUse hook and, if given, its stop hook. Keep other hooks."""
    with config_lock(path):
        original = path.read_bytes() if path.exists() else None
        try:
            settings = json.loads(original) if original is not None else {"version": 1}
        except ValueError:
            raise PigeonError("invalid_config", f"Fix the JSON in {path}, then retry.") from None
        hooks = settings.get("hooks", {}) if isinstance(settings, dict) else None
        wanted = {"preToolUse": (hook_entry(command), is_pigeon_hook)}
        if stop_command is not None:
            wanted["stop"] = (stop_entry(stop_command), is_pigeon_stop_hook)
        updated = {}
        for event, (entry, ours) in wanted.items():
            entries = hooks.get(event, []) if isinstance(hooks, dict) else None
            if not isinstance(entries, list):
                raise PigeonError("invalid_config", f"Fix the hook configuration in {path}.")
            # Replace an earlier Pigeon entry, such as one from a previous install path.
            kept = [item for item in entries if not ours(item)]
            if kept + [entry] != entries:
                updated[event] = kept + [entry]
        if not updated:
            return
        settings.setdefault("version", 1)
        settings.setdefault("hooks", {}).update(updated)
        # Another tool may write without Pigeon's lock. Do not replace its newer copy.
        if (path.read_bytes() if path.exists() else None) != original:
            raise PigeonError("invalid_config", f"{path} changed while Pigeon was updating it.")
        write_atomic(path, json.dumps(settings, indent=2) + "\n")


def is_pigeon_stop_hook(item) -> bool:
    return isinstance(item, dict) and str(item.get("command", "")).endswith(" cursor-stop-hook")


def stop_hook_installed(path: Path) -> bool:
    try:
        entries = json.loads(path.read_text())["hooks"]["stop"]
        return any(is_pigeon_stop_hook(item) for item in entries)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def is_pigeon_hook(item) -> bool:
    return isinstance(item, dict) and str(item.get("command", "")).endswith(" cursor-hook")


def hook_installed(path: Path) -> bool:
    try:
        entries = json.loads(path.read_text())["hooks"]["preToolUse"]
        return any(is_pigeon_hook(item) for item in entries)
    except (OSError, ValueError, KeyError, TypeError):
        return False


async def stop_wake(event: dict, profile: Path, *, watch_for: float = STOP_WATCH) -> dict:
    """Answer a Cursor stop hook event: wait for Pigeon activity, then start a wake turn.

    Cursor submits `followup_message` as the next user message in the chat that just
    finished a turn. A chat without a Pigeon inbox and an open session returns at once.
    The newest hook for a chat replaces an older one, so turns never stack wakes.
    """
    import asyncio
    import secrets
    import time

    from .client import open_client
    from .config import Config, chat_address, chat_share, chat_state, load, remember_chat_address
    from .models import ListCalls, Ping
    from .wake import WAKE_PROMPT, WAKE_RETRY_DELAYS, listen

    conversation = event.get("conversation_id")
    if (
        event.get("hook_event_name") != "stop"
        or event.get("status") != "completed"
        or not isinstance(conversation, str)
        or not CONVERSATION.fullmatch(conversation)
    ):
        return {}
    chat = f"cursor:{conversation}"
    config = load(profile)
    try:
        share = chat_share(profile, config, chat, existing_only=True)
    except PigeonError:
        return {}
    state = chat_state(profile, config, chat)
    owner, woke = state.with_suffix(".stop"), state.with_suffix(".woke")
    claim = secrets.token_hex(8)
    owner.write_text(claim)
    address = chat_address(profile, config, chat)
    if address is None:
        async with open_client(config.relay, config.token) as client:
            address = (await client.call(share.model_copy(update={"resume": True})))["address"]
        remember_chat_address(profile, config, chat, address)
    inbox = Config(relay=config.relay, agent=address, token=share.session_token)
    async with open_client(inbox.relay, inbox.token) as client:
        features = (await client.call(Ping())).get("features", [])
        sessions = await client.call(ListCalls())
    if not any(not row.get("closed") for row in sessions):
        return {}
    # Never wake twice for one request, even if this chat could not claim it.
    attempts = {}
    with suppress(OSError):
        if previous := woke.read_text().strip():
            attempts[previous] = (len(WAKE_RETRY_DELAYS) + 1, 0, time.time() + STOP_TIMEOUT)
    diagnostics: dict = {}
    activity = asyncio.Event()

    async def notify():
        activity.set()

    def superseded() -> bool:
        try:
            return owner.read_text() != claim
        except OSError:
            return True

    listener = asyncio.create_task(
        listen(inbox, notify, features=features, diagnostics=diagnostics, attempts=attempts)
    )
    try:
        until = time.monotonic() + watch_for
        while not activity.is_set():
            if superseded() or time.monotonic() >= until:
                return {}
            with suppress(TimeoutError):
                await asyncio.wait_for(activity.wait(), 1)
    finally:
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener
    if superseded():
        return {}
    request = (diagnostics.get("last_notification") or {}).get("request_id")
    if request:
        write_atomic(woke, request + "\n")
    return {"followup_message": WAKE_PROMPT}
