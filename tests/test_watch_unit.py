"""Waiting for a new chat message or channel post by polling (issue #864)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from blumkin.cli import main
from blumkin.exit_codes import EXIT_NOT_FOUND, EXIT_SUCCESS, EXIT_USAGE, EXIT_WATCH_TIMEOUT
from blumkin.watch import (
    WINDOW,
    format_channel_watch_human,
    format_chat_watch_human,
    parse_cursor,
    retry_after_seconds,
    throttled,
    watch,
    watch_channel,
    watch_chat,
)


def _msg(n: int, text: str = "hi") -> dict[str, Any]:
    return {
        "body_text": text,
        "created": f"2026-12-05T10:00:{n:02d}+00:00",
        "from_name": "Sam",
        "id": f"m{n}",
    }


class _Clock:
    """A fake clock: sleeping moves it, so a watch runs instantly and deterministically."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _run(fetch: Any, clock: _Clock, **kwargs: Any) -> dict[str, Any]:
    options: dict[str, Any] = {"since": None, "timeout": 60.0, "interval": 10.0}
    options.update(kwargs)
    return asyncio.run(watch(fetch, sleep=clock.sleep, clock=clock, **options))


def _feed(*polls: list[dict[str, Any]]) -> Any:
    """A fetch that answers each poll with the next list (newest first), then the last again."""
    queue = list(polls)
    calls: list[int] = []

    async def fetch(n: int) -> dict[str, Any]:
        calls.append(n)
        rows = queue.pop(0) if len(queue) > 1 else queue[0]
        return {"items": rows[:n]}

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def test_a_new_message_is_returned_with_a_cursor_and_not_the_old_ones() -> None:
    fetch = _feed([_msg(1)], [_msg(1)], [_msg(3), _msg(2), _msg(1)])
    result = _run(fetch, _Clock())
    assert [i["id"] for i in result["items"]] == ["m2", "m3"]  # oldest first
    assert result["timed_out"] is False
    assert result["cursor"].endswith("|m3")


def test_the_returned_cursor_never_reports_a_message_twice() -> None:
    first = _run(_feed([_msg(1)], [_msg(2), _msg(1)]), _Clock())
    again = _run(
        _feed([_msg(2), _msg(1)]), _Clock(), since=first["cursor"], timeout=20.0, interval=10.0
    )
    assert again["timed_out"] is True and again["items"] == []
    assert again["cursor"] == first["cursor"]


def test_nothing_new_times_out_and_keeps_the_cursor() -> None:
    clock = _Clock()
    result = _run(_feed([_msg(1)]), clock, timeout=25.0, interval=10.0)
    assert result["timed_out"] is True and result["items"] == []
    assert result["cursor"].endswith("|m1")
    assert clock.now == pytest.approx(25.0)  # never waits past the timeout
    assert clock.sleeps == [10.0, 10.0, 5.0]


def test_an_empty_chat_still_reports_the_first_message() -> None:
    result = _run(_feed([], [], [_msg(1)]), _Clock())
    assert [i["id"] for i in result["items"]] == ["m1"]


def test_an_empty_chat_that_stays_empty_returns_a_cursor_to_resume_from() -> None:
    result = _run(_feed([]), _Clock(), timeout=10.0, interval=10.0)
    assert result["timed_out"] is True
    assert result["cursor"] is not None and parse_cursor(result["cursor"])


def test_since_skips_the_baseline_read() -> None:
    fetch = _feed([_msg(2), _msg(1)])
    result = _run(fetch, _Clock(), since="2026-12-05T10:00:01+00:00|m1")
    assert [i["id"] for i in result["items"]] == ["m2"]
    assert fetch.calls == [WINDOW + 1]


def test_exactly_a_window_of_new_messages_is_not_flagged() -> None:
    rows = [_msg(n) for n in range(WINDOW, 0, -1)]
    result = _run(_feed([_msg(0)], rows), _Clock())
    assert result["truncated"] is False and len(result["items"]) == WINDOW


def test_more_new_messages_than_one_poll_reads_are_flagged() -> None:
    rows = [_msg(n) for n in range(WINDOW + 5, 0, -1)]
    result = _run(_feed([_msg(0)], rows), _Clock())
    assert result["truncated"] is True and len(result["items"]) == WINDOW
    assert result["items"][-1]["id"] == f"m{WINDOW + 5}"  # the newest are the ones kept


class _Throttle(Exception):
    def __init__(self, status: int, retry_after: str | None = None) -> None:
        self.response_status_code = status
        self.response_headers = {"Retry-After": retry_after} if retry_after else {}


