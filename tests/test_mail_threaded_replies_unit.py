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
from blumkin.skills.mail import thread_candidates as microsoft_thread_candidates
from blumkin.threaded_replies import (
    LOOKUP_FETCH,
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
    search = AsyncMock(return_value=items)
    monkeypatch.setattr("blumkin.skills.mail.thread_candidates", search)
    return search


def _msg(subject: str, *people: str, id: str = "m") -> dict[str, Any]:
    return {"id": id, "subject": subject, "participants": list(people)}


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
    search.assert_awaited_once_with(query="plan", config=ANY)


def test_a_matching_message_to_the_same_person_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [_msg("Plan", "A@B.com", "me@x.com", id="AAMk-1")],
    )
    with pytest.raises(ValueError, match=r"looks like a reply.*mail reply --id AAMk-1"):
        asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    client.me.messages.post.assert_not_called()


def test_same_subject_but_another_person_is_not_a_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [_msg("Plan", "z@z.com", "y@y.com")],
    )
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert payload["draft"]["id"] == "draft-1"


def test_same_person_but_another_subject_is_not_a_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [_msg("Lunch", "a@b.com", "me@x.com")],
    )
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert payload["draft"]["id"] == "draft-1"


def test_new_thread_skips_the_mailbox_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    search = _mailbox(
        monkeypatch,
        [_msg("Plan", "a@b.com", "me@x.com")],
    )
    payload = asyncio.run(
        mail_draft(to="a@b.com", subject="Plan", body="x", new_thread=True, config=_cfg())
    )
    assert payload["draft"]["new_thread"] is True
    search.assert_not_called()


def test_a_failed_lookup_fails_open_with_a_visible_note(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    monkeypatch.setattr(
        "blumkin.skills.mail.thread_candidates", AsyncMock(side_effect=RuntimeError("graph down"))
    )
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert payload["draft"]["id"] == "draft-1"
    assert "mailbox lookup failed" in payload["draft"]["thread_check"]
    assert "note: thread check skipped" in "\n".join(format_draft_human(payload))


def test_the_lookup_reads_cc_recipients_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(
        monkeypatch,
        [_msg("Plan", "cc@b.com", "me@x.com")],
    )
    with pytest.raises(ValueError, match="looks like a reply"):
        asyncio.run(
            mail_draft(to="a@b.com", cc="cc@b.com", subject="Plan", body="x", config=_cfg())
        )


def test_find_replied_to_ignores_a_blank_query_and_no_recipients() -> None:
    search = AsyncMock(return_value=[])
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


def test_a_later_recipient_or_cc_of_the_old_message_still_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch)
    _mailbox(monkeypatch, [_msg("Plan", "me@x.com", "first@b.com", "second@b.com")])
    with pytest.raises(ValueError, match="looks like a reply"):
        asyncio.run(mail_draft(to="second@b.com", subject="Plan", body="x", config=_cfg()))


def test_a_bcc_recipient_counts_for_the_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _client(monkeypatch)
    _mailbox(monkeypatch, [_msg("Plan", "me@x.com", "hidden@b.com")])
    with pytest.raises(ValueError, match="looks like a reply"):
        asyncio.run(
            mail_draft(to="a@b.com", bcc="hidden@b.com", subject="Plan", body="x", config=_cfg())
        )


@pytest.mark.parametrize(
    ("subject", "query"),
    [
        ("Plan - draft", "plan draft"),
        ("Q4: budget", "q4 budget"),
        ("RE: Re: -urgent (v2)", "urgent v2"),
        ("Café menu", "café menu"),
    ],
)
def test_the_lookup_query_never_carries_search_syntax(subject: str, query: str) -> None:
    search = AsyncMock(return_value=[])
    asyncio.run(find_replied_to(subject, ["a@b.com"], search=search))
    search.assert_awaited_once_with(query)


def test_a_subject_made_only_of_punctuation_skips_the_lookup() -> None:
    search = AsyncMock(return_value=[])
    assert asyncio.run(find_replied_to("-- !!", ["a@b.com"], search=search)) == (None, None)
    search.assert_not_called()


