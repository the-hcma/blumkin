"""Hermetic unit tests for Google Gmail writes (draft / update / delete / send / reply / fwd)."""

from __future__ import annotations

import asyncio
import base64
import json
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as _email_policy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from click.testing import CliRunner
from googleapiclient.errors import HttpError

from blumkin.cli import main
from blumkin.config import BlumkinConfig, MailSignatureConfig, PreferencesConfig
from blumkin.exit_codes import EXIT_MISSING_SCOPE, EXIT_NOT_FOUND
from blumkin.providers.google.mail import thread_candidates as _real_google_thread_candidates
from blumkin.providers.google_auth import GOOGLE_SCOPES
from blumkin.providers.google_provider import GoogleWorkspaceProvider
from blumkin.providers.kind import ProviderKind
from blumkin.skills.mail import MailDraftNotFoundError, MailMessageNotFoundError

_W = '<div style="font-family:Calibri;font-size:11pt">'


_MAIL_WRITES = "blumkin.providers.google.mail_writes"


def test_google_scopes_include_gmail_compose() -> None:
    assert "https://www.googleapis.com/auth/gmail.compose" in GOOGLE_SCOPES


def test_mail_draft_builds_rfc822_and_skill_payload(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to=["a@example.com", "b@example.com"],
                cc="c@example.com",
                subject="Renewal",
                body="Please review - thanks.",
                body_type="text",
            )
        )
    assert payload["draft"] == {
        "attachments": [],
        "bcc": None,
        "body_type": "text",
        "cc": "c@example.com",
        "id": "draft-1",
        "subject": "Renewal",
        "to": "a@example.com, b@example.com",
    }
    sent = _sent_message(service, "create")
    assert sent["Subject"] == "Renewal"
    assert sent["To"] == "a@example.com, b@example.com"
    assert sent["Cc"] == "c@example.com"
    assert _content(sent, "plain").strip() == "Please review - thanks."


def test_mail_draft_unescapes_html_entities_in_subject(tmp_path: Path) -> None:
    # Same rationale as the Microsoft path: subject is a plain header, never
    # rendered as HTML, so a caller's habitual HTML-escaping of it must be undone.
    service = _service(create_result={"id": "draft-1"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="Q3 &amp; Q4 Plans",
                body="hi",
                body_type="text",
            )
        )
    assert payload["draft"]["subject"] == "Q3 & Q4 Plans"
    sent = _sent_message(service, "create")
    assert sent["Subject"] == "Q3 & Q4 Plans"


def test_mail_draft_rejects_disallowed_subject_before_provider_call(tmp_path: Path) -> None:
    service = _service()
    with _patched(service), pytest.raises(ValueError, match="mail subject.*disallowed dash"):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="Q3 &#8212; Plans",
                body="hi",
            )
        )
    service.users.return_value.drafts.return_value.create.assert_not_called()


def test_mail_draft_html_adds_alternative(tmp_path: Path) -> None:
    service = _service(create_result={"id": "d"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="Hi",
                body="<p>Hello there</p>",
                body_type="html",
            )
        )
    assert payload["draft"]["body_type"] == "html"
    sent = _sent_message(service, "create")
    assert _content(sent, "html").strip() == (_W + "<p>Hello there</p></div>")
    assert "Hello there" in _content(sent, "plain")


def test_mail_draft_text_adds_reflowed_html_alternative(tmp_path: Path) -> None:
    # Issue #304: a hand-wrapped body_type=text send went out text/plain only,
    # so any HTML-capable client displayed the hard wrap as mid-sentence breaks.
    service = _service(create_result={"id": "d"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="Notes",
                body="Wanted to flag\nwhat is still open.\n\nSecond para.",
                body_type="text",
            )
        )
    assert payload["draft"]["body_type"] == "text"
    sent = _sent_message(service, "create")
    # The wire text/plain part is untouched - still hard-wrapped as authored (Gmail's
    # raw MIME normalizes \n to \r\n, same as every other text-mode send).
    plain = _content(sent, "plain").strip().replace("\r\n", "\n")
    assert plain == "Wanted to flag\nwhat is still open.\n\nSecond para."
    # The html alternative reflows the wrapped paragraph into flowing prose.
    assert (
        _content(sent, "html").strip()
        == _W + "<p>Wanted to flag what is still open.</p><p>Second para.</p></div>"
    )


def test_mail_draft_text_html_alternative_does_not_interpret_markdown(tmp_path: Path) -> None:
    # --body-type text is "send exactly what I typed" - the html alternative must
    # not run authored text through the markdown renderer.
    service = _service(create_result={"id": "d"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="S", body="**not bold**", body_type="text"
            )
        )
    sent = _sent_message(service, "create")
    html = _content(sent, "html")
    assert "**not bold**" in html
    assert "<strong>" not in html


def test_mail_draft_text_no_body_adds_no_html_alternative(tmp_path: Path) -> None:
    # No signature configured and an empty (default) body: nothing to render, so
    # _build_message must not add a spurious empty html alternative.
    service = _service(create_result={"id": "d"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="S", body="", body_type="text"
            )
        )
    sent = _sent_message(service, "create")
    assert not sent.is_multipart()


def test_mail_draft_text_html_alternative_keeps_signature_lines_separate(tmp_path: Path) -> None:
    # The text-mode signature is "Name\nTitle" (no blank line between them) - naively
    # reflowing the whole body+signature blob as one paragraph-joined blob would
    # squash it into "Name Title" on one run-on line.
    service = _service(create_result={"id": "d"})
    signature = MailSignatureConfig(enabled=True, name="Ada", title="Engineer")
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path, signature=signature)).mail_draft(
                to="a@example.com", subject="S", body="Hello there", body_type="text"
            )
        )
    sent = _sent_message(service, "create")
    plain = _content(sent, "plain").strip().replace("\r\n", "\n")
    assert plain == "Hello there\n\nAda\nEngineer"
    html = _content(sent, "html")
    assert "<p>Hello there</p>" in html
    assert "Ada" in html
    assert "Engineer" in html
    assert "Ada Engineer" not in html


def test_mail_reply_text_html_alternative_blockquotes_the_original(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Q", sender="Ada <ada@example.com>", body="line a\nline b"
        ),
        create_result={"id": "draft-1"},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1", body="my reply\nstill one para", body_type="text"
            )
        )
    sent = _sent_message(service, "create")
    # Plain part keeps blumkin's own "> "-per-line quoting, untouched.
    plain = _content(sent, "plain").replace("\r\n", "\n")
    assert "my reply\nstill one para" in plain
    assert "> line a\n> line b" in plain
    # The html alternative reflows the new comment and blockquotes the original,
    # matching the shape _quote_for_reply already produces for --body-type html -
    # not a paragraph-joined run-on of the comment and every quoted line.
    html = _content(sent, "html")
    assert _W + "<p>my reply still one para</p></div>" in html  # the effective font
    assert "<blockquote>" in html
    assert "line a<br>line b" in html


