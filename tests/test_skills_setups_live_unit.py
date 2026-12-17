"""The live-run harness (`evals/skills_setups_live.py`): no model is called here.

The property that matters is that nothing a model asks for is ever run: the stub server
records a call and answers with a canned result, so a draft or a reaction is never made.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "evals" / "skills_setups_live.py"


def _load():
    sys.path.insert(0, str(_PATH.parent))
    spec = importlib.util.spec_from_file_location("skills_setups_live_eval", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["skills_setups_live_eval"] = module
    spec.loader.exec_module(module)
    return module


live = _load()


def _talk(setup: str, tmp_path: Path, calls: list[tuple[str, dict]]) -> tuple[list[dict], Path]:
    record = tmp_path / "calls.jsonl"
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    messages = [init, {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    for index, (name, arguments) in enumerate(calls, start=2):
        messages.append(
            {
                "jsonrpc": "2.0",
                "id": index,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
    env = {**os.environ, "BLUMKIN_EVAL_RECORD": str(record), "BLUMKIN_CONFIG_DIR": str(tmp_path)}
    server = subprocess.Popen(
        [sys.executable, str(_PATH), "--serve", setup],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=env,
    )
    assert server.stdin is not None and server.stdout is not None
    replies: list[dict] = []
    try:
        for message in messages:  # a request is sent only once the last one was answered
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()
            if "id" in message:
                replies.append(json.loads(server.stdout.readline()))
    finally:
        server.stdin.close()
        server.wait(timeout=30)
    return replies, record


def test_a_write_call_is_recorded_and_never_run(tmp_path: Path) -> None:
    replies, record = _talk("flat", tmp_path, [("chat.react", {"chat": "x", "emoji": "like"})])

    by_id = {r["id"]: r for r in replies if "id" in r}
    text = by_id[2]["result"]["content"][0]["text"]
    assert "nothing was run" in text
    assert [json.loads(line)["call"] for line in record.read_text().splitlines()] == ["chat.react"]
    assert not (tmp_path / "config.toml").exists()  # no account was loaded, so none was reached


def test_the_indexed_stub_records_a_call_through_skills_call_by_the_skill_it_names(
    tmp_path: Path,
) -> None:
    replies, record = _talk(
        "indexed",
        tmp_path,
        [
            ("skills.search", {"query": "draft"}),
            ("skills.call", {"skill": "mail.draft", "arguments": {"to": ["a@example.com"]}}),
        ],
    )

    by_id = {r["id"]: r for r in replies if "id" in r}
    assert "mail.draft" in by_id[2]["result"]["content"][0]["text"]  # the real offline search
    assert "nothing was run" in by_id[3]["result"]["content"][0]["text"]
    assert [json.loads(line)["call"] for line in record.read_text().splitlines()] == [
        "skills.search",
        "skills.call:mail.draft",
    ]


def test_the_stub_stops_a_run_that_keeps_calling(tmp_path: Path) -> None:
    calls = [("mail.list", {})] * (live.CALL_LIMIT + 2)

    replies, _ = _talk("flat", tmp_path, calls)

    last = max((r for r in replies if "id" in r), key=lambda r: r["id"])
    assert "limit reached" in last["result"]["content"][0]["text"]


def test_a_skills_only_reply_is_read_as_the_command_lines_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = (
        "I would run:\n```\nblumkin profiles list --json\nblumkin mail search --query 'x' \\\n```\n"
        "and then nothing else."
    )
    monkeypatch.setattr(live, "_claude", lambda *a, **k: reply)
    task = {"skill_file": "blumkin-mail", "prompt": "Find a mail by its subject."}

    assert live._skills_only(task, "sonnet") == [
        "blumkin profiles list --json",
        "blumkin mail search --query 'x'",
    ]


def test_a_command_continued_with_a_backslash_is_one_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = "```\nblumkin calendar suggest \\\n  --with a@example.com \\\n  --json\n```"
    monkeypatch.setattr(live, "_claude", lambda *a, **k: reply)
    task = {"skill_file": "blumkin-calendar", "prompt": "Find a time."}

    assert live._skills_only(task, "sonnet") == [
        "blumkin calendar suggest --with a@example.com --json"
    ]


def test_the_model_runs_only_against_the_recording_stub_with_no_built_in_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def fake(extra: list[str], prompt: str, model: str, **_: object) -> str:
        seen.append(extra)
        return ""

    monkeypatch.setattr(live, "_claude", fake)
    task = {"id": "t", "prompt": "p", "skill_file": "blumkin", "accept": [], "queries": []}

    assert live.run_once(task, "flat", "sonnet") == []

    (flags,) = seen
    assert flags[flags.index("--tools") + 1] == ""  # no shell, no file access
    assert "--strict-mcp-config" in flags  # only the stub, no real blumkin server
    assert flags[flags.index("--allowedTools") + 1] == "mcp__blumkin"


def test_a_run_is_scored_from_its_recorded_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "run_once", lambda task, setup, model: ["mail.draft"])

    rows = live.evaluate(model="m", runs=2, only="draft-mail")

    assert len(rows) == 2 * len(live.SETUPS)
    assert all(row["first_choice_correct"] and row["reached"] for row in rows)


def test_the_flat_setup_skips_a_task_it_has_no_skill_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "run_once", lambda task, setup, model: [])

    rows = live.evaluate(model="m", runs=1, only="list-domain-skills")

    assert {row["setup"] for row in rows} == {"indexed", "skills-only"}


def test_the_stub_does_not_ask_for_the_go_ahead_the_real_tools_ask_for(tmp_path: Path) -> None:
    """`claude --print` has nobody to ask and would deny the call before it is recorded."""
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    for setup in ("flat", "indexed"):
        server = subprocess.Popen(
            [sys.executable, str(_PATH), "--serve", setup],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "BLUMKIN_EVAL_RECORD": str(tmp_path / "c.jsonl")},
        )
        assert server.stdin is not None and server.stdout is not None
        try:
            server.stdin.write(json.dumps(init) + "\n")
            server.stdin.flush()
            server.stdout.readline()
            server.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            )
            server.stdin.write(json.dumps(listing) + "\n")
            server.stdin.flush()
            tools = json.loads(server.stdout.readline())["result"]["tools"]
        finally:
            server.stdin.close()
            server.wait(timeout=30)
        assert tools
        assert all("anthropic/requiresUserInteraction" not in (t.get("_meta") or {}) for t in tools)


def test_prose_that_starts_with_the_program_name_is_not_a_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = (
        "blumkin will then list the skills, which is what I want.\n"
        "```bash\nblumkin skills list --domain mail --json\n```\n"
        "blumkin is the only program involved."
    )
    monkeypatch.setattr(live, "_claude", lambda *a, **k: reply)
    task = {"skill_file": "blumkin", "prompt": "List the skills of the mail domain."}

    assert live._skills_only(task, "sonnet") == ["blumkin skills list --domain mail --json"]


def test_a_failed_claude_run_stops_the_evaluation_instead_of_scoring_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failed(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["claude"], 1, stdout="", stderr="not logged in")

    monkeypatch.setattr(live.subprocess, "run", failed)

    with pytest.raises(RuntimeError, match="not logged in"):
        live._claude([], "prompt", "sonnet")


def test_the_skills_only_run_loads_no_mcp_server(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake(extra: list[str], prompt: str, model: str, **_: object) -> str:
        seen.append(extra)
        return ""

    monkeypatch.setattr(live, "_claude", fake)

    live._skills_only({"skill_file": "blumkin", "prompt": "p"}, "sonnet")

    (flags,) = seen
    assert "--strict-mcp-config" in flags
    assert flags[flags.index("--tools") + 1] == ""


def test_a_backslash_before_a_blank_line_does_not_swallow_the_next_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = "```\nblumkin mail search --query x \\\n\nblumkin mail get --id y\n```"
    monkeypatch.setattr(live, "_claude", lambda *a, **k: reply)
    task = {"skill_file": "blumkin-mail", "prompt": "Find a mail."}

    assert live._skills_only(task, "sonnet") == [
        "blumkin mail search --query x",
        "blumkin mail get --id y",
    ]


def test_a_tilde_fence_and_a_longer_fence_are_read_like_a_backtick_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = (
        "~~~sh\nblumkin mail search --query x\n~~~\n"
        "````\nblumkin mail get --id y\n```\nblumkin mail list\n````\n"
    )
    monkeypatch.setattr(live, "_claude", lambda *a, **k: reply)
    task = {"skill_file": "blumkin-mail", "prompt": "Find a mail."}

    assert live._skills_only(task, "sonnet") == [
        "blumkin mail search --query x",
        "blumkin mail get --id y",
        "blumkin mail list",
    ]


def test_calls_over_the_budget_are_never_recorded(tmp_path: Path) -> None:
    calls = [("mail.list", {})] * live.CALL_LIMIT + [("mail.draft", {"to": ["a@example.com"]})]

    _, record = _talk("flat", tmp_path, calls)

    recorded = [json.loads(line)["call"] for line in record.read_text().splitlines()]
    assert len(recorded) == live.CALL_LIMIT
    assert "mail.draft" not in recorded


def test_claude_runs_bare_from_an_empty_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["command"], seen["cwd"] = command, kwargs["cwd"]
        seen["empty"] = not any(Path(str(kwargs["cwd"])).iterdir())
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(live.subprocess, "run", run)

    live._claude(["--tools", ""], "prompt", "sonnet")

    command: list[str] = seen["command"]  # type: ignore[assignment]
    assert "--bare" in command
    assert command[command.index("--setting-sources") + 1] == ""  # no user or project settings
    assert seen["empty"] is True
    assert Path(str(seen["cwd"])).resolve() != Path.cwd().resolve()


def test_help_prints_usage_and_starts_no_model_run(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def no_run(**kwargs: object) -> list[dict]:
        raise AssertionError("--help must not start a model run")

    monkeypatch.setattr(live, "evaluate", no_run)

    for flag in ("--help", "-h"):
        assert live.main([flag]) == 0
        assert "Live runs of a model" in capsys.readouterr().out


def test_the_indexed_stub_gives_the_index_instructions_the_real_server_gives(
    tmp_path: Path,
) -> None:
    def instructions(setup: str) -> str | None:
        server = subprocess.Popen(
            [sys.executable, str(_PATH), "--serve", setup],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "BLUMKIN_EVAL_RECORD": str(tmp_path / "c.jsonl")},
        )
        assert server.stdin is not None and server.stdout is not None
        try:
            server.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "t", "version": "0"},
                        },
                    }
                )
                + "\n"
            )
            server.stdin.flush()
            return json.loads(server.stdout.readline())["result"].get("instructions")
        finally:
            server.stdin.close()
            server.wait(timeout=30)

    indexed = instructions("indexed")
    assert indexed is not None
    assert "Skills are indexed" in indexed and "skills.search" in indexed and "mail (" in indexed
    assert instructions("flat") is None
