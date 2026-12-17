"""Offline comparison of three agent setups: flat MCP tools, indexed MCP mode, skills only.

Run `uv run python evals/skills_setups.py` for a table (add `--json` for the raw numbers).
It measures what can be measured without a model: the context each setup puts in front of the
agent, whether the right skill is reachable, and how many round trips and candidates the route
takes. What an agent then *chooses* (wrong picks, turns) needs a live run: record its tool calls
and score them with `score_run`, so the numbers stay comparable with these.

Token counts are estimated as characters divided by four, the same rough rule for every setup.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

import click

from blumkin.cli import main as cli_main
from blumkin.mcp_server import (
    _INDEX_TOOLS,
    _describe_result,
    _index_tools,
    _profiles_list_tool,
    _search_result,
    build_tools,
)
from blumkin.skills import skills_catalog

ROOT = Path(__file__).resolve().parent.parent


SETUPS = ("flat", "indexed", "skills-only")


TASKS = Path(__file__).with_name("skills_setups_tasks.json")


def flat_context() -> int:
    return tokens(_tool_text(build_tools()))


def indexed_context() -> int:
    """The tools an indexed client lists: the three index tools and `profiles.list`."""
    index = _index_tools(multi=False, profiles=[], skills=list(_callable().values()))
    return tokens(_tool_text([*index, _profiles_list_tool()]))


def load_tasks() -> list[dict[str, Any]]:
    return json.loads(TASKS.read_text(encoding="utf-8"))["tasks"]


def main(argv: list[str]) -> int:
    result = run()
    if "--json" in argv:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(f"{'task':22} {'setup':12} {'reachable':>9} {'trips':>5} {'tokens':>7}")
    for row in result["rows"]:
        for setup in SETUPS:
            cell = row[setup]
            print(
                f"{row['id']:22} {setup:12} {cell['reachable']!s:>9} "
                f"{cell['round_trips']:>5} {cell['context_tokens']:>7}"
            )
    return 0


def measure_task(task: dict[str, Any]) -> dict[str, Any]:
    accept = set(task["accept"])
    flat_tools = {t.name for t in build_tools()}
    index_text = _skill_text("blumkin")
    domain_text = _skill_text(task["skill_file"]) if task["skill_file"] != "blumkin" else ""
    shown = [" ".join(("blumkin", *sid.split("."))) for sid in task["accept"]]
    return {
        "id": task["id"],
        "flat": {
            "reachable": None if task.get("flat_na") else bool(accept & flat_tools),
            "round_trips": 1,
            "context_tokens": flat_context(),
        },
        "indexed": _indexed_route(task),
        "skills-only": {
            "reachable": any(cmd in index_text + domain_text for cmd in shown),
            "round_trips": 1,
            "context_tokens": tokens(index_text + domain_text),
        },
    }


def run() -> dict[str, Any]:
    rows = [measure_task(task) for task in load_tasks()]
    return {
        "flat_tools": len(build_tools()),
        "rows": rows,
        "setups": {"flat": flat_context(), "indexed": indexed_context()},
    }


def score_run(task: dict[str, Any], calls: list[str]) -> dict[str, Any]:
    """Score a recorded live run, `calls` being what the agent invoked, in order.

    A call is a skill id (`chat.react`), a CLI command as shown (`blumkin chat react`, for a
    skills-only run) or `skills.call:ID` for a call through the indexed mode; each is turned into
    the skill id it names, and that skill is the choice. Lookups (`profiles.list`,
    `skills.describe`, `skills.domains`, `skills.list`, `skills.search`, and the bare program, as in
    `blumkin --version`) and the task's own `prerequisites` (a read that must come first, such as
    `chat.last` before a reaction) are turns, not choices, unless the task accepts them (listing a
    domain's skills is `skills.search` itself). The run `reached` the task when an accepted skill
    was chosen at all.
    """
    accept = set(task["accept"])
    lookups = {*_DISCOVERY, *task.get("prerequisites", [])}
    chosen = []
    for call in calls:
        skill_id = _skill_id_of(call)
        if skill_id in accept or (skill_id not in lookups and skill_id != "skills.call"):
            chosen.append(skill_id)
    first = chosen[0] if chosen else None
    return {
        "first_choice": first,
        "first_choice_correct": first in accept,
        "reached": any(choice in accept for choice in chosen),
        "turns": len(calls),
        "wrong_choices": sum(1 for choice in chosen if choice not in accept),
    }


def tokens(text: str) -> int:
    """A rough token estimate: four characters a token."""
    return -(-len(text) // 4)


_DISCOVERY = (
    "blumkin",  # the bare program (`blumkin --version`): a check, not a choice
    "profiles.list",
    "skills.describe",
    "skills.domains",
    "skills.list",
    "skills.search",
)


def _callable() -> dict[str, dict[str, Any]]:
    """The skills the server offers (the ones `skills.call` accepts), by id."""
    names = {tool.name for tool in build_tools()}
    return {s["id"]: s for s in skills_catalog()["skills"] if s["id"] in names}


def _indexed_route(task: dict[str, Any]) -> dict[str, Any]:
    """The route in indexed mode, answered by the server's own search and describe handlers."""
    skills = _callable()
    schemas = {tool.name: tool.input_schema for tool in build_tools()}
    context = indexed_context()
    if set(task["accept"]) & set(_INDEX_TOOLS):  # an index tool itself does the job
        result = _search_result({"domain": task["domain"]}, skills)
        listed = json.loads(result.content[0].text)["skills"]  # type: ignore[union-attr]
        return {
            "reachable": bool(listed) and all(s["domain"] == task["domain"] for s in listed),
            "rank_in_results": None,
            "round_trips": 1,
            "context_tokens": context + _result_tokens(result),
        }
    searches = 0
    for query in task["queries"]:
        searches += 1
        result = _search_result({"query": query}, skills)
        context += _result_tokens(result)
        ids = [s["id"] for s in json.loads(result.content[0].text)["skills"]]  # type: ignore[union-attr]
        hit = next((sid for sid in ids if sid in task["accept"]), None)
        if hit is not None:
            described = _describe_result({"skill": hit}, skills, schemas)
            return {
                "reachable": True,
                "rank_in_results": ids.index(hit) + 1,
                "round_trips": searches + 2,  # the searches, then describe, then call
                "context_tokens": context + _result_tokens(described),
            }
    return {
        "reachable": False,
        "rank_in_results": None,
        "round_trips": searches,
        "context_tokens": context,
    }


def _result_tokens(result: Any) -> int:
    return tokens("".join(getattr(block, "text", "") for block in result.content))


def _skill_id_of(call: str) -> str:
    """The skill id a recorded call names: `skills.call:ID`, a CLI command or an id.

    A CLI command may start with root options (`blumkin --profile work chat react ...`): they
    and their values are skipped before the command words are matched.
    """
    call = call.strip().removeprefix("skills.call:")
    try:
        words = shlex.split(call)
    except ValueError:
        words = call.split()
    if not words or words[0] != "blumkin":
        return call
    words = words[1:]
    options = {
        spelling: 0 if param.is_flag else param.nargs
        for param in cli_main.params
        if isinstance(param, click.Option)
        for spelling in (*param.opts, *param.secondary_opts)
    }
    while words and words[0].startswith("-"):
        flag, equals, _ = words[0].partition("=")
        words = words[1 + (0 if equals else options.get(flag, 0)) :]
    if not words:
        return "blumkin"
    by_cli = {tuple(s["cli"][1:]): s["id"] for s in skills_catalog()["skills"]}
    by_cli[("profiles", "list")] = "profiles.list"  # the CLI form of the MCP lookup tool
    for size in range(len(words), 0, -1):  # the longest command words, flags and values after
        if tuple(words[:size]) in by_cli:
            return by_cli[tuple(words[:size])]
    return call


def _skill_text(name: str) -> str:
    return (ROOT / ".agents" / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def _tool_text(tools: list[Any]) -> str:
    return json.dumps(
        [
            {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
            for t in tools
        ],
        sort_keys=True,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
