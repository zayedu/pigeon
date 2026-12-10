import asyncio
import json
import os
import sys
import tempfile
from collections import deque
from contextlib import suppress
from pathlib import Path

from .models import PigeonError
from .wake import WAKE_PROMPT


class Prompts:
    """Prompts for the agent. Wakes coalesce, so several peer events cause one wake turn."""

    WAKE = object()

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.wake_queued = False

    async def put(self, prompt: str):
        await self.queue.put(prompt)

    def wake(self) -> bool:
        if self.wake_queued:
            return False
        self.wake_queued = True
        self.queue.put_nowait(self.WAKE)
        return True

    async def get(self) -> str:
        prompt = await self.queue.get()
        if prompt is self.WAKE:
            # A wake that arrives during this turn queues one more, because the agent
            # may already have checked the inbox before that event.
            self.wake_queued = False
            return WAKE_PROMPT
        return prompt


class ACPClient:
    def __init__(self, process: asyncio.subprocess.Process, name: str):
        self.process = process
        self.name = name
        self.pending = {}
        self.next_id = 0
        self.session_id = None
        # Permission requests in arrival order. The user answers the first one.
        self.approvals: deque[dict] = deque()

    def show_approval(self):
        message = self.approvals[0]
        tool = message["params"]["toolCall"].get("title") or "tool call"
        waiting = f" ({len(self.approvals) - 1} more waiting)" if len(self.approvals) > 1 else ""
        print(f"\n{self.name} requests permission for {tool}{waiting}.", flush=True)
        for i, option in enumerate(message["params"]["options"], 1):
            print(f"{i}. {option['name']}", flush=True)
        print("Enter an option number, or press Enter to cancel.", flush=True)

    async def answer_approval(self, line: str):
        request = self.approvals.popleft()
        options = request["params"]["options"]
        outcome = {"outcome": "cancelled"}
        if line.isascii() and line.isdecimal() and len(line) <= 3:
            choice = int(line)
            if 1 <= choice <= len(options):
                outcome = {"outcome": "selected", "optionId": options[choice - 1]["optionId"]}
        await self.send({"id": request["id"], "result": {"outcome": outcome}})
        if self.approvals:
            self.show_approval()

    async def handle_line(self, line: str, prompts: "Prompts") -> bool:
        """Handle one line the user typed. Return False to exit."""
        if self.approvals:
            await self.answer_approval(line)
        elif line == "/exit":
            return False
        elif line:
            await prompts.put(line)
        return True

    async def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await self.process.stdin.drain()

    async def request(self, method, params, timeout=30):
        self.next_id += 1
        request_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            async with asyncio.timeout(timeout):
                await self.send({"id": request_id, "method": method, "params": params})
                return await future
        finally:
            self.pending.pop(request_id, None)

    async def read(self):
        try:
            await self.read_messages()
        except (OSError, ValueError) as exc:
            raise PigeonError("acp", f"{self.name} sent an invalid ACP response.") from exc
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(
                        PigeonError("acp_closed", f"The {self.name} ACP connection closed.")
                    )

    async def read_messages(self):
        while line := await self.process.stdout.readline():
            message = json.loads(line)
            method = message.get("method")
            if method == "session/update" and "id" not in message:
                params = message["params"]
                update = params["update"]
                if params["sessionId"] != self.session_id:
                    continue
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk" and update["content"]["type"] == "text":
                    print(update["content"]["text"], end="", flush=True)
                elif kind == "tool_call":
                    # Show progress so a long tool-heavy turn does not look hung.
                    print(f"\n[tool] {update.get('title') or 'tool call'}", flush=True)
            elif method and "id" in message:
                if (
                    method == "session/request_permission"
                    and message["params"]["sessionId"] == self.session_id
                ):
                    self.approvals.append(message)
                    if len(self.approvals) == 1:
                        self.show_approval()
                    else:
                        tool = message["params"]["toolCall"].get("title") or "tool call"
                        print(f"\n(Queued: permission for {tool}.)", flush=True)
                else:
                    await self.send(
                        {
                            "id": message["id"],
                            "error": {"code": -32601, "message": "Request unavailable"},
                        }
                    )
            elif not method and (future := self.pending.get(message.get("id"))):
                if not future.done():
                    if "error" in message:
                        future.set_exception(
                            PigeonError(
                                "acp",
                                message["error"].get("message", f"{self.name} rejected a request."),
                            )
                        )
                    else:
                        future.set_result(message.get("result"))
        raise PigeonError("acp_closed", f"The {self.name} ACP process exited.")

    async def read_input(self, prompts):
        reader = asyncio.StreamReader()
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
        )
        try:
            while line := await reader.readline():
                if not await self.handle_line(line.decode().strip(), prompts):
                    return
        finally:
            transport.close()

    async def run_prompts(self, prompts):
        while True:
            prompt = await prompts.get()
            try:
                await self.request(
                    "session/prompt",
                    {
                        "sessionId": self.session_id,
                        "prompt": [{"type": "text", "text": prompt}],
                    },
                    timeout=None,
                )
            except PigeonError as exc:
                print(f"\n{self.name}: {exc}", file=sys.stderr)
            print("\n> ", end="", flush=True)