def _flaky(*errors: Exception, then: list[dict[str, Any]]) -> Any:
    queue = list(errors)
    calls: list[int] = []

    async def fetch(n: int) -> dict[str, Any]:
        calls.append(n)
        if n == 1:
            return {"items": [_msg(1)]}
        if queue:
            raise queue.pop(0)
        return {"items": then}

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def test_a_throttled_poll_waits_for_retry_after_and_then_goes_on() -> None:
    clock = _Clock()
    fetch = _flaky(_Throttle(429, "30"), then=[_msg(2), _msg(1)])
    result = _run(fetch, clock, timeout=120.0)
    assert [i["id"] for i in result["items"]] == ["m2"]
    assert clock.sleeps == [30.0]


def test_a_throttle_without_retry_after_backs_off_by_doubling() -> None:
    clock = _Clock()
    fetch = _flaky(_Throttle(503), _Throttle(504), then=[_msg(2), _msg(1)])
    _run(fetch, clock, timeout=300.0, interval=10.0)
    assert clock.sleeps == [20.0, 40.0]


def test_a_throttle_that_outlasts_the_timeout_reports_it() -> None:
    clock = _Clock()
    fetch = _flaky(_Throttle(429, "500"), then=[_msg(2)])
    result = _run(fetch, clock, timeout=60.0)
    assert result["timed_out"] is True and result["throttled"] is True
    assert clock.now <= 60.0


def test_any_other_error_stops_the_watch() -> None:
    fetch = _flaky(RuntimeError("boom"), then=[])
    with pytest.raises(RuntimeError, match="boom"):
        _run(fetch, _Clock())


def test_a_throttle_is_found_behind_a_translated_error() -> None:
    try:
        try:
            raise _Throttle(429, "7")
        except _Throttle as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert throttled(outer) is True
        assert throttled(RuntimeError("plain")) is False


def test_retry_after_reads_seconds_in_any_header_case() -> None:
    err = SimpleNamespace(response_headers={"retry-after": "12"})
    assert retry_after_seconds(err) == 12.0
    assert retry_after_seconds(SimpleNamespace(response_headers={"Retry-After": "soon"})) is None
    assert retry_after_seconds(SimpleNamespace(response_headers=None)) is None


@pytest.mark.parametrize(
    ("timeout", "interval"), [(0, 10), (-1, 10), (90000, 10), (60, 1), (60, 301)]
)
def test_unbounded_timeouts_and_intervals_are_refused(timeout: float, interval: float) -> None:
    with pytest.raises(ValueError, match="--timeout|--interval"):
        _run(_feed([_msg(1)]), _Clock(), timeout=timeout, interval=interval)


def test_a_bad_cursor_is_refused() -> None:
    with pytest.raises(ValueError, match="--since"):
        _run(_feed([_msg(1)]), _Clock(), since="yesterday")


def test_a_chat_is_found_once_and_then_read_by_id() -> None:
    calls: list[dict[str, Any]] = []

    async def last(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"chat": {"id": "chat-1", "topic": "t"}, "items": [_msg(1)]}

    result = asyncio.run(
        watch_chat(
            last,
            with_name="Sam",
            chat_id=None,
            since="2026-12-05T10:00:00+00:00|",
            timeout=10.0,
            interval=5.0,
            allow_partial=False,
        )
    )
    assert calls[0]["with_name"] == "Sam"
    assert all("with_name" not in c and c["chat_id"] == "chat-1" for c in calls[1:])
    assert result["chat"]["id"] == "chat-1" and result["items"][0]["id"] == "m1"


def test_a_chat_that_matches_nothing_is_not_watched() -> None:
    async def last(**kwargs: Any) -> dict[str, Any]:
        return {"chat": None, "items": [], "partial": False, "query": "x", "skipped": 0}

    result = asyncio.run(
        watch_chat(
            last,
            with_name="x",
            chat_id=None,
            since=None,
            timeout=10.0,
            interval=5.0,
            allow_partial=False,
        )
    )
    assert result["chat"] is None and result["timed_out"] is False


def test_a_channel_is_resolved_once_and_then_read_by_id() -> None:
    calls: list[dict[str, Any]] = []

    async def last(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "channel": {"id": "c-1", "name": "General"},
            "items": [_msg(1)],
            "team": {"id": "t-1", "name": "Platform"},
        }

    result = asyncio.run(
        watch_channel(
            last,
            team="Platform",
            channel="General",
            since="2026-12-05T10:00:00+00:00|",
            timeout=10.0,
            interval=5.0,
        )
    )
    assert calls[0]["team"] == "Platform"
    assert all(c["team"] == "t-1" and c["channel"] == "c-1" for c in calls[1:])
    assert result["team"]["name"] == "Platform" and result["items"][0]["id"] == "m1"