def test_mail_forward_text_html_alternative_blockquotes_the_original(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Doc", sender="Ada <ada@example.com>", body="orig one\norig two"
        ),
        create_result={"id": "d", "message": {"threadId": "t"}},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(
                message_id="m-1", to="dana@example.com", body="fyi\nsee below", body_type="text"
            )
        )
    sent = _sent_message(service, "create")
    assert "fyi\nsee below" in _content(sent, "plain").replace("\r\n", "\n")
    html = _content(sent, "html")
    assert _W + "<p>fyi see below</p></div>" in html  # the effective font
    assert "<blockquote>" in html
    assert "orig one<br>orig two" in html


def test_mail_update_draft_subject_only_reports_text_after_prior_text_draft(
    tmp_path: Path,
) -> None:
    # Regression: a text draft's auto html alternative must not make a later
    # subject-only update mistake the stored draft for an html body - both are,
    # structurally, a multipart/alternative with a plain part and an html part.
    create_service = _service(create_result={"id": "d-t"})
    with _patched(create_service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="S", body="hello there", body_type="text"
            )
        )
    created = _sent_message(create_service, "create")
    stored_raw = base64.urlsafe_b64encode(created.as_bytes()).decode()
    update_service = _service(
        get_result={"id": "d-t", "message": {"raw": stored_raw}},
        update_result={"id": "d-t"},
    )
    with _patched(update_service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d-t", subject="S2")
        )
    assert payload["draft"]["body_type"] == "text"


def test_mail_update_draft_rejects_disallowed_subject_before_provider_call(
    tmp_path: Path,
) -> None:
    service = _service()
    with _patched(service), pytest.raises(ValueError, match="mail subject.*disallowed dash"):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="draft-1", subject="Q3 &ndash; Plans"
            )
        )
    service.users.return_value.drafts.return_value.get.assert_not_called()


def test_mail_update_draft_text_body_replace_adds_html_alternative(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="S", to="a@example.com", body="old body"),
        update_result={"id": "d"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d", body="new one\nstill one para\n\nnew two", body_type="text"
            )
        )
    assert payload["draft"]["body_type"] == "text"
    sent = _sent_message(service, "update")
    plain = _content(sent, "plain").strip().replace("\r\n", "\n")
    assert plain == "new one\nstill one para\n\nnew two"
    assert (
        _content(sent, "html").strip() == _W + "<p>new one still one para</p><p>new two</p></div>"
    )


def test_mail_update_draft_keep_quoted_forces_html_and_drops_text_alternative_tag(
    tmp_path: Path,
) -> None:
    # Regression: this is the one branch that discards new_html_alternative - a
    # text body joined to an extracted html quoted tail is coerced to html, so
    # body_type_out must report "html" and the (now real) html part must not
    # carry the auto-generated text-alternative tag.
    service = _service(
        get_result=_raw_draft(
            subject="S",
            to="a@example.com",
            body="old lead<blockquote>quoted original</blockquote>",
            body_type="html",
        ),
        update_result={"id": "d"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d", body="fresh text", body_type="text", keep_quoted=True
            )
        )
    assert payload["draft"]["body_type"] == "html"
    sent = _sent_message(service, "update")
    html_part = sent.get_body(preferencelist=("html",))
    assert html_part is not None
    assert _W + "fresh text</div>" in html_part.get_content()  # the effective font
    assert "quoted original" in html_part.get_content()
    assert html_part.get("X-Blumkin-Text-Alternative") is None


def test_mail_draft_defaults_to_markdown_rendered_as_html(tmp_path: Path) -> None:
    # No --body-type: the Gmail path must render markdown to HTML on the wire and
    # report body_type "html", and the text/plain alternative must not collapse
    # the list into "cliffwindow".
    service = _service(create_result={"id": "d"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="Asks", body="Two things:\n\n1. cliff\n2. window"
            )
        )
    assert payload["draft"]["body_type"] == "html"
    sent = _sent_message(service, "create")
    assert _content(sent, "html").strip() == (
        _W + "<p>Two things:</p><ol><li>cliff</li><li>window</li></ol></div>"
    )
    plain = _content(sent, "plain").replace("\r\n", "\n")
    assert "cliff\nwindow" in plain
    assert "cliffwindow" not in plain


def test_mail_reply_empty_body_appends_html_signature(tmp_path: Path) -> None:
    # Empty-body reply on the markdown default: the signature renders as HTML to
    # match the HTML quoted original (the Gmail counterpart of the Graph case).
    service = _service(
        message_result=_full_message(subject="Q", sender="Ada <ada@example.com>"),
        create_result={"id": "d"},
    )
    cfg = _cfg(tmp_path, signature=MailSignatureConfig(enabled=True, name="Ada Lovelace"))
    with _patched(service):
        asyncio.run(GoogleWorkspaceProvider(cfg).mail_reply(message_id="m-1"))
    html = _content(_sent_message(service, "create"), "html")
    assert "font-weight:bold" in html
    assert "Ada Lovelace" in html


def test_mail_reply_unescapes_html_entities_in_the_source_subject(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(subject="Q3 &amp; Q4", sender="Ada <ada@example.com>"),
        create_result={"id": "d"},
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(message_id="m-1"))
    assert payload["draft"]["subject"] == "Re: Q3 & Q4"
    sent = _sent_message(service, "create")
    assert sent["Subject"] == "Re: Q3 & Q4"


def test_mail_draft_attaches_file(tmp_path: Path) -> None:
    attachment = tmp_path / "note.txt"
    attachment.write_text("payload bytes")
    service = _service(create_result={"id": "d"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="With file",
                body="see attached",
                attach=[str(attachment)],
            )
        )
    assert payload["draft"]["attachments"] == [
        {"id": None, "name": "note.txt", "size": len(b"payload bytes")}
    ]
    names = [part.get_filename() for part in _sent_message(service, "create").iter_attachments()]
    assert names == ["note.txt"]


def test_mail_draft_appends_configured_signature(tmp_path: Path) -> None:
    service = _service(create_result={"id": "d"})
    cfg = _cfg(tmp_path, signature=MailSignatureConfig(enabled=True, name="Ada Lovelace"))
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(cfg).mail_draft(
                to="a@example.com", subject="S", body="Body line"
            )
        )
    body = _content(_sent_message(service, "create"), "plain")
    assert "Body line" in body
    assert "Ada Lovelace" in body


def test_mail_send_draft_calls_drafts_send(tmp_path: Path) -> None:
    service = _service(send_result={"id": "m", "threadId": "t-1", "labelIds": ["SENT"]})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_send_draft(draft_id=" draft-9 ")
        )
    # `sent` stays the draft id; the delivered message has its own id (#565).
    assert payload == {"conversation_id": "t-1", "message_id": "m", "sent": "draft-9"}
    service.users.return_value.drafts.return_value.send.assert_called_once_with(
        userId="me", body={"id": "draft-9"}
    )


def test_mail_send_draft_404_maps_to_not_found_via_cli(tmp_path: Path) -> None:
    service = MagicMock()
    service.users.return_value.drafts.return_value.send.return_value.execute.side_effect = (
        HttpError(httplib2.Response({"status": 404}), b'{"error":{"message":"not found"}}', uri="x")
    )
    provider = GoogleWorkspaceProvider(_cfg(tmp_path))
    with _patched(service), patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(
            main, ["mail", "send-draft", "--id", "missing", "--yes", "--json"]
        )
    assert result.exit_code == EXIT_NOT_FOUND
    assert json.loads(result.stderr)["error"] == "not_found"


