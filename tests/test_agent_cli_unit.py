"""`blumkin agent status`/`lock` CLI wiring (issue #328, foundation layer)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from click.testing import CliRunner

from blumkin.agent import client as agent_client
from blumkin.agent.client import AgentUnavailableError
from blumkin.cli import main
from blumkin.exit_codes import EXIT_OTHER, EXIT_SUCCESS


def test_agent_lock_json_when_not_running_is_a_no_op() -> None:
    with patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")):
        result = CliRunner().invoke(main, ["agent", "lock", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": false' in result.output
    assert '"locked": true' in result.output


def test_agent_lock_json_when_running() -> None:
    with patch("blumkin.cli.agent_client.call", return_value={"ok": True}):
        result = CliRunner().invoke(main, ["agent", "lock", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": true' in result.output
    assert '"locked": true' in result.output


def test_agent_lock_json_when_unreachable_does_not_claim_it_locked() -> None:
    """An unresponsive agent may still hold state - this must not report `locked: true`."""
    with patch(
        "blumkin.cli.agent_client.call",
        side_effect=agent_client.AgentUnreachableError("did not reply in time"),
    ):
        result = CliRunner().invoke(main, ["agent", "lock", "--json"])
    assert result.exit_code == EXIT_OTHER
    assert '"agent_running": true' in result.output
    assert '"reachable": false' in result.output
    assert '"locked": false' in result.output
    assert '"ok": false' in result.output


def test_agent_lock_never_spawns_an_agent() -> None:
    """Locking must always call with `spawn=False` - never start one to lock it."""
    with patch("blumkin.cli.agent_client.call", return_value={"ok": True}) as call:
        CliRunner().invoke(main, ["agent", "lock", "--json"])
    call.assert_called_once_with("lock", spawn=False)


def test_agent_lock_text_when_unreachable_does_not_say_locked_and_fails() -> None:
    """A lock that did not happen must not read `locked:` (it prints `locked: ...`

    on both success branches) and must exit non-zero, not silently succeed
    while `locked` is `false` in the equivalent JSON output (see PR #329
    review).
    """
    with patch(
        "blumkin.cli.agent_client.call",
        side_effect=agent_client.AgentUnreachableError("did not reply in time"),
    ):
        result = CliRunner().invoke(main, ["agent", "lock"])
    assert result.exit_code == EXIT_OTHER
    assert "lock failed" in result.output
    assert not result.output.startswith("locked:")


def test_agent_status_json_when_not_running() -> None:
    with patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": false' in result.output


def test_agent_status_json_when_running() -> None:
    fake_response = {
        "ok": True,
        "agent_version": "1.4.0",
        "agent_pid": 999,
        "cached_profiles": [],
    }
    with (
        patch("blumkin.cli.agent_client.call", return_value=fake_response),
        patch("blumkin.cli.package_version", return_value="1.4.0"),
    ):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": true' in result.output
    assert '"agent_pid": 999' in result.output
    assert '"version_skew": false' in result.output


def test_agent_status_json_when_version_skewed() -> None:
    """Issue #401: an agent still running the pre-upgrade build must be flagged."""
    fake_response = {
        "ok": True,
        "agent_version": "1.7.0",
        "agent_pid": 999,
        "cached_profiles": [],
    }
    with (
        patch("blumkin.cli.agent_client.call", return_value=fake_response),
        patch("blumkin.cli.package_version", return_value="1.9.2"),
    ):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"version_skew": true' in result.output
    assert '"cli_version": "1.9.2"' in result.output


def test_agent_status_text_when_version_skewed_warns() -> None:
    fake_response = {
        "ok": True,
        "agent_version": "1.7.0",
        "agent_pid": 999,
        "cached_profiles": [],
    }
    with (
        patch("blumkin.cli.agent_client.call", return_value=fake_response),
        patch("blumkin.cli.package_version", return_value="1.9.2"),
    ):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert result.exit_code == EXIT_SUCCESS
    assert "warning: agent is running 1.7.0, this CLI is 1.9.2" in result.output


def test_agent_status_json_when_unreachable() -> None:
    """A live-but-unresponsive agent must not be reported as "not running"."""
    with patch(
        "blumkin.cli.agent_client.call",
        side_effect=agent_client.AgentUnreachableError("did not reply in time"),
    ):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": true' in result.output
    assert '"reachable": false' in result.output