def _invoke(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, args: list[str], payload: dict) -> Any:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\ndefault_tz = "UTC"\n')

    async def fake(*_args: object, **_kwargs: object) -> dict[str, object]:
        return payload

    monkeypatch.setattr("blumkin.providers.microsoft.watch_chat", fake)
    return CliRunner().invoke(main, args)


_NEW = {"chat": {"id": "c", "topic": "t"}, "items": [_msg(1)], "timed_out": False, "cursor": "x|y"}
_TIMEOUT = {**_NEW, "items": [], "timed_out": True}
_NONE = {"chat": None, "items": [], "timed_out": False, "query": "nobody"}


@pytest.mark.parametrize(
    ("payload", "code", "ok"),
    [
        (_NEW, EXIT_SUCCESS, True),
        (_TIMEOUT, EXIT_WATCH_TIMEOUT, False),
        (_NONE, EXIT_NOT_FOUND, False),
    ],
)
def test_the_chat_watch_exit_code_says_what_happened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, payload: dict, code: int, ok: bool
) -> None:
    result = _invoke(monkeypatch, tmp_path, ["chat", "watch", "--with", "Sam", "--json"], payload)
    assert result.exit_code == code
    body = json.loads(result.stdout)
    assert body["ok"] is ok and result.stderr == ""


def test_a_throttle_on_the_starting_read_is_waited_out_too() -> None:
    clock = _Clock()
    calls: list[int] = []

    async def fetch(n: int) -> dict[str, Any]:
        calls.append(n)
        if len(calls) == 1:
            raise _Throttle(429, "15")
        return {"items": [_msg(2), _msg(1)] if n > 1 else [_msg(1)]}

    result = _run(fetch, clock, timeout=120.0)
    assert clock.sleeps[0] == 15.0
    assert [i["id"] for i in result["items"]] == ["m2"]


def test_a_throttle_on_the_read_that_finds_the_chat_is_waited_out() -> None:
    clock = _Clock()
    attempts: list[int] = []

    async def last(**kwargs: Any) -> dict[str, Any]:
        attempts.append(1)
        if len(attempts) == 1:
            raise _Throttle(503, "9")
        return {"chat": {"id": "chat-1", "topic": "t"}, "items": [_msg(1)]}

    result = asyncio.run(
        watch_chat(
            last,
            with_name="Sam",
            chat_id=None,
            since="2026-12-05T10:00:00+00:00|",
            timeout=60.0,
            interval=5.0,
            allow_partial=False,
            sleep=clock.sleep,
            clock=clock,
        )
    )
    assert clock.sleeps == [9.0] and result["items"][0]["id"] == "m1"


def test_a_throttle_that_never_ends_on_the_first_channel_read_is_a_timeout_payload() -> None:
    clock = _Clock()

    async def last(**kwargs: Any) -> dict[str, Any]:
        raise _Throttle(429, "500")

    result = asyncio.run(
        watch_channel(
            last,
            team="t",
            channel="c",
            since=None,
            timeout=60.0,
            interval=5.0,
            sleep=clock.sleep,
            clock=clock,
        )
    )
    assert result["timed_out"] is True and result["throttled"] is True
    assert result["team"] is None and result["channel"] is None


def _cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Any, args: list[str], **config: str) -> Any:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    lines = "".join(f"{k} = {v}\n" for k, v in config.items())
    (tmp_path / "config.toml").write_text(f'[profiles.default]\ndefault_tz = "UTC"\n{lines}')
    return CliRunner().invoke(main, args)


_CHANNEL_NEW = {
    "channel": {"id": "c", "name": "General"},
    "team": {"id": "t", "name": "Platform"},
    "items": [_msg(1)],
    "timed_out": False,
    "cursor": "x|y",
}


@pytest.mark.parametrize(
    ("payload", "code", "ok"),
    [
        (_CHANNEL_NEW, EXIT_SUCCESS, True),
        ({**_CHANNEL_NEW, "items": [], "timed_out": True}, EXIT_WATCH_TIMEOUT, False),
    ],
)
def test_the_channel_watch_exit_code_says_what_happened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, payload: dict, code: int, ok: bool
) -> None:
    async def fake(*_args: object, **_kwargs: object) -> dict[str, object]:
        return payload

    monkeypatch.setattr("blumkin.providers.microsoft.watch_channel", fake)
    result = _cli(
        monkeypatch,
        tmp_path,
        ["channel", "watch", "--team", "Platform", "--channel", "General", "--json"],
        channel_scopes="true",
    )
    assert result.exit_code == code
    assert json.loads(result.stdout)["ok"] is ok