def test_mail_delete_draft_ok(tmp_path: Path) -> None:
    service = _service(get_result=_raw_draft(subject="Draft"))
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_delete_draft(draft_id="d-1")
        )
    assert payload == {"deleted": "d-1"}
    service.users.return_value.drafts.return_value.delete.assert_called_once_with(
        userId="me", id="d-1"
    )


def test_mail_delete_draft_missing_raises_not_found(tmp_path: Path) -> None:
    service = MagicMock()
    service.users.return_value.drafts.return_value.get.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 404}), b"{}", uri="x"
    )
    service.users.return_value.drafts.return_value.list.return_value.execute.return_value = {}
    with _patched(service), pytest.raises(MailDraftNotFoundError):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_delete_draft(draft_id="gone"))


def test_mail_update_draft_replaces_subject_keeps_body_and_recipients(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="Old", to="keep@example.com", body="original body text"),
        update_result={"id": "d-2"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-2", subject="New subject"
            )
        )
    assert payload["draft"]["subject"] == "New subject"
    assert payload["draft"]["to"] == "keep@example.com"
    sent = _sent_message(service, "update")
    assert sent["Subject"] == "New subject"
    assert sent["To"] == "keep@example.com"
    assert "original body text" in _content(sent, "plain")


def test_mail_update_draft_unescapes_html_entities_in_subject(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="Old", to="keep@example.com", body="original body text"),
        update_result={"id": "d-2"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-2", subject="Q3 &amp; Q4 Plans"
            )
        )
    assert payload["draft"]["subject"] == "Q3 & Q4 Plans"
    sent = _sent_message(service, "update")
    assert sent["Subject"] == "Q3 & Q4 Plans"


def test_mail_update_draft_requires_at_least_one_field(tmp_path: Path) -> None:
    with _patched(_service()), pytest.raises(ValueError, match="provide at least one"):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d"))


def test_mail_update_draft_appends_attachment_to_existing(tmp_path: Path) -> None:
    existing = _raw_draft(
        subject="Doc", to="a@example.com", body="hi", attachments=[("first.txt", b"one")]
    )
    new_file = tmp_path / "second.txt"
    new_file.write_text("two")
    service = _service(get_result=existing, update_result={"id": "d-3"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-3", attach=[str(new_file)]
            )
        )
    # The response reports everything the draft carries, not only what this call added (#564).
    assert [a["name"] for a in payload["draft"]["attachments"]] == ["first.txt", "second.txt"]
    names = [p.get_filename() for p in _sent_message(service, "update").iter_attachments()]
    assert names == ["first.txt", "second.txt"]


def test_mail_update_draft_skips_reattaching_an_identical_file(tmp_path: Path) -> None:
    """Re-attaching the same file (same name + size) must reuse it, not duplicate it (#392)."""
    existing = _raw_draft(
        subject="Doc", to="a@example.com", body="hi", attachments=[("report.pdf", b"pdf-bytes")]
    )
    same_file = tmp_path / "report.pdf"
    same_file.write_bytes(b"pdf-bytes")
    service = _service(get_result=existing, update_result={"id": "d-3"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-3", body="edited", attach=[str(same_file)]
            )
        )
    assert [a["name"] for a in payload["draft"]["attachments"]] == ["report.pdf"]
    sent = _sent_message(service, "update")
    names = [p.get_filename() for p in sent.iter_attachments()]
    assert names == ["report.pdf"]


def test_mail_update_draft_dedups_repeated_attach_within_the_same_call(tmp_path: Path) -> None:
    """Passing the same file twice in one --attach call must attach it once (#392)."""
    existing = _raw_draft(subject="Doc", to="a@example.com", body="hi")
    dupe_file = tmp_path / "note.txt"
    dupe_file.write_text("same contents")
    service = _service(get_result=existing, update_result={"id": "d-4"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-4", attach=[str(dupe_file), str(dupe_file)]
            )
        )
    assert [a["name"] for a in payload["draft"]["attachments"]] == ["note.txt"]
    names = [p.get_filename() for p in _sent_message(service, "update").iter_attachments()]
    assert names == ["note.txt"]


def test_mail_update_draft_reattaches_when_same_name_but_different_size(
    tmp_path: Path,
) -> None:
    """A same-named file with different content must not be treated as a duplicate (#392)."""
    existing = _raw_draft(
        subject="Doc", to="a@example.com", body="hi", attachments=[("report.pdf", b"old")]
    )
    changed_file = tmp_path / "report.pdf"
    changed_file.write_bytes(b"new-and-longer-content")
    service = _service(get_result=existing, update_result={"id": "d-5"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-5", attach=[str(changed_file)]
            )
        )
    assert [(a["name"], a["size"]) for a in payload["draft"]["attachments"]] == [
        ("report.pdf", 3),
        ("report.pdf", 22),
    ]
    sent = _sent_message(service, "update")
    parts = [
        (p.get_filename(), p.get_payload(decode=True))
        for p in sent.iter_attachments()
        if p.get_filename() == "report.pdf"
    ]
    # Both the stale "old" bytes and the new content are attached under the same
    # name, proving the size mismatch prevented over-deduping.
    assert {payload_bytes for _, payload_bytes in parts} == {b"old", b"new-and-longer-content"}


def test_mail_update_draft_replaces_to_and_body(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="S", to="old@example.com", body="old body"),
        update_result={"id": "d-x"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-x", to=["new@example.com"], body="new body"
            )
        )
    assert payload["draft"]["to"] == "new@example.com"
    sent = _sent_message(service, "update")
    assert _addresses(sent, "To") == ["new@example.com"]
    assert "new body" in _content(sent, "plain")
    assert "old body" not in _content(sent, "plain")


def test_mail_update_draft_body_replace_keeps_regular_attachment(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(
            subject="S", to="a@example.com", body="old", attachments=[("keep.pdf", b"PDF")]
        ),
        update_result={"id": "d-b"},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-b", body="new body"
            )
        )
    sent = _sent_message(service, "update")
    assert "new body" in _content(sent, "plain")
    assert [p.get_filename() for p in sent.iter_attachments()] == ["keep.pdf"]


def test_mail_update_draft_body_replace_html_keeps_alternative(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="S", to="a@example.com", body="old", body_type="html"),
        update_result={"id": "d-h2"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-h2", body="<p>fresh</p>", body_type="html"
            )
        )
    assert payload["draft"]["body_type"] == "html"
    sent = _sent_message(service, "update")
    assert "<p>fresh</p>" in _content(sent, "html")
    assert "fresh" in _content(sent, "plain")


def test_mail_update_draft_replaces_cc_bcc_adding_when_absent(tmp_path: Path) -> None:
    # Draft has a Cc but no Bcc header — exercises both del-existing and add-absent.
    service = _service(
        get_result=_raw_draft(subject="S", to="a@example.com", cc="old@example.com", body="b"),
        update_result={"id": "d-cb"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-cb", cc=["new@example.com"], bcc=["hidden@example.com"]
            )
        )
    assert payload["draft"]["cc"] == "new@example.com"
    assert payload["draft"]["bcc"] == "hidden@example.com"
    sent = _sent_message(service, "update")
    assert _addresses(sent, "Cc") == ["new@example.com"]
    assert _addresses(sent, "Bcc") == ["hidden@example.com"]