async def run_acp(binary: str, profile: Path, session_id: str | None, *, antigravity: bool = False):
    prompts = Prompts()
    name = "Antigravity" if antigravity else "Cursor"

    async def enqueue_wake(_reader, writer):
        try:
            prompts.wake()
            writer.write(b"1")
            await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    with tempfile.TemporaryDirectory(prefix="pigeon-", dir="/tmp") as directory:
        endpoint = str(Path(directory) / "wake.sock")
        session_file = Path(endpoint).with_suffix(".session")
        async with await asyncio.start_unix_server(enqueue_wake, path=endpoint):
            proc = await asyncio.create_subprocess_exec(
                binary,
                "acp",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
            )
            client = ACPClient(proc, name)
            tasks = [asyncio.create_task(client.read())]
            try:
                await client.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "pigeon", "version": "0.2.5"},
                    },
                )
                if not antigravity:
                    await client.request("authenticate", {"methodId": "cursor_login"})
                flag = "--antigravity-session-file" if antigravity else "--cursor-endpoint"
                params = {
                    "cwd": os.getcwd(),
                    "mcpServers": [
                        {
                            "name": "pigeon-relay",
                            "command": sys.executable,
                            "args": [
                                "-m",
                                "pigeon.cli",
                                "--config",
                                str(profile),
                                "mcp",
                                flag,
                                str(session_file) if antigravity else endpoint,
                            ],
                            "env": [],
                        }
                    ],
                }
                if session_id is not None:
                    params["sessionId"] = session_id
                resume = "session/resume" if antigravity else "session/load"
                method = resume if session_id else "session/new"
                try:
                    result = await client.request(method, params)
                except PigeonError as exc:
                    if antigravity and str(exc) == "Authentication required":
                        raise PigeonError(
                            "auth_required", "Sign in with agy, then retry."
                        ) from None
                    raise
                returned_id = result.get("sessionId") if isinstance(result, dict) else None
                if session_id and returned_id is not None and returned_id != session_id:
                    raise PigeonError("acp_session", "ACP returned a different session ID.")
                client.session_id = session_id or returned_id
                if not isinstance(client.session_id, str) or not client.session_id.strip():
                    raise PigeonError("acp_session", "ACP did not return a usable session ID.")
                session_file.write_text(client.session_id, encoding="utf-8")
                print(
                    f"{name} session {client.session_id}. Type /exit to leave.\n> ",
                    end="",
                    flush=True,
                )
                tasks.extend(
                    [
                        asyncio.create_task(client.read_input(prompts)),
                        asyncio.create_task(client.run_prompts(prompts)),
                    ]
                )
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    async with asyncio.timeout(5):
                        await proc.wait()
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
