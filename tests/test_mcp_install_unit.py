"""Hermetic coverage for `blumkin mcp install` / `mcp status` (blumkin.mcp_install)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from blumkin import mcp_install as mi
from blumkin.cli import main
from blumkin.exit_codes import EXIT_OTHER, EXIT_SUCCESS, EXIT_USAGE


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def all_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    binaries = {"blumkin", "claude", "copilot", "grok"}
    monkeypatch.setattr(
        mi.shutil, "which", lambda name: f"/usr/bin/{name}" if name in binaries else None
    )


@pytest.fixture
def fake_subprocess(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    return calls


# --------------------------------------------------------------------------- module


def test_serve_spec_args() -> None:
    assert mi.ServeSpec().args() == ["mcp", "serve"]
    assert mi.ServeSpec(read_only=True).args() == ["mcp", "serve", "--read-only"]
    assert mi.ServeSpec(profile="work", only=("mail", "calendar")).args() == [
        "mcp",
        "serve",
        "--profile",
        "work",
        "--only",
        "mail",
        "--only",
        "calendar",
    ]


def test_desired_entry_copilot_carries_stdio_and_tools() -> None:
    assert mi.desired_entry("claude", "blumkin", mi.ServeSpec()) == {
        "command": "blumkin",
        "args": ["mcp", "serve"],
    }
    assert mi.desired_entry("copilot", "blumkin", mi.ServeSpec()) == {
        "type": "stdio",
        "command": "blumkin",
        "args": ["mcp", "serve"],
        "tools": ["*"],
    }


def test_detect_knows_nothing_of_cursor(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Cursor is deprecated in favour of Grok: neither its binaries nor a ~/.cursor directory
    # count as a client, and it is not one `mcp install` can register with.
    (home / ".cursor").mkdir()
    monkeypatch.setattr(
        mi.shutil, "which", lambda name: "/x" if name in ("cursor", "cursor-agent") else None
    )
    assert mi.detect() == set()
    assert "cursor" not in mi.CLIENTS


def test_detect_reads_which(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda name: "/x" if name == "claude" else None)
    assert mi.detect() == {"claude"}
    monkeypatch.setattr(mi.shutil, "which", lambda name: "/x")
    assert mi.detect() == {"claude", "copilot", "grok"}


def test_config_path_matrix(home: Path) -> None:
    cwd = Path("/repo")
    assert mi.config_path("claude", "user", cwd) == home / ".claude.json"
    assert mi.config_path("claude", "project", cwd) == cwd / ".mcp.json"
    assert mi.config_path("copilot", "user", cwd) == home / ".copilot" / "mcp-config.json"
    assert mi.config_path("copilot", "project", cwd) == cwd / ".mcp.json"


def test_build_plan_classifies_add_unchanged_update(home: Path, all_clients: None) -> None:
    cwd = home / "repo"
    cwd.mkdir()
    serve = mi.ServeSpec()

    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=serve, cwd=cwd
    )
    assert plan.action == "add"

    (cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"blumkin": mi.desired_entry("copilot", "blumkin", serve)}})
    )
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=serve, cwd=cwd
    )
    assert plan.action == "unchanged"

    (plan,) = mi.build_plan(
        clients=["copilot"],
        scope="project",
        binary="blumkin",
        serve=mi.ServeSpec(read_only=True),
        cwd=cwd,
    )
    assert plan.action == "update"


def test_matches_command_and_missing_required_keys() -> None:
    copilot = mi.desired_entry("copilot", "blumkin", mi.ServeSpec())

    # extra keys the client added (env) are ignored; command must be exact
    ok = {"type": "stdio", "command": "blumkin", "args": ["mcp", "serve"], "env": {}}
    assert mi._matches(ok, copilot, "blumkin") is True

    # a bare `blumkin` left behind after the binary moved no longer matches an abs path
    moved = {"command": "blumkin", "args": ["mcp", "serve"]}
    desired_abs = {"command": "/venv/bin/blumkin", "args": ["mcp", "serve"]}
    assert mi._matches(moved, desired_abs, "/venv/bin/blumkin") is False

    # a Copilot entry missing the required `type` is NOT a match -> forces an update
    no_type = {"command": "blumkin", "args": ["mcp", "serve"], "tools": ["*"]}
    assert mi._matches(no_type, copilot, "blumkin") is False

    # `tools` narrowed by the user is still a match
    narrowed = {**ok, "tools": ["calendar"]}
    assert mi._matches(narrowed, copilot, "blumkin") is True


@pytest.mark.parametrize("placeholder", ["", "   \n"])
def test_apply_file_merges_into_an_empty_placeholder_config(
    home: Path, monkeypatch: pytest.MonkeyPatch, placeholder: str
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(placeholder)  # 0-byte / whitespace-only placeholder (issue #198)
    path.chmod(0o644)  # a client-dropped placeholder carries default umask perms
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    assert mi.apply_plan(plan, binary="blumkin") == "added"
    assert json.loads(path.read_text())["mcpServers"]["blumkin"]["args"] == ["mcp", "serve"]
    # No content to preserve -> the merged file is created private, not left 0644.
    assert (path.stat().st_mode & 0o777) == 0o600


def test_apply_file_preserves_other_servers(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    assert mi.apply_plan(plan, binary="blumkin") == "added"
    data = json.loads(path.read_text())
    assert data["mcpServers"]["other"] == {"command": "x"}
    assert data["mcpServers"]["blumkin"]["args"] == ["mcp", "serve"]


def test_apply_file_refuses_a_malformed_config(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text('{ "mcpServers": { "other": {} },')  # trailing comma - invalid
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    with pytest.raises(mi.McpInstallError, match="not valid JSON"):
        mi.apply_plan(plan, binary="blumkin")
    assert path.read_text() == '{ "mcpServers": { "other": {} },'  # left untouched


def test_apply_file_refuses_a_symlinked_target(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    victim = home / "secret"
    victim.write_text("do not touch")
    (cwd / ".mcp.json").symlink_to(victim)
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    with pytest.raises(mi.McpInstallError, match="symlink"):
        mi.apply_plan(plan, binary="blumkin")
    assert victim.read_text() == "do not touch"


def test_build_plan_updates_a_copilot_entry_missing_type(home: Path, all_clients: None) -> None:
    cwd = home / "repo"
    cwd.mkdir()
    (cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"blumkin": {"command": "blumkin", "args": ["mcp", "serve"]}}})
    )
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    assert plan.action == "update"


def test_grok_add_failure_hides_an_environment_value_the_subprocess_echoes(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "blumkin", ["mcp", "serve"], env_secret=True)

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        failing = cmd[:3] == ["grok", "mcp", "add"] and "--tool-names" in cmd
        err = "error: bad value s3cret-value for API_TOKEN" if failing else ""
        return subprocess.CompletedProcess(cmd, 1 if failing else 0, stdout="", stderr=err)

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError) as raised:
        mi.apply_plan(plan, binary="blumkin")
    assert "s3cret-value" not in f"{raised.value} {raised.value.hint}"
    assert "bad value *** for API_TOKEN" in str(raised.value)


@pytest.mark.parametrize("scope", ["user", "project"])
def test_grok_add_goes_through_grok_mcp_add_with_the_scope(
    home: Path, all_clients: None, fake_subprocess: list[list[str]], scope: mi.Scope
) -> None:
    (plan,) = mi.build_plan(
        clients=["grok"], scope=scope, binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    assert plan.action == "add"
    assert plan.via == "cli"
    assert mi.apply_plan(plan, binary="blumkin") == "added"
    assert fake_subprocess == [
        [
            "grok", "mcp", "add", "--scope", scope, "blumkin", "--",
            "blumkin", "mcp", "serve", "--tool-names", "underscore",
        ]
    ]  # fmt: skip


def test_grok_add_that_times_out_restores_the_previous_entry(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "/old/blumkin", ["mcp", "serve"])
    calls: list[list[str]] = []

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[:3] == ["grok", "mcp", "add"] and "--tool-names" in cmd:
            raise subprocess.TimeoutExpired(cmd, 30)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="timed out"):
        mi.apply_plan(plan, binary="blumkin")
    assert calls[-1][:6] == ["grok", "mcp", "add", "--scope", "user", "blumkin"]
    assert "/old/blumkin" in calls[-1]  # the old entry was put back


def test_grok_add_that_times_out_says_when_the_restore_failed_too(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "/old/blumkin", ["mcp", "serve"])

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["grok", "mcp", "add"]:
            raise subprocess.TimeoutExpired(cmd, 30)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="could NOT be restored"):
        mi.apply_plan(plan, binary="blumkin")


def test_grok_config_paths_and_entry_shape(home: Path) -> None:
    cwd = Path("/repo")
    assert mi.config_path("grok", "user", cwd) == home / ".grok" / "config.toml"
    assert mi.config_path("grok", "project", cwd) == cwd / ".grok" / "config.toml"
    assert mi.desired_entry("grok", "blumkin", mi.ServeSpec(read_only=True)) == {
        "command": "blumkin",
        "args": ["mcp", "serve", "--read-only", "--tool-names", "underscore"],
    }
    # Every other client keeps the dotted ids.
    assert "--tool-names" not in mi.desired_entry("claude", "blumkin", mi.ServeSpec())["args"]
    assert "--tool-names" not in mi.desired_entry("copilot", "blumkin", mi.ServeSpec())["args"]


def test_grok_entry_with_an_unusable_environment_name_is_left_alone(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    path = home / ".grok" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        '[mcp_servers.blumkin]\ncommand = "blumkin"\nargs = ["mcp", "serve"]\n'
        '[mcp_servers.blumkin.env]\n"" = "s3cret-value"\n'
    )
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="unusable variable name") as raised:
        mi.apply_plan(plan, binary="blumkin")
    assert "s3cret-value" not in f"{raised.value} {raised.value.hint}"
    assert fake_subprocess == []  # nothing was removed


def test_grok_entry_with_settings_blumkin_cannot_recreate_is_not_replaced(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    path = home / ".grok" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        '[mcp_servers.blumkin]\ncommand = "/old/blumkin"\nargs = ["mcp", "serve"]\n'
        "startup_timeout_sec = 120\n"
    )
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="startup_timeout_sec"):
        mi.apply_plan(plan, binary="blumkin")
    assert fake_subprocess == []  # nothing was removed


def test_grok_entry_with_the_enabled_flag_grok_writes_itself_is_replaced(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    path = home / ".grok" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        '[mcp_servers.blumkin]\ncommand = "blumkin"\nargs = ["mcp", "serve"]\nenabled = true\n'
    )
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    assert mi.apply_plan(plan, binary="blumkin") == "updated"
    assert fake_subprocess[0][:3] == ["grok", "mcp", "remove"]

    path.write_text(path.read_text().replace("enabled = true", "enabled = false"))
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="enabled"):
        mi.apply_plan(plan, binary="blumkin")  # a disabled entry would come back enabled


def test_grok_entry_with_the_same_command_and_args_is_left_unchanged(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    _write_grok_entry(
        home / ".grok" / "config.toml",
        "blumkin",
        ["mcp", "serve", "--tool-names", "underscore"],
    )
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    assert plan.action == "unchanged"
    assert mi.apply_plan(plan, binary="blumkin") == "unchanged"
    assert fake_subprocess == []


def test_grok_entry_without_the_tool_names_flag_is_updated_by_remove_then_add(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "blumkin", ["mcp", "serve"])
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    assert plan.action == "update"
    assert mi.apply_plan(plan, binary="blumkin") == "updated"
    assert fake_subprocess[0] == ["grok", "mcp", "remove", "--scope", "user", "blumkin"]
    assert fake_subprocess[1][:6] == ["grok", "mcp", "add", "--scope", "user", "blumkin"]


def test_grok_failed_add_never_prints_the_environment_values(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "blumkin", ["mcp", "serve"], env_secret=True)

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        failing = cmd[:3] == ["grok", "mcp", "add"] and "--tool-names" in cmd
        return subprocess.CompletedProcess(cmd, 1 if failing else 0, stdout="", stderr="boom")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError) as raised:
        mi.apply_plan(plan, binary="blumkin")
    shown = f"{raised.value} {raised.value.hint}"
    assert "s3cret-value" not in shown
    assert "API_TOKEN=***" in shown


def test_grok_failed_add_restores_the_previous_entry(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "/old/blumkin", ["mcp", "serve"])
    calls: list[list[str]] = []

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # the first add (the new entry) fails; the restoring add succeeds
        failing = cmd[:3] == ["grok", "mcp", "add"] and "--tool-names" in cmd
        return subprocess.CompletedProcess(cmd, 1 if failing else 0, stdout="", stderr="boom")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="grok mcp add"):
        mi.apply_plan(plan, binary="blumkin")
    assert calls[-1] == [
        "grok", "mcp", "add", "--scope", "user", "blumkin", "--", "/old/blumkin", "mcp", "serve"
    ]  # fmt: skip


def test_grok_failed_add_restores_the_previous_environment_too(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = home / ".grok" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        '[mcp_servers.blumkin]\ncommand = "/old/blumkin"\nargs = ["mcp", "serve"]\n'
        '[mcp_servers.blumkin.env]\nBLUMKIN_CONFIG_DIR = "/tmp/cfg"\n'
    )
    calls: list[list[str]] = []

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        failing = cmd[:3] == ["grok", "mcp", "add"] and "--tool-names" in cmd
        return subprocess.CompletedProcess(cmd, 1 if failing else 0, stdout="", stderr="boom")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError):
        mi.apply_plan(plan, binary="blumkin")
    restore = calls[-1]
    assert restore[:6] == ["grok", "mcp", "add", "--scope", "user", "blumkin"]
    sep = restore.index("--")
    assert restore[6:sep] == ["-e", "BLUMKIN_CONFIG_DIR=/tmp/cfg"]
    assert restore[sep:] == ["--", "/old/blumkin", "mcp", "serve"]


def test_grok_remove_goes_through_grok_mcp_remove(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    _write_grok_entry(home / ".grok" / "config.toml", "blumkin", ["mcp", "serve"])
    assert mi.remove_entry("grok", "user", home) == "removed"
    assert fake_subprocess == [["grok", "mcp", "remove", "--scope", "user", "blumkin"]]


def test_grok_remove_reports_absent_without_calling_grok(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    assert mi.remove_entry("grok", "user", home) == "absent"
    (home / ".grok").mkdir()
    (home / ".grok" / "config.toml").write_text('[other]\nkeep = "me"\n')
    assert mi.remove_entry("grok", "user", home) == "absent"
    assert fake_subprocess == []


def test_grok_remove_without_the_grok_binary_never_edits_the_toml_as_json(
    home: Path, monkeypatch: pytest.MonkeyPatch, fake_subprocess: list[list[str]]
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    path = home / ".grok" / "config.toml"
    _write_grok_entry(path, "blumkin", ["mcp", "serve"])
    before = path.read_text()
    with pytest.raises(mi.McpInstallError, match="not on PATH"):
        mi.remove_entry("grok", "user", home)
    assert path.read_text() == before
    assert fake_subprocess == []


def test_grok_update_keeps_the_existing_environment(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    path = home / ".grok" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        '[mcp_servers.blumkin]\ncommand = "blumkin"\nargs = ["mcp", "serve"]\n'
        '[mcp_servers.blumkin.env]\nBLUMKIN_CONFIG_DIR = "/tmp/cfg"\n'
    )
    (plan,) = mi.build_plan(
        clients=["grok"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    assert plan.action == "update"
    assert mi.apply_plan(plan, binary="blumkin") == "updated"
    add = fake_subprocess[-1]
    assert add[:6] == ["grok", "mcp", "add", "--scope", "user", "blumkin"]
    sep = add.index("--")
    assert add[6:sep] == ["-e", "BLUMKIN_CONFIG_DIR=/tmp/cfg"]
    assert add[sep:] == ["--", "blumkin", "mcp", "serve", "--tool-names", "underscore"]


def test_apply_cli_fresh_add_does_not_remove_first(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    (plan,) = mi.build_plan(
        clients=["claude"],
        scope="user",
        binary="blumkin",
        serve=mi.ServeSpec(read_only=True),
        cwd=home,
    )
    assert mi.apply_plan(plan, binary="blumkin") == "added"
    assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_subprocess)
    add = next(c for c in fake_subprocess if c[:3] == ["claude", "mcp", "add"])
    assert add == [
        "claude",
        "mcp",
        "add",
        "blumkin",
        "-s",
        "user",
        "--transport",
        "stdio",
        "--",
        "blumkin",
        "mcp",
        "serve",
        "--read-only",
    ]


def test_apply_cli_update_removes_then_adds(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"blumkin": {"command": "blumkin", "args": ["mcp", "serve"]}}})
    )
    (plan,) = mi.build_plan(
        clients=["claude"],
        scope="user",
        binary="blumkin",
        serve=mi.ServeSpec(read_only=True),
        cwd=home,
    )
    assert plan.action == "update"
    assert mi.apply_plan(plan, binary="blumkin") == "updated"
    assert ["claude", "mcp", "remove", "blumkin", "-s", "user"] in fake_subprocess


def test_apply_cli_restores_previous_entry_on_add_failure(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".claude.json").write_text(
        json.dumps(
            {"mcpServers": {"blumkin": {"command": "/old/bin/blumkin", "args": ["mcp", "serve"]}}}
        )
    )
    calls: list[list[str]] = []

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        rc = 1 if cmd[:3] == ["claude", "mcp", "add"] else 0  # the replacing add fails
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="nope")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["claude"],
        scope="user",
        binary="blumkin",
        serve=mi.ServeSpec(read_only=True),
        cwd=home,
    )
    with pytest.raises(mi.McpInstallError, match="claude mcp add"):
        mi.apply_plan(plan, binary="blumkin")
    # add-json put the old entry back verbatim (preserves every key)
    restore = next(c for c in calls if c[:3] == ["claude", "mcp", "add-json"])
    assert json.loads(restore[-1]) == {"command": "/old/bin/blumkin", "args": ["mcp", "serve"]}


def test_apply_cli_copilot_restore_reconstructs_env_and_tools(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".copilot").mkdir()
    (home / ".copilot" / "mcp-config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "blumkin": {
                        "type": "stdio",
                        "command": "blumkin",
                        "args": ["mcp", "serve"],
                        "tools": ["calendar", "mail"],
                        "env": {"BLUMKIN_PROFILE": "work"},
                    }
                }
            }
        )
    )
    calls: list[list[str]] = []

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # the replacing add fails; remove and the restore add succeed
        rc = 1 if cmd[:3] == ["copilot", "mcp", "add"] and "--read-only" in cmd else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="nope")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["copilot"],
        scope="user",
        binary="blumkin",
        serve=mi.ServeSpec(read_only=True),
        cwd=home,
    )
    assert plan.action == "update"
    with pytest.raises(mi.McpInstallError, match="copilot mcp add"):
        mi.apply_plan(plan, binary="blumkin")
    restore = [c for c in calls if c[:3] == ["copilot", "mcp", "add"]][-1]
    assert "--tools" in restore and restore[restore.index("--tools") + 1] == "calendar,mail"
    assert "--env" in restore and "BLUMKIN_PROFILE=work" in restore


def test_apply_cli_claude_project_scope_refuses_a_symlink(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    cwd = home / "repo"
    cwd.mkdir()
    victim = home / "secret"
    victim.write_text("keep me")
    (cwd / ".mcp.json").symlink_to(victim)
    (plan,) = mi.build_plan(
        clients=["claude"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    with pytest.raises(mi.McpInstallError, match="symlink"):
        mi.apply_plan(plan, binary="blumkin")
    assert not any(c[:2] == ["claude", "mcp"] for c in fake_subprocess)
    assert victim.read_text() == "keep me"


def test_apply_cli_reports_when_restore_also_fails(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"blumkin": {"command": "blumkin", "args": ["mcp", "serve"]}}})
    )

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        rc = 0 if cmd[:3] == ["claude", "mcp", "remove"] else 1  # remove ok, both adds fail
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="down")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["claude"],
        scope="user",
        binary="blumkin",
        serve=mi.ServeSpec(read_only=True),
        cwd=home,
    )
    with pytest.raises(mi.McpInstallError, match="could NOT be restored"):
        mi.apply_plan(plan, binary="blumkin")


def test_apply_file_write_is_atomic_and_cleans_up(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))

    monkeypatch.setattr(mi.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    with pytest.raises(mi.McpInstallError, match="could not write"):
        mi.apply_plan(plan, binary="blumkin")
    assert json.loads(path.read_text())["mcpServers"] == {"other": {"command": "x"}}  # intact
    assert not list(path.parent.glob(".*blumkin*"))  # temp file cleaned up


def test_command_is_current(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mi.command_is_current("blumkin", "blumkin") is True
    monkeypatch.setattr(
        mi.shutil, "which", lambda n: "/opt/bin/blumkin" if n == "blumkin" else None
    )
    assert mi.command_is_current("blumkin", "/opt/bin/blumkin") is True
    assert mi.command_is_current("/dead/venv/bin/blumkin", "blumkin") is False


def test_apply_cli_nonzero_returncode_raises(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        rc = 1 if cmd[:3] == ["claude", "mcp", "add"] else 0
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="boom")

    monkeypatch.setattr(mi.subprocess, "run", _run)
    (plan,) = mi.build_plan(
        clients=["claude"], scope="user", binary="blumkin", serve=mi.ServeSpec(), cwd=home
    )
    with pytest.raises(mi.McpInstallError, match="claude mcp add"):
        mi.apply_plan(plan, binary="blumkin")


# --------------------------------------------------------------------------- CLI


def _invoke(args: list[str], **kw: Any) -> Any:
    return CliRunner().invoke(main, args, **kw)


_COPILOT_PROJECT = ["mcp", "install", "--client", "copilot", "--scope", "project", "--yes"]


def test_cli_install_writes_and_is_idempotent(
    home: Path, all_clients: None, fake_subprocess: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    first = _invoke([*_COPILOT_PROJECT, "--json"])
    assert first.exit_code == EXIT_SUCCESS, first.output
    payload = json.loads(first.output)
    assert payload["ok"] is True
    assert payload["clients"][0]["action"] == "added"
    assert (home / ".mcp.json").is_file()

    again = _invoke([*_COPILOT_PROJECT, "--json"])
    assert json.loads(again.output)["clients"][0]["action"] == "unchanged"


def test_a_dev_run_does_not_claim_blumkin_is_missing_from_path(
    home: Path,
    all_clients: None,
    fake_subprocess: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Registering the launcher is a choice, not a missing binary (#564)."""
    launcher = tmp_path / "blumkin-launcher"
    launcher.write_text("#!/bin/sh\n")
    monkeypatch.chdir(home)
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(launcher))
    result = _invoke(_COPILOT_PROJECT)
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "is not on PATH" not in result.output
    assert f"registering the dev launcher {launcher}" in result.output