def test_mail_update_draft_body_replace_html_draft_with_attachment(tmp_path: Path) -> None:
    outer = EmailMessage()
    outer["Subject"] = "Newsletter"
    outer["To"] = "a@example.com"
    outer.set_content("old plain")
    outer.add_alternative("<p>old html</p>", subtype="html")
    outer.add_attachment(b"PDFBYTES", maintype="application", subtype="pdf", filename="brief.pdf")
    stored = {"id": "d", "message": {"raw": base64.urlsafe_b64encode(outer.as_bytes()).decode()}}
    service = _service(get_result=stored, update_result={"id": "d-hx"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-hx", body="<p>new html</p>", body_type="html"
            )
        )
    sent = _sent_message(service, "update")
    assert "<p>new html</p>" in _content(sent, "html")
    assert "new html" in _content(sent, "plain")
    atts = list(sent.iter_attachments())
    assert [p.get_filename() for p in atts] == ["brief.pdf"]
    assert atts[0].get_payload(decode=True) == b"PDFBYTES"


def test_mail_update_draft_body_replace_rejects_inline_images(tmp_path: Path) -> None:
    inline = EmailMessage()
    inline["Subject"] = "Newsletter"
    inline["To"] = "a@example.com"
    inline.set_content("text")
    inline.add_related(b"PNGDATA", maintype="image", subtype="png", cid="<logo@x>")
    stored = {
        "id": "d",
        "message": {"raw": base64.urlsafe_b64encode(inline.as_bytes()).decode()},
    }
    service = _service(get_result=stored, update_result={"id": "d-i"})
    with _patched(service), pytest.raises(ValueError, match="inline images"):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d-i", body="new")
        )


def test_mail_update_draft_body_replace_keeps_rfc822_attachment(tmp_path: Path) -> None:
    forwarded = EmailMessage()
    forwarded["Subject"] = "Original"
    forwarded["From"] = "x@example.com"
    forwarded.set_content("inner")
    outer = EmailMessage()
    outer["Subject"] = "Draft"
    outer["To"] = "a@example.com"
    outer.set_content("old")
    outer.add_attachment(forwarded)
    stored = {"id": "d", "message": {"raw": base64.urlsafe_b64encode(outer.as_bytes()).decode()}}
    service = _service(get_result=stored, update_result={"id": "d-r8"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d-r8", body="new")
        )
    sent = _sent_message(service, "update")
    rfc822_parts = [p for p in sent.iter_attachments() if p.get_content_type() == "message/rfc822"]
    assert len(rfc822_parts) == 1
    payload = rfc822_parts[0].get_payload()
    assert isinstance(payload, list) and len(payload) == 1
    nested = payload[0]
    assert isinstance(nested, EmailMessage)
    assert nested["Subject"] == "Original"
    assert "inner" in nested.get_content()


def test_update_draft_reports_an_attached_email_as_an_attachment(tmp_path: Path) -> None:
    """A message/rfc822 part has no decodable payload; it must not vanish from the response."""
    forwarded = EmailMessage()
    forwarded["Subject"] = "Original"
    forwarded["From"] = "x@example.com"
    forwarded.set_content("inner")
    outer = EmailMessage()
    outer["Subject"] = "Draft"
    outer["To"] = "a@example.com"
    outer.set_content("old")
    outer.add_attachment(forwarded)
    stored = {"id": "d", "message": {"raw": base64.urlsafe_b64encode(outer.as_bytes()).decode()}}
    service = _service(get_result=stored, update_result={"id": "d-r9"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d-r9", body="new")
        )
    (reported,) = payload["draft"]["attachments"]
    assert reported["name"] == "Original.eml"
    assert reported["size"] > len("inner")


def test_mail_update_draft_body_replace_allowed_with_forwarded_inline_image(
    tmp_path: Path,
) -> None:
    # The forwarded message's own inline (cid) image must not trip the
    # inline-images guard: it's carried wholesale, not reflowed.
    forwarded = EmailMessage()
    forwarded["Subject"] = "Original"
    forwarded.set_content("inner")
    forwarded.add_related(b"PNGDATA", maintype="image", subtype="png", cid="<img@inner>")
    outer = EmailMessage()
    outer["Subject"] = "Draft"
    outer["To"] = "a@example.com"
    outer.set_content("old")
    outer.add_attachment(forwarded)
    stored = {"id": "d", "message": {"raw": base64.urlsafe_b64encode(outer.as_bytes()).decode()}}
    service = _service(get_result=stored, update_result={"id": "d-r9"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d-r9", body="new")
        )
    sent = _sent_message(service, "update")
    assert "new" in _content(sent, "plain")
    rfc822_parts = [p for p in sent.iter_attachments() if p.get_content_type() == "message/rfc822"]
    assert len(rfc822_parts) == 1
    payload = rfc822_parts[0].get_payload()
    assert isinstance(payload, list) and len(payload) == 1
    nested = payload[0]
    assert isinstance(nested, EmailMessage)
    assert "inner" in _content(nested, "plain")
    nested_cid_parts = [p for p in nested.walk() if p.get("Content-ID") == "<img@inner>"]
    assert len(nested_cid_parts) == 1
    assert nested_cid_parts[0].get_payload(decode=True) == b"PNGDATA"


def test_mail_update_draft_preserves_bcc_and_headers_on_subject_only_update(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(
            subject="Old",
            to="a@example.com",
            bcc="secret@example.com",
            body="body",
            extra_headers={"In-Reply-To": "<prev@mail>", "References": "<prev@mail>"},
        ),
        update_result={"id": "d-h"},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-h", subject="New", new_thread=True
            )
        )
    sent = _sent_message(service, "update")
    assert sent["Subject"] == "New"
    assert _addresses(sent, "Bcc") == ["secret@example.com"]
    assert sent["In-Reply-To"] == "<prev@mail>"
    assert sent["References"] == "<prev@mail>"


def test_mail_update_draft_keeps_html_body_on_subject_only_update(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(
            subject="Old", to="a@example.com", body="<p>rich body</p>", body_type="html"
        ),
        update_result={"id": "d-html"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-html", subject="New"
            )
        )
    assert payload["draft"]["body_type"] == "html"
    sent = _sent_message(service, "update")
    assert "<p>rich body</p>" in _content(sent, "html")


def test_mail_update_draft_preserves_quoted_display_name_with_comma(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="S", to='"Doe, Jane" <jane@example.com>', body="body"),
        update_result={"id": "d-c"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d-c", subject="New")
        )
    assert payload["draft"]["to"] == "jane@example.com"
    assert _addresses(_sent_message(service, "update"), "To") == ["jane@example.com"]


def test_mail_draft_403_maps_to_missing_scope_via_cli(tmp_path: Path) -> None:
    service = MagicMock()
    service.users.return_value.drafts.return_value.create.return_value.execute.side_effect = (
        HttpError(
            httplib2.Response({"status": 403}),
            b'{"error":{"message":"insufficient authentication scopes"}}',
            uri="x",
        )
    )
    provider = GoogleWorkspaceProvider(_cfg(tmp_path))
    with _patched(service), patch("blumkin.cli._workspace", return_value=provider):
        result = CliRunner().invoke(
            main,
            ["mail", "draft", "--to", "a@example.com", "--subject", "S", "--body", "B", "--json"],
        )
    assert result.exit_code == EXIT_MISSING_SCOPE
    assert json.loads(result.stderr)["error"] == "missing_scope"


def test_mail_reply_threads_with_original_and_sets_headers(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Renewal", sender="Ada <ada@example.com>", message_id="<orig@mail>"
        ),
        create_result={"id": "d-r", "threadId": "thread-1"},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1", body="On it.", body_type="text"
            )
        )
    draft = payload["draft"]
    assert draft["kind"] == "reply"
    assert draft["to"] == "ada@example.com"
    assert draft["subject"] == "Re: Renewal"
    assert draft["conversation_id"] == "thread-1"
    assert draft["attachments"] == []
    create_body = service.users.return_value.drafts.return_value.create.call_args.kwargs["body"]
    assert create_body["message"]["threadId"] == "thread-1"
    sent = _sent_message(service, "create")
    assert sent["In-Reply-To"] == "<orig@mail>"
    assert "<orig@mail>" in sent["References"]
    assert sent["Subject"] == "Re: Renewal"
    assert "On it." in _content(sent, "plain")
    assert "> original body" in _content(sent, "plain")


