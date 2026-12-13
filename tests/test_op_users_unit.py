"""`blumkin onepassword users` against a fake HTTP layer (issue #958).

Nothing here reaches 1Password: the HTTP transport is an in-memory fake, and the client id,
secret and tokens are obvious placeholders. The rule behind the feature: none of them is ever
printed, put in JSON or included in an error, and suspend/reactivate need a person at a terminal.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from blumkin import op_secrets, op_users
from blumkin.cli import main
from blumkin.config import load_config
from blumkin.exit_codes import EXIT_AUTH, EXIT_NOT_FOUND, EXIT_OTHER, EXIT_USAGE


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Server:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc"\nonepassword_users_account_id = "{_ACCOUNT}"\n'
    )
    monkeypatch.setenv(op_users.ENV_CLIENT_ID, _ID)
    monkeypatch.setenv(op_users.ENV_CLIENT_SECRET, _SECRET)
    fake = _Server()
    real = op_users.UsersClient

    def build(config: Any, credentials: Any, **_kw: Any) -> op_users.UsersClient:
        base, account = op_users.settings(config)
        return real(
            base,
            account,
            credentials,
            sleep=lambda _s: None,
            transport=httpx.MockTransport(fake.handle),
        )

    monkeypatch.setattr(op_users, "build_client", build)
    return fake


def test_401_on_token_gives_credentials_hint(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(401, json={"code": "unauthenticated", "message": _SECRET})
            if r.url.path == "/v1/oauth/token"
            else None
        )
    )
    result = _run("list")
    assert result.exit_code == EXIT_AUTH
    assert "set-credentials" in result.output and "client id and secret" in result.output
    _no_secret(result.output)


def test_403_names_the_scope(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(403, json={"code": "permission_denied", "message": "m"})
            if r.url.path.endswith(":suspend")
            else None
        )
    )
    result = _run("list")
    assert result.exit_code == 0
    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        transport=httpx.MockTransport(server.handle),
    )
    with pytest.raises(op_secrets.SecretError) as caught:
        client.change_state("U1", op_users.ACTION_SUSPEND)
    assert "users.suspend" in caught.value.message
    assert "lacks the `users.suspend` scope" in caught.value.message
    assert "create an app with it" in caught.value.message
    assert caught.value.kind == op_secrets.KIND_AUTH


def test_403_on_read_names_view_scope(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(403, json={"code": "permission_denied", "message": "m"})
            if r.url.path.endswith("/users")
            else None
        )
    )
    result = _run("list")
    assert result.exit_code == EXIT_AUTH
    assert "users.view" in result.output


def test_403_says_other_causes_too(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(403, json={"code": "permission_denied", "message": "m"})
            if r.url.path.endswith("/users")
            else None
        )
    )
    assert "last owner" in _run("list").output


def test_a_first_chunk_that_arrives_after_the_limit_is_cut_off(server: _Server) -> None:
    clock = [0.0]

    class _Late(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            clock[0] += 31.0  # the first chunk comes after the 30 second limit
            yield b"{}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth/token":
            return httpx.Response(200, json={"access_token": _TOKEN, "expires_in": 900})
        return httpx.Response(200, stream=_Late())

    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        monotonic=lambda: clock[0],
        sleep=lambda _s: None,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(op_secrets.SecretError) as caught:
        client.get_user("U1")
    assert "did not answer in time" in caught.value.message


def test_a_gzip_error_reply_is_decoded_too(server: _Server) -> None:
    packed = _gzipped({"code": "permission_denied", "message": "no"})
    server.overrides.append(
        lambda r: (
            httpx.Response(403, headers={"Content-Encoding": "gzip"}, content=packed)
            if r.url.path.endswith("/users")
            else None
        )
    )
    result = _run("list")
    assert result.exit_code == EXIT_AUTH
    assert "users.view" in result.output and "Could not reach" not in result.output
    assert "code permission_denied" in result.output  # the body was read, not lost


@pytest.mark.parametrize("pieces", [1, 5])
def test_a_gzip_reply_is_decoded_once(server: _Server, pieces: int) -> None:
    """1Password replies gzip. The body is decoded while it is read, so the response rebuilt from
    it must not still say it is compressed (issue #974: "Could not reach 1Password")."""
    users = {"results": [_ALEX, _SAM]}
    packed = _gzipped(users)
    step = max(1, len(packed) // pieces)
    chunks = [packed[i : i + step] for i in range(0, len(packed), step)]

    class _Pieces(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            yield from chunks

    def gzipped(request: httpx.Request) -> httpx.Response | None:
        if request.method == "GET" and request.url.path.endswith("/users"):
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip", "Content-Length": str(len(packed))},
                stream=_Pieces(),
            )
        return None

    server.overrides.append(gzipped)
    result = _run("list", "--json")
    assert result.exit_code == 0, result.output
    assert [u["id"] for u in json.loads(result.output)["users"]] == ["U1", "U2"]


def test_a_gzip_reply_keeps_the_headers_that_still_apply(server: _Server) -> None:
    waits: list[float] = []
    hits: list[int] = []
    packed = _gzipped({"code": "resource_exhausted"})

    def limited(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users") and not hits:
            hits.append(1)
            return httpx.Response(
                429, headers={"Content-Encoding": "gzip", "Retry-After": "7"}, content=packed
            )
        return None

    server.overrides.append(limited)
    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        sleep=waits.append,
        transport=httpx.MockTransport(server.handle),
    )
    assert len(client.list_users()) == 2
    assert waits == [7.0]  # Retry-After survived the rebuild


def test_a_gzip_reply_with_a_non_ascii_raw_header_still_works(server: _Server) -> None:
    """A header value that is not ASCII (a raw byte string) must survive the rebuild: turning the
    headers into text and back would raise, escaping the request's error handling."""
    packed = _gzipped({"results": [_ALEX]})

    def raw_headers(request: httpx.Request) -> httpx.Response | None:
        if request.method == "GET" and request.url.path.endswith("/users"):
            return httpx.Response(
                200,
                headers=[
                    (b"content-encoding", b"gzip"),
                    (b"x-note", b"caf\xe9"),
                    (b"x-dup", b"one"),
                    (b"x-dup", b"two"),
                ],
                content=packed,
            )
        return None

    server.overrides.append(raw_headers)
    result = _run("list", "--json")
    assert result.exit_code == 0, result.output
    assert [u["id"] for u in json.loads(result.output)["users"]] == ["U1"]


def test_a_reply_that_is_too_large_is_cut_off(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(op_users, "MAX_RESPONSE_BYTES", 10)
    server.overrides.append(
        lambda r: httpx.Response(200, content=b"x" * 100) if r.url.path.endswith("/users") else None
    )
    result = _run("list")
    assert result.exit_code == EXIT_OTHER and "did not answer in time" in result.output


def test_a_reply_that_trickles_in_past_the_time_limit_is_cut_off(server: _Server) -> None:
    clock = [0.0]

    class _Slow(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            for _ in range(10):
                clock[0] += 20.0  # a chunk every 20 seconds: each wait is within the timeout
                yield b" "

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth/token":
            return httpx.Response(200, json={"access_token": _TOKEN, "expires_in": 900})
        return httpx.Response(200, stream=_Slow())

    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        monotonic=lambda: clock[0],
        sleep=lambda _s: None,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(op_secrets.SecretError) as caught:
        client.get_user("U1")
    assert "did not answer in time" in caught.value.message
    # Each attempt stops after the second chunk (40 s of the fake clock), not after all ten.
    assert clock[0] <= 40.0 * op_users.MAX_ATTEMPTS


def test_a_retry_that_would_run_past_the_budget_is_not_taken(server: _Server) -> None:
    clock = [0.0]

    def slow_429(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users"):
            # the reply arrives whole, and the request has then used up the whole budget
            return _reply_then_spend(clock, 429, {}, headers={"Retry-After": "1"})
        return None

    server.overrides.append(slow_429)
    with pytest.raises(op_secrets.SecretError) as caught:
        _clocked(server, clock).list_users()
    assert "rate limit" in caught.value.message
    assert len(server.calls("GET")) == 1  # no second attempt, though attempts were left


def test_account_id_is_required(
    server: _Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "abc"\n')
    result = _run("list")
    assert result.exit_code == EXIT_USAGE and "onepassword_users_account_id" in result.output
    assert "first path" in result.output and "#/" in result.output  # says where to find it
    assert "an agent: ask the user" in result.output and "Never guess" in result.output
    # The fixture put the credentials in the environment, so this check is real.
    assert os.environ[op_users.ENV_CLIENT_ID] == _ID
    assert _ID not in result.output and _SECRET not in result.output


def test_ambiguous_email_refuses_before_any_prompt(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.users.append({**_ALEX, "id": "U9"})
    person = _Person()
    _person(monkeypatch, person)
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_USAGE
    assert "U1" in result.output and "U9" in result.output
    assert person.prompts == [] and server.calls("POST") == []


def test_an_abandoned_write_still_pending_makes_the_restore_incomplete(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keychain write that timed out may land after the rollback has read the slot back, so
    the old pair cannot be called restored while it is outstanding (issue #958 review)."""
    old = {op_users.KEYCHAIN_CLIENT_ID: "old-id", op_users.KEYCHAIN_CLIENT_SECRET: "old-secret"}
    vault = _Vault(old, fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    monkeypatch.setattr(
        op_users.app_secrets,
        "app_secret_mutation_pending",
        lambda _c, kind: kind == op_users.KEYCHAIN_CLIENT_ID,
    )
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER and "could not be fully put back" in result.output
    _no_secret(result.output)


def test_bad_identifier_is_not_echoed(server: _Server) -> None:
    result = _run("get", "postgres://u:hunter2@h/db")
    assert result.exit_code == EXIT_USAGE
    assert "hunter2" not in result.output
    assert server.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "http://api.1password.com",
        "https://evil.example.com",
        "https://api.1password.com.evil.example",
        "https://user@api.1password.com",
        "https://api.1password.com/v1",
        "https://api.1password.com:8443",
    ],
)
def test_base_url_must_be_a_1password_host(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config_for(tmp_path, monkeypatch, url)
    with pytest.raises(op_secrets.SecretError):
        op_users.settings(config)


def test_change_has_no_yes_and_no_json(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    _person(monkeypatch, _Person())
    assert _run("suspend", "alex@example.com", "--yes").exit_code == 2
    refused = _run("suspend", "alex@example.com", "--json")
    assert refused.exit_code == EXIT_USAGE
    assert server.calls("POST") == []


@pytest.mark.parametrize("action", ["suspend", "reactivate"])
def test_change_refuses_without_a_terminal(
    server: _Server, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _person(monkeypatch, None)
    result = _run(action, "alex@example.com")
    assert result.exit_code == EXIT_USAGE
    assert "own terminal window" in result.output
    assert "alex@example.com" not in result.output
    assert server.requests == []


def test_credentials_come_from_the_keychain(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(op_users.ENV_CLIENT_ID)
    monkeypatch.delenv(op_users.ENV_CLIENT_SECRET)
    vault = {op_users.KEYCHAIN_CLIENT_ID: _ID, op_users.KEYCHAIN_CLIENT_SECRET: _SECRET}
    monkeypatch.setattr(
        op_users.app_secrets, "read_app_secret_or_reason", lambda _c, kind: (vault[kind], None)
    )
    assert _run("list").exit_code == 0
    expected = "Basic " + base64.b64encode(f"{_ID}:{_SECRET}".encode()).decode()
    assert server.requests[0].headers["Authorization"] == expected


def test_credentials_need_both_or_neither(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(op_users.ENV_CLIENT_SECRET)
    result = _run("list")
    assert result.exit_code == EXIT_USAGE
    _no_secret(result.output)


def test_delete_confirms_with_a_check_that_ignores_token_storage(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _Vault({op_users.KEYCHAIN_CLIENT_SECRET: "kept"})
    vault.stays.add(op_users.KEYCHAIN_CLIENT_SECRET)  # the keychain refused the delete
    vault.install(monkeypatch)
    _person(monkeypatch, _Person())
    result = _run("set-credentials", "--delete")
    assert result.exit_code == EXIT_OTHER and "did not confirm" in result.output
    assert "Removed" not in result.output


def test_delete_failing_to_check_is_not_success(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(op_users.app_secrets, "delete_app_secret", lambda _c, _k: None)

    def cannot_tell(_c: Any, _k: Any) -> bool:
        raise TimeoutError("x")

    monkeypatch.setattr(op_users.app_secrets, "app_secret_still_vaulted", cannot_tell)
    _person(monkeypatch, _Person())
    assert _run("set-credentials", "--delete").exit_code == EXIT_OTHER


def test_delete_failure_in_file_mode_has_a_deletion_message(
    server: _Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc"\ntoken_storage = "file"\n'
        f'onepassword_users_account_id = "{_ACCOUNT}"\n'
    )

    def refuse(_c: Any, _k: Any) -> None:
        raise op_users.SecretWriteError("locked")

    monkeypatch.setattr(op_users.app_secrets, "delete_app_secret", refuse)
    _person(monkeypatch, _Person())
    result = _run("set-credentials", "--delete")
    assert result.exit_code == EXIT_OTHER
    assert "could not remove" in result.output and "Keychain Access" in result.output
    assert "token_storage" not in result.output and "OP_USERS_CLIENT" not in result.output


def test_dropped_connection_on_a_change_says_to_check_before_retrying(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def drop(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith(":suspend"):
            raise httpx.RemoteProtocolError("reset")
        return None

    server.overrides.append(drop)
    _person(monkeypatch, _Person())
    result = _run("suspend", "alex@example.com")
    assert "may or may not have been applied" in result.output
    assert "users get" in result.output and "base URL" not in result.output
    assert len(server.calls("POST")) == 1


def test_email_changed_while_confirming_is_not_changed(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ask(_prompt: str) -> str:
        server.users[0]["email"] = "someone.else@example.com"  # same id, same state
        return "alex@example.com"

    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(ask=ask, ask_hidden=ask, write=lambda _t: None),
    )
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_OTHER and "changed while you were confirming" in result.output
    assert server.calls("POST") == []


def test_error_body_message_is_never_shown(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(400, json={"code": f"x{_SECRET}", "message": _SECRET})
            if r.url.path.endswith("/users")
            else None
        )
    )
    result = _run("list")
    _no_secret(result.output)


def test_expired_token_is_renewed_once(server: _Server) -> None:
    seen: list[str] = []

    def reject_first(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users") and not seen:
            seen.append("x")
            return httpx.Response(401, json={"code": "unauthenticated", "message": "m"})
        return None

    server.overrides.append(reject_first)
    result = _run("list")
    assert result.exit_code == 0, result.output
    assert sum(r.url.path == "/v1/oauth/token" for r in server.requests) == 2


def test_failed_second_write_on_an_empty_keychain_removes_the_new_id(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _Vault(fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    _typed(monkeypatch)
    assert _run("set-credentials").exit_code == EXIT_OTHER
    assert vault.items == {}


def test_failed_second_write_restores_the_previous_pair(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {op_users.KEYCHAIN_CLIENT_ID: "old-id", op_users.KEYCHAIN_CLIENT_SECRET: "old-secret"}
    vault = _Vault(old, fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER
    assert vault.items == old
    assert "could not be fully put back" not in result.output
    _no_secret(result.output)


def test_first_write_failing_with_nothing_changed_does_not_claim_a_failed_restore(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _Vault(fail_on=op_users.KEYCHAIN_CLIENT_ID)
    vault.install(monkeypatch)

    def no_backend(_c: Any, _k: str) -> None:
        raise op_users.SecretWriteError("no backend")

    monkeypatch.setattr(op_users.app_secrets, "delete_app_secret", no_backend)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER
    assert "could not be fully put back" not in result.output


def test_get_by_email_and_by_id(server: _Server) -> None:
    by_email = _run("get", "ALEX@example.com", "--json")
    assert json.loads(by_email.output)["user"]["id"] == "U1"
    by_id = _run("get", "U2")
    assert "sam@example.com" in by_id.output


def test_get_unknown_email_is_not_found(server: _Server) -> None:
    result = _run("get", "nobody@example.com")
    assert result.exit_code == EXIT_NOT_FOUND
    assert "nobody@example.com" not in result.output


def test_interrupt_between_the_two_writes_restores_the_previous_pair(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {op_users.KEYCHAIN_CLIENT_ID: "old-id", op_users.KEYCHAIN_CLIENT_SECRET: "old-secret"}
    vault = _Vault(old)
    vault.install(monkeypatch)
    real_write = op_users.app_secrets.write_app_secret

    def write(config: Any, kind: Any, value: str) -> None:
        if kind == op_users.KEYCHAIN_CLIENT_SECRET and value != "old-secret":
            raise KeyboardInterrupt  # Ctrl+C after the id was written, before the secret
        real_write(config, kind, value)

    monkeypatch.setattr(op_users.app_secrets, "write_app_secret", write)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER and "Interrupted" in result.output
    assert vault.items == old
    assert "could not be fully put back" not in result.output
    _no_secret(result.output)


def test_list_follows_page_tokens(server: _Server) -> None:
    server.page = 1
    server.users = [dict(_ALEX), dict(_SAM), {**_ALEX, "id": "U3", "email": "pat@example.com"}]
    result = _run("list")
    assert all(e in result.output for e in ("alex@", "sam@", "pat@"))
    lists = server.calls("GET")
    assert [r.url.params.get("page_token") for r in lists] == [None, "1", "2"]
    assert lists[0].url.params["max_page_size"] == "1000"
    assert "max_page_size" not in lists[1].url.params


def test_list_shows_users_and_never_secrets(server: _Server) -> None:
    result = _run("list")
    assert "alex@example.com  Alex  ACTIVE  U1" in result.output
    assert "sam@example.com  Sam  SUSPENDED  U2" in result.output
    _no_secret(result.output)
    as_json = _run("list", "--json")
    assert [u["email"] for u in json.loads(as_json.output)["users"]] == [
        "alex@example.com",
        "sam@example.com",
    ]
    _no_secret(as_json.output)


def test_list_state_filter_and_unspecified(server: _Server) -> None:
    result = _run("list", "--state", "suspended")
    assert "sam@example.com" in result.output and "alex@example.com" not in result.output
    server.users[0]["state"] = "STATE_UNSPECIFIED"
    assert "UNSPECIFIED" in _run("list").output


@pytest.mark.parametrize("url", ["https://api.1password.com:bad", "https://[abc"])
def test_malformed_base_url_gets_the_host_message(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config_for(tmp_path, monkeypatch, url)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_users.settings(config)
    assert "1Password's own https hosts" in caught.value.message
    assert caught.value.kind == op_secrets.KIND_USAGE


def test_missing_credentials_point_to_set_credentials(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(op_users.ENV_CLIENT_ID)
    monkeypatch.delenv(op_users.ENV_CLIENT_SECRET)
    monkeypatch.setattr(op_users.app_secrets, "read_app_secret_or_reason", lambda *_a: (None, None))
    result = _run("list")
    assert result.exit_code == EXIT_AUTH and "set-credentials" in result.output


def test_no_op_asks_nothing(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    person = _Person()
    _person(monkeypatch, person)
    result = _run("suspend", "sam@example.com")
    assert result.exit_code == 0 and "already SUSPENDED" in result.output
    assert person.prompts == [] and server.calls("POST") == []


def test_no_pending_write_leaves_a_clean_restore(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {op_users.KEYCHAIN_CLIENT_ID: "old-id", op_users.KEYCHAIN_CLIENT_SECRET: "old-secret"}
    vault = _Vault(old, fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    monkeypatch.setattr(op_users.app_secrets, "app_secret_mutation_pending", lambda _c, _k: False)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert "could not be fully put back" not in result.output and vault.items == old


def test_no_request_starts_after_the_budget_is_spent(server: _Server) -> None:
    clock = [0.0]
    seen: list[int] = []

    def spend_then_reject(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users") and not seen:
            seen.append(1)
            return _reply_then_spend(clock, 401, {"code": "unauthenticated", "message": "m"})
        return None

    server.overrides.append(spend_then_reject)
    with pytest.raises(op_secrets.SecretError) as caught:
        _clocked(server, clock).list_users()
    assert "ran out of its time allowance" in caught.value.message
    assert "may or may not" not in caught.value.message
    assert sum(r.url.path == "/v1/oauth/token" for r in server.requests) == 1  # no new token


def test_one_token_is_reused_in_memory(server: _Server) -> None:
    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        transport=httpx.MockTransport(server.handle),
    )
    client.list_users()
    client.get_user("U1")
    assert sum(r.url.path == "/v1/oauth/token" for r in server.requests) == 1
    assert _SECRET not in repr(client) and _SECRET not in repr(op_users.Credentials(_ID, _SECRET))


def test_pending_user_by_id_cannot_be_changed_and_is_not_prompted(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.users.append(dict(_PENDING))
    person = _Person()
    _person(monkeypatch, person)
    result = _run("suspend", "U3")
    assert result.exit_code == EXIT_OTHER and "UNSPECIFIED" in result.output
    assert person.prompts == [] and server.calls("POST") == []


def test_pending_user_is_not_found_by_email_and_the_hint_says_to_use_the_id(
    server: _Server,
) -> None:
    server.users.append(dict(_PENDING))
    result = _run("get", "pat@example.com")
    assert result.exit_code == EXIT_NOT_FOUND and "by id" in result.output
    assert "UNSPECIFIED" in _run("get", "U3").output


def test_rate_limit_gives_up_after_bounded_attempts(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(429, headers={"Retry-After": "1"}, json={})
            if r.url.path.endswith("/users")
            else None
        )
    )
    result = _run("list")
    assert result.exit_code == EXIT_OTHER and "rate limit" in result.output
    assert len(server.calls("GET")) == op_users.MAX_ATTEMPTS


def test_rate_limit_is_retried_with_retry_after(server: _Server) -> None:
    waits: list[float] = []
    hits: list[int] = []

    def limited(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users") and not hits:
            hits.append(1)
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"code": "x"})
        return None

    server.overrides.append(limited)
    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        sleep=waits.append,
        transport=httpx.MockTransport(server.handle),
    )
    assert len(client.list_users()) == 2
    assert waits == [7.0]


def test_reactivate_works_on_a_suspended_user(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person(monkeypatch, _Person("sam@example.com"))
    result = _run("reactivate", "sam@example.com")
    assert result.exit_code == 0, result.output
    assert server.users[1]["state"] == "ACTIVE"


def test_regional_base_url_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config_for(tmp_path, monkeypatch, "https://api.1password.eu/")
    assert op_users.settings(config) == ("https://api.1password.eu", _ACCOUNT)


def test_restore_is_read_back_after_a_normal_return(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete that returns normally but left the new id behind is not a restoration."""
    vault = _Vault(fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    vault.stays.add(op_users.KEYCHAIN_CLIENT_ID)  # the keychain refuses to remove the new id
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER and "could not be fully put back" in result.output
    _no_secret(result.output)


def test_restore_that_fails_is_reported(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    old = {op_users.KEYCHAIN_CLIENT_ID: "old-id", op_users.KEYCHAIN_CLIENT_SECRET: "old-secret"}
    vault = _Vault(old, fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    real_write = op_users.app_secrets.write_app_secret

    def write(config: Any, kind: Any, value: str) -> None:
        if value == "old-id":  # the restore of the first slot fails too
            raise op_users.SecretWriteError("no")
        real_write(config, kind, value)

    monkeypatch.setattr(op_users.app_secrets, "write_app_secret", write)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER and "could not be fully put back" in result.output
    _no_secret(result.output)


def test_restore_that_removes_the_new_value_gives_no_warning(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _Vault(fail_on=op_users.KEYCHAIN_CLIENT_SECRET)
    vault.install(monkeypatch)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER
    assert "could not be fully put back" not in result.output and vault.items == {}


def test_restore_with_an_unreadable_slot_is_incomplete(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _Vault({op_users.KEYCHAIN_CLIENT_ID: "old-id", op_users.KEYCHAIN_CLIENT_SECRET: "o"})
    vault.install(monkeypatch)
    vault.fail_on = op_users.KEYCHAIN_CLIENT_SECRET
    reads = {"n": 0}

    def read(_c: Any, kind: str) -> str | None:
        reads["n"] += 1
        if reads["n"] > 2:  # the two reads before the writes work; the read-back does not
            raise TimeoutError("x")
        return vault.items.get(kind)

    monkeypatch.setattr(op_users.app_secrets, "_read_app_secret_or_raise", read)
    _typed(monkeypatch)
    result = _run("set-credentials")
    assert "could not be fully put back" in result.output


def test_retry_after_garbage_falls_back_to_a_short_wait(server: _Server) -> None:
    assert _read_with_retry_after(server, "soon", 429) == [5.0]


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_http_date_beyond_the_bound_is_not_retried(
    server: _Server, status: int
) -> None:
    assert _read_with_retry_after(server, _date_in(600), status) == [-1.0]
    assert len(server.calls("GET")) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_http_date_in_the_past_is_no_wait(server: _Server, status: int) -> None:
    assert _read_with_retry_after(server, _date_in(-3600), status) == [0.0]


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_http_date_within_the_bound_is_waited(server: _Server, status: int) -> None:
    (wait,) = _read_with_retry_after(server, _date_in(20), status)
    assert 15.0 <= wait <= 20.0


def test_server_error_honours_retry_after_on_reads(server: _Server) -> None:
    waits: list[float] = []
    hits: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users") and len(hits) < 2:
            hits.append(1)
            headers = {"Retry-After": "20"} if len(hits) == 1 else {}
            return httpx.Response(503, headers=headers, json={})
        return None

    server.overrides.append(flaky)
    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        sleep=waits.append,
        transport=httpx.MockTransport(server.handle),
    )
    assert len(client.list_users()) == 2
    assert waits == [20.0, 4.0]  # the server's wait, then the exponential one


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error_on_a_change_says_to_check_before_retrying(
    server: _Server, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    server.overrides.append(
        lambda r: httpx.Response(status, json={}) if r.url.path.endswith(":suspend") else None
    )
    _person(monkeypatch, _Person())
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_OTHER
    assert "may or may not have been applied" in result.output
    assert "users get" in result.output
    assert len(server.calls("POST")) == 1


def test_server_error_on_a_read_has_no_change_warning(server: _Server) -> None:
    server.overrides.append(
        lambda r: httpx.Response(500, json={}) if r.url.path.endswith("/users") else None
    )
    assert "may or may not" not in _run("list").output


def test_server_error_on_a_write_is_not_retried(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.overrides.append(
        lambda r: httpx.Response(503, json={}) if r.url.path.endswith(":suspend") else None
    )
    _person(monkeypatch, _Person())
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_OTHER
    assert len(server.calls("POST")) == 1


def test_server_error_with_a_too_long_retry_after_is_not_retried_early(server: _Server) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(503, headers={"Retry-After": "999"}, json={})
            if r.url.path.endswith("/users")
            else None
        )
    )
    result = _run("list")
    assert result.exit_code == EXIT_OTHER
    assert len(server.calls("GET")) == 1


def test_set_credentials_delete(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    gone: list[str] = []
    monkeypatch.setattr(
        op_users.app_secrets, "delete_app_secret", lambda _c, kind: gone.append(kind)
    )
    monkeypatch.setattr(op_users.app_secrets, "app_secret_still_vaulted", lambda _c, _k: False)
    _person(monkeypatch, _Person())
    result = _run("set-credentials", "--delete")
    assert result.exit_code == 0
    assert gone == [op_users.KEYCHAIN_CLIENT_ID, op_users.KEYCHAIN_CLIENT_SECRET]


def test_set_credentials_failure_text_is_fixed(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_c: Any, _k: Any, _v: str) -> None:
        raise op_users.SecretWriteError(f"leak {_SECRET}")

    monkeypatch.setattr(op_users.app_secrets, "write_app_secret", refuse)
    answers = iter([_ID, _SECRET])
    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(
            ask=lambda _p: "", ask_hidden=lambda _p: next(answers), write=lambda _t: None
        ),
    )
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER and "keychain" in result.output
    _no_secret(result.output)


def test_set_credentials_is_typed_hidden_and_vaulted(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved: dict[str, str] = {}
    monkeypatch.setattr(
        op_users.app_secrets,
        "write_app_secret",
        lambda _c, kind, value: saved.update({kind: value}),
    )
    answers = iter([_ID, _SECRET])
    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(
            ask=lambda _p: "", ask_hidden=lambda _p: next(answers), write=lambda _t: None
        ),
    )
    result = _run("set-credentials")
    assert result.exit_code == 0, result.output
    assert saved == {op_users.KEYCHAIN_CLIENT_ID: _ID, op_users.KEYCHAIN_CLIENT_SECRET: _SECRET}
    _no_secret(result.output)


def test_set_credentials_refuses_without_a_terminal(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person(monkeypatch, None)
    result = _run("set-credentials")
    assert result.exit_code == EXIT_USAGE and "own terminal window" in result.output
    assert _run("set-credentials", "--json").exit_code == EXIT_USAGE


def test_set_credentials_with_file_storage_says_why(
    server: _Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc"\ntoken_storage = "file"\n'
        f'onepassword_users_account_id = "{_ACCOUNT}"\n'
    )
    answers = iter([_ID, _SECRET])
    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(
            ask=lambda _p: "", ask_hidden=lambda _p: next(answers), write=lambda _t: None
        ),
    )
    result = _run("set-credentials")
    assert result.exit_code == EXIT_OTHER and "token_storage" in result.output
    _no_secret(result.output)


def test_state_with_control_characters_is_never_shown(server: _Server) -> None:
    server.users[0]["state"] = "ACTIVE\x1b]0;pwned\x07"
    result = _run("list")
    assert "\x1b" not in result.output and "UNSPECIFIED" in result.output


def test_suspend_needs_the_typed_email(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    person = _Person(answer="yes")
    _person(monkeypatch, person)
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_OTHER and "Not confirmed" in result.output
    assert server.calls("POST") == []
    shown = "\n".join(person.shown)
    assert _ACCOUNT in shown and "alex@example.com" in shown and "U1" in shown
    _no_secret(shown, result.output)


def test_suspend_with_an_app_that_has_no_suspend_scope_names_it(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.overrides.append(
        lambda r: (
            httpx.Response(403, json={"code": "permission_denied", "message": "m"})
            if r.url.path.endswith(":suspend")
            else None
        )
    )
    _person(monkeypatch, _Person())
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_AUTH
    assert "lacks the `users.suspend` scope (suspend user)" in result.output
    assert "create an app with it" in result.output
    assert server.users[0]["state"] == "ACTIVE"
    _no_secret(result.output)


def test_suspend_with_the_typed_email_changes_the_user(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person(monkeypatch, _Person())
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == 0, result.output
    assert "SUSPENDED" in result.output
    posts = server.calls("POST")
    assert [r.url.path for r in posts] == [f"/v1/accounts/{_ACCOUNT}/users/U1:suspend"]
    assert posts[0].content == b""
    _no_secret(result.output)


def test_the_budget_error_on_a_change_says_nothing_was_changed(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]

    def spend_then_reject(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith(":suspend"):
            return _reply_then_spend(clock, 401, {"code": "unauthenticated", "message": "m"})
        return None

    server.overrides.append(spend_then_reject)
    with pytest.raises(op_secrets.SecretError) as caught:
        _clocked(server, clock).change_state("U1", op_users.ACTION_SUSPEND)
    assert "may or may not" not in caught.value.message
    assert "nothing was changed" in (caught.value.hint or "")
    assert server.users[0]["state"] == "ACTIVE"


def test_timeout_on_a_write_says_it_may_have_applied(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith(":suspend"):
            raise httpx.ReadTimeout(_SECRET)
        return None

    server.overrides.append(boom)
    _person(monkeypatch, _Person())
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_OTHER
    assert "may or may not" in result.output
    _no_secret(result.output)
    assert len(server.calls("POST")) == 1


def test_token_request_shape(server: _Server) -> None:
    result = _run("list")
    assert result.exit_code == 0, result.output
    token = server.requests[0]
    assert (token.method, token.url.path) == ("POST", "/v1/oauth/token")
    assert token.url.host == "api.1password.com"
    expected = "Basic " + base64.b64encode(f"{_ID}:{_SECRET}".encode()).decode()
    assert token.headers["Authorization"] == expected
    assert token.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert token.content == b"grant_type=client_credentials"
    assert token.headers["User-Agent"].startswith("blumkin/")
    api = server.requests[1]
    assert api.headers["Authorization"] == f"Bearer {_TOKEN}"


def test_transport_error_text_is_not_shown(server: _Server) -> None:
    def boom(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users"):
            raise httpx.ConnectError(f"leak {_SECRET} {_TOKEN}")
        return None

    server.overrides.append(boom)
    result = _run("list")
    assert result.exit_code == EXIT_OTHER and "Could not reach" in result.output
    _no_secret(result.output)


def test_unexpected_exception_text_is_not_shown(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users"):
            raise RuntimeError(f"leak {_SECRET} {_TOKEN}")
        return None

    server.overrides.append(boom)
    result = _run("list")
    assert result.exit_code == EXIT_OTHER
    _no_secret(result.output)


def test_user_changed_while_confirming_is_not_changed(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = _Person()

    def ask(prompt: str) -> str:
        server.users[0]["state"] = "SUSPENDED"  # someone else got there first
        return "alex@example.com"

    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(ask=ask, ask_hidden=ask, write=person.shown.append),
    )
    result = _run("suspend", "alex@example.com")
    assert result.exit_code == EXIT_OTHER and "changed while you were confirming" in result.output
    assert server.calls("POST") == []


def test_user_shifted_across_pages_is_one_user(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def twice(request: httpx.Request) -> httpx.Response | None:
        if request.method == "GET" and request.url.path.endswith("/users"):
            page = request.url.params.get("page_token")
            rows = [_ALEX] if page is None else [_ALEX, _SAM]
            body: dict[str, Any] = {"results": rows}
            if page is None:
                body["next_page_token"] = "2"
            return httpx.Response(200, json=body)
        return None

    server.overrides.append(twice)
    assert [u["id"] for u in json.loads(_run("list", "--json").output)["users"]] == ["U1", "U2"]
    _person(monkeypatch, _Person())
    assert _run("suspend", "alex@example.com").exit_code == 0


_ACCOUNT = "WX52YXL2MVEPBK43P3R4XMWKXI"


_ALEX = {"id": "U1", "email": "alex@example.com", "display_name": "Alex", "state": "ACTIVE"}


_ID = "fake-client-id-not-real"


_PENDING = {"id": "U3", "email": "pat@example.com", "display_name": "Pat"}


class _Person:
    """A scripted person at a terminal."""

    def __init__(self, answer: str = "alex@example.com") -> None:
        self.answer = answer
        self.prompts: list[str] = []
        self.shown: list[str] = []

    def tty(self) -> op_secrets.Tty:
        def ask(prompt: str) -> str:
            self.prompts.append(prompt)
            return self.answer

        return op_secrets.Tty(ask=ask, ask_hidden=ask, write=self.shown.append)


_SAM = {"id": "U2", "email": "sam@example.com", "display_name": "Sam", "state": "SUSPENDED"}


_SECRET = "fake-client-secret/not+real"


class _Server:
    """A fake Users API: records every request, answers from a handler or the defaults."""

    def __init__(self, users: list[dict[str, Any]] | None = None, *, page: int = 100) -> None:
        self.users = [dict(u) for u in (users if users is not None else [_ALEX, _SAM])]
        self.page = page
        self.requests: list[httpx.Request] = []
        self.overrides: list[Callable[[httpx.Request], httpx.Response | None]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for override in self.overrides:
            reply = override(request)
            if reply is not None:
                return reply
        path = request.url.path
        if path == "/v1/oauth/token":
            return httpx.Response(200, json={"access_token": _TOKEN, "expires_in": 900})
        base = f"/v1/accounts/{_ACCOUNT}/users"
        if request.method == "GET" and path == base:
            start = int(request.url.params.get("page_token") or 0)
            listed = [u for u in self.users if u.get("state")]  # the API omits pending users
            chunk = listed[start : start + self.page]
            body: dict[str, Any] = {"results": chunk}
            if start + self.page < len(listed):
                body["next_page_token"] = str(start + self.page)
            return httpx.Response(200, json=body)
        for user in self.users:
            if path == f"{base}/{user['id']}":
                return httpx.Response(200, json=user)
            if path == f"{base}/{user['id']}:suspend":
                user["state"] = "SUSPENDED"
                return httpx.Response(200, json=user)
            if path == f"{base}/{user['id']}:reactivate":
                user["state"] = "ACTIVE"
                return httpx.Response(200, json=user)
        return httpx.Response(404, json={"code": "not_found", "message": "no"})

    def calls(self, method: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path != "/v1/oauth/token"]


_TOKEN = "fake-access-token-not-real"


class _Vault:
    """An in-memory keychain behind the app_secrets functions."""

    def __init__(self, items: dict[str, str] | None = None, *, fail_on: str | None = None) -> None:
        self.items = dict(items or {})
        self.fail_on = fail_on
        self.stays: set[str] = set()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def write(_c: Any, kind: str, value: str) -> None:
            if kind == self.fail_on and value != self.items.get(kind):
                self.fail_on = None
                raise op_users.SecretWriteError("no")
            self.items[kind] = value

        def delete(_c: Any, kind: str) -> None:
            if kind not in self.stays:
                self.items.pop(kind, None)

        monkeypatch.setattr(op_users.app_secrets, "write_app_secret", write)
        monkeypatch.setattr(op_users.app_secrets, "delete_app_secret", delete)
        monkeypatch.setattr(
            op_users.app_secrets, "_read_app_secret_or_raise", lambda _c, k: self.items.get(k)
        )
        monkeypatch.setattr(
            op_users.app_secrets, "app_secret_still_vaulted", lambda _c, k: k in self.items
        )


def _clocked(server: _Server, clock: list[float]) -> op_users.UsersClient:
    return op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        transport=httpx.MockTransport(server.handle),
    )


def _config_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_url: str) -> Any:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f'[profiles.default]\nclient_id = "abc"\nonepassword_users_account_id = "{_ACCOUNT}"\n'
        f'onepassword_users_base_url = "{base_url}"\n'
    )
    return load_config()


def _date_in(seconds: float) -> str:
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds), usegmt=True)


def _gzipped(payload: dict[str, Any]) -> bytes:
    return gzip.compress(json.dumps(payload).encode())


def _no_secret(*texts: str) -> None:
    for text in texts:
        for value in (_ID, _SECRET, _TOKEN, base64.b64encode(f"{_ID}:{_SECRET}".encode()).decode()):
            assert value not in text


def _person(monkeypatch: pytest.MonkeyPatch, person: _Person | None) -> None:
    monkeypatch.setattr(
        op_secrets, "real_tty", lambda **_kw: person.tty() if person is not None else None
    )


def _read_with_retry_after(server: _Server, value: str, status: int) -> list[float]:
    waits: list[float] = []
    hits: list[int] = []

    def limited(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/users") and not hits:
            hits.append(1)
            return httpx.Response(status, headers={"Retry-After": value}, json={})
        return None

    server.overrides.append(limited)
    client = op_users.UsersClient(
        "https://api.1password.com",
        _ACCOUNT,
        op_users.Credentials(_ID, _SECRET),
        sleep=waits.append,
        transport=httpx.MockTransport(server.handle),
    )
    try:
        client.list_users()
    except op_secrets.SecretError:
        waits.append(-1.0)  # gave up instead of retrying
    return waits


def _reply_then_spend(
    clock: list[float], status: int, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx.Response:
    """A reply that arrives whole, after which the command's whole time budget is spent."""
    body = json.dumps(payload).encode()

    class _Stream(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            yield body
            clock[0] += op_users.TOTAL_BUDGET_SECONDS

    return httpx.Response(status, headers=headers, stream=_Stream())


def _run(*args: str) -> Any:
    return CliRunner().invoke(main, ["onepassword", "users", *args])


def _typed(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([_ID, _SECRET])
    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(
            ask=lambda _p: "", ask_hidden=lambda _p: next(answers), write=lambda _t: None
        ),
    )
