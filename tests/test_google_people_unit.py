"""Hermetic tests for Google people resolve."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from googleapiclient.errors import HttpError

from blumkin.config import BlumkinConfig, MailSignatureConfig, PreferencesConfig
from blumkin.providers.google_auth import GOOGLE_SCOPES
from blumkin.providers.google_provider import GoogleWorkspaceProvider
from blumkin.providers.kind import ProviderKind

_DIRECTORY_SCOPE = "https://www.googleapis.com/auth/directory.readonly"
_GOOGLE_PEOPLE = "blumkin.providers.google.people"


def _contact(
    name: str,
    *emails: str,
    title: str | None = None,
    company: str | None = None,
    phones: tuple[str, ...] = (),
) -> dict:
    person: dict = {
        "names": [{"displayName": name}],
        "emailAddresses": [
            {"value": addr, "metadata": {"primary": i == 0}} for i, addr in enumerate(emails)
        ],
    }
    if title or company:
        person["organizations"] = [{"title": title, "name": company}]
    if phones:
        person["phoneNumbers"] = [{"value": number} for number in phones]
    return {"person": person}


def test_people_resolve_returns_one_match(tmp_path: Path) -> None:
    service = _service(
        contacts=[_contact("Ada Lovelace", "ada@example.com", title="Fellow", company="BRK")]
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["ambiguous"] is False
    assert payload["person"]["email"] == "ada@example.com"
    assert payload["person"]["display_name"] == "Ada Lovelace"
    assert payload["person"]["job_title"] == "Fellow"
    assert payload["person"]["company"] == "BRK"
    assert payload["query"] == {"email": None, "name": "Ada"}


def test_people_resolve_is_ambiguous_with_several_matches(tmp_path: Path) -> None:
    """Fail closed like the Microsoft path: candidates listed, no winner picked."""
    service = _service(
        contacts=[
            _contact("Ada Lovelace", "ada@example.com"),
            _contact("Ada Byron", "byron@example.com"),
        ]
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["ambiguous"] is True
    assert payload["person"] is None
    assert len(payload["matches"]) == 2


def test_people_resolve_raises_when_nothing_matches(tmp_path: Path) -> None:
    with _patched(_service()), pytest.raises(LookupError, match="no people match"):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Nobody"))


def test_people_resolve_merges_directory_and_dedupes_by_email(tmp_path: Path) -> None:
    service = _service(
        contacts=[_contact("Ada Lovelace", "ada@example.com")],
        directory=[_contact("Ada Lovelace", "ada@example.com")["person"]],
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    # Same person from both sources must not read as an ambiguous pair.
    assert payload["ambiguous"] is False
    assert payload["person"]["email"] == "ada@example.com"


def test_people_resolve_survives_a_consumer_account_without_a_directory(tmp_path: Path) -> None:
    """Personal Gmail has no domain directory; contacts alone must still resolve."""
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    service.people.return_value.searchDirectoryPeople.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 403}), b"{}", uri="x"
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["person"]["email"] == "ada@example.com"


def test_people_resolve_filters_by_exact_email(tmp_path: Path) -> None:
    service = _service(
        contacts=[_contact("Ada Lovelace", "ada@example.com"), _contact("Bob", "bob@example.com")]
    )
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(email="BOB@example.com")
        )
    assert payload["ambiguous"] is False
    assert payload["person"]["email"] == "bob@example.com"


def test_people_resolve_validates_arguments(tmp_path: Path) -> None:
    provider = GoogleWorkspaceProvider(_cfg(tmp_path))
    with _patched(_service()):
        with pytest.raises(ValueError, match="provide --name and/or --email"):
            asyncio.run(provider.people_resolve())
        with pytest.raises(ValueError, match=r"--top must be >= 1"):
            asyncio.run(provider.people_resolve(name="Ada", top=0))
        with pytest.raises(ValueError, match=r"--top must be <= 50"):
            asyncio.run(provider.people_resolve(name="Ada", top=51))


def test_google_scopes_include_people_reads() -> None:
    assert "https://www.googleapis.com/auth/contacts.readonly" in GOOGLE_SCOPES
    assert "https://www.googleapis.com/auth/directory.readonly" in GOOGLE_SCOPES


def _cfg(config_dir: Path, *, scopes: tuple[str, ...] = (_DIRECTORY_SCOPE,)) -> BlumkinConfig:
    _write_token(config_dir, *scopes)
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
        mail_signature=MailSignatureConfig(),
        preferences=PreferencesConfig(),
        profile="default",
        provider=ProviderKind.GOOGLE,
        tags=(),
        tenant_id="",
        wo1162425_scopes=False,
    )


def _patched(service: MagicMock):
    return patch.multiple(
        _GOOGLE_PEOPLE,
        get_credentials=MagicMock(return_value=MagicMock()),
        build_api_service=MagicMock(return_value=service),
    )


def _write_token(config_dir: Path, *scopes: str) -> None:
    """Persist the granted-scope set the way google_auth does."""
    profile_dir = config_dir / "profiles" / "default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "google_token.json").write_text(json.dumps({"scopes": list(scopes)}))


def _service(
    *, contacts: list[dict] | None = None, directory: list[dict] | None = None
) -> MagicMock:
    service = MagicMock()
    people = service.people.return_value
    people.searchContacts.return_value.execute.return_value = {"results": contacts or []}
    people.searchDirectoryPeople.return_value.execute.return_value = {"people": directory or []}
    return service


def test_people_resolve_clamps_top_to_the_people_api_page_cap(tmp_path: Path) -> None:
    """--top 50 is legal on Graph; People caps pageSize at 30, so clamp rather than 400."""
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    with _patched(service):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada", top=50))
    assert service.people.return_value.searchContacts.call_args.kwargs["pageSize"] == 30
    assert service.people.return_value.searchDirectoryPeople.call_args.kwargs["pageSize"] == 30


_DOMAIN_USER_400 = (
    b'{"error": {"code": 400, "message": "Must be a G Suite domain user.", '
    b'"status": "FAILED_PRECONDITION"}}'
)


def test_people_resolve_survives_a_consumer_account_that_answers_400_not_a_domain_user(
    tmp_path: Path,
) -> None:
    """The directory call answers a consumer Gmail with 400, not 403/404 (issue #731)."""
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    service.people.return_value.searchDirectoryPeople.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 400}), _DOMAIN_USER_400, uri="x"
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["person"]["email"] == "ada@example.com"


