import json
import os
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from pigeon import cli
from pigeon.cli import HOMEBREW_LAUNCHER_ENV, app, installed_from_index
from pigeon.config import Config, save


def test_homebrew_setup_registers_stable_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    launcher = tmp_path / "opt" / "pigeon" / "bin" / "pigeon"
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv(HOMEBREW_LAUNCHER_ENV, str(launcher))
    profile = tmp_path / "profile.json"
    save(profile, Config(relay="ws://127.0.0.1:8765", agent="@test/agent", token="a" * 43))
    # An entry written by an earlier version upgrades in place.
    (tmp_path / ".cursor").mkdir()
    old = {"command": str(launcher), "args": ["--config", str(profile), "mcp"]}
    (tmp_path / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"pigeon-relay": old}})
    )

    for _ in range(2):
        result = CliRunner().invoke(app, ["--config", str(profile), "setup", "cursor"])
        assert result.exit_code == 0, result.output

    servers = json.loads((Path.home() / ".cursor" / "mcp.json").read_text())["mcpServers"]
    assert servers["pigeon-relay"] == {
        "command": str(launcher),
        "args": ["--config", str(profile), "mcp", "--cursor"],
    }
    hooks = json.loads((Path.home() / ".cursor" / "hooks.json").read_text())
    assert hooks["hooks"]["preToolUse"] == [
        {
            "command": f"{launcher} cursor-hook",
            "matcher": "^MCP:pigeon_",
            "failClosed": True,
            "timeout": 15,
        }
    ]


def test_homebrew_update_uses_brew_instructions(monkeypatch):
    monkeypatch.setenv(HOMEBREW_LAUNCHER_ENV, "/opt/homebrew/opt/pigeon/bin/pigeon")
    monkeypatch.setenv("PATH", "")

    result = CliRunner().invoke(app, ["update"])
    assert result.exit_code == 0
    assert "brew upgrade pigeon" in result.output


def test_update_upgrades_from_the_source_it_was_installed_from(monkeypatch):
    commands = []
    monkeypatch.delenv(HOMEBREW_LAUNCHER_ENV, raising=False)
    monkeypatch.setattr(cli.shutil, "which", lambda _name: "/bin/uv")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda command, **_: commands.append(command) or subprocess.CompletedProcess(command, 0),
    )

    monkeypatch.setattr(cli, "installed_from_index", lambda: True)
    assert CliRunner().invoke(app, ["update"]).exit_code == 0
    assert commands[0] == ["/bin/uv", "tool", "upgrade", "pigeon-agents"]

    commands.clear()
    monkeypatch.setattr(cli, "installed_from_index", lambda: False)
    assert CliRunner().invoke(app, ["update"]).exit_code == 0
    assert commands[0][:4] == ["/bin/uv", "tool", "install", "--reinstall"]
    assert commands[0][4].startswith("git+https://github.com/zayedu/pigeon")


def test_checkout_is_not_mistaken_for_an_index_install():
    # This test runs from an editable checkout, which records its source.
    assert installed_from_index() is False


def test_default_relay_can_be_overridden(monkeypatch):
    def default(env):
        return subprocess.run(
            [sys.executable, "-c", "from pigeon.cli import DEFAULT_RELAY; print(DEFAULT_RELAY)"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    env = {k: v for k, v in os.environ.items() if k != "PIGEON_DEFAULT_RELAY"}
    assert default(env) == "wss://pigeon-relay-rust.vercel.app"
    assert default(env | {"PIGEON_DEFAULT_RELAY": "ws://127.0.0.1:8765"}) == "ws://127.0.0.1:8765"
