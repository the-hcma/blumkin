"""Unit tests for ``require_threaded_replies`` on ``mail draft`` / ``mail update-draft`` (#866)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from msgraph.generated.models.body_type import BodyType

from blumkin.config import MailSignatureConfig, MessagePolicyConfig
from blumkin.skills.mail import format_draft_human, mail_draft, mail_update_draft
from blumkin.threaded_replies import (
    LOOKUP_TOP,
    check_new_draft_subject,
    check_subject_change,
    find_replied_to,
    normalized_subject,
    subject_kind,
)


def _cfg(*, rule: bool = True) -> Any:
    return SimpleNamespace(
        default_tz="UTC",
        client_id="x",
        mail_signature=MailSignatureConfig(),
        message_policy=MessagePolicyConfig(require_threaded_replies=rule),
    )


def _client(monkeypatch: pytest.MonkeyPatch, *, existing_subject: str | None = None) -> MagicMock:
    client = MagicMock()
    client.me.messages.post = AsyncMock(return_value=SimpleNamespace(id="draft-1", subject="s"))
    item = client.me.messages.by_message_id.return_value
    item.attachments.get = AsyncMock(return_value=SimpleNamespace(value=[]))
    patched = SimpleNamespace(
        id="draft-1",
        subject="s",
        body=SimpleNamespace(content_type=BodyType.Text, content="old"),
        bcc_recipients=[],
        cc_recipients=[],
        to_recipients=[],
    )
    item.patch = AsyncMock(return_value=patched)
    item.get = AsyncMock(
        return_value=SimpleNamespace(
            id="draft-1",
            is_draft=True,
            subject=existing_subject,
            body=SimpleNamespace(content_type=BodyType.Text, content="old"),
            bcc_recipients=[],
            cc_recipients=[],
            to_recipients=[],
        )
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    return client


def _mailbox(monkeypatch: pytest.MonkeyPatch, items: list[dict[str, Any]]) -> AsyncMock:
    search = AsyncMock(return_value={"items": items})
    monkeypatch.setattr("blumkin.skills.mail.mail_search", search)
    return search


@pytest.mark.parametrize(
    ("subject", "kind"),
    [
        ("RE: Plan", "reply"),
        ("Re: Plan", "reply"),
        ("  re :Plan", "reply"),
        ("RE: RE: Plan", "reply"),
        ("FW: Plan", "forward"),
        ("Fwd: Plan", "forward"),
        ("fwd:Plan", "forward"),
        ("Plan", None),
        ("Research: Plan", None),
        ("Free: Plan", None),
    ],
)
def test_subject_kind(subject: str, kind: str | None) -> None:
    assert subject_kind(subject) == kind


def test_normalized_subject_drops_markers_case_and_spacing() -> None:
    assert normalized_subject("RE:  Fwd: The   Plan ") == "the plan"


@pytest.mark.parametrize("subject", ["RE: Plan", "Re: Plan", "FW: Plan", "Fwd: Plan"])
def test_a_marked_subject_is_refused_and_names_the_fix(
    subject: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch)
    with pytest.raises(ValueError, match=r"mail reply.*mail forward.*--new-thread"):
        asyncio.run(mail_draft(to="a@b.com", subject=subject, body="x", config=_cfg()))
    client.me.messages.post.assert_not_called()


def test_new_thread_lets_a_marked_subject_through_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch)
    payload = asyncio.run(
        mail_draft(to="a@b.com", subject="RE: Plan", body="x", new_thread=True, config=_cfg())
    )
    assert payload["draft"]["new_thread"] is True
    assert "new thread: yes" in "\n".join(format_draft_human(payload))


def test_the_rule_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    search = _mailbox(monkeypatch, [])
    payload = asyncio.run(
        mail_draft(to="a@b.com", subject="RE: Plan", body="x", config=_cfg(rule=False))
    )
    assert "new_thread" not in payload["draft"]
    search.assert_not_called()


def test_a_plain_subject_with_no_match_is_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    search = _mailbox(monkeypatch, [])
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert "thread_check" not in payload["draft"] and "new_thread" not in payload["draft"]
    search.assert_awaited_once_with(query="plan", top=LOOKUP_TOP, config=ANY)


def test_a_matching_message_to_the_same_person_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [{"id": "AAMk-1", "subject": "Plan", "from_email": "A@B.com", "to_email": "me@x.com"}],
    )
    with pytest.raises(ValueError, match=r"looks like a reply.*mail reply --id AAMk-1"):
        asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    client.me.messages.post.assert_not_called()


def test_same_subject_but_another_person_is_not_a_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [{"id": "m", "subject": "Plan", "from_email": "z@z.com", "to_email": "y@y.com"}],
    )
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert payload["draft"]["id"] == "draft-1"


def test_same_person_but_another_subject_is_not_a_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [{"id": "m", "subject": "Lunch", "from_email": "a@b.com", "to_email": "me@x.com"}],
    )
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert payload["draft"]["id"] == "draft-1"


def test_new_thread_skips_the_mailbox_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    search = _mailbox(
        monkeypatch,
        [{"id": "m", "subject": "Plan", "from_email": "a@b.com", "to_email": "me@x.com"}],
    )
    payload = asyncio.run(
        mail_draft(to="a@b.com", subject="Plan", body="x", new_thread=True, config=_cfg())
    )
    assert payload["draft"]["new_thread"] is True
    search.assert_not_called()


def test_a_failed_lookup_fails_open_with_a_visible_note(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    monkeypatch.setattr(
        "blumkin.skills.mail.mail_search", AsyncMock(side_effect=RuntimeError("graph down"))
    )
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert payload["draft"]["id"] == "draft-1"
    assert "mailbox lookup failed" in payload["draft"]["thread_check"]
    assert "note: thread check skipped" in "\n".join(format_draft_human(payload))


def test_the_lookup_reads_cc_recipients_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [{"id": "m", "subject": "Plan", "from_email": "cc@b.com", "to_email": "me@x.com"}],
    )
    with pytest.raises(ValueError, match="looks like a reply"):
        asyncio.run(
            mail_draft(to="a@b.com", cc="cc@b.com", subject="Plan", body="x", config=_cfg())
        )


def test_find_replied_to_ignores_a_blank_query_and_no_recipients() -> None:
    search = AsyncMock(return_value={"items": []})
    assert asyncio.run(find_replied_to("RE:", ["a@b.com"], search=search)) == (None, None)
    assert asyncio.run(find_replied_to("Plan", [], search=search)) == (None, None)
    search.assert_not_called()


def test_check_new_draft_subject_reports_the_kind_when_allowed() -> None:
    cfg = _cfg()
    assert check_new_draft_subject("FW: x", config=cfg, new_thread=True) == "forward"
    assert check_new_draft_subject("x", config=cfg) is None


@pytest.mark.parametrize("new", ["Re: Plan", "RE: plan", "Fwd: Re: Plan"])
def test_a_threaded_draft_keeps_its_subject(new: str) -> None:
    check_subject_change("Re: Plan", new, config=_cfg())


@pytest.mark.parametrize("new", ["Plan", "Re: Plan B", "Lunch"])
def test_a_subject_change_that_breaks_the_thread_is_refused(new: str) -> None:
    with pytest.raises(ValueError, match="break the thread"):
        check_subject_change("Re: Plan", new, config=_cfg())


def test_new_thread_allows_breaking_the_thread() -> None:
    check_subject_change("Re: Plan", "Lunch", config=_cfg(), new_thread=True)


def test_a_fresh_draft_cannot_pose_as_a_reply_through_update_draft() -> None:
    with pytest.raises(ValueError, match="mail reply"):
        check_subject_change("Plan", "RE: Plan", config=_cfg())
    check_subject_change("Plan", "Plan B", config=_cfg())
    check_subject_change(None, "Plan B", config=_cfg())


def test_update_draft_refuses_to_break_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, existing_subject="Re: Plan")
    with pytest.raises(ValueError, match="break the thread"):
        asyncio.run(mail_update_draft(draft_id="draft-1", subject="Lunch", config=_cfg()))
    client.me.messages.by_message_id.return_value.patch.assert_not_called()


def test_update_draft_allows_the_break_with_new_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, existing_subject="Re: Plan")
    asyncio.run(
        mail_update_draft(draft_id="draft-1", subject="Lunch", new_thread=True, config=_cfg())
    )
    client.me.messages.by_message_id.return_value.patch.assert_awaited()


def test_update_draft_without_a_subject_change_is_unaffected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, existing_subject="Re: Plan")
    asyncio.run(mail_update_draft(draft_id="draft-1", body="new text", config=_cfg()))
    client.me.messages.by_message_id.return_value.patch.assert_awaited()


def test_the_rule_loads_from_config_and_defaults_on(tmp_path: Any, monkeypatch: Any) -> None:
    from blumkin.config import load_config

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    assert load_config().message_policy.require_threaded_replies is True
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "abc"\n'
        "[profiles.default.message_policy]\nrequire_threaded_replies = false\n"
    )
    assert load_config().message_policy.require_threaded_replies is False