def test_people_resolve_still_propagates_any_other_400_from_the_directory(tmp_path: Path) -> None:
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    service.people.return_value.searchDirectoryPeople.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 400}),
        b'{"error": {"code": 400, "message": "Invalid value at query"}}',
        uri="x",
    )
    with _patched(service), pytest.raises(HttpError):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))


def test_the_phrase_in_another_field_or_a_body_that_is_not_json_is_not_a_no_directory_answer(
    tmp_path: Path,
) -> None:
    """Only `error.message` counts: the same words elsewhere in a 400 must still surface."""
    bodies = [
        (
            b'{"error": {"code": 400, "message": "Invalid value", '
            b'"details": "Must be a G Suite domain user"}}'
        ),
        b"Must be a G Suite domain user.",
        b'{"error": "Must be a G Suite domain user."}',
    ]
    for body in bodies:
        service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
        search = service.people.return_value.searchDirectoryPeople
        search.return_value.execute.side_effect = HttpError(
            httplib2.Response({"status": 400}), body, uri="x"
        )
        with _patched(service), pytest.raises(HttpError):
            asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))


def test_the_domain_user_message_is_only_a_no_directory_answer_on_a_400(tmp_path: Path) -> None:
    """The same words on a 500 are a server failure and must not drop the directory silently."""
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    service.people.return_value.searchDirectoryPeople.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 500}), _DOMAIN_USER_400, uri="x"
    )
    with _patched(service), pytest.raises(HttpError):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))


def test_people_resolve_propagates_a_transient_directory_failure(tmp_path: Path) -> None:
    """Swallowing a 429/5xx could turn two real candidates into one confident answer."""
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    service.people.return_value.searchDirectoryPeople.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 429}), b"{}", uri="x"
    )
    with _patched(service), pytest.raises(HttpError):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))


def test_people_resolve_name_filter_applies_on_top_of_an_email_match(tmp_path: Path) -> None:
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    with _patched(service):
        # Email hits, display name does not -> fail closed rather than return a winner.
        with pytest.raises(LookupError, match="no people match"):
            asyncio.run(
                GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(
                    name="Grace", email="ada@example.com"
                )
            )
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(
                name="Lovelace", email="ada@example.com"
            )
        )
    assert payload["person"]["email"] == "ada@example.com"


def test_people_resolve_refuses_a_unique_match_without_an_email(tmp_path: Path) -> None:
    """A single hit with no address is not something a caller can act on."""
    service = _service(contacts=[_contact("Ada Lovelace")])
    with _patched(service), pytest.raises(LookupError, match="found a match but it has no email"):
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))


def test_the_no_email_refusal_says_a_contact_was_found(tmp_path: Path) -> None:
    """Not "no such person": the match exists and was dropped for lack of an address (#1053)."""
    service = _service(contacts=[_contact("Ada Lovelace", phones=("+1 555 0100",))])
    with _patched(service), pytest.raises(LookupError) as refused:
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert "found a match but it has no email address" in str(refused.value)
    assert "+1 555 0100" not in str(refused.value)  # a number is never put in an error


