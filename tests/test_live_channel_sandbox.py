"""Live posting tests against a throwaway channel (issue #865). Opt-in; never run by CI.

Needs a profile that can post (``channel_write_scopes``, and ``channel_edit_scopes`` for the
edit and delete), plus ``BLUMKIN_LIVE_SANDBOX=1`` and the ids of a team and channel made for
testing (``BLUMKIN_LIVE_SANDBOX_TEAM_ID`` and ``BLUMKIN_LIVE_SANDBOX_CHANNEL_ID``). Every
post is made to that channel only (the resolved ids of each draft are checked before it is
sent). Each post the test saw succeed is deleted at the end, even when a later step fails. A send
that raises (a timeout, say) may still have posted: its error names the run's tag so the
leftover can be found and removed by hand. The profile is the default one, or
``BLUMKIN_CONFIG_DIR``'s.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from live_sandbox import require_sandbox, require_sandbox_ids

from blumkin.config import load_config
from blumkin.skills.channel import (
    channel_delete,
    channel_draft,
    channel_edit,
    channel_edit_draft,
    channel_send,
)

pytestmark = pytest.mark.live


def test_post_reply_edit_and_delete_in_the_sandbox_channel() -> None:
    team_id, channel_id = require_sandbox_ids()
    cfg = load_config()
    tag = uuid.uuid4().hex[:8]
    posted: list[tuple[str, str, str | None]] = []  # (message id, current text, reply_to)

    async def post(text: str, reply_to: str | None = None) -> str:
        draft = await channel_draft(
            team=team_id, channel=channel_id, text=text, reply_to=reply_to, config=cfg
        )
        require_sandbox(draft, (team_id, channel_id))
        try:
            sent = await channel_send(draft_id=draft["draft"]["id"], config=cfg)
        except Exception as err:
            raise AssertionError(
                f"the send failed ({err!r}); a post whose text starts with "
                f"'blumkin live test {tag}' may be in the sandbox channel: delete it by hand"
            ) from err
        message_id = str(sent["message"]["id"])
        posted.append((message_id, text, reply_to))
        return message_id

    async def run() -> None:
        root = await post(f"blumkin live test {tag}: post")
        reply = await post(f"blumkin live test {tag}: reply", reply_to=root)
        edited = f"blumkin live test {tag}: edited"
        edit_draft = await channel_edit_draft(
            team=team_id, channel=channel_id, message_id=root, text=edited, config=cfg
        )
        require_sandbox(edit_draft, (team_id, channel_id))
        await channel_edit(draft_id=edit_draft["draft"]["id"], config=cfg)
        posted[0] = (root, edited, None)
        assert reply != root

    async def clean_up() -> list[str]:
        failures: list[str] = []
        for message_id, text, reply_to in reversed(posted):  # replies before their post
            try:
                await channel_delete(
                    team=team_id,
                    channel=channel_id,
                    message_id=message_id,
                    expected_text=text,
                    reply_to=reply_to,
                    config=cfg,
                )
            except Exception as err:  # keep going: delete as many as possible
                failures.append(f"{message_id}: {err}")
        return failures

    async def main() -> Any:
        try:
            await run()
        finally:
            failures = await clean_up()
            assert not failures, f"left test posts in the sandbox channel: {failures}"

    asyncio.run(main())