def test_mail_reply_all_ccs_others_excluding_self(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Sync",
            sender="Ada <ada@example.com>",
            to="me@example.com, Bob <bob@example.com>",
            cc="carol@example.com",
        ),
        profile_email="me@example.com",
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1", body="thanks", reply_all=True
            )
        )
    draft = payload["draft"]
    assert draft["kind"] == "reply-all"
    assert draft["to"] == "ada@example.com"
    assert set(draft["cc"].split(", ")) == {"bob@example.com", "carol@example.com"}


def test_mail_reply_missing_original_raises_not_found(tmp_path: Path) -> None:
    service = MagicMock()
    service.users.return_value.messages.return_value.get.return_value.execute.side_effect = (
        HttpError(httplib2.Response({"status": 404}), b"{}", uri="x")
    )
    with _patched(service), pytest.raises(MailMessageNotFoundError):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(message_id="gone"))


def test_mail_forward_prefixes_subject_and_carries_attachment(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Contract",
            sender="Ada <ada@example.com>",
            attachments=[("contract.pdf", "att-1")],
        ),
        attachment_result={"data": base64.urlsafe_b64encode(b"PDFDATA").decode()},
        # drafts.create returns threadId on the nested message, not the draft top level.
        create_result={"id": "d-f", "message": {"threadId": "thread-9"}},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(
                message_id="m-1", to="dana@example.com", body="fyi"
            )
        )
    draft = payload["draft"]
    assert draft["kind"] == "forward"
    assert draft["subject"] == "Fwd: Contract"
    assert draft["to"] == "dana@example.com"
    assert draft["conversation_id"] == "thread-9"
    assert [a["name"] for a in draft["attachments"]] == ["contract.pdf"]
    sent = _sent_message(service, "create")
    assert "In-Reply-To" not in sent
    names = [part.get_filename() for part in sent.iter_attachments()]
    assert names == ["contract.pdf"]
    assert "Forwarded message" in _content(sent, "plain")


def test_mail_forward_unescapes_html_entities_in_the_source_subject(tmp_path: Path) -> None:
    # Review follow-up on #252: the source subject came from a message we did not
    # compose - an entity already baked into it must not carry through the "Fwd:"
    # prefix and into the new draft, and the summary must report the same value.
    service = _service(
        message_result=_full_message(subject="Q3 &amp; Q4", sender="Ada <ada@example.com>"),
        create_result={"id": "d-f", "message": {"threadId": "thread-9"}},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(
                message_id="m-1", to="dana@example.com", body="fyi"
            )
        )
    assert payload["draft"]["subject"] == "Fwd: Q3 & Q4"
    sent = _sent_message(service, "create")
    assert sent["Subject"] == "Fwd: Q3 & Q4"


def test_mail_forward_strips_crlf_from_a_malicious_source_subject(tmp_path: Path) -> None:
    # Review follow-up on #252 (security): the source subject is from a message a
    # third party wrote. html.unescape resolves numeric character references too,
    # so &#13;/&#10; decode to a real CR/LF - stripped only at the ends, an interior
    # pair would reach the Subject header: a crash under the default email policy,
    # or on a layer that tolerates it, MIME header injection (a forged Bcc line).
    service = _service(
        message_result=_full_message(
            subject="Hi&#13;&#10;Bcc: attacker@example.com", sender="Ada <ada@example.com>"
        ),
        create_result={"id": "d-f", "message": {"threadId": "thread-9"}},
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(
                message_id="m-1", to="dana@example.com", body="fyi"
            )
        )
    assert payload["draft"]["subject"] == "Fwd: HiBcc: attacker@example.com"
    sent = _sent_message(service, "create")
    assert sent["Subject"] == "Fwd: HiBcc: attacker@example.com"
    assert "\r" not in sent["Subject"]
    assert "\n" not in sent["Subject"]
    assert sent["Bcc"] is None


def test_mail_forward_requires_to(tmp_path: Path) -> None:
    with _patched(_service()), pytest.raises(ValueError, match="--to is required"):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(message_id="m-1", to="  "))


def test_mail_reply_to_own_sent_message_addresses_original_recipients(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Update",
            sender="me@example.com",
            to="client@example.com, cc@example.com",
        ),
        profile_email="me@example.com",
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(message_id="m-1", body="follow-up")
        )
    # Following up on your own mail goes to whoever it was sent to, not yourself.
    assert set(payload["draft"]["to"].split(", ")) == {"client@example.com", "cc@example.com"}


def test_mail_reply_all_excludes_reply_to_with_display_name(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Sync",
            sender="Ada <ada@example.com>",
            to="Ada <ada@example.com>, me@example.com, Bob <bob@example.com>",
            reply_to="Ada Lovelace <ada@example.com>",
        ),
        profile_email="me@example.com",
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1", body="thanks", reply_all=True
            )
        )
    assert payload["draft"]["to"] == "ada@example.com"
    # ada@example.com must not also appear in Cc.
    assert payload["draft"]["cc"] == "bob@example.com"


def test_mail_reply_spoofed_reply_to_self_still_replies_to_sender(tmp_path: Path) -> None:
    # From is a third party; a sender-controlled Reply-To: me must NOT redirect the
    # reply to the other recipients.
    service = _service(
        message_result=_full_message(
            subject="Invoice",
            sender="attacker@evil.com",
            to="me@example.com",
            cc="victim@example.com",
            reply_to="me@example.com",
        ),
        profile_email="me@example.com",
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(message_id="m-1", body="no thanks")
        )
    assert payload["draft"]["to"] == "me@example.com"  # honors Reply-To as given
    assert "victim@example.com" not in (payload["draft"].get("cc") or "")


def test_mail_reply_all_merges_cc_flag_with_original(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Sync",
            sender="Ada <ada@example.com>",
            to="me@example.com, Bob <bob@example.com>",
        ),
        profile_email="me@example.com",
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1",
                body="ok",
                reply_all=True,
                cc=["bob@example.com", "extra@example.com"],
            )
        )
    # bob (from the original) + extra (from --cc), deduped.
    assert set(payload["draft"]["cc"].split(", ")) == {"bob@example.com", "extra@example.com"}