def test_agent_status_never_spawns_an_agent() -> None:
    with patch("blumkin.cli.agent_client.call", return_value={"ok": True}) as call:
        CliRunner().invoke(main, ["agent", "status", "--json"])
    call.assert_called_once_with("status", spawn=False)


def test_agent_status_text_when_running() -> None:
    fake_response = {
        "ok": True,
        "agent_version": "1.4.0",
        "agent_pid": 999,
        "cached_profiles": ["work"],
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert result.exit_code == EXIT_SUCCESS
    assert "agent_pid: 999" in result.output
    assert "cached_profiles: work" in result.output


def test_agent_stop_json_when_not_running_is_a_no_op() -> None:
    with patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")):
        result = CliRunner().invoke(main, ["agent", "stop", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": false' in result.output
    assert '"stopped": true' in result.output


def test_agent_stop_json_when_protocol_mismatch_still_counts_as_stopped() -> None:
    """A stale agent replies `ok: false` but has already committed to
    shutting itself down (see `dispatch` in `rust-agent/src/server.rs`) -
    that is the success case `version_skew_hint` asks the operator to
    trigger, not a failure (see PR #404 review)."""
    fake_response = {"ok": False, "error": "protocol_mismatch"}
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "stop", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": true' in result.output
    assert '"stopped": true' in result.output
    assert '"ok": true' in result.output
    assert '"error"' not in result.output


def test_agent_stop_json_when_running() -> None:
    with patch("blumkin.cli.agent_client.call", return_value={"ok": True}):
        result = CliRunner().invoke(main, ["agent", "stop", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    assert '"agent_running": true' in result.output
    assert '"stopped": true' in result.output


def test_agent_stop_json_when_unreachable_does_not_claim_it_stopped() -> None:
    with patch(
        "blumkin.cli.agent_client.call",
        side_effect=agent_client.AgentUnreachableError("did not reply in time"),
    ):
        result = CliRunner().invoke(main, ["agent", "stop", "--json"])
    assert result.exit_code == EXIT_OTHER
    assert '"agent_running": true' in result.output
    assert '"reachable": false' in result.output
    assert '"stopped": false' in result.output
    assert '"ok": false' in result.output


def test_agent_stop_never_spawns_an_agent() -> None:
    """Stopping must always call with `spawn=False` - never start one to stop it."""
    with patch("blumkin.cli.agent_client.call", return_value={"ok": True}) as call:
        CliRunner().invoke(main, ["agent", "stop", "--json"])
    call.assert_called_once_with("shutdown", spawn=False)


def test_agent_stop_text_when_unreachable_fails() -> None:
    with patch(
        "blumkin.cli.agent_client.call",
        side_effect=agent_client.AgentUnreachableError("did not reply in time"),
    ):
        result = CliRunner().invoke(main, ["agent", "stop"])
    assert result.exit_code == EXIT_OTHER
    assert "stop failed" in result.output


# ------------------------------------------------------------------ orphaned agents (#408)


def _orphan_instance() -> Any:
    from blumkin.agent import processes as agent_processes

    return agent_processes.AgentInstance(
        socket_path=Path("/tmp/legacy/agent.sock"),
        pid=999,
        version="1.9.2",
        is_primary=False,
    )


def test_agent_status_json_reports_an_orphaned_agent() -> None:
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch(
            "blumkin.cli.agent_processes.orphaned_agent_instances",
            return_value=[_orphan_instance()],
        ),
    ):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    payload = json.loads(result.output)
    assert payload["orphaned_agents"] == [
        {
            "socket_path": "/tmp/legacy/agent.sock",
            "pid": 999,
            "version": "1.9.2",
            "is_primary": False,
        }
    ]


def test_agent_status_text_warns_about_an_orphaned_agent() -> None:
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch(
            "blumkin.cli.agent_processes.orphaned_agent_instances",
            return_value=[_orphan_instance()],
        ),
    ):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "orphaned agent(s)" in result.output
    assert "pid=999" in result.output


def test_agent_status_json_omits_orphaned_agents_key_when_none_found() -> None:
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch("blumkin.cli.agent_processes.orphaned_agent_instances", return_value=[]),
    ):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    payload = json.loads(result.output)
    assert "orphaned_agents" not in payload


def test_agent_stop_all_also_stops_orphaned_agents() -> None:
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch(
            "blumkin.cli.agent_processes.orphaned_agent_instances",
            return_value=[_orphan_instance()],
        ),
        patch("blumkin.cli.agent_client.call_at", return_value={"ok": True}) as call_at,
    ):
        result = CliRunner().invoke(main, ["agent", "stop", "--all", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    payload = json.loads(result.output)
    assert payload["orphaned_agents"] == [
        {
            "socket_path": "/tmp/legacy/agent.sock",
            "pid": 999,
            "version": "1.9.2",
            "is_primary": False,
            "stopped": True,
        }
    ]
    call_at.assert_called_once_with(Path("/tmp/legacy/agent.sock"), "shutdown")


def test_agent_stop_all_counts_a_protocol_mismatch_orphan_as_stopped() -> None:
    """A legacy orphan may reply `protocol_mismatch` to `shutdown` - it already
    committed to shutting itself down before replying (PR #404), so this is
    the success case, not a failure (PR #409 review)."""
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch(
            "blumkin.cli.agent_processes.orphaned_agent_instances",
            return_value=[_orphan_instance()],
        ),
        patch(
            "blumkin.cli.agent_client.call_at",
            return_value={"ok": False, "error": "protocol_mismatch"},
        ),
    ):
        result = CliRunner().invoke(main, ["agent", "stop", "--all", "--json"])
    payload = json.loads(result.output)
    assert payload["orphaned_agents"][0]["stopped"] is True


def test_agent_stop_all_reports_an_orphan_it_could_not_stop() -> None:
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch(
            "blumkin.cli.agent_processes.orphaned_agent_instances",
            return_value=[_orphan_instance()],
        ),
        patch("blumkin.cli.agent_client.call_at", return_value=None),
    ):
        result = CliRunner().invoke(main, ["agent", "stop", "--all", "--json"])
    payload = json.loads(result.output)
    assert payload["orphaned_agents"][0]["stopped"] is False


def test_agent_stop_without_all_never_touches_orphaned_agents() -> None:
    with (
        patch("blumkin.cli.agent_client.call", side_effect=AgentUnavailableError("no agent")),
        patch(
            "blumkin.cli.agent_processes.orphaned_agent_instances",
            return_value=[_orphan_instance()],
        ),
        patch("blumkin.cli.agent_client.call_at") as call_at,
    ):
        result = CliRunner().invoke(main, ["agent", "stop", "--json"])
    payload = json.loads(result.output)
    assert "orphaned_agents" not in payload
    call_at.assert_not_called()


def test_agent_status_text_shows_the_presence_counters() -> None:
    """Issue #897: the user can see how often the device owner is being asked."""
    fake_response = {
        "ok": True,
        "agent_version": "1.4.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {"fresh": 9, "reused": 120, "shared": 4},
            "last_24h": {"fresh": 5, "denied": 1, "timed_out": 0, "busy": 0},
            "last_7d": {"fresh": 8, "denied": 1, "timed_out": 0},
            "prompts_per_hour_24h": 0.25,
            "last_prompt_at": 1_796_680_000,
            "since": 1_796_600_000,
            "truncated_24h": False,
            "truncated_7d": False,
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert result.exit_code == EXIT_SUCCESS
    # Five passed and one declined: all six were shown to the user.
    assert "presence_prompts_24h: 6 (0.25 per hour)" in result.output
    assert "presence_prompts_7d: 9" in result.output
    assert "presence_last_prompt: 2026-12-07 " in result.output
    assert "presence_served_by_live_grant: 120 (since 2026-12-0" in result.output
    assert "presence_shared_a_prompt: 4 (since 2026-12-0" in result.output
    assert "presence_failed_24h: 1 denied, 0 timed out, 0 busy, 0 interrupted" in result.output
    assert "presence_prompt_open_since" not in result.output


def test_agent_status_text_says_when_the_presence_history_was_truncated() -> None:
    fake_response = {
        "ok": True,
        "agent_version": "1.4.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {},
            "last_24h": {"denied": 3},
            "last_7d": {"denied": 3},
            "prompts_per_hour_24h": 0.125,
            "last_prompt_at": None,
            "truncated_24h": True,
            "truncated_7d": True,
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "presence_prompts_24h: 3 (0.12 per hour) (history truncated" in result.output
    assert "presence_prompts_7d: 3 (history truncated" in result.output
    assert "presence_last_prompt: never" in result.output


def test_agent_status_text_shows_an_open_prompt_and_counts_an_interrupted_one() -> None:
    """A prompt that is showing now, or that an agent died during, is not left out."""
    fake_response = {
        "ok": True,
        "agent_version": "1.4.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {},
            "last_24h": {"fresh": 1, "interrupted": 2},
            "last_7d": {"fresh": 1, "interrupted": 2},
            "prompts_per_hour_24h": 0.125,
            "last_prompt_at": 1_796_680_000,
            "prompt_open_since": 1_796_680_100,
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "presence_prompts_24h: 3 (0.12 per hour)" in result.output
    assert "2 interrupted" in result.output
    assert "presence_prompt_open_since: 2026-12-07 " in result.output


def test_agent_status_text_names_the_client_that_asked_for_each_recent_prompt() -> None:
    """Issue #902: which process triggered a prompt is on the status page."""
    fake_response = {
        "ok": True,
        "agent_version": "1.5.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {},
            "last_24h": {"fresh": 2},
            "last_7d": {"fresh": 2},
            "prompts_per_hour_24h": 0.08,
            "last_prompt_at": 1_796_680_000,
            "prompt_open_since": 1_796_680_100,
            "prompt_open_client": "python3.14 (4211) < claude (3990)",
            "recent_prompts": [
                {
                    "at": 1_796_680_000,
                    "event": "fresh",
                    "source": "unlock:work",
                    "client": "python3.14 (4211) < claude (3990)",
                },
                {"at": 1_796_670_000, "event": "denied", "source": "keychain", "client": None},
            ],
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    lines = result.output.splitlines()
    assert any(
        line.startswith("presence_prompt_open_since: 2026-12-07 ")
        and line.endswith("(asked by python3.14 (4211) < claude (3990))")
        for line in lines
    )
    recent = [line for line in lines if line.startswith("presence_recent_prompt: ")]
    assert len(recent) == 2
    assert recent[0].endswith("fresh unlock:work - asked by python3.14 (4211) < claude (3990)")
    assert recent[1].endswith("denied keychain - asked by client unknown")


def test_agent_status_text_says_why_a_prompt_was_needed_and_who_sent_each_lock() -> None:
    """Issue #902: a prompt names its cause, and the locks that end grants are listed."""
    fake_response = {
        "ok": True,
        "agent_version": "1.5.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {"locked": 3},
            "last_24h": {"fresh": 1, "locked": 2},
            "last_7d": {"fresh": 1, "locked": 3},
            "last_prompt_at": 1_796_680_000,
            "prompt_open_since": 1_796_680_100,
            "prompt_open_client": "python3.14 (4211) < claude (3990)",
            "prompt_open_why": "after lock:all from blumkin (7) < zsh (2), 41s earlier",
            "recent_prompts": [
                {
                    "at": 1_796_680_000,
                    "event": "fresh",
                    "source": "keychain",
                    "client": "python3.14 (4211) < claude (3990)",
                    "why": "no successful check since the agent started",
                },
            ],
            "recent_locks": [
                {
                    "at": 1_796_679_950,
                    "source": "lock:all",
                    "client": "blumkin (7) < zsh (2)",
                },
                {"at": 1_796_679_000, "source": "lock:work", "client": None},
            ],
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    lines = result.output.splitlines()
    assert "presence_locks_24h: 2" in lines
    locks = [line for line in lines if line.startswith("presence_recent_lock: ")]
    assert len(locks) == 2
    assert locks[0].endswith("lock:all - sent by blumkin (7) < zsh (2)")
    assert locks[1].endswith("lock:work - sent by client unknown")
    assert any(
        line.startswith("presence_prompt_open_since: ")
        and line.endswith(
            "(asked by python3.14 (4211) < claude (3990)) "
            "because after lock:all from blumkin (7) < zsh (2), 41s earlier"
        )
        for line in lines
    )
    recent = [line for line in lines if line.startswith("presence_recent_prompt: ")]
    assert recent[0].endswith(
        "asked by python3.14 (4211) < claude (3990) "
        "because no successful check since the agent started"
    )


def test_agent_status_text_does_not_claim_zero_locks_for_an_agent_that_does_not_count_them() -> (
    None
):
    """An upgrade leaves the old agent running: no `locked` key means unknown, not none."""
    fake_response = {
        "ok": True,
        "agent_version": "1.18.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {"totals": {}, "last_24h": {"fresh": 1}, "last_7d": {"fresh": 1}},
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "presence_prompts_24h: 1" in result.output
    assert "presence_locks_24h" not in result.output
    assert "presence_recent_lock" not in result.output


def test_agent_status_text_qualifies_the_lock_count_when_the_history_was_truncated() -> None:
    """Evicted records can hide a lock, so a zero must not rule one out."""
    fake_response = {
        "ok": True,
        "agent_version": "1.5.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {"locked": 4},
            "last_24h": {"fresh": 1, "locked": 0},
            "last_7d": {"fresh": 1},
            "truncated_24h": True,
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "presence_locks_24h: 0 (history truncated, counts are a lower bound)" in result.output


def test_agent_status_text_keeps_the_end_of_a_long_why() -> None:
    """The why embeds a client label, so it gets more room than the label does."""
    why = "after lock:all from " + "c" * 200 + ", 41s earlier"
    fake_response = {
        "ok": True,
        "agent_version": "1.5.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {},
            "last_24h": {"fresh": 1, "locked": 1},
            "last_7d": {"fresh": 1},
            "recent_prompts": [
                {"at": 1_796_680_000, "event": "fresh", "source": "keychain", "why": why}
            ],
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    recent = [line for line in result.output.splitlines() if "presence_recent_prompt" in line]
    assert recent[0].endswith(", 41s earlier")


def test_agent_status_text_cleans_and_bounds_a_hostile_client_label() -> None:
    evil = "ev\x1b[31mil" + "x" * 5_000
    fake_response = {
        "ok": True,
        "agent_version": "1.5.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {},
            "last_24h": {},
            "last_7d": {},
            "recent_prompts": [
                {"at": 1_796_680_000, "event": "fresh", "source": "keychain", "client": evil},
                {"at": "soon", "event": "fresh", "source": "keychain", "client": "dropped"},
                "not a prompt",
            ],
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "\x1b" not in result.output
    recent = [line for line in result.output.splitlines() if "presence_recent_prompt" in line]
    assert len(recent) == 1
    assert "ev?[31mil" in recent[0]
    assert len(recent[0]) < 400


def test_agent_status_json_carries_the_recent_prompts_through() -> None:
    presence = {
        "totals": {"fresh": 1},
        "last_24h": {"fresh": 1},
        "last_7d": {"fresh": 1},
        "recent_prompts": [
            {"at": 1, "event": "fresh", "source": "keychain", "client": "python3.14 (1)"}
        ],
    }
    fake_response = {"ok": True, "agent_version": "1.5.0", "agent_pid": 9, "presence": presence}
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert json.loads(result.output)["presence"] == presence


def test_agent_status_text_survives_out_of_range_presence_timestamps() -> None:
    """A corrupt counters file must never make `agent status` raise."""
    far = 253_402_300_800  # one second past the end of year 9999
    fake_response = {
        "ok": True,
        "agent_version": "1.4.0",
        "agent_pid": 999,
        "cached_profiles": [],
        "presence": {
            "totals": {"reused": 2, "shared": 1},
            "last_24h": {},
            "last_7d": {},
            "last_prompt_at": far,
            "since": far,
            "prompt_open_since": far,
        },
    }
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert result.exit_code == EXIT_SUCCESS
    assert "presence_last_prompt: never" in result.output
    assert "presence_served_by_live_grant: 2\n" in result.output
    assert "presence_prompt_open_since" not in result.output


def test_agent_status_json_carries_the_presence_counters_through() -> None:
    presence = {"totals": {"fresh": 1}, "last_24h": {"fresh": 1}, "last_7d": {"fresh": 1}}
    fake_response = {"ok": True, "agent_version": "1.4.0", "agent_pid": 9, "presence": presence}
    with (
        patch("blumkin.cli.agent_client.call", return_value=fake_response),
        patch("blumkin.cli.package_version", return_value="1.4.0"),
    ):
        result = CliRunner().invoke(main, ["agent", "status", "--json"])
    assert json.loads(result.output)["presence"] == presence


def test_agent_status_text_without_presence_counters_prints_none_of_them() -> None:
    """An agent from before #897 sends no counters; the text output stays as it was."""
    fake_response = {"ok": True, "agent_version": "1.4.0", "agent_pid": 9, "cached_profiles": []}
    with patch("blumkin.cli.agent_client.call", return_value=fake_response):
        result = CliRunner().invoke(main, ["agent", "status"])
    assert "presence_" not in result.output