def test_people_resolve_returns_a_contacts_phone_numbers(tmp_path: Path) -> None:
    service = _service(
        contacts=[_contact("Ada Lovelace", "ada@example.com", phones=("+1 555 0100", "555 0101"))]
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["person"]["phones"] == ["+1 555 0100", "555 0101"]
    mask = service.people.return_value.searchContacts.call_args.kwargs["readMask"]
    assert "phoneNumbers" in mask.split(",")


def test_a_contact_without_phone_numbers_has_an_empty_list(tmp_path: Path) -> None:
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["person"]["phones"] == []


def test_a_merged_contact_and_directory_row_keeps_every_phone_number(tmp_path: Path) -> None:
    service = _service(
        contacts=[_contact("Ada Lovelace", "ada@example.com", phones=("+1 555 0100",))],
        directory=[_contact("Ada Lovelace", "ada@example.com", phones=("+1 555 0199",))["person"]],
    )
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert payload["person"]["phones"] == ["+1 555 0100", "+1 555 0199"]


def test_people_resolve_propagates_403_when_the_directory_scope_is_missing(tmp_path: Path) -> None:
    """A stale token without directory.readonly must surface, not answer from contacts."""
    service = _service(contacts=[_contact("Ada Lovelace", "ada@example.com")])
    service.people.return_value.searchDirectoryPeople.return_value.execute.side_effect = HttpError(
        httplib2.Response({"status": 403}), b"{}", uri="x"
    )
    stale = _cfg(tmp_path, scopes=("https://www.googleapis.com/auth/contacts.readonly",))
    with _patched(service), pytest.raises(HttpError):
        asyncio.run(GoogleWorkspaceProvider(stale).people_resolve(name="Ada"))


def test_people_resolve_merges_one_person_reported_under_two_primaries(tmp_path: Path) -> None:
    """Contacts and the directory disagree on which address is primary for one human."""
    contact = _contact("Ada Lovelace", "ada@personal.example", "ada@work.example")
    directory = _contact("Ada Lovelace", "ada@work.example", "ada@personal.example")["person"]
    service = _service(contacts=[contact], directory=[directory])
    with _patched(service):
        payload = asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    # One human, so a confident answer - not a spurious "ambiguous, pick one".
    assert payload["ambiguous"] is False
    assert set(payload["person"]["emails"]) == {"ada@personal.example", "ada@work.example"}


def test_people_resolve_by_email_answers_with_the_address_that_was_asked_for(
    tmp_path: Path,
) -> None:
    """The merged row's primary comes from whichever source merged first.

    Contacts merge before the directory, so a contact card flagging a personal
    address as primary would otherwise win and `person.email` would hand back an
    address the caller never asked about - which an agent may then mail.
    """
    contact = _contact("Ada Lovelace", "ada@personal.example", "ada@work.example")
    directory = _contact("Ada Lovelace", "ada@work.example", "ada@personal.example")["person"]
    service = _service(contacts=[contact], directory=[directory])
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(email="ada@work.example")
        )
    assert payload["ambiguous"] is False
    assert payload["person"]["email"] == "ada@work.example"
    # Both addresses stay visible; only the answer is pinned to the query.
    assert set(payload["person"]["emails"]) == {"ada@personal.example", "ada@work.example"}


def test_people_resolve_by_email_is_case_insensitive_but_returns_api_casing(
    tmp_path: Path,
) -> None:
    contact = _contact("Ada Lovelace", "ada@personal.example", "Ada@Work.example")
    service = _service(contacts=[contact], directory=[])
    with _patched(service):
        payload = asyncio.run(
            GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(email="ADA@work.EXAMPLE")
        )
    assert payload["person"]["email"] == "Ada@Work.example"


def test_two_rows_without_an_email_for_one_person_keep_every_phone_number(tmp_path: Path) -> None:
    service = _service(
        contacts=[_contact("Ada Lovelace", phones=("+1 555 0100",))],
        directory=[_contact("Ada Lovelace", phones=("+1 555 0199",))["person"]],
    )
    with _patched(service), pytest.raises(LookupError) as refused:
        asyncio.run(GoogleWorkspaceProvider(_cfg(tmp_path)).people_resolve(name="Ada"))
    assert "found a match but it has no email" in str(refused.value)
    merged = _merged_rows(service)
    assert merged[0]["phones"] == ["+1 555 0100", "+1 555 0199"]


def _merged_rows(service: MagicMock) -> list[dict]:
    from blumkin.providers.google import people as google_people

    rows = [
        google_people._person_to_dict(item)
        for item in (
            *service.people.return_value.searchContacts.return_value.execute.return_value[
                "results"
            ],
            *service.people.return_value.searchDirectoryPeople.return_value.execute.return_value[
                "people"
            ],
        )
    ]
    return google_people._merge_by_any_address(rows)


def test_no_email_rows_with_different_companies_do_not_share_phone_numbers() -> None:
    from blumkin.providers.google import people as google_people

    first = _contact("Sam Lee", company="Acme", phones=("+1 555 0100",))["person"]
    second = _contact("Sam Lee", company="Globex", phones=("+1 555 0199",))["person"]
    rows = google_people._merge_by_any_address(
        [google_people._person_to_dict(first), google_people._person_to_dict(second)]
    )
    assert [row["phones"] for row in rows][0] == ["+1 555 0100"]