def test_mail_reply_html_quotes_original_in_blockquote(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(subject="Q", sender="Ada <ada@example.com>", body="a < b"),
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1", body="<p>reply</p>", body_type="html"
            )
        )
    html = _content(_sent_message(service, "create"), "html")
    assert "<blockquote>" in html
    assert "a &lt; b" in html  # original escaped
    plain = _content(_sent_message(service, "create"), "plain")
    assert "reply" in plain


def test_mail_forward_html_quotes_forwarded_block(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(subject="Doc", sender="Ada <ada@example.com>", body="x & y"),
        create_result={"id": "d", "message": {"threadId": "t"}},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(
                message_id="m-1", to="dana@example.com", body="<p>fyi</p>", body_type="html"
            )
        )
    html = _content(_sent_message(service, "create"), "html")
    assert "Forwarded message" in html
    assert "x &amp; y" in html


def test_mail_update_draft_reasserts_threadid(tmp_path: Path) -> None:
    draft = _raw_draft(subject="Re: X", to="a@example.com", body="draft")
    draft["message"]["threadId"] = "thread-77"
    service = _service(get_result=draft, update_result={"id": "d-t"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-t", subject="Re: X2", new_thread=True
            )
        )
    body = service.users.return_value.drafts.return_value.update.call_args.kwargs["body"]
    assert body["message"]["threadId"] == "thread-77"


def _raw_bytes(service: MagicMock, verb: str) -> bytes:
    call = getattr(service.users.return_value.drafts.return_value, verb).call_args
    raw = call.kwargs["body"]["message"]["raw"]
    return base64.urlsafe_b64decode(raw.encode() + b"=" * (-len(raw) % 4))


def test_mail_draft_body_serialized_with_crlf(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="Notes",
                body="para one\n\npara two\n1. first\n2. second",
                body_type="text",
            )
        )
    raw = _raw_bytes(service, "create")
    body = raw[raw.index(b"\r\n\r\n") + 4 :]
    # Gmail only honours CRLF line breaks; a bare LF anywhere in the body is the bug.
    assert b"\n" not in body.replace(b"\r\n", b"")
    assert b"para one\r\n\r\npara two\r\n1. first\r\n2. second" in body


def test_mail_draft_crlf_input_does_not_double(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="S", body="one\r\ntwo\rthree", body_type="text"
            )
        )
    body = _raw_bytes(service, "create")
    assert b"\r\r" not in body
    assert b"one\r\ntwo\r\nthree" in body


def test_mail_reply_quoted_original_uses_crlf(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Q", sender="Ada <ada@example.com>", body="line a\nline b"
        ),
        create_result={"id": "draft-1"},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_reply(
                message_id="m-1", body="my reply\n\nsecond para", body_type="text"
            )
        )
    body = _raw_bytes(service, "create")
    assert b"\n" not in body[body.index(b"\r\n\r\n") + 4 :].replace(b"\r\n", b"")
    assert b"> line a\r\n> line b" in body


def test_mail_forward_quoted_block_uses_crlf(tmp_path: Path) -> None:
    service = _service(
        message_result=_full_message(
            subject="Doc", sender="Ada <ada@example.com>", body="orig one\norig two"
        ),
        create_result={"id": "d", "message": {"threadId": "t"}},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_forward(
                message_id="m-1", to="dana@example.com", body="fyi\n\nsee below", body_type="text"
            )
        )
    body = _raw_bytes(service, "create")
    assert b"\n" not in body[body.index(b"\r\n\r\n") + 4 :].replace(b"\r\n", b"")
    assert b"orig one\r\norig two" in body


def test_mail_update_draft_body_replace_serialized_with_crlf(tmp_path: Path) -> None:
    # update-draft is the round-trip case: the stored raw is parsed under
    # policy.default and the body re-added via set_content before _raw re-serializes.
    service = _service(
        get_result=_raw_draft(subject="S", to="a@example.com", body="old body"),
        update_result={"id": "d"},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d", body="new one\n\nnew two\nnew three", body_type="text"
            )
        )
    raw = _raw_bytes(service, "update")
    body = raw[raw.index(b"\r\n\r\n") + 4 :]
    assert b"\r\r" not in raw
    assert b"\n" not in body.replace(b"\r\n", b"")
    assert b"new one\r\n\r\nnew two\r\nnew three" in body


def _cfg(config_dir: Path, *, signature: MailSignatureConfig | None = None) -> BlumkinConfig:
    oauth = config_dir / "desktop-client.json"
    if not oauth.is_file():
        oauth.write_text(
            '{"installed": {"client_id": "id.apps.googleusercontent.com", "client_secret": "s"}}'
        )
    return BlumkinConfig(
        client_id="id.apps.googleusercontent.com",
        config_dir=config_dir,
        default_tz="UTC",
        email="",
        files_scopes=False,
        google_oauth_client_file=oauth,
        graph_timeout_seconds=60.0,
        mail_signature=signature or MailSignatureConfig(),
        preferences=PreferencesConfig(),
        profile="default",
        provider=ProviderKind.GOOGLE,
        tags=(),
        tenant_id="",
        wo1162425_scopes=False,
    )


def _addresses(message: Any, header: str) -> list[str]:
    from email.utils import getaddresses

    return [addr for _, addr in getaddresses(message.get_all(header, [])) if addr]


def _content(message: Any, subtype: str) -> str:
    part = message.get_body(preferencelist=(subtype,))
    assert part is not None, f"no {subtype} body part"
    return part.get_content()


def _patched(service: MagicMock):
    return patch.multiple(
        _MAIL_WRITES,
        get_credentials=MagicMock(return_value=MagicMock()),
        build_api_service=MagicMock(return_value=service),
    )


def _raw_draft(
    *,
    subject: str,
    to: str = "",
    cc: str = "",
    bcc: str = "",
    body: str = "",
    body_type: str = "text",
    extra_headers: dict[str, str] | None = None,
    attachments: list[tuple[str, bytes]] | None = None,
) -> dict:
    message = EmailMessage()
    message["Subject"] = subject
    if to:
        message["To"] = to
    if cc:
        message["Cc"] = cc
    if bcc:
        message["Bcc"] = bcc
    for name, value in (extra_headers or {}).items():
        message[name] = value
    if body_type == "html":
        message.set_content("(plain fallback)")
        message.add_alternative(body, subtype="html")
    else:
        message.set_content(body)
    for name, data in attachments or []:
        message.add_attachment(data, maintype="text", subtype="plain", filename=name)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    return {"id": "d", "message": {"raw": raw}}


def _sent_message(service: MagicMock, verb: str):
    call = getattr(service.users.return_value.drafts.return_value, verb).call_args
    raw = call.kwargs["body"]["message"]["raw"]
    return message_from_bytes(
        base64.urlsafe_b64decode(raw.encode() + b"=" * (-len(raw) % 4)),
        policy=_email_policy,
    )