def test_a_dev_run_hints_at_the_launcher_not_a_bare_blumkin(
    all_clients: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launcher = tmp_path / "blumkin-launcher"
    launcher.write_text("#!/bin/sh\n")
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(launcher))
    result = _invoke(["mcp", "install", "--client", "copilot", "--scope", "user", "--json"])
    assert result.exit_code == EXIT_USAGE
    hint = json.loads(result.output)["hint"]
    assert f"`{launcher} mcp install --yes --scope user`" in hint


def test_the_launcher_hint_quotes_a_path_with_spaces(
    all_clients: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A checkout under `work tree` would otherwise copy as two shell words (#564)."""
    folder = tmp_path / "work tree"
    folder.mkdir()
    launcher = folder / "blumkin-launcher"
    launcher.write_text("#!/bin/sh\n")
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(launcher))
    result = _invoke(["mcp", "install", "--client", "copilot", "--scope", "user", "--json"])
    hint = json.loads(result.output)["hint"]
    assert f"`'{launcher}' mcp install --yes --scope user`" in hint


def _worktree_launcher(tmp_path: Path, *, linked: bool) -> Path:
    root = tmp_path / ("linked" if linked else "primary")
    (root / "scripts" / "dev").mkdir(parents=True)
    # A linked worktree has a `.git` file pointing at a per-worktree folder in the main
    # repository, and that folder holds a `commondir` file; a clone has a `.git` directory.
    if linked:
        per_worktree = tmp_path / "main" / ".git" / "worktrees" / "x"
        per_worktree.mkdir(parents=True)
        (per_worktree / "commondir").write_text("../..\n")
        (root / ".git").write_text(f"gitdir: {per_worktree}\n")
    else:
        (root / ".git").mkdir()
    launcher = root / "scripts" / "dev" / "blumkin"
    launcher.write_text("#!/bin/sh\n")
    return launcher


def test_installing_from_a_linked_worktree_warns_and_reports_the_real_command(
    home: Path,
    all_clients: None,
    fake_subprocess: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A worktree is short-lived: the entry breaks once it is removed (#565)."""
    launcher = _worktree_launcher(tmp_path, linked=True)
    monkeypatch.chdir(home)
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(launcher))
    payload = json.loads(_invoke([*_COPILOT_PROJECT, "--json"]).output)
    assert payload["serve"][0] == str(launcher)
    assert payload["serve"][1:] == ["mcp", "serve"]
    (warning,) = payload["warnings"]
    assert "worktree" in warning and "removed" in warning
    human = _invoke(_COPILOT_PROJECT).output
    assert "warning:" in human and "worktree" in human


def test_only_a_real_linked_worktree_triggers_the_warning(tmp_path: Path) -> None:
    """Judged by git's own metadata, not by whether a path happens to contain `/worktrees/`."""

    def launcher_with_git_file(name: str, gitdir: Path, *, commondir: bool) -> Path:
        gitdir.mkdir(parents=True, exist_ok=True)
        if commondir:
            (gitdir / "commondir").write_text("../..\n")
        root = tmp_path / name
        (root / "scripts" / "dev").mkdir(parents=True)
        (root / ".git").write_text(f"gitdir: {gitdir}\n")
        launcher = root / "scripts" / "dev" / "blumkin"
        launcher.write_text("#!/bin/sh\n")
        return launcher

    submodule = launcher_with_git_file(
        "sub", tmp_path / "super" / ".git" / "modules" / "sub", commondir=False
    )
    # A primary clone whose git directory merely lives under a folder named `worktrees`.
    separate = launcher_with_git_file(
        "sep", tmp_path / "data" / "worktrees" / "repo.git", commondir=False
    )
    linked = launcher_with_git_file(
        "lnk", tmp_path / "main" / ".git" / "worktrees" / "x", commondir=True
    )
    assert mi.launcher_worktree_warning(str(submodule)) is None
    assert mi.launcher_worktree_warning(str(separate)) is None
    assert mi.launcher_worktree_warning(str(linked)) is not None
    # A relative `gitdir:` resolves from the `.git` file's own folder.
    relative_root = tmp_path / "rel"
    (relative_root / "scripts" / "dev").mkdir(parents=True)
    (relative_root.parent / "rel-main" / ".git" / "worktrees" / "r").mkdir(parents=True)
    (relative_root.parent / "rel-main" / ".git" / "worktrees" / "r" / "commondir").write_text(
        "../..\n"
    )
    (relative_root / ".git").write_text("gitdir: ../rel-main/.git/worktrees/r\n")
    relative = relative_root / "scripts" / "dev" / "blumkin"
    relative.write_text("#!/bin/sh\n")
    assert mi.launcher_worktree_warning(str(relative)) is not None
    # A symlink to a launcher inside a worktree (say, in ~/bin) is still that launcher.
    link = tmp_path / "bin-blumkin"
    link.symlink_to(linked)
    assert mi.launcher_worktree_warning(str(link)) is not None


def test_the_human_server_line_quotes_a_launcher_path_with_spaces(
    home: Path,
    all_clients: None,
    fake_subprocess: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "work tree"
    (root / "scripts" / "dev").mkdir(parents=True)
    launcher = root / "scripts" / "dev" / "blumkin"
    launcher.write_text("#!/bin/sh\n")
    monkeypatch.chdir(home)
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(launcher))
    out = _invoke(_COPILOT_PROJECT).output
    assert f"server: '{launcher}' mcp serve" in out


def test_the_install_help_describes_the_warnings_field() -> None:
    from blumkin import help_text

    assert "`warnings`" in help_text.MCP_INSTALL_EPILOG
    assert "worktree" in help_text.MCP_INSTALL_EPILOG
    # `serve` is what this run offers to register; each client's action says what happened.
    assert "offers to register" in help_text.MCP_INSTALL_EPILOG


def test_installing_from_a_plain_clone_or_a_release_does_not_warn(
    home: Path,
    all_clients: None,
    fake_subprocess: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(home)
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(_worktree_launcher(tmp_path, linked=False)))
    assert json.loads(_invoke([*_COPILOT_PROJECT, "--json"]).output)["warnings"] == []
    monkeypatch.delenv("BLUMKIN_DEV")
    monkeypatch.delenv("BLUMKIN_DEV_LAUNCHER")
    released = json.loads(_invoke([*_COPILOT_PROJECT, "--json"]).output)
    assert released["warnings"] == [] and released["serve"][:1] == ["blumkin"]


def test_cli_install_no_client_detected_is_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    monkeypatch.setattr(mi, "detect", lambda clients=mi.CLIENTS: set())
    result = _invoke(["mcp", "install", "--scope", "user", "--yes", "--json"])
    assert result.exit_code == EXIT_USAGE
    assert json.loads(result.output)["error"] == "usage_error"


def test_cli_install_without_scope_non_interactive_is_usage_error(all_clients: None) -> None:
    result = _invoke(["mcp", "install", "--client", "copilot", "--yes", "--json"])
    assert result.exit_code == EXIT_USAGE
    assert "scope is required" in json.loads(result.output)["message"]


def test_cli_install_non_tty_without_yes_is_usage_error(all_clients: None) -> None:
    # CliRunner gives a non-TTY stdin/stdout: writing every client's config
    # without the per-client prompt must require an explicit --yes.
    result = _invoke(["mcp", "install", "--client", "copilot", "--scope", "user", "--json"])
    assert result.exit_code == EXIT_USAGE
    assert "--yes" in json.loads(result.output)["message"]


def test_cli_install_reports_a_failing_client(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)

    def _boom(plan: mi.ClientPlan, **_kw: Any) -> str:
        raise mi.McpInstallError("copilot mcp add failed", hint="try again")

    monkeypatch.setattr(mi, "apply_plan", _boom)
    result = _invoke(
        ["mcp", "install", "--client", "copilot", "--scope", "user", "--yes", "--json"]
    )
    assert result.exit_code == EXIT_OTHER
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["clients"][0]["action"] == "failed"


def test_cli_status_lists_registrations(
    home: Path, all_clients: None, fake_subprocess: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    _invoke(_COPILOT_PROJECT)
    result = _invoke(["mcp", "status", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    payload = json.loads(result.output)
    assert "copilot" in payload["detected"]
    copilot_regs = [r for r in payload["registrations"] if r["client"] == "copilot"]
    assert copilot_regs and copilot_regs[0]["args"] == ["mcp", "serve"]
    assert copilot_regs[0]["resolves_to_blumkin"] is True


def test_cli_status_empty_and_stale(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    empty = _invoke(["mcp", "status"])
    assert "no client has blumkin registered" in empty.output

    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"blumkin": {"command": "/dead/bin/blumkin", "args": []}}})
    )
    stale = _invoke(["mcp", "status", "--json"])
    reg = json.loads(stale.output)["registrations"][0]
    assert reg["resolves_to_blumkin"] is False
    assert "does not resolve" in _invoke(["mcp", "status"]).output


def test_cli_install_force_reapplies_a_matching_entry(
    home: Path, all_clients: None, fake_subprocess: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    _invoke([*_COPILOT_PROJECT, "--json"])
    forced = _invoke([*_COPILOT_PROJECT, "--force", "--json"])
    assert json.loads(forced.output)["clients"][0]["action"] == "updated"


def _tty(monkeypatch: pytest.MonkeyPatch) -> None:
    import blumkin.cli as cli

    monkeypatch.setattr(cli, "_stdio_is_tty", lambda: True)


def _write_grok_entry(
    path: Path, command: str, args: list[str], *, env_secret: bool = False
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    quoted = ", ".join(json.dumps(a) for a in args)
    env = '[mcp_servers.blumkin.env]\nAPI_TOKEN = "s3cret-value"\n' if env_secret else ""
    path.write_text(
        '[other]\nkeep = "me"\n\n[mcp_servers.blumkin]\n'
        f"command = {json.dumps(command)}\nargs = [{quoted}]\n{env}"
    )


def test_cli_install_interactive_decline_skips_without_writing(
    home: Path, all_clients: None, fake_subprocess: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    _tty(monkeypatch)
    # scope prompt -> project; read-only? -> n; families -> blank; confirm copilot -> n
    result = _invoke(["mcp", "install", "--client", "copilot"], input="project\nn\n\nn\n")
    assert result.exit_code == EXIT_SUCCESS
    assert "skipped" in result.output
    assert not (home / ".mcp.json").exists()


def test_cli_install_interactive_confirm_writes(
    home: Path, all_clients: None, fake_subprocess: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(home)
    _tty(monkeypatch)
    result = _invoke(["mcp", "install", "--client", "copilot"], input="project\nn\n\ny\n")
    assert result.exit_code == EXIT_SUCCESS
    assert "added" in result.output
    assert (home / ".mcp.json").is_file()


def test_apply_file_keeps_a_locked_down_file_private(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"secret": {"env": {"TOKEN": "x"}}}}))
    path.chmod(0o600)
    (plan,) = mi.build_plan(
        clients=["copilot"], scope="project", binary="blumkin", serve=mi.ServeSpec(), cwd=cwd
    )
    mi.apply_plan(plan, binary="blumkin")
    assert (path.stat().st_mode & 0o777) == 0o600
    assert json.loads(path.read_text())["mcpServers"]["secret"] == {"env": {"TOKEN": "x"}}


@pytest.mark.parametrize(
    ("client", "path_parts", "expected"),
    [
        ("claude", (".claude.json",), ["claude", "mcp", "remove", "blumkin", "-s", "user"]),
        (
            "copilot",
            (".copilot", "mcp-config.json"),
            ["copilot", "mcp", "remove", "blumkin"],
        ),
    ],
)
def test_remove_entry_cli_driven_runs_client_remove(
    home: Path,
    all_clients: None,
    fake_subprocess: list[list[str]],
    client: str,
    path_parts: tuple[str, ...],
    expected: list[str],
) -> None:
    path = home.joinpath(*path_parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"blumkin": {"command": "blumkin", "args": []}}}))

    assert mi.remove_entry(client, "user", home) == "removed"
    assert expected in fake_subprocess