def test_channel_watch_is_refused_with_the_read_toggle_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    forbidden = AsyncMock(side_effect=AssertionError("no Graph call with the toggle off"))
    monkeypatch.setattr("blumkin.providers.microsoft.watch_channel", forbidden)
    result = _cli(
        monkeypatch,
        tmp_path,
        ["channel", "watch", "--team", "Platform", "--channel", "General", "--json"],
    )
    assert result.exit_code == EXIT_USAGE
    forbidden.assert_not_called()


@pytest.mark.parametrize("option", [["--timeout", "0"], ["--interval", "1"], ["--since", "x"]])
def test_bad_watch_options_are_usage_errors_through_the_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, option: list[str]
) -> None:
    async def last(**_kwargs: object) -> dict[str, object]:
        return {"chat": {"id": "c", "topic": "t"}, "items": []}

    monkeypatch.setattr("blumkin.providers.microsoft.MicrosoftWorkspaceProvider.chat_last", last)
    result = _cli(monkeypatch, tmp_path, ["chat", "watch", "--chat-id", "c", *option, "--json"])
    assert result.exit_code == EXIT_USAGE


def test_the_google_provider_refuses_to_watch_a_chat() -> None:
    from blumkin.providers.google_provider import GoogleWorkspaceProvider

    provider = object.__new__(GoogleWorkspaceProvider)
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.chat_watch(chat_id="spaces/x"))
    with pytest.raises(ValueError, match="Microsoft Teams only"):
        asyncio.run(provider.channel_watch(team="t", channel="c"))


def test_a_throttle_past_the_timeout_on_the_finding_read_is_a_timeout_payload() -> None:
    clock = _Clock()

    async def last(**kwargs: Any) -> dict[str, Any]:
        raise _Throttle(429, "500")

    result = asyncio.run(
        watch_chat(
            last,
            with_name="Sam",
            chat_id=None,
            since=None,
            timeout=60.0,
            interval=5.0,
            allow_partial=False,
            sleep=clock.sleep,
            clock=clock,
        )
    )
    assert result["timed_out"] is True and result["throttled"] is True
    assert result["chat"] is None and result["query"] == "Sam"
    assert result["cursor"] is None
    assert clock.now == pytest.approx(60.0)  # waited the whole timeout, not a tight exit