def _full_message(
    *,
    subject: str,
    sender: str,
    to: str = "",
    cc: str = "",
    body: str = "original body",
    message_id: str = "<orig@mail>",
    references: str = "",
    thread_id: str = "thread-1",
    reply_to: str = "",
    attachments: list[tuple[str, str]] | None = None,
) -> dict:
    headers = [
        {"name": "From", "value": sender},
        {"name": "Subject", "value": subject},
        {"name": "Message-ID", "value": message_id},
        {"name": "Date", "value": "Mon, 01 Sep 2026 09:00:00 +0000"},
    ]
    if to:
        headers.append({"name": "To", "value": to})
    if cc:
        headers.append({"name": "Cc", "value": cc})
    if references:
        headers.append({"name": "References", "value": references})
    if reply_to:
        headers.append({"name": "Reply-To", "value": reply_to})
    parts: list[dict] = [
        {
            "mimeType": "text/plain",
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
        }
    ]
    for name, att_id in attachments or []:
        parts.append(
            {
                "mimeType": "application/pdf",
                "filename": name,
                "body": {"attachmentId": att_id, "size": 3},
            }
        )
    return {
        "id": "m-1",
        "threadId": thread_id,
        "internalDate": "1756717200000",
        "payload": {"mimeType": "multipart/mixed", "headers": headers, "parts": parts},
    }


def _service(
    *,
    create_result: dict | None = None,
    update_result: dict | None = None,
    get_result: dict | None = None,
    send_result: dict | None = None,
    message_result: dict | None = None,
    attachment_result: dict | None = None,
    profile_email: str = "me@example.com",
) -> MagicMock:
    service = MagicMock()
    users = service.users.return_value
    drafts = users.drafts.return_value
    drafts.create.return_value.execute.return_value = create_result or {"id": "d", "threadId": "t"}
    drafts.update.return_value.execute.return_value = update_result or {"id": "d"}
    drafts.get.return_value.execute.return_value = get_result or _raw_draft(subject="d")
    drafts.delete.return_value.execute.return_value = ""
    drafts.send.return_value.execute.return_value = send_result or {"id": "m"}
    messages = users.messages.return_value
    messages.get.return_value.execute.return_value = message_result or _full_message(
        subject="Hi", sender="Ada <ada@example.com>"
    )
    messages.attachments.return_value.get.return_value.execute.return_value = attachment_result or {
        "data": base64.urlsafe_b64encode(b"pdf").decode()
    }
    users.getProfile.return_value.execute.return_value = {"emailAddress": profile_email}
    return service


def _message_id_service(*, pages: list[dict[str, Any]]) -> MagicMock:
    """A mailbox where `drafts.get` knows only the draft id `r-9`, not the message id `m-5`."""
    service = _service(get_result=_raw_draft(subject="Re: hi", to="ada@example.com"))
    drafts = service.users.return_value.drafts.return_value

    def get(*, userId: str, id: str, format: str) -> MagicMock:  # noqa: A002, N803
        call = MagicMock()
        if id == "r-9":
            call.execute.return_value = _raw_draft(subject="Re: hi", to="ada@example.com")
        else:
            call.execute.side_effect = HttpError(httplib2.Response({"status": 404}), b"{}", uri="x")
        return call

    drafts.get.side_effect = get
    drafts.list.return_value.execute.side_effect = pages
    return service


_DRAFT_PAGES = [
    {"drafts": [{"id": "other", "message": {"id": "m-1"}}], "nextPageToken": "p2"},
    {"drafts": [{"id": "r-9", "message": {"id": "m-5"}}]},
]


def test_delete_draft_given_a_message_id_deletes_the_draft_behind_it(tmp_path: Path) -> None:
    service = _message_id_service(pages=list(_DRAFT_PAGES))
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_delete_draft(draft_id="m-5")
        )

    assert payload == {"deleted": "m-5"}
    service.users.return_value.drafts.return_value.delete.assert_called_once_with(
        userId="me", id="r-9"
    )


def test_update_draft_given_a_message_id_patches_the_draft_behind_it(tmp_path: Path) -> None:
    service = _message_id_service(pages=list(_DRAFT_PAGES))
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="m-5", subject="New subject", new_thread=True
            )
        )

    assert service.users.return_value.drafts.return_value.update.call_args.kwargs["id"] == "r-9"


def test_send_draft_given_a_message_id_sends_the_draft_behind_it(tmp_path: Path) -> None:
    service = _message_id_service(pages=list(_DRAFT_PAGES))
    with _patched(service):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_send_draft(draft_id="m-5"))

    service.users.return_value.drafts.return_value.send.assert_called_once_with(
        userId="me", body={"id": "r-9"}
    )


def test_an_id_that_is_neither_a_draft_nor_a_draft_message_is_not_found(tmp_path: Path) -> None:
    service = _message_id_service(pages=[{"drafts": [{"id": "r-9", "message": {"id": "m-5"}}]}])
    with _patched(service), pytest.raises(MailDraftNotFoundError, match="m-404"):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_delete_draft(draft_id="m-404"))

    service.users.return_value.drafts.return_value.delete.assert_not_called()


def test_a_draft_lookup_that_never_runs_out_of_pages_stops_at_the_bound(tmp_path: Path) -> None:
    from blumkin.providers.google.mail_writes import _DRAFT_LIST_MAX_PAGES

    endless = {"drafts": [{"id": "x", "message": {"id": "other"}}], "nextPageToken": "again"}
    service = _message_id_service(pages=[])
    lister = service.users.return_value.drafts.return_value.list
    lister.return_value.execute.side_effect = None
    lister.return_value.execute.return_value = endless
    with _patched(service), pytest.raises(MailDraftNotFoundError, match="m-5"):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).mail_delete_draft(draft_id="m-5"))

    assert lister.call_count == _DRAFT_LIST_MAX_PAGES
    service.users.return_value.drafts.return_value.delete.assert_not_called()


def test_canonical_draft_id_maps_a_message_id_to_its_draft_and_keeps_a_draft_id(
    tmp_path: Path,
) -> None:
    service = _message_id_service(pages=list(_DRAFT_PAGES))
    provider = GoogleWorkspaceProvider(_cfg(tmp_path))
    with _patched(service):
        from_message = asyncio.run(provider.mail_canonical_draft_id(draft_id="m-5"))
        from_draft = asyncio.run(provider.mail_canonical_draft_id(draft_id="r-9"))

    assert (from_message, from_draft) == ("r-9", "r-9")


# --- threaded replies (#866) -------------------------------------------------------------


def _thread_service(messages: dict[str, dict[str, Any]]) -> MagicMock:
    service = MagicMock()
    users = service.users.return_value.messages.return_value
    users.list.return_value.execute.return_value = {"messages": [{"id": mid} for mid in messages]}

    def get(*, userId: str, id: str, format: str, metadataHeaders: list[str]) -> MagicMock:  # noqa: A002, N803
        call = MagicMock()
        call.execute.return_value = messages[id]
        return call

    users.get.side_effect = get
    service.users.return_value.getProfile.return_value.execute.return_value = {
        "emailAddress": "Me@Example.com"
    }
    return service


