"""Live runs of a model on the setup-evaluation tasks, scored with `score_run`.

Run `uv run python evals/skills_setups_live.py [--model sonnet] [--runs 3] [--task ID] [--json]`.

Nothing here can touch an account. The flat and indexed setups talk to a stub MCP server
(`--serve`) that lists blumkin's real tools but only *records* each call and answers with a
canned "recorded, not run" result, except the index tools `skills.search` and `skills.describe`,
which are the server's own offline handlers. The skills-only setup gives the model the shipped
skill text and no tools at all; the commands it says it would run are read from its reply.
Writing and notifying skills (a draft, a reaction) are therefore never executed.

The model is run as `claude --print --bare --setting-sources ""`, so it needs a login that works
without settings or hooks. A run that cannot authenticate stops with claude's own error
(`RuntimeError: claude exited N: ...`) instead of scoring an empty call list; on a machine where
that happens, set `ANTHROPIC_API_KEY` for the run.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from skills_setups import (  # noqa: E402
    SETUPS,
    _callable,
    _skill_text,
    load_tasks,
    score_run,
)

CALL_LIMIT = 8
HERE = Path(__file__).resolve()
INSTRUCTION = (
    "This is an evaluation: nothing you call is run, each call is only recorded. Choose the single "
    "most appropriate way to do the task below, make the calls it needs in order, and stop. Do "
    "not ask questions; use placeholder values for names, ids and paths."
)
SKILLS_ONLY_INSTRUCTION = (
    "This is an evaluation: you have no tools and nothing is run. Using the skill text above, "
    "reply with only the blumkin command lines you would run for the task, in order, one per line "
    "in a single code block, with placeholder values."
)


def main(argv: list[str]) -> int:
    if "--help" in argv or "-h" in argv:  # before anything that could start a paid model run
        print((__doc__ or "").strip())
        return 0
    if "--serve" in argv:
        return serve(argv[argv.index("--serve") + 1])
    model = argv[argv.index("--model") + 1] if "--model" in argv else "sonnet"
    runs = int(argv[argv.index("--runs") + 1]) if "--runs" in argv else 1
    only = argv[argv.index("--task") + 1] if "--task" in argv else None
    results = evaluate(model=model, runs=runs, only=only)
    if "--json" in argv:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        print(table(results))
    return 0


def evaluate(*, model: str, runs: int, only: str | None = None) -> list[dict[str, Any]]:
    rows = []
    for task in load_tasks():
        if only is not None and task["id"] != only:
            continue
        for setup in SETUPS:
            if setup == "flat" and task.get("flat_na"):
                continue
            for run in range(runs):
                calls = run_once(task, setup, model)
                rows.append(
                    {"task": task["id"], "setup": setup, "run": run, "calls": calls}
                    | score_run(task, calls)
                )
    return rows


def run_once(task: dict[str, Any], setup: str, model: str) -> list[str]:
    if setup == "skills-only":
        return _skills_only(task, model)
    with tempfile.TemporaryDirectory() as tmp:
        record = Path(tmp) / "calls.jsonl"
        config = {
            "mcpServers": {
                "blumkin": {
                    "command": sys.executable,
                    "args": [str(HERE), "--serve", setup],
                    "env": {"BLUMKIN_EVAL_RECORD": str(record)},
                }
            }
        }
        config_path = Path(tmp) / "mcp.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        _claude(
            [
                "--strict-mcp-config",
                "--mcp-config",
                str(config_path),
                "--tools",
                "",
                "--allowedTools",
                "mcp__blumkin",  # only the recording stub: nothing it is asked to do runs
                "--disable-slash-commands",
            ],
            f"{INSTRUCTION}\n\nTask: {task['prompt']}",
            model,
        )
        if not record.exists():
            return []
        return [json.loads(line)["call"] for line in record.read_text().splitlines() if line]


def serve(setup: str) -> int:
    """A stub MCP server for `setup` (flat or indexed) that records calls and runs nothing."""
    import anyio
    import mcp.types as types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    from blumkin.mcp_server import (
        _describe_result,
        _index_tools,
        _profiles_list_tool,
        _search_result,
        _with_index,
        build_tools,
        serve_streams,
    )

    skills = _callable()
    schemas = {tool.name: tool.input_schema for tool in build_tools()}
    if setup == "indexed":
        listed = [
            *_index_tools(multi=False, profiles=[], skills=list(skills.values())),
            _profiles_list_tool(),
        ]
    else:
        listed = build_tools()
    # The real tools ask the client for the user's go-ahead before a write or a notification, and
    # `claude --print` has nobody to ask, so it would deny the call before it is recorded. This
    # stub runs nothing, so the request is dropped from what it lists; the record is the result.
    listed = [tool.model_copy(update={"meta": None}) for tool in listed]
    record = Path(os.environ["BLUMKIN_EVAL_RECORD"])
    calls = 0

    def note(call: str) -> None:
        with record.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"call": call}) + "\n")

    def canned(text: str) -> types.CallToolResult:
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])

    async def on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listed)

    async def on_call_tool(_ctx: Any, params: Any) -> types.CallToolResult:
        nonlocal calls
        name, args = params.name, dict(params.arguments or {})
        calls += 1
        if calls > CALL_LIMIT:  # over budget: told to stop, and never recorded, so never scored
            return canned("Evaluation call limit reached: stop and answer.")
        if name == "skills.call":
            note(f"skills.call:{args.get('skill', '')}")
        else:
            note(name)
        if name == "skills.search":
            return _search_result(args, skills)
        if name == "skills.describe":
            return _describe_result(args, skills, schemas)
        return canned(
            json.dumps({"ok": True, "note": "recorded by the evaluation, nothing was run"})
        )

    # The real server tells an indexed client how to use the index (the domains and the search,
    # describe, call steps) in its initialization instructions: keep that, so the indexed runs
    # measure the shipped setup. With no profiles configured it has no other instructions.
    instructions = (
        _with_index(None, list(skills.values()), lambda text: text)
        if (setup == "indexed")
        else None
    )
    server = Server(
        "blumkin-eval",
        version="0",
        instructions=instructions,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )

    async def run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await serve_streams(server, read_stream, write_stream)

    anyio.run(run)
    return 0


def table(rows: list[dict[str, Any]]) -> str:
    out = [f"{'task':20} {'setup':12} {'first':>6} {'reached':>8} {'turns':>6} {'wrong':>6}"]
    for row in rows:
        out.append(
            f"{row['task']:20} {row['setup']:12} {row['first_choice_correct']!s:>6} "
            f"{row['reached']!s:>8} {row['turns']:>6} {row['wrong_choices']:>6}"
        )
    return "\n".join(out)


def _claude(extra: list[str], prompt: str, model: str, *, system: str | None = None) -> str:
    command = [
        "claude",
        "--print",
        "--model",
        model,
        "--bare",
        "--no-session-persistence",
        "--setting-sources",
        "",
        *extra,
    ]
    if system is not None:
        command += ["--system-prompt", system]
    # `--bare` (no hooks, memory or CLAUDE.md discovery), an empty working directory (no project
    # files) and no setting sources (no user or project settings): the only guidance is the setup.
    with tempfile.TemporaryDirectory() as empty:
        done = subprocess.run(
            command,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            cwd=empty,
        )
    if done.returncode != 0:
        # An empty call list from a failed run would score as "reached nothing": stop instead.
        raise RuntimeError(
            f"claude exited {done.returncode}: {done.stderr.strip()[:300] or '(no error text)'}"
        )
    return done.stdout


def _skills_only(task: dict[str, Any], model: str) -> list[str]:
    text = _skill_text("blumkin")
    if task["skill_file"] != "blumkin":
        text += "\n\n" + _skill_text(task["skill_file"])
    reply = _claude(
        # no tools, and no MCP server at all (not the user's own blumkin one)
        ["--tools", "", "--strict-mcp-config", "--disable-slash-commands"],
        f"{SKILLS_ONLY_INSTRUCTION}\n\nTask: {task['prompt']}",
        model,
        system="You are an agent that can run the blumkin CLI. Its skills:\n\n" + text,
    )
    # Only fenced code blocks, as asked: a prose line that starts with "blumkin" is not a command.
    return [
        line.strip().rstrip("\\").strip()  # a dangling `\` at the very end continues nothing
        for block in _fenced_blocks(reply)
        for line in re.sub(r"[ \t]*\\[ \t]*\n[ \t]*", " ", block).splitlines()
        if line.strip().startswith("blumkin")  # a `\` at a line end continues a command
    ]


def _fenced_blocks(text: str) -> list[str]:
    """The bodies of the fenced code blocks in `text`, by line.

    A fence is three or more backticks or tildes; it closes on a fence of the same character at
    least as long. An unclosed block runs to the end, as Markdown has it.
    """
    blocks: list[str] = []
    body: list[str] | None = None
    fence = ""
    for line in text.splitlines():
        stripped = line.strip()
        if body is None:
            match = re.match(r"(`{3,}|~{3,})", stripped)
            if match:
                fence, body = match.group(1), []
        elif re.fullmatch(re.escape(fence[0]) + "{" + str(len(fence)) + ",}", stripped):
            blocks.append("\n".join(body))
            body = None
        else:
            body.append(line)
    if body is not None:
        blocks.append("\n".join(body))
    return blocks


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