def test_remove_entry_cli_driven_invalid_json_still_runs_client_remove(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    path = home / ".claude.json"
    path.write_text("{ not json")

    assert mi.remove_entry("claude", "user", home) == "removed"
    assert ["claude", "mcp", "remove", "blumkin", "-s", "user"] in fake_subprocess
    assert path.read_text() == "{ not json"


def test_remove_entry_file_driven_preserves_other_servers(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"mcpServers": {"blumkin": {"command": "blumkin"}, "other": {"command": "x"}}})
    )
    path.chmod(0o600)

    assert mi.remove_entry("copilot", "project", cwd) == "removed"
    assert json.loads(path.read_text()) == {"mcpServers": {"other": {"command": "x"}}}
    assert path.stat().st_mode & 0o777 == 0o600


def test_remove_entry_file_driven_write_is_atomic_and_cleans_up(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"blumkin": {"command": "blumkin"}}}))

    def _boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(mi.os, "replace", _boom)

    with pytest.raises(mi.McpInstallError, match="could not write"):
        mi.remove_entry("copilot", "project", cwd)

    assert json.loads(path.read_text()) == {"mcpServers": {"blumkin": {"command": "blumkin"}}}
    assert list(path.parent.glob(".*.blumkin-*")) == []


def test_remove_entry_absent_returns_absent(home: Path, fake_subprocess: list[list[str]]) -> None:
    assert mi.remove_entry("claude", "user", home) == "absent"
    assert fake_subprocess == []


