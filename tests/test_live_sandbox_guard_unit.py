"""The sandbox guard for live posting tests (issue #865): offline, no Graph."""

from __future__ import annotations

import asyncio

import pytest
from live_sandbox import (
    CHANNEL,
    ENABLE,
    TEAM,
    NotTheSandboxError,
    delete_all,
    require_sandbox,
    sandbox_ids,
)

_ENV = {ENABLE: "1", TEAM: "t-1", CHANNEL: "c-1"}


def test_the_sandbox_needs_the_opt_in_and_both_ids() -> None:
    assert sandbox_ids(_ENV) == ("t-1", "c-1")
    assert sandbox_ids({}) is None
    assert sandbox_ids({**_ENV, ENABLE: "0"}) is None
    assert sandbox_ids({**_ENV, TEAM: " "}) is None
    assert sandbox_ids({**_ENV, CHANNEL: ""}) is None


def test_a_result_for_the_sandbox_passes() -> None:
    require_sandbox({"team": {"id": "t-1"}, "channel": {"id": "c-1"}}, ("t-1", "c-1"))


@pytest.mark.parametrize(
    "result",
    [
        {"team": {"id": "t-1"}, "channel": {"id": "other"}},
        {"team": {"id": "other"}, "channel": {"id": "c-1"}},
        {"team": {"id": "t-1"}},
        {},
    ],
)
def test_any_other_channel_is_refused(result: dict[str, object]) -> None:
    with pytest.raises(NotTheSandboxError):
        require_sandbox(result, ("t-1", "c-1"))


def test_cleanup_tries_the_edited_text_when_the_edit_may_have_been_applied() -> None:
    current = {"root": "edited", "reply": "reply"}
    gone: list[str] = []

    async def delete(message_id: str, text: str, reply_to: str | None) -> None:
        if current[message_id] != text:
            raise ValueError("expected text does not match")
        gone.append(message_id)

    posted = [("root", ["edited", "original"], None), ("reply", ["reply"], "root")]
    assert asyncio.run(delete_all(posted, delete)) == []
    assert gone == ["reply", "root"]  # the reply first


def test_cleanup_reports_a_post_it_cannot_delete_and_keeps_going() -> None:
    gone: list[str] = []

    async def delete(message_id: str, text: str, reply_to: str | None) -> None:
        if message_id == "reply":
            raise RuntimeError("no permission")
        gone.append(message_id)

    posted = [("root", ["a"], None), ("reply", ["b"], "root")]
    failures = asyncio.run(delete_all(posted, delete))
    assert (
        len(failures) == 1 and failures[0].startswith("reply: ") and "no permission" in failures[0]
    )
    assert gone == ["root"]