def _graph_message(
    id: str,
    subject: str,
    folder: str,
    *,
    sender: str,
    to: list[str],
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    draft: bool = False,
) -> SimpleNamespace:
    def entry(address: str) -> SimpleNamespace:
        return SimpleNamespace(email_address=SimpleNamespace(address=address))

    return SimpleNamespace(
        id=id,
        subject=subject,
        is_draft=draft,
        parent_folder_id=folder,
        from_=entry(sender),
        to_recipients=[entry(a) for a in to],
        cc_recipients=[entry(a) for a in cc or []],
        bcc_recipients=[entry(a) for a in bcc or []],
    )


def test_microsoft_candidates_skip_drafts_and_deleted_items_and_list_every_participant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = SimpleNamespace(
        value=[
            _graph_message(
                "1",
                "Plan",
                "inbox",
                sender="a@b.com",
                to=["me@x.com", "b@b.com"],
                cc=["c@b.com"],
                bcc=["hidden@b.com"],
            ),
            _graph_message("2", "Plan", "gone", sender="a@b.com", to=["me@x.com"]),
            _graph_message("3", "Plan", "inbox", sender="me@x.com", to=["a@b.com"], draft=True),
            _graph_message("4", "Plan", "drafts", sender="me@x.com", to=["a@b.com"]),
            _graph_message("5", "Plan", "junk", sender="a@b.com", to=["me@x.com"]),
        ]
    )
    client = MagicMock()
    client.me.messages.get = AsyncMock(return_value=page)
    client.me.get = AsyncMock(
        return_value=SimpleNamespace(mail="Me@X.com", user_principal_name="me@x.onmicrosoft.com")
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    ids = {"deleteditems": "gone", "drafts": "drafts", "junkemail": "junk"}
    client.me.mail_folders.by_mail_folder_id.side_effect = lambda name: SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(id=ids[name]))
    )
    found = asyncio.run(microsoft_thread_candidates(query="plan", config=_cfg()))
    assert found == [
        {
            "id": "1",
            "subject": "Plan",
            "participants": ["a@b.com", "b@b.com", "c@b.com", "hidden@b.com"],
        }
    ]
    call = client.me.messages.get.await_args
    assert call is not None
    params = call.args[0].query_parameters
    assert params.search == '"subject:(plan)"' and params.top == LOOKUP_FETCH


def test_microsoft_candidates_survive_an_empty_page(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.me.messages.get = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    assert asyncio.run(microsoft_thread_candidates(query="plan", config=_cfg())) == []


def test_a_failed_folder_lookup_reaches_the_fail_open_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = SimpleNamespace(
        value=[_graph_message("1", "Plan", "inbox", sender="a@b.com", to=["me@x.com"])]
    )
    client = MagicMock()
    client.me.messages.get = AsyncMock(return_value=page)
    client.me.mail_folders.by_mail_folder_id.side_effect = lambda _name: SimpleNamespace(
        get=AsyncMock(side_effect=RuntimeError("folders down"))
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    monkeypatch.setattr("blumkin.skills.mail.thread_candidates", microsoft_thread_candidates)
    _client_for_draft = _client(monkeypatch)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    client.me.messages.post = _client_for_draft.me.messages.post
    client.me.messages.by_message_id = _client_for_draft.me.messages.by_message_id
    payload = asyncio.run(mail_draft(to="a@b.com", subject="Plan", body="x", config=_cfg()))
    assert "mailbox lookup failed" in payload["draft"]["thread_check"]


def test_copying_yourself_never_matches_unrelated_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Microsoft candidates drop the author, so a self-Cc cannot match any same-subject mail."""
    page = SimpleNamespace(
        value=[_graph_message("1", "Plan", "inbox", sender="news@list.com", to=["me@x.com"])]
    )
    client = MagicMock()
    client.me.messages.get = AsyncMock(return_value=page)
    client.me.get = AsyncMock(
        return_value=SimpleNamespace(mail="me@x.com", user_principal_name=None)
    )
    client.me.mail_folders.by_mail_folder_id.side_effect = lambda _name: SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(id="other"))
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    candidates = asyncio.run(microsoft_thread_candidates(query="plan", config=_cfg()))
    match, _note = asyncio.run(
        find_replied_to(
            "Plan", ["me@x.com", "other@y.com"], search=AsyncMock(return_value=candidates)
        )
    )
    assert match is None


def test_microsoft_candidates_keep_the_first_eligible_ones_past_excluded_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Junk and drafts fill the front of the page; an eligible match behind them still counts."""
    junk = [
        _graph_message(str(n), "Plan", "junk", sender="a@b.com", to=["me@x.com"])
        for n in range(LOOKUP_TOP + 2)
    ]
    eligible = [
        _graph_message(f"ok{n}", "Plan", "inbox", sender="a@b.com", to=["me@x.com"])
        for n in range(LOOKUP_TOP + 3)
    ]
    client = MagicMock()
    client.me.messages.get = AsyncMock(return_value=SimpleNamespace(value=junk + eligible))
    client.me.get = AsyncMock(
        return_value=SimpleNamespace(mail="me@x.com", user_principal_name=None)
    )
    ids = {"deleteditems": "gone", "drafts": "drafts", "junkemail": "junk"}
    client.me.mail_folders.by_mail_folder_id.side_effect = lambda name: SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(id=ids[name]))
    )
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    found = asyncio.run(microsoft_thread_candidates(query="plan", config=_cfg()))
    assert [c["id"] for c in found] == [f"ok{n}" for n in range(LOOKUP_TOP)]


