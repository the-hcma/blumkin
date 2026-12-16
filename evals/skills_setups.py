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
import sys
from pathlib import Path
from typing import Any

from blumkin.mcp_server import _index_tools, build_tools
from blumkin.skills import search_skills, skills_catalog

ROOT = Path(__file__).resolve().parent.parent
TASKS = Path(__file__).with_name("skills_setups_tasks.json")
SETUPS = ("flat", "indexed", "skills-only")


def tokens(text: str) -> int:
    """A rough token estimate: four characters a token."""
    return -(-len(text) // 4)


def load_tasks() -> list[dict[str, Any]]:
    return json.loads(TASKS.read_text(encoding="utf-8"))["tasks"]


def _tool_text(tools: list[Any]) -> str:
    return json.dumps(
        [
            {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
            for t in tools
        ],
        sort_keys=True,
    )


def flat_context() -> int:
    return tokens(_tool_text(build_tools()))


def indexed_context() -> int:
    return tokens(
        _tool_text(_index_tools(multi=False, profiles=[], skills=skills_catalog()["skills"]))
    )


def _skill_text(name: str) -> str:
    return (ROOT / ".agents" / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def measure_task(task: dict[str, Any]) -> dict[str, Any]:
    accept = set(task["accept"])
    flat_tools = {t.name for t in build_tools()}
    searches = 0
    candidates = 0
    rank: int | None = None
    result_tokens = 0
    for query in task["queries"]:
        searches += 1
        found = search_skills(query)
        candidates += len(found)
        result_tokens += tokens(json.dumps(found, sort_keys=True))
        ids = [s["id"] for s in found]
        hit = next((i for i, sid in enumerate(ids) if sid in accept), None)
        if hit is not None:
            rank = hit + 1
            break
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
        "indexed": {
            "reachable": rank is not None,
            "rank_in_results": rank,
            "round_trips": searches + 2
            if rank is not None
            else searches,  # search(es), describe, call
            "context_tokens": indexed_context() + result_tokens,
        },
        "skills-only": {
            "reachable": any(cmd in index_text + domain_text for cmd in shown),
            "round_trips": 1,
            "context_tokens": tokens(index_text + domain_text),
        },
    }


def score_run(task: dict[str, Any], calls: list[str]) -> dict[str, Any]:
    """Score a recorded live run: `calls` are the skill ids the agent used, in order."""
    accept = set(task["accept"])
    first = calls[0] if calls else None
    return {
        "first_choice": first,
        "first_choice_correct": first in accept,
        "turns": len(calls),
        "wrong_choices": sum(1 for call in calls if call not in accept),
    }


def run() -> dict[str, Any]:
    rows = [measure_task(task) for task in load_tasks()]
    return {
        "flat_tools": len(build_tools()),
        "rows": rows,
        "setups": {"flat": flat_context(), "indexed": indexed_context()},
    }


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


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
