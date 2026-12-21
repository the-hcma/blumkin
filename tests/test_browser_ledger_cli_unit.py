"""`blumkin browser ledger`: begin, record, status, list, submitted and discard (#488)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from blumkin.cli import main
from blumkin.exit_codes import EXIT_NOT_FOUND, EXIT_OTHER, EXIT_SUCCESS, EXIT_USAGE

_SHA = "ab12cd34" * 8


@pytest.fixture(autouse=True)
def _config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(config))
    (config / "config.toml").write_text('[profiles.default]\nclient_id = "abc-123"\n')
    return config


def _run(*args: str) -> Any:
    return CliRunner().invoke(main, ["--json", *args])


def _text(*args: str) -> Any:
    return CliRunner().invoke(main, list(args))


def _json(result: Any) -> dict[str, Any]:
    return json.loads(result.output)


def _begin(*extra: str) -> None:
    result = _run("browser", "ledger", "begin", "timesheet", "2026-p21", *extra)
    assert result.exit_code == EXIT_SUCCESS, result.output


def _file(day: str) -> None:
    for state in ("staged", "filled", "verified"):
        result = _run(
            "browser", "ledger", "record", "timesheet", "2026-p21", "day", day, state,
            "--model-version", "1",
        )  # fmt: skip
        assert result.exit_code == EXIT_SUCCESS, result.output


def test_beginning_and_checking_an_instance_reads_like_a_sentence() -> None:
    result = _text("browser", "ledger", "begin", "timesheet", "2026-p21", "--expect", "day=10")
    assert result.exit_code == EXIT_SUCCESS
    assert "0 of 10 days filed, not submitted" in result.output
    _file("2026-10-19")
    status = _text("browser", "ledger", "status", "timesheet", "2026-p21")
    assert "1 of 10 days filed, not submitted" in status.output


def test_the_status_payload_lists_counts_and_items() -> None:
    _begin("--expect", "day=10")
    _file("2026-10-19")
    result = _run(
        "browser", "ledger", "record", "timesheet", "2026-p21", "day", "2026-10-20", "staged"
    )
    assert _json(result)["state"] == "staged"
    payload = _json(_run("browser", "ledger", "status", "timesheet", "2026-p21"))
    assert payload["ok"] is True
    assert payload["phase"] == "open"
    assert payload["expected"] == {"day": 10}
    assert payload["counts"]["day"] == {
        "excluded": 0,
        "failed": 0,
        "filled": 0,
        "staged": 1,
        "verified": 1,
    }
    assert [i["item"] for i in payload["items"]] == ["2026-10-19", "2026-10-20"]
    assert payload["items"][0]["model_version"] == 1
    assert payload["summary"] == "1 of 10 days filed, 1 in progress, not submitted"


def test_a_receipt_is_recorded_with_its_hash() -> None:
    _run("browser", "ledger", "begin", "expense-report", "trip-lisbon")
    result = _run(
        "browser", "ledger", "record", "expense-report", "trip-lisbon", "receipt", "r1", "staged",
        "--sha256", _SHA,
    )  # fmt: skip
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _json(result)["sha256"] == _SHA


def test_a_state_change_that_is_not_allowed_is_a_usage_error() -> None:
    _begin()
    result = _run("browser", "ledger", "record", "timesheet", "2026-p21", "day", "d1", "verified")
    assert result.exit_code == EXIT_USAGE
    assert _json(result)["error"] == "usage_error"


def test_instances_are_listed() -> None:
    _begin()
    assert _json(_run("browser", "ledger", "list", "timesheet"))["instances"] == [
        {"instance": "2026-p21", "phase": "open"}
    ]
    assert "2026-p21: open" in _text("browser", "ledger", "list", "timesheet").output
    assert "no instances" in _text("browser", "ledger", "list", "other-task").output


def test_marking_submitted_needs_yes_and_then_closes_the_instance() -> None:
    _begin()
    refused = _run("browser", "ledger", "submitted", "timesheet", "2026-p21")
    assert refused.exit_code == EXIT_USAGE
    done = _run("browser", "ledger", "submitted", "timesheet", "2026-p21", "--yes")
    assert done.exit_code == EXIT_SUCCESS
    assert _json(done)["phase"] == "submitted"
    late = _run("browser", "ledger", "record", "timesheet", "2026-p21", "day", "d1", "staged")
    assert late.exit_code == EXIT_USAGE


def test_discarding_needs_yes_and_keeps_the_journal(_config_dir: Path) -> None:
    _begin()
    assert _run("browser", "ledger", "discard", "timesheet", "2026-p21").exit_code == EXIT_USAGE
    done = _run("browser", "ledger", "discard", "timesheet", "2026-p21", "--yes")
    assert _json(done)["phase"] == "discarded"
    assert (_config_dir / "browser-tasks" / "timesheet" / "2026-p21" / "journal.jsonl").is_file()


def test_an_unknown_instance_is_not_found() -> None:
    result = _run("browser", "ledger", "status", "timesheet", "2026-p21")
    assert result.exit_code == EXIT_NOT_FOUND
    assert _json(result)["error"] == "not_found"


@pytest.mark.parametrize("bad", ["day", "day=0", "day=x", "week=2", "day=1001", "=3"])
def test_a_bad_expectation_is_a_usage_error(bad: str) -> None:
    result = _run("browser", "ledger", "begin", "timesheet", "2026-p21", "--expect", bad)
    assert result.exit_code == EXIT_USAGE


def test_a_damaged_journal_is_reported_not_guessed_at(_config_dir: Path) -> None:
    _begin()
    _file("2026-10-19")
    journal = _config_dir / "browser-tasks" / "timesheet" / "2026-p21" / "journal.jsonl"
    lines = journal.read_bytes().splitlines(keepends=True)
    lines[1] = b"garbage\n"
    journal.write_bytes(b"".join(lines))
    result = _run("browser", "ledger", "status", "timesheet", "2026-p21")
    assert result.exit_code == EXIT_OTHER
    assert _json(result)["error"] == "ledger_invalid"


# --------------------------------------------------------------------------- report, close (#592)


def _begin_trip() -> None:
    assert _run("browser", "ledger", "begin", "expense-report", "trip").exit_code == EXIT_SUCCESS


def test_ledger_report_records_the_report_and_status_shows_it() -> None:
    _begin_trip()

    result = _run(
        "browser", "ledger", "report", "expense-report", "trip",
        "--report-id", "100234", "--draft-saved", "--total-confirmed",
    )  # fmt: skip

    assert result.exit_code == EXIT_SUCCESS, result.output
    payload = _json(_run("browser", "ledger", "status", "expense-report", "trip"))
    assert payload["report"]["report_id"] == "100234"
    assert payload["report"]["draft_saved"] is True
    assert payload["submitted"] is False
    assert "total" not in json.dumps(payload["report"]).replace("total_confirmed", "")


def test_ledger_status_lists_what_is_on_the_server_and_what_is_only_local() -> None:
    _begin_trip()
    for state in ("staged", "filled", "verified"):
        _run("browser", "ledger", "record", "expense-report", "trip", "receipt", "a", state,
             "--sha256", _SHA)  # fmt: skip
    _run("browser", "ledger", "record", "expense-report", "trip", "receipt", "b", "staged",
         "--sha256", _SHA)  # fmt: skip

    payload = _json(_run("browser", "ledger", "status", "expense-report", "trip"))
    text = _text("browser", "ledger", "status", "expense-report", "trip").output

    assert payload["on_server"] == ["a"]
    assert payload["local_only"] == ["b"]
    assert "on the server (read back): 1; only local or not read back: 1" in text


def test_ledger_close_needs_the_users_yes_and_an_outcome() -> None:
    _begin_trip()

    no_yes = _run("browser", "ledger", "close", "expense-report", "trip", "--outcome", "done")
    no_outcome = _run("browser", "ledger", "close", "expense-report", "trip", "--yes")

    assert no_yes.exit_code == EXIT_USAGE
    assert no_outcome.exit_code == EXIT_USAGE


def test_ledger_close_pending_records_the_answer_and_shows_how_to_resume() -> None:
    _begin_trip()
    _run(
        "browser", "ledger", "report", "expense-report", "trip", "--report-id", "7", "--draft-saved"
    )

    result = _run(
        "browser", "ledger", "close", "expense-report", "trip", "--outcome", "pending", "--yes"
    )

    assert result.exit_code == EXIT_SUCCESS, result.output
    payload = _json(result)
    assert payload["session"]["outcome"] == "pending"
    assert "reopen the saved report 7" in payload["resume"]
    assert payload["phase"] == "open"
    text = _text("browser", "ledger", "status", "expense-report", "trip").output
    assert "pending: reopen the saved report 7" in text


def test_ledger_close_records_the_answer_before_closing_the_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _begin_trip()
    monkeypatch.setattr("blumkin.browser.ledger_commands.require_profile", lambda *a, **k: None)
    order: list[str] = []

    def fake_close(config_dir: Path, task: str, **kwargs: Any) -> dict[str, Any]:
        status = _json(_run("browser", "ledger", "status", task, "trip"))
        order.append(f"closed after session={status['session']['outcome']}")
        return {"forced": False, "ok": True, "task": task, "was_running": True}

    monkeypatch.setattr("blumkin.browser.ledger_commands.close_task_browser", fake_close)

    result = _run(
        "browser", "ledger", "close", "expense-report", "trip",
        "--outcome", "done", "--close-browser", "--yes",
    )  # fmt: skip

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert order == ["closed after session=done"]
    assert _json(result)["browser_closed"] is True


def test_ledger_close_does_not_claim_a_browser_kept_open_for_others_was_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _begin_trip()
    monkeypatch.setattr("blumkin.browser.ledger_commands.require_profile", lambda *a, **k: None)

    def detach_only(config_dir: Path, task: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "forced": False,
            "kept_running": True,
            "ok": True,
            "still_attached": ["time-sheet"],
            "task": task,
            "was_running": True,
        }

    monkeypatch.setattr("blumkin.browser.ledger_commands.close_task_browser", detach_only)

    result = _run(
        "browser", "ledger", "close", "expense-report", "trip",
        "--outcome", "done", "--close-browser", "--yes",
    )  # fmt: skip

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _json(result)["browser_closed"] is False


def test_a_failed_browser_close_leaves_the_recorded_answer_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.browser.launcher import BrowserCloseError

    _begin_trip()
    monkeypatch.setattr("blumkin.browser.ledger_commands.require_profile", lambda *a, **k: None)

    def broken(config_dir: Path, task: str, **kwargs: Any) -> dict[str, Any]:
        raise BrowserCloseError("Expected the browser to close, got a hang")

    monkeypatch.setattr("blumkin.browser.ledger_commands.close_task_browser", broken)

    result = _run(
        "browser", "ledger", "close", "expense-report", "trip",
        "--outcome", "pending", "--close-browser", "--yes",
    )  # fmt: skip

    assert result.exit_code == EXIT_OTHER
    assert _json(result)["error"] == "browser_close_failed"
    assert "already recorded in the ledger" in _json(result)["message"]
    status = _json(_run("browser", "ledger", "status", "expense-report", "trip"))
    assert status["session"]["outcome"] == "pending"


def test_closing_the_session_never_submits_the_report() -> None:
    _begin_trip()
    _run("browser", "ledger", "close", "expense-report", "trip", "--outcome", "done", "--yes")

    status = _json(_run("browser", "ledger", "status", "expense-report", "trip"))

    assert status["submitted"] is False
    assert status["phase"] == "open"


def test_the_handoff_says_what_is_on_the_server_and_what_is_local() -> None:
    _begin_trip()
    for state in ("staged", "filled", "verified"):
        _run(
            "browser", "ledger", "record", "expense-report", "trip", "receipt", "a", state,
            "--sha256", _SHA,
        )  # fmt: skip
    _run(
        "browser", "ledger", "report", "expense-report", "trip", "--report-id", "7", "--draft-saved"
    )

    payload = _json(
        _run("browser", "ledger", "handoff", "expense-report", "trip", "--step", "Review it.")
    )

    summary = " ".join(payload["summary"])
    assert "report 7 saved as a draft" in summary
    assert "on the server (read back from the page): 1 item(s)" in summary


def test_closing_with_no_browser_running_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _begin_trip()
    monkeypatch.setattr("blumkin.browser.ledger_commands.require_profile", lambda *a, **k: None)
    monkeypatch.setattr(
        "blumkin.browser.ledger_commands.close_task_browser",
        lambda config_dir, task, **kwargs: {"forced": False, "ok": True, "was_running": False},
    )

    text = _text(
        "browser", "ledger", "close", "expense-report", "trip",
        "--outcome", "done", "--close-browser", "--yes",
    )  # fmt: skip

    assert text.exit_code == EXIT_SUCCESS, text.output
    assert "no task browser was running" in text.output


def test_done_with_only_local_items_warns_that_it_verified_nothing() -> None:
    _begin_trip()
    _run("browser", "ledger", "record", "expense-report", "trip", "receipt", "a", "staged",
         "--sha256", _SHA)  # fmt: skip

    result = _run(
        "browser", "ledger", "close", "expense-report", "trip", "--outcome", "done", "--yes"
    )

    assert "done does not verify them" in _json(result)["warnings"][0]


def test_a_task_without_a_profile_fails_before_the_answer_is_recorded() -> None:
    _begin_trip()

    result = _run(
        "browser", "ledger", "close", "expense-report", "trip",
        "--outcome", "pending", "--close-browser", "--yes",
    )  # fmt: skip

    assert result.exit_code == EXIT_NOT_FOUND
    assert _json(_run("browser", "ledger", "status", "expense-report", "trip"))["session"] is None


def _pausing_apply(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []

    def fake(config: Any, task: str, instance: str, kind: str, item: str, **kw: Any) -> dict:
        seen.append(kw["from_step"])
        return {
            "item": {"item": item, "kind": kind, "state": "staged"},
            "noop": False,
            "ok": True,
            "paused": {
                "instruction": "Click OK, then Save.",
                "resume_from_step": 3,
                "step": 2,
            },
            "status": {"summary": "1 staged"},
        }

    monkeypatch.setattr("blumkin.cli.ledger_apply", fake)
    return seen


def test_apply_prints_what_the_human_is_to_do_and_how_to_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _pausing_apply(monkeypatch)

    result = _text(
        "browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r1", "--flow", "attach"
    )

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "paused at step 2: Click OK, then Save." in result.output
    assert "--from-step 3" in result.output
    assert seen == [None]


def test_apply_prints_one_timing_line(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(config: Any, task: str, instance: str, kind: str, item: str, **kw: Any) -> dict:
        return {
            "item": {"item": item, "kind": kind, "state": "filled"},
            "noop": False,
            "ok": True,
            "status": {"summary": "1 filled"},
            "timing": {
                "steps": [
                    {"action": "click", "seconds": 1.5, "step": 1},
                    {"action": "fill", "seconds": 4.25, "step": 2},
                ],
                "total_seconds": 5.75,
            },
        }

    monkeypatch.setattr("blumkin.cli.ledger_apply", fake)

    result = _text(
        "browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r1", "--flow", "attach"
    )

    assert "timing: 5.75s (1 click 1.5s, 2 fill 4.25s)" in result.output


def test_apply_from_step_is_passed_on_and_json_carries_the_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _pausing_apply(monkeypatch)

    result = _run(
        "browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r1",
        "--flow", "attach", "--from-step", "3",
    )  # fmt: skip

    assert _json(result)["paused"]["resume_from_step"] == 3
    assert seen == [3]


def test_apply_refuses_a_from_step_below_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _pausing_apply(monkeypatch)

    result = _run(
        "browser", "ledger", "apply", "timesheet", "2026-p21", "day", "d1",
        "--flow", "attach", "--from-step", "0",
    )  # fmt: skip

    assert result.exit_code == EXIT_USAGE


def test_a_step_condition_failure_is_a_runtime_error_not_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.browser.ledger_ops import StepConditionError

    def fail(*_a: Any, **_k: Any) -> dict:
        raise StepConditionError("Flow step 2 (click) was made, but its condition failed")

    monkeypatch.setattr("blumkin.cli.ledger_apply", fail)

    result = _run("browser", "ledger", "apply", "timesheet", "2026-p21", "day", "d1", "--flow", "f")

    assert result.exit_code == EXIT_OTHER
    assert "usage_error" not in result.output + (result.stderr or "")


def test_expect_changes_the_count_and_status_reads_it(tmp_path: Path) -> None:
    _begin("--expect", "day=3")

    changed = _run("browser", "ledger", "expect", "timesheet", "2026-p21", "--expect", "day=14")
    status = _text("browser", "ledger", "status", "timesheet", "2026-p21")

    assert changed.exit_code == EXIT_SUCCESS, changed.output
    assert "0 of 14 days filed" in _json(changed)["summary"]
    assert "0 of 14 days filed" in status.output


def test_expect_needs_an_expectation_and_an_open_instance() -> None:
    _begin()

    assert _run("browser", "ledger", "expect", "timesheet", "2026-p21").exit_code == EXIT_USAGE
    assert (
        _run("browser", "ledger", "expect", "timesheet", "nope", "--expect", "day=3").exit_code
        == EXIT_NOT_FOUND
    )
    _run("browser", "ledger", "discard", "timesheet", "2026-p21", "--yes")
    closed = _run("browser", "ledger", "expect", "timesheet", "2026-p21", "--expect", "day=3")
    assert closed.exit_code == EXIT_USAGE


def test_status_shows_where_a_flow_stopped_for_an_item(tmp_path: Path) -> None:
    from blumkin.browser.ledger import ItemKind, ItemState, record_item, record_resume

    _begin()
    config = tmp_path / "config"
    record_item(config, "timesheet", "2026-p21", ItemKind.DAY, "d1", ItemState.STAGED)
    record_resume(config, "timesheet", "2026-p21", ItemKind.DAY, "d1", "fill-day", 4)

    status = _run("browser", "ledger", "status", "timesheet", "2026-p21")

    (item,) = _json(status)["items"]
    assert item["resume"] == {"flow": "fill-day", "step": 4}


def test_status_says_a_timed_out_step_may_have_taken_effect(tmp_path: Path) -> None:
    from blumkin.browser.ledger import ItemKind, ItemState, record_item, record_resume

    _begin()
    config = tmp_path / "config"
    record_item(config, "timesheet", "2026-p21", ItemKind.DAY, "d1", ItemState.STAGED)
    record_resume(config, "timesheet", "2026-p21", ItemKind.DAY, "d1", "fill-day", 4, unsure=True)

    (item,) = _json(_run("browser", "ledger", "status", "timesheet", "2026-p21"))["items"]
    text = _text("browser", "ledger", "status", "timesheet", "2026-p21").output

    assert item["resume"] == {"flow": "fill-day", "step": 4, "unsure": True}
    assert "may or may not have taken effect" in text
    assert "--from-step 4 if it did not" in text and "--from-step 5 if it did" in text


def test_apply_passes_restart_on_and_refuses_it_with_from_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, Any]] = []

    def fake(config: Any, task: str, instance: str, kind: str, item: str, **kw: Any) -> dict:
        seen.append((kw["from_step"], kw["restart"]))
        return {"item": {"item": item, "kind": kind, "state": "staged"}, "noop": False,
                "ok": True, "status": {"summary": "1 staged"}}  # fmt: skip

    monkeypatch.setattr("blumkin.cli.ledger_apply", fake)
    base = ["browser", "ledger", "apply", "timesheet", "2026-p21", "day", "d1", "--flow", "f"]

    _run(*base, "--restart")
    _run(*base, "--from-step", "3")
    _run(*base)

    assert seen == [(None, True), (3, False), (None, False)]


def test_the_plain_status_text_shows_where_a_flow_stopped(tmp_path: Path) -> None:
    from blumkin.browser.ledger import ItemKind, ItemState, record_item, record_resume

    _begin()
    config = tmp_path / "config"
    record_item(config, "timesheet", "2026-p21", ItemKind.DAY, "d1", ItemState.STAGED)
    record_resume(config, "timesheet", "2026-p21", ItemKind.DAY, "d1", "fill-day", 4)

    result = _text("browser", "ledger", "status", "timesheet", "2026-p21")

    assert "day d1: stopped in flow fill-day, go on with --from-step 4" in result.output


# --------------------------------------------------------------------- exclude / include (#697)


def _stage_receipt(item: str = "r1", sha: str = "a" * 64) -> Any:
    return _run(
        "browser", "ledger", "stage", "timesheet", "2026-p21", "receipt", item, "--sha256", sha
    )


def test_exclude_needs_yes_and_then_status_says_why_the_receipt_is_out() -> None:
    _begin()
    assert _stage_receipt().exit_code == EXIT_SUCCESS
    base = ("browser", "ledger", "exclude", "timesheet", "2026-p21", "receipt", "r1")

    assert _run(*base, "--reason", "duplicate").exit_code == EXIT_USAGE  # no --yes
    done = _run(*base, "--reason", "duplicate", "--yes")
    status = _text("browser", "ledger", "status", "timesheet", "2026-p21")

    assert done.exit_code == EXIT_SUCCESS, done.output
    assert "1 excluded" in _json(done)["summary"]
    assert _json(done)["items"][0]["excluded_reason"] == "duplicate"
    assert "1 excluded" in status.output


def test_an_excluded_receipt_is_refused_by_stage_and_taken_back_by_include() -> None:
    _begin()
    _stage_receipt()
    _run(
        "browser", "ledger", "exclude", "timesheet", "2026-p21", "receipt", "r1",
        "--reason", "duplicate", "--yes",
    )  # fmt: skip

    again = _stage_receipt("r2")  # the same file under a new id
    included = _run(
        "browser", "ledger", "include", "timesheet", "2026-p21", "receipt", "r1", "--yes"
    )

    assert again.exit_code == EXIT_USAGE and "excluded" in _json(again)["message"]
    assert included.exit_code == EXIT_SUCCESS, included.output
    assert _json(included)["items"][0]["state"] == "staged"
    assert (
        _run(
            "browser", "ledger", "include", "timesheet", "2026-p21", "receipt", "r1", "--yes"
        ).exit_code
        == EXIT_USAGE
    )  # not excluded any more


def test_a_reason_outside_the_fixed_words_is_a_usage_error() -> None:
    _begin()
    _stage_receipt()

    result = _run(
        "browser", "ledger", "exclude", "timesheet", "2026-p21", "receipt", "r1",
        "--reason", "my own words", "--yes",
    )  # fmt: skip

    assert result.exit_code == EXIT_USAGE


# --------------------------------------------------------------------- decisions (#710)


def _handoff(*extra: str) -> Any:
    return _run("browser", "ledger", "handoff", "timesheet", "2026-p21", "--step", "Review", *extra)


def test_a_handoff_decision_shows_in_status_and_decide_closes_it() -> None:
    _begin()
    assert _handoff("--decision", "Was Friday a holiday?").exit_code == EXIT_SUCCESS

    status = _text("browser", "ledger", "status", "timesheet", "2026-p21")
    as_json = _json(_run("browser", "ledger", "status", "timesheet", "2026-p21"))
    decided = _run(
        "browser", "ledger", "decide", "timesheet", "2026-p21", "d1", "--answer", "yes, a holiday"
    )
    after = _text("browser", "ledger", "status", "timesheet", "2026-p21")

    assert (
        "1 open decision" in status.output
        and "decision d1 (open): Was Friday a holiday?" in status.output
    )
    assert as_json["open_decisions"] == 1 and as_json["decisions"][0]["answer"] is None
    assert decided.exit_code == EXIT_SUCCESS, decided.output
    assert _json(decided)["open_decisions"] == 0
    assert "open decision" not in _json(decided)["summary"]
    assert "decision d1 (answered): Was Friday a holiday? -> yes, a holiday" in after.output


def test_decide_refuses_an_unknown_decision_an_amount_and_a_missing_answer() -> None:
    _begin()
    _handoff("--decision", "Was Friday a holiday?")
    base = ("browser", "ledger", "decide", "timesheet", "2026-p21")

    assert _run(*base, "d9", "--answer", "x").exit_code == EXIT_USAGE
    assert _run(*base, "d1", "--answer", "it cost 12.50").exit_code == EXIT_USAGE
    assert _run(*base, "d1").exit_code == EXIT_USAGE  # --answer is required
    assert (
        _json(_run("browser", "ledger", "status", "timesheet", "2026-p21"))["open_decisions"] == 1
    )


# ------------------------------------------------------- one item, several files (#932)


def test_one_receipt_tracks_its_supporting_files_through_stage_status_and_verify() -> None:
    _begin()
    other = "b" * 64
    staged = _run(
        *("browser", "ledger", "stage", "timesheet", "2026-p21", "receipt", "r1"),
        *("--sha256", "a" * 64, "--also-sha256", other),
    )
    assert staged.exit_code == EXIT_SUCCESS, staged.output

    status = _json(_run("browser", "ledger", "status", "timesheet", "2026-p21", "--json"))
    assert status["items"][0]["also_sha256"] == [other]

    verify = ("browser", "ledger", "verify", "timesheet", "2026-p21", "receipt", "r1")
    assert _run(*verify).exit_code != EXIT_SUCCESS  # the supporting file is not confirmed
    done = _run(*verify, "--sha256", "a" * 64, "--also-sha256", other)
    assert done.exit_code == EXIT_SUCCESS, done.output
    assert _json(done)["item"]["state"] == "verified"


def test_apply_and_record_carry_the_supporting_files_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _begin()
    other = "b" * 64
    recorded = _run(
        *("browser", "ledger", "record", "timesheet", "2026-p21", "receipt", "r1", "staged"),
        *("--sha256", "a" * 64, "--also-sha256", other),
    )
    assert recorded.exit_code == EXIT_SUCCESS, recorded.output
    assert _json(recorded)["also_sha256"] == [other]

    seen: dict[str, Any] = {}

    def fake_apply(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"item": {"state": "filled"}, "noop": False, "status": {"summary": "x"}, "ok": True}

    monkeypatch.setattr("blumkin.cli.ledger_apply", fake_apply)
    applied = _run(
        *("browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r2", "--flow", "f"),
        *("--sha256", "a" * 64, "--also-sha256", other, "--also-sha256", "c" * 64, "--json"),
    )
    assert applied.exit_code == EXIT_SUCCESS, applied.output
    assert seen["also_sha256"] == (other, "c" * 64)


def _batch_file(tmp_path: Path, content: Any) -> Path:
    path = tmp_path / "items.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def test_apply_batch_reads_the_file_and_prints_one_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake(config_dir: Any, task: str, instance: str, kind: Any, entries: Any, **kw: Any) -> Any:
        from blumkin.browser.ledger_ops import BatchResult

        seen.update(entries=entries, flow=kw["flow_name"], kind=kind.value)
        return BatchResult(done=(), stopped=None)

    monkeypatch.setattr("blumkin.browser.ledger_commands.apply_batch", fake)
    path = _batch_file(
        tmp_path, [{"item": "a", "values": {"Amount": "8"}, "sha256": "ab" * 32, "from_step": 2}]
    )

    result = _run(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "day", str(path),
        "--flow", "fill-day",
    )  # fmt: skip

    assert result.exit_code == EXIT_SUCCESS, result.output
    assert seen["flow"] == "fill-day" and seen["kind"] == "day"
    (entry,) = seen["entries"]
    assert (entry.item, dict(entry.values), entry.sha256, entry.from_step) == (
        "a", {"Amount": "8"}, "ab" * 32, 2,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("content", "wording"),
    [
        ("not json", "readable JSON"),
        ({"item": "a"}, "JSON list"),
        (["a"], "to be an object"),
        ([{"values": {}}], "name its item"),
        ([{"item": "a", "valeus": {}}], "other key"),
        ([{"item": "a", "values": {"k": 8}}], "text for each key"),
        ([{"item": "a", "from_step": 0}], "from 1"),
        ([{"item": "a", "from_step": True}], "from 1"),
        ([{"item": "a", "restart": "yes"}], "true or false"),
        ([{"item": "a", "also_sha256": "x"}], "list of text"),
    ],
)
def test_apply_batch_refuses_a_malformed_file_before_anything_runs(
    tmp_path: Path, content: Any, wording: str
) -> None:
    path = _batch_file(tmp_path, content)

    result = _run(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "day", str(path),
        "--flow", "fill-day",
    )  # fmt: skip

    assert result.exit_code != EXIT_SUCCESS
    assert wording in result.output


def test_apply_batch_text_output_names_the_pause_and_the_items_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "items": [
                {
                    "item": {"item": "a", "kind": "receipt", "state": "staged"},
                    "noop": False,
                    "paused": {"instruction": "Click OK.", "resume_from_step": 3, "step": 2},
                    "status": {"summary": "1 staged"},
                }
            ],
            "not_run": ["b", "c"],
            "ok": True,
            "stopped": "handoff",
            "stopped_item": "a",
            "total_seconds": 4.5,
        }

    monkeypatch.setattr("blumkin.cli.ledger_apply_batch", fake)
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = _text(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "receipt", str(path),
        "--flow", "attach",
    )  # fmt: skip

    assert "1 receipt item(s) listed, 4.5s in steps" in result.output
    assert "paused at step 2: Click OK." in result.output
    assert "--from-step 3" in result.output
    assert "not run: b, c" in result.output


def _stopped_batch(monkeypatch: pytest.MonkeyPatch, stopped: str) -> None:
    def fake(*args: Any, **kwargs: Any) -> dict[str, Any]:
        item = {"item": "a", "kind": "receipt", "state": "staged"}
        entry: dict[str, Any] = {
            "item": item,
            "noop": False,
            "status": {"summary": "1 staged"},
            "timing": {
                "steps": [{"action": "click", "seconds": 1.5, "step": 1}],
                "total_seconds": 1.5,
            },
        }
        return {
            "error": "BrowserActionError: the page broke" if stopped == "error" else None,
            "items": [entry],
            "not_run": ["b"],
            "ok": stopped != "error",
            "stopped": stopped,
            "stopped_item": "a",
            "total_seconds": 1.5,
        } | ({} if stopped == "error" else {"error": None})

    monkeypatch.setattr("blumkin.cli.ledger_apply_batch", fake)


def test_apply_batch_that_stops_on_an_error_exits_nonzero_in_both_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped_batch(monkeypatch, "error")
    path = _batch_file(tmp_path, [{"item": "a"}])
    args = ("browser", "ledger", "apply-batch", "timesheet", "2026-p21", "receipt", str(path))

    as_json = _run(*args, "--flow", "attach")
    as_text = _text(*args, "--flow", "attach")

    assert as_json.exit_code == EXIT_OTHER and json.loads(as_json.stdout)["ok"] is False
    assert as_text.exit_code == EXIT_OTHER
    assert "stopped at a: BrowserActionError: the page broke" in as_text.output
    assert "not run: b" in as_text.output


def test_apply_batch_that_pauses_for_the_person_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped_batch(monkeypatch, "handoff")
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = _run(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "receipt", str(path),
        "--flow", "attach",
    )  # fmt: skip

    assert result.exit_code == EXIT_SUCCESS and _json(result)["ok"] is True


def test_apply_batch_text_output_shows_each_items_step_timing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped_batch(monkeypatch, "handoff")
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = _text(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "receipt", str(path),
        "--flow", "attach",
    )  # fmt: skip

    assert "timing: 1.5s (1 click 1.5s)" in result.output


@pytest.mark.parametrize(("stopped", "ok"), [("error", False), ("handoff", True), (None, True)])
def test_the_batch_payload_is_not_ok_only_when_an_error_stopped_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: str | None, ok: bool
) -> None:
    from types import SimpleNamespace

    from blumkin.browser.ledger_commands import ledger_apply_batch
    from blumkin.browser.ledger_ops import BatchResult

    monkeypatch.setattr(
        "blumkin.browser.ledger_commands.apply_batch",
        lambda *a, **k: BatchResult(
            done=(), stopped=stopped, error="x" if stopped == "error" else None
        ),
    )
    monkeypatch.setattr("blumkin.browser.ledger_commands.resolve_store", lambda config: tmp_path)
    config: Any = SimpleNamespace(config_dir=tmp_path)

    payload = ledger_apply_batch(
        config, "timesheet", "2026-p21", "day", _batch_file(tmp_path, [{"item": "a"}]), flow="f"
    )

    assert payload["ok"] is ok


def test_apply_batch_text_output_strips_terminal_escapes_from_item_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "error": "BrowserActionError: x",
            "items": [
                {
                    "item": {"item": "a\x1b[31m", "kind": "day", "state": "failed"},
                    "noop": False,
                    "status": {"summary": "1 failed"},
                }
            ],
            "not_run": ["b\x1b[32m"],
            "ok": False,
            "stopped": "error",
            "stopped_item": "a\x1b[31m",
            "total_seconds": 0,
        }

    monkeypatch.setattr("blumkin.cli.ledger_apply_batch", fake)
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = _text(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "day", str(path),
        "--flow", "fill-day",
    )  # fmt: skip

    assert "\x1b" not in result.output
    assert "stopped at a" in result.output and "not run: b" in result.output  # it rendered


def test_apply_batch_counts_and_names_the_item_an_error_failed_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "error": "BrowserActionError: the page broke",
            "items": [],
            "not_run": ["b"],
            "ok": False,
            "stopped": "error",
            "stopped_item": "a",
            "stopped_state": "failed",
            "total_seconds": 0,
        }

    monkeypatch.setattr("blumkin.cli.ledger_apply_batch", fake)
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = _text(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "day", str(path),
        "--flow", "fill-day",
    )  # fmt: skip

    assert "0 day item(s) listed" in result.output  # only items the result lists are counted
    assert "stopped at a (failed): BrowserActionError: the page broke" in result.output


def test_a_failed_batch_writes_one_message_to_stderr_and_the_whole_result_to_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stopped_batch(monkeypatch, "error")
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = CliRunner().invoke(
        main,
        ["--json", "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "receipt",
         str(path), "--flow", "attach"],
    )  # fmt: skip

    assert result.exit_code == EXIT_OTHER
    assert json.loads(result.stdout)["ok"] is False  # stdout stays one JSON document
    assert "the batch stopped at a: BrowserActionError: the page broke" in result.stderr


def _failing_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.browser.ledger_ops import StepConditionError

    def fake(config: Any, task: str, instance: str, kind: str, item: str, **kw: Any) -> dict:
        failure = StepConditionError("Flow step 2 (fill) was made, but its condition failed")
        failure.step_timing = {  # type: ignore[attr-defined]
            "steps": [
                {"action": "click", "seconds": 1.5, "step": 1},
                {"action": "fill", "seconds": 4.25, "step": 2},
            ],
            "total_seconds": 5.75,
        }
        raise failure

    monkeypatch.setattr("blumkin.cli.ledger_apply", fake)


def test_a_failed_apply_prints_the_timing_line_with_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _failing_apply(monkeypatch)

    result = _text(
        "browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r1", "--flow", "attach"
    )

    assert result.exit_code != EXIT_SUCCESS
    assert "condition failed" in result.output
    assert "timing: 5.75s (1 click 1.5s, 2 fill 4.25s)" in result.output


def test_a_failed_apply_carries_the_timing_in_its_json_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _failing_apply(monkeypatch)

    result = _run(
        "browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r1", "--flow", "attach"
    )

    assert result.exit_code != EXIT_SUCCESS
    payload = json.loads(result.stderr)
    assert payload["ok"] is False and payload["timing"]["total_seconds"] == 5.75


def test_apply_batch_text_output_shows_the_timing_of_the_item_an_error_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "error": "BrowserActionError: the page broke",
            "items": [],
            "not_run": [],
            "ok": False,
            "stopped": "error",
            "stopped_item": "a",
            "stopped_state": "failed",
            "stopped_timing": {
                "steps": [{"action": "fill", "seconds": 4.25, "step": 2}],
                "total_seconds": 4.25,
            },
            "total_seconds": 0.0,
        }

    monkeypatch.setattr("blumkin.cli.ledger_apply_batch", fake)
    path = _batch_file(tmp_path, [{"item": "a"}])

    result = _text(
        "browser", "ledger", "apply-batch", "timesheet", "2026-p21", "receipt", str(path),
        "--flow", "attach",
    )  # fmt: skip

    assert "stopped at a (failed): BrowserActionError: the page broke" in result.output
    assert "timing: 4.25s (2 fill 4.25s)" in result.output


def test_an_unmapped_error_still_carries_the_timing_in_json_and_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A raw error the browser commands do not map (here a RuntimeError) takes the generic path.
    def fake(config: Any, task: str, instance: str, kind: str, item: str, **kw: Any) -> dict:
        failure = RuntimeError("the driver fell over")
        failure.step_timing = {  # type: ignore[attr-defined]
            "steps": [{"action": "fill", "seconds": 4.25, "step": 2}],
            "total_seconds": 4.25,
        }
        raise failure

    monkeypatch.setattr("blumkin.cli.ledger_apply", fake)
    args = ("browser", "ledger", "apply", "timesheet", "2026-p21", "receipt", "r1", "--flow", "a")

    as_json = _run(*args)
    as_text = _text(*args)

    assert as_json.exit_code != EXIT_SUCCESS and as_text.exit_code != EXIT_SUCCESS
    payload = json.loads(as_json.stderr)
    assert payload["ok"] is False and payload["timing"]["total_seconds"] == 4.25
    assert "the driver fell over" in payload["message"]
    assert "timing: 4.25s (2 fill 4.25s)" in as_text.output
