"""The guard for live tests that post to a real channel (issue #865).

Nothing here talks to Graph. A live posting test names its channel only through the two
environment variables below, and ``require_sandbox`` refuses any resolved channel whose ids are
not exactly those, so a test cannot post anywhere else however it was written.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import pytest

ENABLE = "BLUMKIN_LIVE_SANDBOX"
TEAM = "BLUMKIN_LIVE_SANDBOX_TEAM_ID"
CHANNEL = "BLUMKIN_LIVE_SANDBOX_CHANNEL_ID"


class NotTheSandboxError(AssertionError):
    """A live test resolved a team or channel that is not the designated sandbox."""


def sandbox_ids(env: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """The sandbox ``(team_id, channel_id)``, or None unless the opt-in and both ids are set."""
    source = os.environ if env is None else env
    if source.get(ENABLE, "").strip() not in {"1", "true", "yes"}:
        return None
    team = source.get(TEAM, "").strip()
    channel = source.get(CHANNEL, "").strip()
    return (team, channel) if team and channel else None


def require_sandbox_ids() -> tuple[str, str]:
    """The sandbox ids, or skip the test when it is not opted in."""
    ids = sandbox_ids()
    if ids is None:
        pytest.skip(
            f"set {ENABLE}=1, {TEAM} and {CHANNEL} (ids of a throwaway team and channel) to run "
            "the posting tests; they post and then delete in that channel only"
        )
    return ids


def require_sandbox(result: Mapping[str, Any], ids: tuple[str, str]) -> None:
    """Refuse unless ``result`` (a draft or send result) names exactly the sandbox."""
    team = str((result.get("team") or {}).get("id") or "")
    channel = str((result.get("channel") or {}).get("id") or "")
    if (team, channel) != ids:
        raise NotTheSandboxError(
            "resolved a team or channel that is not the sandbox; nothing was posted"
        )


async def delete_all(
    posted: Sequence[tuple[str, Sequence[str], str | None]],
    delete: Callable[[str, str, str | None], Awaitable[object]],
) -> list[str]:
    """Delete each recorded post, newest first (replies go before their post); returns failures.

    A post lists every text it may have now: the one it was posted with, and the edited one when
    an edit may have been applied though its answer was lost. Each is tried in turn, because the
    delete refuses unless the text matches the current body. One that cannot be deleted is
    reported, and the rest are still tried.
    """
    failures: list[str] = []
    for message_id, texts, reply_to in reversed(posted):
        errors: list[str] = []
        for text in texts:
            try:
                await delete(message_id, text, reply_to)
                break
            except Exception as err:
                errors.append(str(err))
        else:
            failures.append(f"{message_id}: {'; '.join(errors)}")
    return failures