def test_a_recipient_typed_with_a_display_name_still_matches() -> None:
    old = [_msg("Plan", "ada@example.com", "me@x.com")]
    match, _ = asyncio.run(
        find_replied_to(
            "Plan", ["Ada Lovelace <ada@example.com>"], search=AsyncMock(return_value=old)
        )
    )
    assert match is not None


def test_a_reply_without_an_english_marker_is_still_threaded() -> None:
    cfg = _cfg()
    with pytest.raises(ValueError, match="break the thread"):
        check_subject_change("Antwort: Plan", "New", config=cfg, has_reply_headers=True)
    with pytest.raises(ValueError, match="break the thread"):
        check_subject_change("Plan", "New", config=cfg, has_reply_headers=True)
    check_subject_change("Plan", "plan", config=cfg, has_reply_headers=True)
    check_subject_change("Plan", "New", config=cfg, has_reply_headers=True, new_thread=True)
    check_subject_change("Plan", "New", config=cfg, has_reply_headers=False)


def test_update_draft_treats_reply_headers_as_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    from blumkin.skills.mail import _has_reply_headers

    client = _client(monkeypatch)
    client.me.messages.by_message_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(
            internet_message_headers=[SimpleNamespace(name="In-Reply-To", value="<a@b>")]
        )
    )
    assert asyncio.run(_has_reply_headers(client, "draft-1")) is True
    client.me.messages.by_message_id.return_value.get = AsyncMock(
        return_value=SimpleNamespace(internet_message_headers=[])
    )
    assert asyncio.run(_has_reply_headers(client, "draft-1")) is False
    client.me.messages.by_message_id.return_value.get = AsyncMock(side_effect=RuntimeError("x"))
    assert asyncio.run(_has_reply_headers(client, "draft-1")) is False


def test_microsoft_update_draft_passes_the_reply_headers_to_the_thread_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply with no English marker (``Antwort:``/none) still cannot change its subject."""
    client = _client(monkeypatch, existing_subject="Plan")
    item = client.me.messages.by_message_id.return_value
    full = item.get.return_value
    headers = SimpleNamespace(
        internet_message_headers=[SimpleNamespace(name="References", value="<a@b>")]
    )

    async def get(request_config: Any = None) -> Any:
        return headers if request_config is not None else full

    item.get = AsyncMock(side_effect=get)
    with pytest.raises(ValueError, match="break the thread"):
        asyncio.run(mail_update_draft(draft_id="draft-1", subject="Lunch", config=_cfg()))
    item.patch.assert_not_called()
    # Same text with those headers is fine, and without them a plain draft may be renamed.
    asyncio.run(mail_update_draft(draft_id="draft-1", subject="plan", config=_cfg()))
    headers.internet_message_headers = []
    asyncio.run(mail_update_draft(draft_id="draft-1", subject="Lunch", config=_cfg()))