def test_remove_entry_cli_branch_returns_absent_for_a_readable_non_blumkin_config(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    path = home / ".claude.json"
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "other"}}}))

    assert mi.remove_entry("claude", "user", home) == "absent"
    assert fake_subprocess == []


def test_remove_entry_cli_failure_raises(
    home: Path, all_clients: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = home / ".claude.json"
    path.write_text(json.dumps({"mcpServers": {"blumkin": {"command": "blumkin", "args": []}}}))

    def _run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    monkeypatch.setattr(mi.subprocess, "run", _run)

    with pytest.raises(mi.McpInstallError, match="could not remove"):
        mi.remove_entry("claude", "user", home)


def test_remove_entry_claude_project_scope_refuses_a_symlink_on_remove(
    home: Path, all_clients: None, fake_subprocess: list[list[str]]
) -> None:
    cwd = home / "repo"
    cwd.mkdir()
    victim = home / "secret"
    victim.write_text(
        json.dumps({"mcpServers": {"blumkin": {"command": "blumkin", "args": ["mcp", "serve"]}}})
    )
    (cwd / ".mcp.json").symlink_to(victim)

    with pytest.raises(mi.McpInstallError, match="symlink"):
        mi.remove_entry("claude", "project", cwd)

    assert fake_subprocess == []
    assert json.loads(victim.read_text())["mcpServers"]["blumkin"]["command"] == "blumkin"


def test_remove_entry_file_driven_invalid_servers_returns_absent(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"mcpServers": []}))

    assert mi.remove_entry("copilot", "project", cwd) == "absent"
    assert json.loads(path.read_text()) == {"mcpServers": []}