def _meta(
    mid: str,
    subject: str,
    *,
    sender: str,
    to: str,
    cc: str = "",
    bcc: str = "",
    labels: list[str] | None = None,
) -> dict[str, Any]:
    headers = [
        {"name": "From", "value": sender},
        {"name": "Subject", "value": subject},
        {"name": "To", "value": to},
    ]
    if cc:
        headers.append({"name": "Cc", "value": cc})
    if bcc:
        headers.append({"name": "Bcc", "value": bcc})
    return {"id": mid, "labelIds": labels or ["INBOX"], "payload": {"headers": headers}}


def test_google_candidates_list_every_participant_and_skip_drafts_trash_and_spam(
    tmp_path: Path,
) -> None:
    service = _thread_service(
        {
            "1": _meta(
                "1",
                "Plan",
                sender="Ada <ada@example.com>",
                to="me@example.com, b@example.com",
                cc="c@example.com",
                bcc="hidden@example.com",
            ),
            "2": _meta(
                "2", "Plan", sender="ada@example.com", to="me@example.com", labels=["DRAFT"]
            ),
            "3": _meta(
                "3", "Plan", sender="ada@example.com", to="me@example.com", labels=["TRASH"]
            ),
            "4": _meta("4", "Plan", sender="ada@example.com", to="me@example.com", labels=["SPAM"]),
        }
    )
    with patch.multiple(
        "blumkin.providers.google.mail",
        get_credentials=MagicMock(return_value=MagicMock()),
        build_api_service=MagicMock(return_value=service),
    ):
        found = asyncio.run(_real_google_thread_candidates(query="plan", config=_cfg(tmp_path)))
    assert found == [
        {
            "id": "1",
            "subject": "Plan",
            "participants": [
                "ada@example.com",
                "b@example.com",
                "c@example.com",
                "hidden@example.com",
            ],
        }
    ]
    listed = service.users.return_value.messages.return_value.list.call_args.kwargs
    assert listed["q"] == "subject:(plan) -in:drafts" and listed["maxResults"] == 10


def test_google_mail_draft_refuses_a_reply_subject(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})
    with _patched(service), pytest.raises(ValueError, match=r"mail reply.*--new-thread"):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="RE: Plan", body="x"
            )
        )
    service.users.return_value.drafts.return_value.create.assert_not_called()


def test_google_mail_draft_new_thread_lets_a_reply_subject_through(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="RE: Plan", body="x", new_thread=True
            )
        )
    assert payload["draft"]["new_thread"] is True


def test_google_mail_draft_refuses_a_mailbox_match_including_bcc(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})
    seen: list[str] = []

    async def candidates(*, query: str, config: object) -> list[dict[str, Any]]:
        seen.append(query)
        return [{"id": "g-1", "subject": "Plan", "participants": ["hidden@example.com"]}]

    with (
        _patched(service),
        patch(f"{_MAIL_WRITES}.google_thread_candidates", candidates),
        pytest.raises(ValueError, match=r"looks like a reply.*mail reply --id g-1"),
    ):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", bcc="hidden@example.com", subject="Plan", body="x"
            )
        )
    assert seen == ["plan"]


def test_google_mail_draft_fails_open_when_the_lookup_fails(tmp_path: Path) -> None:
    service = _service(create_result={"id": "draft-1"})

    async def broken(*, query: str, config: object) -> list[dict[str, Any]]:
        raise RuntimeError("gmail down")

    with _patched(service), patch(f"{_MAIL_WRITES}.google_thread_candidates", broken):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="Plan", body="x"
            )
        )
    assert payload["draft"]["id"] == "draft-1"
    assert "mailbox lookup failed" in payload["draft"]["thread_check"]


def test_google_update_draft_refuses_to_break_a_thread_unless_new_thread(tmp_path: Path) -> None:
    draft = _raw_draft(subject="Re: Plan", to="a@example.com", body="draft")
    service = _service(get_result=draft, update_result={"id": "d-t"})
    provider = GoogleWorkspaceProvider(_cfg(tmp_path))
    with _patched(service):
        with pytest.raises(ValueError, match="break the thread"):
            asyncio.run(provider.mail_update_draft(draft_id="d-t", subject="Lunch"))
        service.users.return_value.drafts.return_value.update.assert_not_called()
        asyncio.run(provider.mail_update_draft(draft_id="d-t", subject="Lunch", new_thread=True))
    service.users.return_value.drafts.return_value.update.assert_called_once()


def test_google_update_draft_treats_reply_headers_as_a_thread(tmp_path: Path) -> None:
    draft = _raw_draft(
        subject="Antwort: Plan",
        to="a@example.com",
        body="draft",
        extra_headers={"In-Reply-To": "<orig@example.com>"},
    )
    service = _service(get_result=draft, update_result={"id": "d-t"})
    with _patched(service), pytest.raises(ValueError, match="break the thread"):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d-t", subject="Something else"
            )
        )
    service.users.return_value.drafts.return_value.update.assert_not_called()


def test_mail_update_draft_keep_quoted_keeps_the_line_breaks_in_the_plain_part(
    tmp_path: Path,
) -> None:
    service = _service(
        get_result=_raw_draft(
            subject="S",
            to="a@example.com",
            body="old lead<blockquote>quoted original</blockquote>",
            body_type="html",
        ),
        update_result={"id": "d"},
    )
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d", body="a\nb", body_type="text", keep_quoted=True
            )
        )
    sent = _sent_message(service, "update")
    plain = _content(sent, "plain").replace("\r\n", "\n")
    assert "a\nb" in plain
    assert "<blockquote>" not in plain


def test_mail_draft_text_with_a_url_is_not_refused_by_the_bare_url_rule(tmp_path: Path) -> None:
    # Plain text is out of scope for forbid_bare_urls_in_formatted; its generated html
    # alternative must not be checked either.
    service = _service(create_result={"id": "d"})
    with _patched(service):
        asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com",
                subject="S",
                body="see https://x.example/app",
                body_type="text",
            )
        )
    assert "https://x.example/app" in _content(_sent_message(service, "create"), "html")


def test_google_mail_draft_warns_about_a_bare_address_in_a_markdown_body(tmp_path: Path) -> None:
    service = _service(create_result={"id": "d-w"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="S", body="ask ada@example.com", body_type="markdown"
            )
        )
    (warning,) = payload["warnings"]
    assert "[ada@example.com](mailto:ada@example.com)" in warning


def test_google_mail_draft_has_no_warnings_key_for_a_text_body(tmp_path: Path) -> None:
    service = _service(create_result={"id": "d-w"})
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_draft(
                to="a@example.com", subject="S", body="ask ada@example.com", body_type="text"
            )
        )
    assert "warnings" not in payload


def test_google_mail_update_draft_warns_only_when_the_body_is_replaced(tmp_path: Path) -> None:
    service = _service(
        get_result=_raw_draft(subject="S", to="a@example.com", body="old body"),
        update_result={"id": "d"},
    )
    with _patched(service):
        replaced = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(
                draft_id="d", body="ask ada@example.com", body_type="markdown"
            )
        )
    assert "[ada@example.com](mailto:ada@example.com)" in replaced["warnings"][0]
    service = _service(
        get_result=_raw_draft(subject="S", to="a@example.com", body="old body"),
        update_result={"id": "d"},
    )
    with _patched(service):
        subject_only = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).mail_update_draft(draft_id="d", subject="T")
        )
    assert "warnings" not in subject_only
