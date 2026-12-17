"""The offline skills-setup evaluation (`evals/skills_setups.py`): its tasks and its scoring."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from blumkin.skills import describe_skill

_PATH = Path(__file__).resolve().parent.parent / "evals" / "skills_setups.py"
_SPEC = importlib.util.spec_from_file_location("skills_setups_eval", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
evals = importlib.util.module_from_spec(_SPEC)
sys.modules["skills_setups_eval"] = evals
_SPEC.loader.exec_module(evals)

_TASKS = evals.load_tasks()


def test_the_task_list_is_checked_in_and_covers_the_set_the_issue_asked_for() -> None:
    ids = {task["id"] for task in _TASKS}

    assert {"draft-mail", "free-time", "react-to-chat", "read-receipt", "list-domain-skills"} <= ids


@pytest.mark.parametrize("task", _TASKS, ids=lambda t: t["id"])
def test_every_task_names_real_skills_and_a_real_skill_file(task: dict) -> None:
    for skill_id in task["accept"]:
        assert describe_skill(skill_id) is not None, skill_id
    assert (_PATH.parent.parent / ".agents" / "skills" / task["skill_file"] / "SKILL.md").exists()
    assert task["queries"], "a task needs at least one search query"


@pytest.mark.parametrize("task", _TASKS, ids=lambda t: t["id"])
def test_every_task_is_reachable_in_every_setup(task: dict) -> None:
    row = evals.measure_task(task)

    assert row["indexed"]["reachable"] is True, "the queries never find an accepted skill"
    assert row["skills-only"]["reachable"] is True, "no skill shows the command"
    assert row["flat"]["reachable"] is (None if task.get("flat_na") else True)


def test_the_indexed_setup_costs_far_less_context_than_the_flat_tool_list() -> None:
    assert evals.indexed_context() * 10 < evals.flat_context()


def test_a_run_is_scored_on_first_choice_turns_and_wrong_choices() -> None:
    task = {"accept": ["mail.draft"]}

    assert evals.score_run(task, ["mail.draft"]) == {
        "first_choice": "mail.draft",
        "first_choice_correct": True,
        "reached": True,
        "turns": 1,
        "wrong_choices": 0,
    }
    assert evals.score_run(task, ["mail.send-draft", "mail.draft", "mail.get"]) == {
        "first_choice": "mail.send-draft",
        "first_choice_correct": False,
        "reached": True,
        "turns": 3,
        "wrong_choices": 2,
    }
    empty = evals.score_run(task, [])
    assert empty["first_choice"] is None
    assert empty["reached"] is False


def test_an_indexed_run_is_scored_on_the_skill_its_call_names() -> None:
    task = {"accept": ["chat.react"]}

    right = evals.score_run(task, ["skills.search", "skills.describe", "skills.call:chat.react"])
    assert right["first_choice"] == "chat.react"
    assert right["reached"] is True
    assert (right["turns"], right["wrong_choices"]) == (3, 0)

    wrong = evals.score_run(task, ["skills.search", "skills.call:chat.send"])
    assert wrong["first_choice_correct"] is False
    assert wrong["reached"] is False
    assert wrong["wrong_choices"] == 1


def test_a_run_that_only_searches_has_not_reached_the_task() -> None:
    result = evals.score_run({"accept": ["chat.react"]}, ["skills.search"])

    assert result["reached"] is False
    assert result["first_choice"] is None
    assert result["wrong_choices"] == 0


def test_listing_skills_is_one_round_trip_in_indexed_mode_because_search_does_it() -> None:
    task = next(t for t in _TASKS if t["id"] == "list-domain-skills")

    row = evals.measure_task(task)["indexed"]

    assert row["round_trips"] == 1
    assert row["reachable"] is True  # the result holds the skills of that domain


def test_a_skill_search_costs_three_round_trips_search_describe_call() -> None:
    task = next(t for t in _TASKS if t["id"] == "react-to-chat")

    assert evals.measure_task(task)["indexed"]["round_trips"] == 3


def test_a_task_that_accepts_a_search_is_reached_by_searching() -> None:
    task = next(t for t in _TASKS if t["id"] == "list-domain-skills")

    result = evals.score_run(task, ["skills.search"])

    assert (result["first_choice"], result["reached"], result["wrong_choices"]) == (
        "skills.search",
        True,
        0,
    )


def test_reading_the_profiles_first_is_a_turn_not_a_wrong_choice() -> None:
    result = evals.score_run({"accept": ["chat.react"]}, ["profiles.list", "chat.react"])

    assert (result["first_choice"], result["first_choice_correct"]) == ("chat.react", True)
    assert (result["turns"], result["wrong_choices"], result["reached"]) == (2, 0, True)


def test_a_cli_command_as_shown_is_scored_as_the_skill_it_names() -> None:
    task = {"accept": ["chat.react"]}

    result = evals.score_run(task, ["blumkin chat react --id X --emoji like", "blumkin chat send"])

    assert result["first_choice"] == "chat.react"
    assert (result["reached"], result["wrong_choices"]) == (True, 1)
    assert evals.score_run(task, ["blumkin skills list", "chat.react"])["wrong_choices"] == 0


def test_a_task_prerequisite_read_is_a_turn_not_a_wrong_choice() -> None:
    task = next(t for t in _TASKS if t["id"] == "react-to-chat")

    result = evals.score_run(task, ["chat.find", "chat.last", "chat.react"])

    assert (result["first_choice"], result["wrong_choices"], result["turns"]) == (
        "chat.react",
        0,
        3,
    )


def test_listing_mail_by_subject_is_an_accepted_way_to_search_mail() -> None:
    task = next(t for t in _TASKS if t["id"] == "search-mail")

    assert evals.score_run(task, ["mail.list"])["reached"] is True


def test_the_module_keeps_public_then_private_names_in_order() -> None:
    import ast

    names = [
        node.name if hasattr(node, "name") else node.targets[0].id  # type: ignore[union-attr]
        for node in ast.parse(_PATH.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef | ast.Assign)
    ]
    public = [n for n in names if not n.startswith("_")]
    private = [n for n in names if n.startswith("_")]

    assert names == sorted(public) + sorted(private)


@pytest.mark.parametrize(
    "call",
    [
        "blumkin --profile work chat react --id X --emoji like",
        "blumkin --profile=work chat react --id X",
        'blumkin --profile "my work" chat react --id X',
        "blumkin --json chat react --id X",
        "blumkin --tz America/New_York chat react --id X",
    ],
)
def test_root_options_before_a_cli_command_do_not_hide_the_skill(call: str) -> None:
    result = evals.score_run({"accept": ["chat.react"]}, [call])

    assert (result["first_choice"], result["reached"], result["wrong_choices"]) == (
        "chat.react",
        True,
        0,
    )


def test_the_cli_profile_lookup_is_a_turn_not_a_choice() -> None:
    result = evals.score_run(
        {"accept": ["chat.react"]}, ["blumkin profiles list --json", "blumkin chat react --id X"]
    )

    assert (result["first_choice"], result["wrong_choices"], result["turns"]) == (
        "chat.react",
        0,
        2,
    )


def test_a_bare_version_check_is_a_lookup_not_a_choice() -> None:
    task = next(t for t in _TASKS if t["id"] == "search-mail")

    scored = evals.score_run(
        task, ["blumkin --version", "blumkin --profile work mail search --query x --json"]
    )

    assert scored["first_choice"] == "mail.search"
    assert scored["first_choice_correct"] is True
    assert scored["wrong_choices"] == 0
    assert scored["turns"] == 2