def test_remove_entry_file_driven_invalid_json_raises(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    cwd = home / "repo"
    cwd.mkdir()
    path = cwd / ".mcp.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{ not json")

    with pytest.raises(mi.McpInstallError, match="not valid JSON"):
        mi.remove_entry("copilot", "project", cwd)


def test_remove_entry_cli_clients_fall_back_to_file_when_binary_is_missing(
    home: Path, monkeypatch: pytest.MonkeyPatch, fake_subprocess: list[list[str]]
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    path = home / ".claude.json"
    path.write_text(json.dumps({"mcpServers": {"blumkin": {"command": "blumkin"}}}))

    assert mi.remove_entry("claude", "user", home) == "removed"
    assert json.loads(path.read_text()) == {"mcpServers": {}}
    assert fake_subprocess == []


def test_remove_entry_user_scope_honours_a_dotfile_symlink(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mi.shutil, "which", lambda _n: None)
    real = home / "dotfiles" / "claude.json"
    real.parent.mkdir(parents=True)
    real.write_text(json.dumps({"mcpServers": {"blumkin": {"command": "blumkin"}}}))
    path = home / ".claude.json"
    path.symlink_to(real)

    assert mi.remove_entry("claude", "user", home) == "removed"
    assert path.is_symlink()
    assert json.loads(real.read_text()) == {"mcpServers": {}}


def test_a_dev_run_registers_the_launcher_not_a_blumkin_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = tmp_path / "blumkin-launcher"
    launcher.write_text("#!/bin/sh\n")
    monkeypatch.setattr(mi.shutil, "which", lambda name: "/usr/local/bin/blumkin")
    monkeypatch.delenv("BLUMKIN_DEV", raising=False)
    monkeypatch.delenv("BLUMKIN_DEV_LAUNCHER", raising=False)
    assert mi.resolve_binary() == ("blumkin", True)
    monkeypatch.setenv("BLUMKIN_DEV", "1")
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(launcher))
    assert mi.resolve_binary() == (str(launcher), False)
    monkeypatch.setenv("BLUMKIN_DEV_LAUNCHER", str(tmp_path / "missing"))
    assert mi.resolve_binary() == ("blumkin", True)


def test_serve_spec_registers_the_indexed_tool_mode_only_when_asked() -> None:
    from blumkin.mcp_install import ServeSpec

    assert ServeSpec().args() == ["mcp", "serve"]
    assert ServeSpec(tool_mode="indexed").args() == ["mcp", "serve", "--tool-mode", "indexed"]