def test_a_finding_read_that_never_answers_is_a_timeout_payload() -> None:
    import time

    async def last(**kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(5)
        return {}

    async def run() -> dict[str, Any]:
        # a deadline of 50 ms from now, through the same helper the wrappers use
        from blumkin.watch import _first_read

        answer, throttled_flag = await _first_read(
            lambda: last(),
            interval=2.0,
            deadline=time.monotonic() + 0.05,
            sleep=asyncio.sleep,
            clock=time.monotonic,
        )
        return {"answer": answer, "throttled": throttled_flag}

    assert asyncio.run(run()) == {"answer": None, "throttled": False}


def test_the_watches_are_not_mcp_tools() -> None:
    from blumkin.mcp_server import _EXCLUDED

    assert {"chat.watch", "channel.watch"} <= set(_EXCLUDED)


def test_a_channel_poll_reads_by_id_without_looking_the_channel_up_again() -> None:
    calls: list[dict[str, Any]] = []

    async def last(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "channel": {"id": "c-1", "name": "General"},
            "items": [_msg(1)],
            "team": {"id": "t-1", "name": "Platform"},
        }

    asyncio.run(
        watch_channel(
            last,
            team="Platform",
            channel="General",
            since="2026-12-05T10:00:00+00:00|",
            timeout=10.0,
            interval=5.0,
        )
    )
    assert "resolved" not in calls[0]
    assert all(
        c["resolved"] == ({"id": "t-1", "name": "Platform"}, {"id": "c-1", "name": "General"})
        and c["max_pages"] == 1
        for c in calls[1:]
    )


def test_a_channel_page_that_is_all_new_while_more_exist_is_flagged_truncated() -> None:
    page = [_msg(n) for n in range(50, 0, -1)]

    async def last(**kwargs: Any) -> dict[str, Any]:
        base = {"channel": {"id": "c", "name": "G"}, "team": {"id": "t", "name": "P"}}
        if "resolved" not in kwargs:
            return {**base, "items": [_msg(0)]}
        return {**base, "items": page, "complete": False}

    result = asyncio.run(
        watch_channel(
            last,
            team="P",
            channel="G",
            since="2026-12-05T10:00:00+00:00|",
            timeout=10.0,
            interval=5.0,
        )
    )
    assert result["truncated"] is True and len(result["items"]) == 50


def test_a_channel_page_with_old_posts_on_it_is_not_flagged() -> None:
    async def last(**kwargs: Any) -> dict[str, Any]:
        base = {"channel": {"id": "c", "name": "G"}, "team": {"id": "t", "name": "P"}}
        if "resolved" not in kwargs:
            return {**base, "items": [_msg(1)]}
        return {**base, "items": [_msg(2), _msg(1)], "complete": False}

    result = asyncio.run(
        watch_channel(
            last,
            team="P",
            channel="G",
            since="2026-12-05T10:00:01+00:00|m1",
            timeout=10.0,
            interval=5.0,
        )
    )
    assert result["truncated"] is False and [i["id"] for i in result["items"]] == ["m2"]


_CHAT = {"id": "chat-1", "topic": "Launch"}
_CHANNEL = {
    "channel": {"id": "c", "name": "General"},
    "team": {"id": "t", "name": "Platform"},
}


def test_the_human_output_lists_new_messages_and_the_cursor() -> None:
    lines = format_chat_watch_human({"chat": _CHAT, "items": [_msg(1, "hello")], "cursor": "c|1"})
    assert lines[0] == "New in 'Launch' (chat-1):"
    assert any("Sam: hello" in line for line in lines)
    assert lines[-1] == "  cursor: c|1"


def test_the_human_output_says_nothing_new_and_when_graph_was_throttling() -> None:
    plain = format_chat_watch_human({"chat": _CHAT, "items": [], "cursor": "c|1"})
    assert plain[0] == "Nothing new in 'Launch' (chat-1) before the timeout."
    slow = format_chat_watch_human({"chat": _CHAT, "items": [], "throttled": True, "cursor": "x"})
    assert "Graph was throttling" in slow[0]


def test_the_human_output_flags_a_truncated_result() -> None:
    lines = format_channel_watch_human(
        {**_CHANNEL, "items": [_msg(1)], "truncated": True, "cursor": "c|1"}
    )
    assert lines[0] == "New in Platform / General:"
    assert any("there may be more new than the 1 shown" in line for line in lines)


def test_the_human_output_says_when_the_target_could_not_be_read_in_time() -> None:
    chat = format_chat_watch_human(
        {"chat": None, "items": [], "timed_out": True, "throttled": True, "query": "Sam"}
    )
    assert chat == ["Timed out before the chat 'Sam' could be read (Graph was throttling)."]
    channel = format_channel_watch_human(
        {"channel": None, "team": None, "items": [], "timed_out": True}
    )
    assert channel == ["Timed out before the channel could be read."]


def test_the_human_output_says_when_no_chat_matched() -> None:
    assert format_chat_watch_human({"chat": None, "items": [], "query": "nobody"}) == [
        "No chat matched 'nobody'"
    ]


def test_the_human_output_strips_terminal_control_characters() -> None:
    hostile = {**_msg(1, "hi\x1b[31mred"), "from_name": "Sam\x07"}
    lines = format_chat_watch_human({"chat": _CHAT, "items": [hostile], "cursor": "c|1"})
    assert not any("\x1b" in line or "\x07" in line for line in lines)


def test_retry_after_zero_means_retry_at_once_not_the_default_back_off() -> None:
    clock = _Clock()
    fetch = _flaky(_Throttle(429, "0"), then=[_msg(2), _msg(1)])
    _run(fetch, clock, timeout=120.0, interval=10.0)
    assert clock.sleeps == [0.0]


def test_the_resolution_diagnostics_reach_the_final_payload() -> None:
    async def last(**kwargs: Any) -> dict[str, Any]:
        return {
            "chat": _CHAT,
            "items": [_msg(1)],
            "partial": True,
            "query": "Sam",
            "skip_reasons": {"forbidden": 2},
            "skipped": 2,
        }

    result = asyncio.run(
        watch_chat(
            last,
            with_name="Sam",
            chat_id=None,
            since="2026-12-05T10:00:00+00:00|",
            timeout=10.0,
            interval=5.0,
            allow_partial=True,
        )
    )
    assert result["partial"] is True and result["skipped"] == 2
    assert result["skip_reasons"] == {"forbidden": 2} and result["query"] == "Sam"


def test_an_answer_that_arrives_after_the_deadline_is_not_used() -> None:
    clock = _Clock()

    async def fetch(n: int) -> dict[str, Any]:
        clock.now += 100.0  # the read took longer than the whole timeout
        return {"items": [_msg(2)]}

    result = _run(fetch, clock, since="2026-12-05T10:00:01+00:00|m1", timeout=60.0)
    assert result["timed_out"] is True and result["items"] == []
