"""`blumkin secret run|put|list` with a fake 1Password client (issue #957).

Nothing here reaches 1Password: the SDK client is replaced by an in-memory fake, and every secret
value is an obvious placeholder. The point of the tests is the rule behind the feature: no value
is ever printed, logged, passed on a command line or seen by the caller.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from blumkin import op_secrets
from blumkin.cli import main
from blumkin.config import (
    BlumkinConfig,
    MailSignatureConfig,
    PreferencesConfig,
    load_config,
)
from blumkin.exit_codes import EXIT_AUTH, EXIT_NOT_FOUND, EXIT_OTHER, EXIT_SUCCESS, EXIT_USAGE
from blumkin.providers.kind import ProviderKind

_FAKE_VALUE = "fake-value-not-a-secret"
_FAKE_TOKEN = "ops_fake-token-not-real"
_MASK = op_secrets.MASK


class _Obj:
    """A bare attribute bag standing in for an SDK model."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


class _FakeClient:
    """In-memory stand-in for the SDK client: one vault, a few items."""

    def __init__(self, *, resolve_error: Exception | None = None) -> None:
        self.created: list[Any] = []
        self.existing_titles = ["deploy key"]
        self.resolve_error = resolve_error
        self.resolved: list[str] = []
        outer = self

        class _Secrets:
            async def resolve(self, reference: str) -> str:
                outer.resolved.append(reference)
                if outer.resolve_error is not None:
                    raise outer.resolve_error
                return _FAKE_VALUE

        class _Items:
            async def create(self, params: Any) -> Any:
                outer.created.append(params)
                return _Obj(id="item-1", title=params.title)

            async def list(self, vault_id: str) -> list[Any]:
                assert vault_id == "vault-id-1"
                return [
                    _Obj(id=f"id-{n}", title=title, category="Password")
                    for n, title in enumerate(outer.existing_titles)
                ]

        class _Vaults:
            async def list(self) -> list[Any]:
                return [_Obj(id="vault-id-1", title="Engineering")]

        self.items = _Items()
        self.secrets = _Secrets()
        self.vaults = _Vaults()


class _FakeTty:
    """A scripted person at a terminal: what they see, what they type."""

    def __init__(self, *, answer: str = "yes", hidden: list[str] | None = None) -> None:
        self.answer = answer
        self.hidden = list(hidden if hidden is not None else [_FAKE_VALUE, _FAKE_VALUE])
        self.prompts: list[str] = []
        self.shown: list[str] = []

    def tty(self) -> op_secrets.Tty:
        def ask(prompt: str) -> str:
            self.prompts.append(prompt)
            return self.answer

        def ask_hidden(prompt: str) -> str:
            self.prompts.append(prompt)
            return self.hidden.pop(0)

        return op_secrets.Tty(ask=ask, ask_hidden=ask_hidden, write=self.shown.append)


def _config(*, vaults: tuple[str, ...] = ("Engineering",), account: str = "acct") -> BlumkinConfig:
    return BlumkinConfig(
        client_id="abc",
        config_dir=Path("unused"),
        default_tz="UTC",
        email="",
        files_scopes=False,
        google_oauth_client_file=None,
        graph_timeout_seconds=60.0,
        mail_signature=MailSignatureConfig(),
        onepassword_account=account,
        onepassword_vaults=vaults,
        preferences=PreferencesConfig(),
        profile="default",
        provider=ProviderKind.MICROSOFT,
        tags=(),
        tenant_id="brk.tech",
        wo1162425_scopes=False,
    )


def _factory(client: _FakeClient):
    async def build(_config: BlumkinConfig) -> _FakeClient:
        return client

    return build


def _write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str = "") -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(f'[profiles.default]\nclient_id = "abc"\n{extra}')
    monkeypatch.delenv(op_secrets.ENV_TOKEN, raising=False)


_ALLOW = 'onepassword_account = "a"\nonepassword_vaults = ["Engineering"]\n'


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: _FakeClient) -> None:
    async def connect(_config: BlumkinConfig) -> _FakeClient:
        return client

    monkeypatch.setattr(op_secrets, "_connect", connect)


def _put_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: Path | str, *extra: str
) -> tuple[Any, _FakeClient, _FakeTty]:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    script = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path), *extra))
    return result, client, script


_REFUSALS: dict[str, tuple[str, str]] = {
    "bad-name": ('{"1 bad": "' + _FAKE_VALUE + '"}', "not allowed"),
    "collision": ('{"API token": "a-dummy", "API_token": "b-dummy"}', "distinct"),
    "duplicate": (
        '{"password": "' + _FAKE_VALUE + '", "password": "x"}',
        "repeats a field name",
    ),
    "empty-object": ("{}", "one JSON object"),
    "empty-value": ('{"password": "  "}', "is empty"),
    "invalid-json": ('{"password": "' + _FAKE_VALUE, "not valid JSON"),
    "non-string": ('{"password": 12345}', "must be a string"),
    "not-object": (json.dumps([_FAKE_VALUE]), "one JSON object"),
    "oversize": (json.dumps({"password": "x" * (1 << 16)}), "larger than"),
}


def _secret_file(tmp_path: Path, body: str | None = None, *, mode: int = 0o600) -> Path:
    folder = tmp_path / "handover"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "secret.json"
    path.write_text(body if body is not None else json.dumps({"password": _FAKE_VALUE}))
    path.chmod(mode)
    return path


def _feed_all(masker: op_secrets.Masker, chunks: list[bytes]) -> bytes:
    return b"".join(masker.feed(chunk) for chunk in chunks) + masker.finish()


# --- config ------------------------------------------------------------------------------------


def test_config_reads_the_account_and_the_vault_allow_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path, monkeypatch, 'onepassword_account = "work"\nonepassword_vaults = ["A", "b"]\n'
    )
    config = load_config()
    assert config.onepassword_account == "work"
    assert config.onepassword_vaults == ("A", "b")


def test_config_defaults_to_no_vault_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch)
    config = load_config()
    assert config.onepassword_account == ""
    assert config.onepassword_vaults == ()


def test_a_malformed_vault_list_does_not_break_loading_but_refuses_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, "onepassword_vaults = [1]\n")
    config = load_config()  # reads and doctor must keep working
    assert config.onepassword_vaults == ()
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.check_vault_allowed(config, "Engineering")
    assert caught.value.kind == op_secrets.KIND_USAGE
    assert "onepassword_vaults" in caught.value.message


# --- auth --------------------------------------------------------------------------------------


def test_the_service_account_token_wins_over_the_desktop_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(op_secrets.ENV_TOKEN, _FAKE_TOKEN)
    assert op_secrets.auth_mode(_config()) == op_secrets.MODE_SERVICE_ACCOUNT


def test_the_desktop_account_is_used_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(op_secrets.ENV_TOKEN, raising=False)
    assert op_secrets.auth_mode(_config()) == op_secrets.MODE_DESKTOP


def test_no_sign_in_configured_is_an_auth_error_that_names_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(op_secrets.ENV_TOKEN, raising=False)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(op_secrets._connect(_config(account="")))
    assert caught.value.kind == op_secrets.KIND_AUTH
    assert op_secrets.ENV_TOKEN in (caught.value.hint or "")


def test_the_service_account_token_is_passed_to_the_sdk_and_redacted_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from onepassword.client import Client

    seen: dict[str, Any] = {}

    async def authenticate(cls: Any, auth: Any, integration_name: str, integration_version: str):
        seen["auth"] = auth
        raise Exception(f"bad token {_FAKE_TOKEN}")

    monkeypatch.setattr(Client, "authenticate", classmethod(authenticate))
    monkeypatch.setenv(op_secrets.ENV_TOKEN, _FAKE_TOKEN)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(op_secrets._connect(_config(account="")))
    assert seen["auth"] == _FAKE_TOKEN
    assert _FAKE_TOKEN not in caught.value.message
    assert "[masked]" in caught.value.message


def test_the_desktop_account_is_passed_to_the_sdk_without_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from onepassword.client import Client
    from onepassword.defaults import DesktopAuth

    seen: dict[str, Any] = {}
    fake = _FakeClient()

    async def authenticate(cls: Any, auth: Any, integration_name: str, integration_version: str):
        seen["auth"] = auth
        seen["name"] = integration_name
        return fake

    monkeypatch.setattr(Client, "authenticate", classmethod(authenticate))
    monkeypatch.delenv(op_secrets.ENV_TOKEN, raising=False)
    assert op_secrets.run_sync(op_secrets._connect(_config(account="my-account"))) is fake
    assert isinstance(seen["auth"], DesktopAuth)
    assert seen["auth"].account_name == "my-account"
    assert seen["name"] == "blumkin"


# --- the masker --------------------------------------------------------------------------------


def test_the_masker_replaces_a_value_in_one_chunk() -> None:
    masker = op_secrets.Masker(["hunter2"])
    assert _feed_all(masker, [b"pw=hunter2!\n"]) == b"pw=" + _MASK + b"!\n"


@pytest.mark.parametrize("step", [1, 2, 3, 5])
def test_the_masker_finds_a_value_split_across_any_chunking(step: int) -> None:
    data = b"before hunter2 after hunter2"
    chunks = [data[i : i + step] for i in range(0, len(data), step)]
    out = _feed_all(op_secrets.Masker(["hunter2"]), chunks)
    assert out == b"before " + _MASK + b" after " + _MASK
    assert b"hunter" not in out


def test_the_masker_merges_overlapping_values_without_leaving_a_fragment() -> None:
    out = _feed_all(op_secrets.Masker(["abcd", "cdef"]), [b"xx abcdef yy"])
    assert out == b"xx " + _MASK + b" yy"


def test_the_masker_masks_a_value_inside_a_longer_one_once() -> None:
    out = _feed_all(op_secrets.Masker(["abc", "abcdef"]), [b"[abcdef]"])
    assert out == b"[" + _MASK + b"]"


def test_the_masker_masks_overlapping_values_that_arrive_split() -> None:
    data = b"..abcdef.."
    chunks = [data[i : i + 1] for i in range(len(data))]
    assert _feed_all(op_secrets.Masker(["abcd", "cdef"]), chunks) == b".." + _MASK + b".."


def test_the_masker_ignores_an_empty_value_and_passes_the_stream_through() -> None:
    assert _feed_all(op_secrets.Masker([""]), [b"plain ", b"text"]) == b"plain text"
    assert _feed_all(op_secrets.Masker([]), [b"plain"]) == b"plain"


def test_the_masker_masks_the_json_and_percent_encoded_forms() -> None:
    value = 'pa"ss word/1'
    out = _feed_all(
        op_secrets.Masker([value]),
        [json.dumps({"k": value}).encode(), b" ", b"pa%22ss%20word%2F1"],
    )
    assert b"pa" not in out.replace(b"[masked]", b"")
    assert out.count(_MASK) == 2


def test_the_masker_does_not_delay_output_that_cannot_start_a_value() -> None:
    masker = op_secrets.Masker(["hunter2"])
    assert masker.feed(b"hello ") == b"hello "
    assert masker.feed(b"hun") == b""
    assert masker.feed(b"x") == b"hunx"


def test_the_masker_never_shows_a_value_in_its_repr() -> None:
    assert "hunter2" not in repr(op_secrets.Masker(["hunter2"]))


# --- running a command with secrets ------------------------------------------------------------


def _run(
    script: str, secrets: dict[str, str], *, base_env: dict[str, str] | None = None
) -> tuple[int, bytes, bytes]:
    out, err = io.BytesIO(), io.BytesIO()
    status = op_secrets.run_child(
        [sys.executable, "-c", script],
        secrets,
        base_env=base_env if base_env is not None else dict(os.environ),
        stdout=out,
        stderr=err,
    )
    return status, out.getvalue(), err.getvalue()


def test_run_child_sets_the_value_in_the_environment_and_masks_stdout_and_stderr() -> None:
    script = (
        "import os, sys; v = os.environ['TOKEN']; print('out', v); print('err', v, file=sys.stderr)"
    )
    status, out, err = _run(script, {"TOKEN": _FAKE_VALUE})
    assert status == 0
    assert out == b"out " + _MASK + b"\n"
    assert err == b"err " + _MASK + b"\n"
    assert _FAKE_VALUE.encode() not in out + err


def test_run_child_masks_a_value_the_child_prints_a_byte_at_a_time() -> None:
    script = (
        "import os, sys, time\n"
        "for ch in os.environ['TOKEN']:\n"
        "    sys.stdout.write(ch); sys.stdout.flush(); time.sleep(0.002)\n"
    )
    status, out, _ = _run(script, {"TOKEN": _FAKE_VALUE})
    assert status == 0
    assert out == _MASK


def test_run_child_returns_the_childs_exit_status() -> None:
    status, _, _ = _run("import sys; sys.exit(7)", {"TOKEN": _FAKE_VALUE})
    assert status == 7


def test_run_child_does_not_pass_the_sign_in_token_on() -> None:
    script = f"import os; print({op_secrets.ENV_TOKEN!r} in os.environ)"
    base = {**os.environ, op_secrets.ENV_TOKEN: _FAKE_TOKEN}
    _, out, _ = _run(script, {"TOKEN": _FAKE_VALUE}, base_env=base)
    assert out.strip() == b"False"


def test_run_child_keeps_the_value_out_of_the_childs_arguments() -> None:
    script = "import sys; print(' '.join(sys.argv))"
    _, out, _ = _run(script, {"TOKEN": _FAKE_VALUE})
    assert _FAKE_VALUE.encode() not in out


def test_run_child_reports_a_missing_program_without_a_value() -> None:
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_child(
            ["/no/such/program"],
            {"TOKEN": _FAKE_VALUE},
            base_env={},
            stdout=io.BytesIO(),
            stderr=io.BytesIO(),
        )
    assert caught.value.kind == op_secrets.KIND_NOT_FOUND
    assert _FAKE_VALUE not in caught.value.message


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "TOKEN",
        "1BAD=op://V/i/f",
        "TOKEN=nope",
        f"{op_secrets.ENV_TOKEN}=op://V/i/f",
        "A B=op://V/i/f",
    ],
)
def test_a_bad_env_spec_is_a_usage_error(spec: str) -> None:
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.parse_env_spec(spec)
    assert caught.value.kind == op_secrets.KIND_USAGE


def test_a_good_env_spec_splits_into_name_and_reference() -> None:
    assert op_secrets.parse_env_spec("TOKEN=op://Eng/item/field") == (
        "TOKEN",
        "op://Eng/item/field",
    )


def test_resolving_references_is_not_gated_by_the_vault_allow_list() -> None:
    client = _FakeClient()
    resolved = op_secrets.run_sync(
        op_secrets.resolve_references(
            _config(vaults=()), {"A": "op://Anywhere/item/field"}, factory=_factory(client)
        )
    )
    assert resolved == {"A": _FAKE_VALUE}


def test_secret_run_gives_the_command_the_value_and_masks_it_in_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    script = "import os; print('got', os.environ['TOKEN'])"
    result = CliRunner().invoke(
        main,
        [
            "secret",
            "run",
            "--env",
            "TOKEN=op://Anywhere/item/field",
            "--",
            sys.executable,
            "-c",
            script,
        ],
    )
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _FAKE_VALUE not in result.output
    assert "[masked]" in result.output


def test_secret_run_passes_on_the_childs_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    result = CliRunner().invoke(
        main,
        [
            "secret",
            "run",
            "--env",
            "T=op://V/i/f",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(9)",
        ],
    )
    assert result.exit_code == 9


def test_secret_run_starts_nothing_when_a_reference_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient(resolve_error=Exception("could not find it")))
    marker = tmp_path / "ran"
    script = f"open({str(marker)!r}, 'w').write('x')"
    result = CliRunner().invoke(
        main,
        ["secret", "run", "--env", "T=op://V/i/f", "--", sys.executable, "-c", script],
    )
    assert result.exit_code == EXIT_NOT_FOUND
    assert not marker.exists()


def test_secret_run_refuses_the_same_variable_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    result = CliRunner().invoke(
        main,
        ["secret", "run", "--env", "T=op://V/i/a", "--env", "T=op://V/i/b", "--", "true"],
    )
    assert result.exit_code == EXIT_USAGE
    assert client.resolved == []


def test_secret_run_disables_core_dumps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import resource

    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    calls: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(resource, "setrlimit", lambda which, limits: calls.append((which, limits)))
    CliRunner().invoke(
        main, ["secret", "run", "--env", "T=op://V/i/f", "--", sys.executable, "-c", "pass"]
    )
    assert (resource.RLIMIT_CORE, (0, 0)) in calls


# --- get is gone -------------------------------------------------------------------------------


def test_there_is_no_secret_get_command_that_could_print_a_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    result = CliRunner().invoke(main, ["secret", "get", "op://Engineering/item/field"])
    assert result.exit_code == EXIT_USAGE
    assert _FAKE_VALUE not in result.output
    assert client.resolved == []
    assert not hasattr(op_secrets, "get_secret")


# --- list --------------------------------------------------------------------------------------


def test_list_returns_titles_ids_and_categories_only_and_is_not_gated() -> None:
    client = _FakeClient()
    items = op_secrets.run_sync(
        op_secrets.list_items(_config(vaults=()), "Engineering", factory=_factory(client))
    )
    assert items == [{"category": "Password", "id": "id-0", "title": "deploy key"}]


def test_list_of_an_unknown_vault_is_not_found() -> None:
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.list_items(_config(), "Missing", factory=_factory(_FakeClient()))
        )
    assert caught.value.kind == op_secrets.KIND_NOT_FOUND


def test_secret_list_json_names_items_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, 'onepassword_account = "a"\n')
    _patch_client(monkeypatch, _FakeClient())
    result = CliRunner().invoke(main, ["secret", "list", "--vault", "Engineering", "--json"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert json.loads(result.output)["items"] == [
        {"category": "Password", "id": "id-0", "title": "deploy key"}
    ]


# --- put: a person at a terminal ---------------------------------------------------------------


def test_put_shows_the_plan_requires_yes_and_asks_each_value_twice() -> None:
    script = _FakeTty()
    fields = op_secrets.collect_put_values(
        script.tty(), vault="Engineering", title="api", category="password", names=["password"]
    )
    assert fields == [("password", _FAKE_VALUE)]
    shown = "\n".join(script.shown)
    assert "Engineering" in shown and "api" in shown and "password" in shown
    assert _FAKE_VALUE not in shown
    assert not any(_FAKE_VALUE in prompt for prompt in script.prompts)
    assert script.prompts[0] == "Create this item? [y/N]: "
    assert len(script.prompts) == 3


@pytest.mark.parametrize("answer", ["", "n", "no", "YES!", "yes please"])
def test_put_without_a_yes_stops_before_any_value_is_asked(answer: str) -> None:
    script = _FakeTty(answer=answer)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.collect_put_values(
            script.tty(), vault="Engineering", title="t", category="password", names=["password"]
        )
    assert caught.value.kind == op_secrets.KIND_ABORTED
    assert len(script.prompts) <= 3  # a muddled answer is asked again, then counts as no
    assert not any(prompt.startswith("Value for") for prompt in script.prompts)


@pytest.mark.parametrize("answer", ["y", "Y", "yes"])
def test_put_accepts_y_or_yes_and_enter_alone_is_no(answer: str) -> None:
    script = _FakeTty(answer=answer)
    fields = op_secrets.collect_put_values(
        script.tty(), vault="V", title="t", category="password", names=["password"]
    )
    assert fields == [("password", _FAKE_VALUE)]


def test_put_refuses_two_entries_that_differ_and_an_empty_value() -> None:
    differ = _FakeTty(hidden=["one-value", "other-value"])
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.collect_put_values(
            differ.tty(), vault="V", title="t", category="password", names=["password"]
        )
    assert caught.value.kind == op_secrets.KIND_USAGE
    assert "one-value" not in caught.value.message
    empty = _FakeTty(hidden=["  "])
    with pytest.raises(op_secrets.SecretError):
        op_secrets.collect_put_values(
            empty.tty(), vault="V", title="t", category="password", names=["password"]
        )


def test_put_creates_one_concealed_item_and_returns_no_value() -> None:
    client = _FakeClient()
    result = op_secrets.run_sync(
        op_secrets.put_secret(
            _config(),
            "Engineering",
            "api",
            [("password", _FAKE_VALUE)],
            factory=_factory(client),
        )
    )
    assert result.item_id == "item-1"
    assert result.vault == "Engineering"
    assert result.fields == ("password",)
    assert _FAKE_VALUE not in repr(result)
    (params,) = client.created
    assert params.vault_id == "vault-id-1"
    assert params.category.value == "Password"
    (field,) = params.fields
    assert field.id == "password"
    assert field.field_type.value == "Concealed"
    assert field.value == _FAKE_VALUE


def test_put_never_overwrites_an_item_with_the_same_title() -> None:
    client = _FakeClient()
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.put_secret(
                _config(),
                "Engineering",
                "deploy key",
                [("password", _FAKE_VALUE)],
                factory=_factory(client),
            )
        )
    assert caught.value.kind == op_secrets.KIND_USAGE
    assert client.created == []
    assert _FAKE_VALUE not in caught.value.message


def test_put_is_gated_by_the_vault_allow_list_with_an_exact_match() -> None:
    client = _FakeClient()
    for config in (_config(vaults=()), _config(vaults=("engineering",))):
        with pytest.raises(op_secrets.SecretError) as caught:
            op_secrets.run_sync(
                op_secrets.put_secret(
                    config, "Engineering", "t", [("password", "x")], factory=_factory(client)
                )
            )
        assert caught.value.kind == op_secrets.KIND_USAGE
    assert client.created == []


def test_put_with_several_fields_makes_a_slug_id_per_field() -> None:
    client = _FakeClient()
    op_secrets.run_sync(
        op_secrets.put_secret(
            _config(),
            "Engineering",
            "api",
            [("API token", "fake-1"), ("secret", "fake-2")],
            category="apicredentials",
            factory=_factory(client),
        )
    )
    (params,) = client.created
    assert [field.id for field in params.fields] == ["api_token", "secret"]


@pytest.mark.parametrize(
    ("title", "fields", "category"),
    [
        ("", [("password", "x")], "password"),
        ("t", [], "password"),
        ("t", [("1bad", "x")], "password"),
        ("t", [("a", "x"), ("A", "y")], "password"),
        ("t", [("API token", "x"), ("API_token", "y")], "password"),
        ("t", [("password", "x")], "nonsense"),
    ],
)
def test_put_refuses_bad_input_before_any_client_is_built(
    title: str, fields: list[tuple[str, str]], category: str
) -> None:
    client = _FakeClient()
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.put_secret(
                _config(), "Engineering", title, fields, category=category, factory=_factory(client)
            )
        )
    assert caught.value.kind == op_secrets.KIND_USAGE
    assert client.created == []


def test_put_failure_text_never_carries_the_value_even_for_overlapping_values() -> None:
    client = _FakeClient()

    async def boom(params: Any) -> Any:
        raise Exception(f"rejected {_FAKE_VALUE}-long and {_FAKE_VALUE} for item")

    client.items.create = boom  # type: ignore[method-assign]
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.put_secret(
                _config(),
                "Engineering",
                "api",
                [("a", _FAKE_VALUE), ("b", _FAKE_VALUE + "-long")],
                factory=_factory(client),
            )
        )
    assert _FAKE_VALUE not in caught.value.message
    assert "[masked]" in caught.value.message


def test_a_put_that_times_out_says_the_item_may_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(op_secrets, "TIMEOUT_SECONDS", 0.05)
    client = _FakeClient()

    async def slow(params: Any) -> Any:
        await asyncio.sleep(5)

    client.items.create = slow  # type: ignore[method-assign]
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.put_secret(
                _config(), "Engineering", "api", [("password", "x")], factory=_factory(client)
            ),
            wrote=True,
        )
    assert "may or may not have been created" in caught.value.message
    assert "secret list" in (caught.value.hint or "")


# --- put: the command refuses anything but a person at a terminal ------------------------------


def _put_args(*extra: str) -> list[str]:
    return ["secret", "put", "--vault", "Engineering", "--title", "api", *extra]


def test_secret_put_refuses_a_non_tty_and_tells_the_agent_to_ask_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    result = CliRunner().invoke(main, _put_args("--json"), input=_FAKE_VALUE + "\n")
    assert result.exit_code == EXIT_USAGE
    payload = json.loads(result.output)
    assert payload["error"] == "human_required"
    assert "blumkin --profile default secret put --vault Engineering --title api" in payload["hint"]
    assert _FAKE_VALUE not in result.output
    assert client.created == []


@pytest.mark.parametrize("extra", [["--stdin"], ["--value", _FAKE_VALUE]])
def test_secret_put_refuses_stdin_and_an_argument_even_at_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    result = CliRunner().invoke(main, _put_args("--json", *extra))
    assert result.exit_code == EXIT_USAGE
    assert json.loads(result.output)["error"] == "human_required"
    assert client.created == []
    assert _FAKE_VALUE not in result.output


def test_secret_put_at_a_terminal_confirms_then_creates_and_prints_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    script = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args("--json"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert _FAKE_VALUE not in result.output
    payload = json.loads(result.output)
    assert payload["id"] == "item-1" and payload["fields"] == ["password"]
    assert client.created[0].fields[0].value == _FAKE_VALUE


def test_secret_put_declined_at_the_terminal_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    script = _FakeTty(answer="no")
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args("--json"))
    assert result.exit_code == EXIT_OTHER
    assert json.loads(result.output)["error"] == "aborted"
    assert client.created == []
    assert len(script.prompts) == 1


def test_secret_put_refuses_an_unlisted_vault_before_asking_for_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, 'onepassword_account = "a"\n')
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    script = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args("--json"))
    assert result.exit_code == EXIT_USAGE
    assert script.prompts == []
    assert client.created == []


def test_secret_put_documents_only_the_file_option_that_takes_values() -> None:
    command = main.commands["secret"].commands["put"]  # type: ignore[attr-defined]
    visible = {
        opt
        for param in command.params
        if not getattr(param, "hidden", False)
        for opt in getattr(param, "opts", [])
    }
    assert {"--stdin", "--value", "--password"}.isdisjoint(visible)
    assert {"--from-file", "--keep-file"} <= visible


def test_without_a_real_terminal_the_person_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert op_secrets.real_tty() is None
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert op_secrets.real_tty() is None  # both ends must be a terminal
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    assert op_secrets.real_tty() is None  # the plan and prompts go to stderr: it must be one too


# --- nothing carries a value -------------------------------------------------------------------


def test_a_locked_desktop_session_exits_with_the_auth_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class DesktopSessionExpiredException(Exception):
        pass

    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient(resolve_error=DesktopSessionExpiredException("locked")))
    result = CliRunner().invoke(main, ["secret", "run", "--env", "T=op://V/i/f", "--", "true"])
    assert result.exit_code == EXIT_AUTH


def test_the_error_types_never_hold_a_value() -> None:
    err = op_secrets.SecretError(op_secrets.KIND_FAILED, "boom")
    assert _FAKE_VALUE not in repr(err) + str(err)
    result = op_secrets.PutResult(
        category="password", fields=("a",), item_id="i", title="t", vault="v", vault_id="vid"
    )
    assert _FAKE_VALUE not in repr(result)


def test_a_slow_answer_fails_fast_instead_of_hanging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(op_secrets, "TIMEOUT_SECONDS", 0.05)

    class _Slow(_FakeClient):
        def __init__(self) -> None:
            super().__init__()

            class _Secrets:
                async def resolve(self, reference: str) -> str:
                    await asyncio.sleep(5)
                    return _FAKE_VALUE

            self.secrets = _Secrets()

    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.resolve_references(_config(), {"A": "op://V/i/f"}, factory=_factory(_Slow()))
        )
    assert caught.value.kind == op_secrets.KIND_FAILED
    assert "did not answer" in caught.value.message


def test_a_call_that_blocks_the_event_loop_still_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(op_secrets, "HARD_TIMEOUT_SECONDS", 0.1)

    async def blocked() -> str:
        time.sleep(0.6)  # a native call that never yields: asyncio's own timeout cannot fire
        return "late"

    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(blocked())
    assert caught.value.kind == op_secrets.KIND_FAILED


# --- the optional extra ------------------------------------------------------------------------


def test_without_the_sdk_the_command_names_the_extra_to_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    _write_config(tmp_path, monkeypatch, _ALLOW)
    real_import = builtins.__import__

    def deny(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("onepassword"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny)
    result = CliRunner().invoke(main, ["secret", "list", "--vault", "Engineering", "--json"])
    assert result.exit_code == EXIT_OTHER
    assert json.loads(result.output)["error"] == "missing_extra"
    assert "onepassword" in result.output


def test_blumkin_starts_without_importing_the_sdk() -> None:
    code = "import blumkin.cli, sys; sys.exit(1 if 'onepassword' in sys.modules else 0)"
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, check=False)
    assert done.returncode == 0, done.stderr.decode()


# --- secret copy: the human-only clipboard path ------------------------------------------------


class _FakePasteboard:
    """A pasteboard in memory: a change count, and a helper that runs when the test says so."""

    def __init__(
        self, *, fail_write: bool = False, fail_helper: bool = False, not_started: bool = False
    ) -> None:
        self.not_started = not_started
        self.content: str | None = None
        self.count = 0
        self.fail_helper = fail_helper
        self.fail_write = fail_write
        self.helper: tuple[int, float] | None = None
        self.cleared_now = False
        self.concealed = False

    def clear_if_unchanged(self, count: int | None, *, wait: bool, seconds: float = 0) -> bool:
        assert count is not None or wait
        if wait:
            if count is None or count == self.count:
                self.cleared_now = True
                self.content = None
                return True
            return False
        if self.fail_helper:
            raise OSError("no helper")
        assert count is not None
        self.helper = (count, seconds)
        return False

    def copy_elsewhere(self, text: str) -> None:
        self.content, self.count, self.concealed = text, self.count + 1, False

    def run_helper(self) -> None:
        assert self.helper is not None
        if self.helper[0] == self.count:
            self.content = None

    def write_concealed(self, value: str) -> int:
        if self.not_started:
            return op_secrets.WRITE_NOT_STARTED
        if self.fail_write:
            return op_secrets.WRITE_UNKNOWN
        self.content, self.count, self.concealed = value, self.count + 1, True
        return self.count


def _as_person(monkeypatch: pytest.MonkeyPatch, board: _FakePasteboard, *, macos: bool = True):
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    monkeypatch.setattr(op_secrets, "is_macos", lambda: macos)
    monkeypatch.setattr(op_secrets, "MacPasteboard", lambda *a, **k: board)


def test_secret_copy_refuses_a_non_tty_and_tells_the_agent_to_ask_the_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client, board = _FakeClient(), _FakePasteboard()
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "is_macos", lambda: True)
    monkeypatch.setattr(op_secrets, "MacPasteboard", lambda *a, **k: board)
    result = CliRunner().invoke(main, ["secret", "copy", "op://V/item/password"])
    assert result.exit_code == EXIT_USAGE
    assert "person at a terminal" in result.output
    assert "blumkin secret copy op://VAULT/ITEM/FIELD" in result.output
    assert client.resolved == []
    assert board.content is None


def test_secret_copy_refuses_outside_macos_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client, board = _FakeClient(), _FakePasteboard()
    _patch_client(monkeypatch, client)
    _as_person(monkeypatch, board, macos=False)
    result = CliRunner().invoke(main, ["secret", "copy", "op://V/item/password"])
    assert result.exit_code == EXIT_USAGE
    assert "macOS only" in result.output
    assert client.resolved == [] and board.content is None


def test_secret_copy_writes_the_value_concealed_and_prints_only_the_field_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    board = _FakePasteboard()
    _patch_client(monkeypatch, _FakeClient())
    _as_person(monkeypatch, board)
    result = CliRunner().invoke(main, ["secret", "copy", "op://V/item/password"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert board.content == _FAKE_VALUE and board.concealed
    assert _FAKE_VALUE not in result.output
    assert "'password'" in result.output and "30 seconds" in result.output
    assert board.helper == (1, 30)


def test_the_helper_clears_only_when_nothing_else_was_copied() -> None:
    board = _FakePasteboard()
    config = _config()
    op_secrets.copy_reference(
        config,
        "op://V/item/f",
        board,
        factory=_factory(_FakeClient()),
    )
    board.copy_elsewhere("something the user copied later")
    board.run_helper()
    assert board.content == "something the user copied later"
    op_secrets.copy_reference(
        config,
        "op://V/item/f",
        board,
        factory=_factory(_FakeClient()),
    )
    board.run_helper()
    assert board.content is None


@pytest.mark.parametrize("seconds", [op_secrets.CLEAR_AFTER_MIN, op_secrets.CLEAR_AFTER_MAX])
def test_clear_after_accepts_its_bounds(seconds: int) -> None:
    board = _FakePasteboard()
    op_secrets.copy_reference(
        _config(),
        "op://V/item/f",
        board,
        clear_after=seconds,
        factory=_factory(_FakeClient()),
    )
    assert board.helper == (1, seconds)


@pytest.mark.parametrize("seconds", [0, 4, 121, -1])
def test_clear_after_outside_its_bounds_is_refused_before_anything_is_resolved(
    seconds: int,
) -> None:
    client, board = _FakeClient(), _FakePasteboard()
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.copy_reference(
            _config(),
            "op://V/item/f",
            board,
            clear_after=seconds,
            factory=_factory(client),
        )
    assert caught.value.kind == op_secrets.KIND_USAGE
    assert client.resolved == [] and board.content is None


@pytest.mark.parametrize("seconds", ["4", "121"])
def test_the_command_rejects_clear_after_outside_its_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: str
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    result = CliRunner().invoke(main, ["secret", "copy", "op://V/item/f", "--clear-after", seconds])
    assert result.exit_code == EXIT_USAGE


def test_a_failed_clipboard_write_copies_nothing_and_says_nothing_about_the_value() -> None:
    board = _FakePasteboard(fail_write=True)
    board.content = "left over from a write that may have happened"
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.copy_reference(
            _config(),
            "op://V/item/f",
            board,
            factory=_factory(_FakeClient()),
        )
    assert caught.value.kind == op_secrets.KIND_FAILED
    assert _FAKE_VALUE not in caught.value.message
    assert board.helper is None
    assert not board.cleared_now  # an uncertain write is warned about, never cleared blind
    assert "clear it yourself" in caught.value.message


def test_a_write_tool_that_never_started_leaves_the_clipboard_alone() -> None:
    board = _FakePasteboard(not_started=True)
    board.content = "what the user had copied before"
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.copy_reference(
            _config(), "op://V/item/f", board, factory=_factory(_FakeClient())
        )
    assert caught.value.kind == op_secrets.KIND_FAILED
    assert not board.cleared_now
    assert board.content == "what the user had copied before"


def test_secret_run_has_no_json_form_and_resolves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    called: list[str] = []
    monkeypatch.setattr(
        op_secrets, "resolve_references", lambda *a, **k: called.append("resolve") or None
    )
    result = CliRunner().invoke(
        main, ["--json", "secret", "run", "--env", "T=op://V/i/f", "--", "echo", "ready"]
    )
    assert result.exit_code == EXIT_USAGE
    assert not called
    assert "ready" not in result.stdout


def test_the_copy_refusal_hint_never_echoes_the_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: None)
    result = CliRunner().invoke(main, ["secret", "copy", "hunter2-not-a-reference"])
    assert "hunter2" not in result.output
    assert "op://VAULT/ITEM/FIELD" in result.output


def test_the_masker_keeps_matching_across_a_forced_flush() -> None:
    masker = op_secrets.Masker(["aa", "aXYZ"])
    out = masker.feed(b"a" * (op_secrets.MAX_HELD_BYTES + 1)) + masker.feed(b"a")
    out += masker.feed(b"XYZ") + masker.finish()
    assert b"XYZ" not in out
    assert out.replace(b"[masked]", b"") == b""


def test_the_pumps_share_one_deadline_and_write_nothing_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(op_secrets, "PUMP_GRACE_SECONDS", 0.5)
    out, err = io.BytesIO(), io.BytesIO()
    started = time.monotonic()
    status = op_secrets.run_child(
        ["sh", "-c", "(sleep 3; echo late; echo late >&2) & echo early; exit 0"],
        {"T": _FAKE_VALUE},
        base_env=dict(os.environ),
        stdout=out,
        stderr=err,
    )
    assert status == 0
    assert time.monotonic() - started < 2.0  # one 0.5 s deadline, not 0.5 s per stream
    assert b"early" in out.getvalue()
    time.sleep(0.2)
    assert b"late" not in out.getvalue() + err.getvalue()


def test_a_child_that_ignores_sigterm_is_killed_after_a_bounded_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(op_secrets, "TERMINATE_GRACE_SECONDS", 0.3)
    real_wait = subprocess.Popen.wait
    calls = {"n": 0}

    def interrupting_wait(self: Any, timeout: float | None = None) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        return real_wait(self, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", interrupting_wait)
    started = time.monotonic()
    status = op_secrets.run_child(
        ["sh", "-c", "trap '' TERM; while :; do sleep 0.1; done"],
        {"T": _FAKE_VALUE},
        base_env=dict(os.environ),
        stdout=io.BytesIO(),
        stderr=io.BytesIO(),
    )
    assert time.monotonic() - started < 5.0
    assert status != 0


def test_the_clearing_helper_must_acknowledge_before_expiry_is_promised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Silent:
        stdout = io.BytesIO(b"")  # closes without ever saying ready

        def kill(self) -> None: ...
        def wait(self) -> int:
            return 0

    monkeypatch.setattr(op_secrets.subprocess, "Popen", lambda *a, **k: _Silent())
    monkeypatch.setattr(op_secrets.select, "select", lambda r, w, x, t: (r, [], []))
    with pytest.raises(subprocess.SubprocessError):
        op_secrets.MacPasteboard("t").clear_if_unchanged(1, wait=False, seconds=30)


def test_a_pasteboard_setter_that_returns_false_fails_the_write() -> None:
    script = op_secrets._WRITE_SCRIPT
    assert script.count("&&") == 3 and "return 'failed'" in script  # every write is checked
    assert script.count("writeObjects") == 1  # text and markers go out in one call
    assert "pb.setStringForType" not in script  # never the text alone on the pasteboard


def test_if_the_clearing_helper_cannot_start_the_clipboard_is_cleared_at_once() -> None:
    board = _FakePasteboard(fail_helper=True)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.copy_reference(
            _config(),
            "op://V/item/f",
            board,
            factory=_factory(_FakeClient()),
        )
    assert board.cleared_now and board.content is None
    assert _FAKE_VALUE not in caught.value.message


def test_the_value_goes_to_the_pasteboard_tool_on_stdin_and_never_in_its_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        seen["run"] = (command, kwargs)
        return subprocess.CompletedProcess(command, 0, stdout=b"7\n", stderr=b"")

    class _Helper:
        stdout = io.BytesIO(b"ready\n")

    def fake_popen(command: list[str], **kwargs: Any) -> Any:
        seen["popen"] = (command, kwargs)
        return _Helper()

    monkeypatch.setattr(op_secrets.select, "select", lambda r, w, x, t: (r, [], []))

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    board = op_secrets.MacPasteboard("name")
    assert board.write_concealed(_FAKE_VALUE) == 7
    board.clear_if_unchanged(7, wait=False, seconds=30)
    run_command, run_kwargs = seen["run"]
    popen_command, popen_kwargs = seen["popen"]
    assert run_kwargs["input"] == _FAKE_VALUE.encode()
    assert not any(_FAKE_VALUE in part for part in run_command + popen_command)
    assert popen_command[-4:] == ["name", "7", "30", "ack"]
    assert popen_kwargs["start_new_session"] is True


def test_the_scripts_set_both_concealed_markers_and_carry_no_value() -> None:
    for marker in op_secrets.PASTEBOARD_MARKERS:
        assert marker in op_secrets._WRITE_SCRIPT
    assert "readDataToEndOfFile" in op_secrets._WRITE_SCRIPT  # the value arrives on stdin
    assert _FAKE_VALUE not in op_secrets._WRITE_SCRIPT + op_secrets._CLEAR_SCRIPT


_read_script = """
ObjC.import('AppKit');
function run(argv) {
  var pb = $.NSPasteboard.pasteboardWithName(argv[0]);
  var s = pb.stringForType('public.utf8-plain-text');
  return JSON.stringify({count: Number(pb.changeCount), types: ObjC.deepUnwrap(pb.types),
                         has: !!ObjC.unwrap(s)});
}
"""


def _peek(name: str) -> dict[str, Any]:
    done = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", _read_script, name],
        capture_output=True,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs the macOS pasteboard")
def test_on_a_real_named_pasteboard_the_markers_are_set_and_a_changed_board_is_kept() -> None:
    name = f"blumkin-test-{os.getpid()}"
    board = op_secrets.MacPasteboard(name)
    count = board.write_concealed(_FAKE_VALUE)
    seen = _peek(name)
    assert seen["has"] and seen["count"] == count
    assert set(op_secrets.PASTEBOARD_MARKERS) <= set(seen["types"])
    # Something else is copied meanwhile: the clear for the earlier count must leave it alone.
    newer = board.write_concealed(_FAKE_VALUE + "-newer")
    board.clear_if_unchanged(count, wait=True)
    assert _peek(name)["has"] and _peek(name)["count"] == newer
    # The count still matches: now it is cleared.
    board.clear_if_unchanged(newer, wait=True)
    assert not _peek(name)["has"]


# --- review follow-ups: robustness -------------------------------------------------------------


def test_a_sink_that_fails_does_not_leave_the_child_blocked_on_a_full_pipe() -> None:
    class _Broken(io.BytesIO):
        def write(self, data: Any) -> int:
            raise BrokenPipeError

    script = "import sys; sys.stdout.write('x' * 2_000_000); sys.stdout.flush()"
    status = op_secrets.run_child(
        [sys.executable, "-c", script],
        {"T": _FAKE_VALUE},
        base_env=dict(os.environ),
        stdout=_Broken(),
        stderr=io.BytesIO(),
    )
    assert status == 0


def test_an_endless_run_of_overlapping_matches_cannot_grow_the_buffer_without_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(op_secrets, "MAX_HELD_BYTES", 64)
    masker = op_secrets.Masker(["aa"])
    emitted = 0
    for _ in range(50):
        emitted += len(masker.feed(b"a" * 40))
    assert emitted > 0
    assert len(masker._buffer) <= 200  # bounded, though the run never ends


def test_stray_arguments_to_put_are_refused_without_being_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    stray = "accidental-secret-value"
    result = CliRunner().invoke(main, _put_args(stray, "--password", stray))
    assert result.exit_code == EXIT_USAGE
    assert stray not in result.output


def test_the_pasteboard_tool_does_not_inherit_the_sign_in_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, stdout=b"3\n", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv(op_secrets.ENV_TOKEN, _FAKE_TOKEN)
    board = op_secrets.MacPasteboard("name")
    board.write_concealed(_FAKE_VALUE)
    board.clear_if_unchanged(3, wait=True)
    board.clear_if_unchanged(None, wait=True)
    assert len(seen) == 3
    assert all(op_secrets.ENV_TOKEN not in env for env in seen)


def test_secret_copy_json_carries_the_field_and_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    board = _FakePasteboard()
    _patch_client(monkeypatch, _FakeClient())
    _as_person(monkeypatch, board)
    result = CliRunner().invoke(main, ["--json", "secret", "copy", "op://V/item/password"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert json.loads(result.output) == {"clears_in_seconds": 30, "field": "password", "ok": True}


# --- review follow-ups: contracts --------------------------------------------------------------


def test_a_reference_without_a_field_is_a_usage_error() -> None:
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.parse_reference("op://Vault/item")
    assert caught.value.kind == op_secrets.KIND_USAGE


def test_the_missing_extra_is_reported_before_a_missing_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    real_import = builtins.__import__

    def deny(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("onepassword"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny)
    monkeypatch.delenv(op_secrets.ENV_TOKEN, raising=False)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(op_secrets._connect(_config(account="")))
    assert caught.value.kind == op_secrets.KIND_UNAVAILABLE


def test_the_interactive_text_goes_to_stderr_so_json_on_stdout_stays_valid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    tty = op_secrets.real_tty()
    assert tty is not None
    tty.write("plan line")
    assert tty.ask("Type yes: ") == "yes"
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "plan line" in captured.err and "Type yes: " in captured.err


@pytest.mark.parametrize("failure", [OSError("gone"), subprocess.TimeoutExpired("osascript", 30)])
def test_a_clear_that_itself_fails_still_ends_in_a_value_free_secret_error(
    failure: Exception,
) -> None:
    class _Stubborn(_FakePasteboard):
        def clear_if_unchanged(self, count: int | None, *, wait: bool, seconds: float = 0) -> bool:
            raise failure

        def write_concealed(self, value: str) -> int:
            return -1 if self.fail_write else super().write_concealed(value)

    for board in (_Stubborn(fail_write=True), _Stubborn()):
        with pytest.raises(op_secrets.SecretError) as caught:
            op_secrets.copy_reference(
                _config(), "op://V/item/f", board, factory=_factory(_FakeClient())
            )
        assert caught.value.kind == op_secrets.KIND_FAILED
        assert "yourself" in caught.value.message.lower()
        assert _FAKE_VALUE not in caught.value.message


def test_a_clear_whose_tool_exits_non_zero_is_not_reported_as_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    failing = shutil.which("false")
    assert failing is not None
    monkeypatch.setattr(op_secrets, "OSASCRIPT", failing)
    board = op_secrets.MacPasteboard("name")
    with pytest.raises(subprocess.CalledProcessError):
        board.clear_if_unchanged(1, wait=True)
    assert op_secrets._cleared_now(board, None) == op_secrets.FAILED


def test_a_token_with_stray_whitespace_is_still_redacted_from_a_sign_in_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from onepassword.client import Client

    async def authenticate(cls: Any, auth: Any, integration_name: str, integration_version: str):
        raise Exception(f"rejected {auth}")

    monkeypatch.setattr(Client, "authenticate", classmethod(authenticate))
    monkeypatch.setenv(op_secrets.ENV_TOKEN, f"  {_FAKE_TOKEN}\n")
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(op_secrets._connect(_config(account="")))
    assert _FAKE_TOKEN not in caught.value.message


def test_the_ask_the_user_hint_keeps_the_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    result = CliRunner().invoke(
        main, _put_args("--field", "token", "--category", "apicredentials", "--json")
    )
    hint = json.loads(result.output)["hint"]
    assert "--field token" in hint and "--category apicredentials" in hint


def test_the_masker_covers_the_common_percent_encodings() -> None:
    from urllib.parse import quote, quote_plus

    value = "pa ss/1+x"
    forms = [
        quote(value),
        quote(value, safe=""),
        quote_plus(value),
        quote(value).lower(),
    ]
    for form in forms:
        out = _feed_all(op_secrets.Masker([value]), [form.encode()])
        assert out == _MASK, form


def test_a_background_process_holding_the_pipe_does_not_keep_run_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(op_secrets, "PUMP_GRACE_SECONDS", 0.2)
    script = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)']); "
        "print('parent done')"
    )
    started = time.monotonic()
    status, out, _ = _run(script, {"TOKEN": _FAKE_VALUE})
    assert status == 0
    assert b"parent done" in out
    assert time.monotonic() - started < 3.5


def test_two_vaults_with_one_title_are_refused_and_an_id_still_works() -> None:
    class _Client:
        class vaults:
            @staticmethod
            async def list() -> list[Any]:
                return [_Obj(id="id-1", title="Shared"), _Obj(id="id-2", title="Shared")]

    with pytest.raises(op_secrets.SecretError) as caught:
        asyncio.run(op_secrets._resolve_vault(_Client(), "Shared"))
    assert "id-1" in (caught.value.hint or "") and "id-2" in (caught.value.hint or "")
    # a write needs the id in the allow-list too: a listed title cannot allow either vault
    assert "onepassword_vaults" in (caught.value.hint or "")
    assert "secret share" in (caught.value.hint or "")  # shared by put and share
    assert asyncio.run(op_secrets._resolve_vault(_Client(), "id-2")) == ("id-2", "Shared")


def test_error_text_masks_encoded_and_overlapping_values() -> None:
    text = 'bad {"k": "pa\\"ss"} and abcd then bcde'
    out = op_secrets._scrubbed(text, ['pa"ss', "abcd", "bcde"])
    assert out.replace("[masked]", "") == 'bad {"k": ""} and  then '
    assert "abcd" not in out and "bcde" not in out and "bcd" not in out
    assert 'pa\\"ss' not in out


def test_secret_list_disables_core_dumps_before_authenticating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    order: list[str] = []
    monkeypatch.setattr(op_secrets, "disable_core_dumps", lambda: order.append("dumps"))

    async def connect(_config: BlumkinConfig) -> _FakeClient:
        order.append("auth")
        return _FakeClient()

    monkeypatch.setattr(op_secrets, "_connect", connect)
    CliRunner().invoke(main, ["secret", "list", "--vault", "Engineering"])
    assert order[:2] == ["dumps", "auth"]


@pytest.mark.parametrize("tty", [True, False])
def test_a_value_typed_as_a_field_name_is_never_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty() if tty else None)
    for flags in (["--json"], []):
        result = CliRunner().invoke(main, _put_args("--field", "password=hunter2xyz", *flags))
        assert "hunter2xyz" not in result.output


def test_ctrl_c_during_the_clipboard_write_warns_and_never_clears_blind() -> None:
    class _Board(_FakePasteboard):
        def write_concealed(self, value: str) -> int:
            super().write_concealed(value)
            raise KeyboardInterrupt

    board = _Board()
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.copy_reference(
            _config(), "op://V/item/f", board, factory=_factory(_FakeClient())
        )
    assert caught.value.kind == op_secrets.KIND_ABORTED
    assert "clear it yourself" in caught.value.message  # the write's outcome is unknown: warn
    assert not board.cleared_now  # and do not erase something that may not be ours


def test_ctrl_c_while_scheduling_the_clear_helper_clears_the_clipboard() -> None:
    class _Board(_FakePasteboard):
        def clear_if_unchanged(self, count: int | None, *, wait: bool, seconds: float = 0) -> bool:
            if not wait:
                raise KeyboardInterrupt
            return super().clear_if_unchanged(count, wait=wait, seconds=seconds)

    board = _Board()
    with pytest.raises(op_secrets.SecretError):
        op_secrets.copy_reference(
            _config(), "op://V/item/f", board, factory=_factory(_FakeClient())
        )
    assert board.cleared_now and board.content is None


def test_a_field_name_with_a_trailing_newline_is_refused() -> None:
    with pytest.raises(op_secrets.SecretError):
        op_secrets.check_put_request("t", ["token\n"], "password")
    assert not op_secrets.is_field_name("token\n")


def test_a_clear_that_leaves_a_newer_copy_alone_says_so() -> None:
    class _Board(_FakePasteboard):
        def clear_if_unchanged(self, count: int | None, *, wait: bool, seconds: float = 0) -> bool:
            if not wait:
                raise OSError("no helper")
            return False  # something newer was on the clipboard

    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.copy_reference(
            _config(), "op://V/item/f", _Board(), factory=_factory(_FakeClient())
        )
    assert "newer" in caught.value.message
    assert "was cleared" not in caught.value.message


def test_a_rejected_setter_reports_failure_without_clearing_anything_else() -> None:
    assert "failed" in op_secrets._WRITE_SCRIPT
    assert "return String(count)" in op_secrets._WRITE_SCRIPT  # the count of our own write


def test_ctrl_c_while_waiting_for_the_helper_stops_it(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    class _Helper:
        stdout = io.BytesIO(b"")

        def kill(self) -> None:
            events.append("kill")

        def wait(self) -> int:
            events.append("wait")
            return 0

    def interrupted(*_a: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(op_secrets.subprocess, "Popen", lambda *a, **k: _Helper())
    monkeypatch.setattr(op_secrets.select, "select", interrupted)
    with pytest.raises(KeyboardInterrupt):
        op_secrets.MacPasteboard("t").clear_if_unchanged(1, wait=False, seconds=30)
    assert events == ["kill", "wait"]


def test_output_dropped_at_the_cutoff_is_reported_not_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(op_secrets, "PUMP_GRACE_SECONDS", 0.3)

    class _Slow(io.BytesIO):
        def write(self, data: Any) -> int:
            time.sleep(1.0)
            return super().write(data)

    err = io.BytesIO()
    op_secrets.run_child(
        ["sh", "-c", "echo one; echo two"],
        {"T": _FAKE_VALUE},
        base_env=dict(os.environ),
        stdout=_Slow(),
        stderr=err,
    )
    assert b"may be missing" in err.getvalue()


def test_the_sdk_exit_finalizer_cannot_write_to_stdout(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import weakref

    hooks: list[Any] = []
    monkeypatch.setattr(op_secrets.atexit, "register", hooks.append)

    class _Client: ...

    def release() -> None:
        print("failed to release client: boom")

    client = _Client()
    client._finalizer = weakref.finalize(client, release)  # type: ignore[attr-defined]
    op_secrets._quiet_teardown(client)
    assert not client._finalizer.alive  # type: ignore[attr-defined]
    hooks[-1]()  # what runs at exit: stdout stays clean, the notice goes to stderr
    captured = capsys.readouterr()
    assert captured.out == "" and "did not shut down cleanly" in captured.err


@pytest.mark.parametrize("tty", [True, False])
def test_a_value_typed_as_a_category_is_never_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty() if tty else None)
    for flags in (["--json"], []):
        result = CliRunner().invoke(main, _put_args("--category", "hunter2xyz", *flags))
        assert "hunter2xyz" not in result.output
        assert result.exit_code != 0


def test_ctrl_c_during_a_write_keeps_the_check_before_retrying_warning() -> None:
    import threading as _t

    started = _t.Event()

    async def slow() -> None:
        started.set()
        await asyncio.sleep(5)

    real_join = _t.Thread.join

    def interrupted(self: Any, timeout: float | None = None) -> None:
        if self.name == "blumkin-onepassword":
            raise KeyboardInterrupt
        real_join(self, timeout)

    import pytest as _p

    with _p.MonkeyPatch.context() as mp:
        mp.setattr(_t.Thread, "join", interrupted)
        with pytest.raises(op_secrets.SecretError) as caught:
            op_secrets.run_sync(slow(), wrote=True)
        assert caught.value.kind == op_secrets.KIND_ABORTED
        assert "secret list" in (caught.value.hint or "")
        with pytest.raises(KeyboardInterrupt):
            op_secrets.run_sync(slow())


def test_the_masker_covers_urlencode_with_a_safe_slash_and_a_space() -> None:
    from urllib.parse import urlencode

    value = "pa ss/word&x"
    for safe in ("", "/"):
        printed = urlencode({"k": value}, safe=safe).split("=", 1)[1]
        masker = op_secrets.Masker([value])
        out = masker.feed(printed.encode()) + masker.finish()
        assert out == b"[masked]", (safe, printed)
    assert "ss" not in op_secrets._scrubbed("err " + urlencode({"k": value}, safe="/"), [value])


@pytest.mark.parametrize(
    "full",
    [
        "1.20.0+dev.abcdef0.20261212",
        "1.20.0 (abcdef0)",
        "1.2.3.4.5.6.7.8.9.10.11.12.13.14.15.16.17",
        "1.20.0",
        "dev-build",
        "",
    ],
)
def test_the_sdk_integration_version_obeys_the_sdks_rules(full: str) -> None:
    clean = op_secrets.integration_version(full)
    assert re.fullmatch(r"[0-9.]{1,20}", clean), clean
    assert not clean.endswith(".")


def test_the_integration_version_keeps_the_real_base_and_falls_back() -> None:
    assert op_secrets.integration_version("1.20.0+dev.abcdef0.20261212") == "1.20.0"
    assert op_secrets.integration_version("1.20.0 (abcdef0)") == "1.20.0"
    assert op_secrets.integration_version("nonsense") == "0.0.0"
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,20}", op_secrets.INTEGRATION_NAME)


def test_the_connect_call_passes_only_clean_integration_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from onepassword.client import Client

    seen: dict[str, Any] = {}

    async def authenticate(cls: Any, auth: Any, integration_name: str, integration_version: str):
        seen.update(name=integration_name, version=integration_version)
        return _FakeClient()

    monkeypatch.setattr(Client, "authenticate", classmethod(authenticate))
    monkeypatch.setattr(op_secrets, "build_version", lambda: "1.20.0 (abcdef0)")
    monkeypatch.setenv(op_secrets.ENV_TOKEN, "not-a-real-token")
    asyncio.run(op_secrets._connect(_config()))
    assert seen == {"name": "blumkin", "version": "1.20.0"}


def test_a_missing_desktop_app_gets_a_1password_hint_and_an_auth_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    monkeypatch.delenv(op_secrets.ENV_TOKEN, raising=False)
    from onepassword.client import Client

    async def authenticate(cls: Any, auth: Any, integration_name: str, integration_version: str):
        raise FileNotFoundError("1Password desktop application not found")

    monkeypatch.setattr(Client, "authenticate", classmethod(authenticate))
    result = CliRunner().invoke(main, ["secret", "list", "--vault", "Engineering"])
    assert result.exit_code == EXIT_AUTH
    assert "mail list" not in result.output and "calendar today" not in result.output
    assert "Developer" in result.output and "OP_SERVICE_ACCOUNT_TOKEN" in result.output


def test_a_not_found_secret_error_never_carries_the_mail_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    result = CliRunner().invoke(main, ["secret", "list", "--vault", "Nope"])
    assert result.exit_code == EXIT_NOT_FOUND
    assert "mail list" not in result.output


def test_put_to_an_ambiguous_vault_title_shows_no_prompt_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()

    class _TwoVaults:
        @staticmethod
        async def list() -> list[Any]:
            return [_Obj(id="id-1", title="Engineering"), _Obj(id="id-2", title="Engineering")]

    client.vaults = _TwoVaults()  # type: ignore[assignment]
    _patch_client(monkeypatch, client)
    script = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args("--json"))
    assert result.exit_code == EXIT_USAGE
    assert script.prompts == [] and script.shown == []  # nobody was asked for anything
    assert client.created == []
    assert "id-1" in result.output and "id-2" in result.output
    assert "nothing was written" not in result.output  # neutral wording, also used by reads


def test_the_put_success_line_names_the_vault_id_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    script = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args())
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "(id vault-id-1)" in result.output
    assert "id vault-id-1" in " ".join(script.shown)  # the plan shows it before the question


# --- share ---------------------------------------------------------------------------------

_LINK = "https://share.example.invalid/l/not-a-real-link"


class _Policy:
    def __init__(
        self,
        *,
        max_expiry: str = "ThirtyDays",
        default_expiry: str = "OneDay",
        max_views: int | None = None,
        types: tuple[str, ...] = ("Authenticated",),
    ) -> None:
        self.max_expiry = max_expiry
        self.default_expiry = default_expiry
        self.max_views = max_views
        self.allowed_types = list(types)
        self.files_allowed = False


class _ShareClient(_FakeClient):
    """The fake SDK plus an item to share and the sharing calls."""

    def __init__(
        self,
        *,
        policy: _Policy | None = None,
        titles: tuple[str, ...] = ("deploy key",),
        vaults: tuple[tuple[str, str], ...] = (("vault-id-1", "Engineering"),),
        create_error: Exception | None = None,
        recipient_error: Exception | None = None,
        notes: str = "",
        changing_titles: list[tuple[str, ...]] | None = None,
    ) -> None:
        super().__init__()
        outer = self
        self.shared: list[Any] = []
        self.validated: list[list[str]] = []
        self.policy = policy or _Policy()
        self.revision = "rev-1"
        self.fetched_revision = ""

        class _Items:
            async def list(self, vault_id: str) -> list[Any]:
                current = changing_titles.pop(0) if changing_titles else titles
                return [
                    _Obj(id=f"item-{n}", title=t, category="Password", updated_at=outer.revision)
                    for n, t in enumerate(current)
                ]

            async def get(self, vault_id: str, item_id: str) -> Any:
                return _Obj(
                    id=item_id,
                    title="deploy key",
                    fields=[_Obj(id="password", value=_FAKE_VALUE)],
                    notes=notes,
                    updated_at=outer.fetched_revision or outer.revision,
                )

        class _Shares:
            async def get_account_policy(self, vault_id: str, item_id: str) -> Any:
                return outer.policy

            async def validate_recipients(self, policy: Any, emails: list[str]) -> list[Any]:
                outer.validated.append(list(emails))
                if recipient_error is not None:
                    raise recipient_error
                from onepassword.types import ValidRecipientEmail, ValidRecipientEmailInner

                return [
                    ValidRecipientEmail(parameters=ValidRecipientEmailInner(email=e))
                    for e in emails
                ]

            async def create(self, item: Any, policy: Any, params: Any) -> str:
                outer.shared.append(params)
                if create_error is not None:
                    raise create_error
                return _LINK

        class _Vaults:
            async def list(self) -> list[Any]:
                return [_Obj(id=i, title=t) for i, t in vaults]

        _Items.shares = _Shares()  # type: ignore[attr-defined]
        self.items = _Items()  # type: ignore[assignment]
        self.items.shares = _Items.shares  # type: ignore[attr-defined]
        self.vaults = _Vaults()  # type: ignore[assignment]


def _share_args(*extra: str) -> list[str]:
    return ["secret", "share", "--vault", "Engineering", "--item", "deploy key", *extra]


def _share_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: _ShareClient, *, tty: _FakeTty | None
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: tty.tty() if tty else None)


def _sdk_available() -> bool:
    try:
        import onepassword.types  # noqa: F401
    except ImportError:
        return False
    return True


pytestmark_share = pytest.mark.skipif(not _sdk_available(), reason="needs the onepassword extra")


@pytestmark_share
def test_share_creates_a_link_for_a_verified_recipient_and_prints_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client, tty = _ShareClient(), _FakeTty(answer="yes")
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "alex@example.com"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert result.stdout.splitlines().count(_LINK) == 1 and "capability" in result.output
    assert _FAKE_VALUE not in result.output + " ".join(tty.shown)
    assert client.validated and all(v == ["alex@example.com"] for v in client.validated)
    params = client.shared[0]
    assert params.one_time_only is False
    assert params.expire_after.value == "OneDay"  # the default
    assert "alex@example.com" in " ".join(tty.shown) and "deploy key" in " ".join(tty.shown)


@pytestmark_share
@pytest.mark.parametrize(
    ("flag", "sdk"),
    [
        ("1h", "OneHour"),
        ("1d", "OneDay"),
        ("7d", "SevenDays"),
        ("14d", "FourteenDays"),
        ("30d", "ThirtyDays"),
    ],
)
def test_share_maps_each_expiry_to_the_sdk_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str, sdk: str
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(
        main, _share_args("--to", "a@example.com", "--expires", flag, "--single-view")
    )
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert client.shared[0].expire_after.value == sdk
    assert client.shared[0].one_time_only is True


def test_share_refuses_a_non_tty_with_the_own_terminal_hint_and_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=None)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_USAGE
    assert "own terminal window" in result.output and "!" in result.output
    assert client.shared == [] and _LINK not in result.output


def test_share_refuses_json_and_never_puts_a_link_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, ["--json", *_share_args("--to", "a@example.com")])
    assert result.exit_code == EXIT_USAGE
    assert client.shared == [] and _LINK not in result.output


@pytestmark_share
def test_share_needs_recipients_and_anyone_needs_its_flag_and_a_second_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tty = _ShareClient(policy=_Policy(types=("Authenticated", "Public"))), _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    refused = CliRunner().invoke(main, _share_args())
    assert refused.exit_code == EXIT_USAGE and tty.prompts == [] and client.shared == []
    # --anyone with the typed word creates a link ...
    tty2 = _FakeTty()
    answers = iter(["yes", "anyone"])
    tty2.tty()  # (shape check)
    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(
            ask=lambda prompt: next(answers), ask_hidden=lambda p: "", write=lambda t: None
        ),
    )
    ok = CliRunner().invoke(main, _share_args("--anyone"))
    assert ok.exit_code == EXIT_SUCCESS, ok.output
    assert client.shared[0].recipients is None
    # ... and a wrong second answer does not.
    client.shared.clear()
    wrong = iter(["yes", "no"])
    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(
            ask=lambda prompt: next(wrong), ask_hidden=lambda p: "", write=lambda t: None
        ),
    )
    declined = CliRunner().invoke(main, _share_args("--anyone"))
    assert declined.exit_code != EXIT_SUCCESS and client.shared == []
    assert _LINK not in declined.output


@pytestmark_share
def test_share_declined_at_the_prompt_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty(answer="no"))
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []


@pytestmark_share
def test_share_to_an_ambiguous_vault_title_shows_no_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(vaults=(("id-1", "Engineering"), ("id-2", "Engineering")))
    tty = _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_USAGE
    assert tty.prompts == [] and tty.shown == [] and client.shared == []
    assert "id-1" in result.output and "id-2" in result.output


@pytestmark_share
def test_share_of_an_ambiguous_item_title_shows_no_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(titles=("deploy key", "deploy key"))
    tty = _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_USAGE and tty.prompts == [] and client.shared == []
    assert "item-0" in result.output and "item-1" in result.output


@pytestmark_share
def test_share_by_item_id_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(
        main,
        ["secret", "share", "--vault", "Engineering", "--item", "item-0", "--to", "a@example.com"],
    )
    assert result.exit_code == EXIT_SUCCESS, result.output


@pytestmark_share
def test_share_surfaces_a_policy_refusal_of_a_recipient_without_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(recipient_error=Exception("recipient domain is not allowed"))
    tty = _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_USAGE
    assert "refused a recipient" in result.output and "not allowed" in result.output
    assert tty.prompts == [] and client.shared == []


@pytestmark_share
def test_share_honours_the_policy_maximum_expiry_and_caps_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(policy=_Policy(max_expiry="OneHour"))
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    too_long = CliRunner().invoke(main, _share_args("--to", "a@example.com", "--expires", "7d"))
    assert too_long.exit_code == EXIT_USAGE and "1h" in too_long.output and client.shared == []
    capped = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert capped.exit_code == EXIT_SUCCESS, capped.output
    assert client.shared[0].expire_after.value == "OneHour"  # the default, capped


@pytestmark_share
def test_share_refuses_a_public_link_when_the_policy_forbids_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(policy=_Policy(types=("Authenticated",)))
    tty = _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--anyone"))
    assert result.exit_code == EXIT_USAGE and tty.prompts == [] and client.shared == []


def test_share_is_gated_by_the_vault_allow_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _write_config(tmp_path, monkeypatch, 'onepassword_account = "a"\n')  # no vaults allowed
    _patch_client(monkeypatch, client)
    tty = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: tty.tty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_USAGE and tty.prompts == [] and client.shared == []


def test_a_value_typed_as_a_recipient_or_expiry_is_never_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    for tty in (_FakeTty(), None):
        _share_env(tmp_path, monkeypatch, client, tty=tty)
        for extra in (["--to", "hunter2xyz"], ["--to", "a@example.com", "--expires", "hunter2xyz"]):
            result = CliRunner().invoke(main, _share_args(*extra))
            assert "hunter2xyz" not in result.output
            assert result.exit_code != EXIT_SUCCESS


@pytestmark_share
def test_a_service_account_that_may_not_share_gets_a_clear_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(create_error=Exception("permission denied: cannot create share links"))
    tty = _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_AUTH
    assert "desktop app" in result.output and "service account" in result.output
    assert _LINK not in result.output


@pytestmark_share
def test_a_share_failure_never_carries_an_item_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(create_error=Exception(f"failed while handling {_FAKE_VALUE}"))
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS
    assert _FAKE_VALUE not in result.output


@pytestmark_share
def test_the_link_is_not_copied_logged_or_sent_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    board_used: list[str] = []
    monkeypatch.setattr(op_secrets, "MacPasteboard", lambda *a, **k: board_used.append("x"))
    with caplog.at_level("DEBUG"):
        result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_SUCCESS
    assert board_used == [] and _LINK not in caplog.text
    assert _LINK not in result.stderr if result.stderr_bytes else True


def test_share_shows_in_the_secret_help_and_the_epilog_states_the_rules() -> None:
    result = CliRunner().invoke(main, ["secret", "share", "--help"])
    assert result.exit_code == EXIT_SUCCESS
    assert "capability" in result.output and "verified" in result.output.lower()


@pytestmark_share
def test_share_uses_the_account_default_expiry_and_caps_it_at_the_maximum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(policy=_Policy(default_expiry="OneHour"))
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert client.shared[0].expire_after.value == "OneHour"  # the account default, not 1d
    client.shared.clear()
    both = _ShareClient(policy=_Policy(default_expiry="SevenDays", max_expiry="OneDay"))
    _share_env(tmp_path, monkeypatch, both, tty=_FakeTty())
    CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert both.shared[0].expire_after.value == "OneDay"  # default above the maximum is capped


@pytestmark_share
def test_share_applies_and_shows_the_account_view_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tty = _ShareClient(policy=_Policy(max_views=1)), _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert client.shared[0].one_time_only is True
    shown = " ".join(tty.shown)
    assert "once per recipient" in shown and "any number of times" not in shown


@pytestmark_share
def test_share_creates_nothing_if_the_item_changed_while_confirming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The title names item-0 at the prompt; by the time the link is made it no longer exists.
    client = _ShareClient(changing_titles=[("deploy key",), ("x",)])
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert _LINK not in result.output


@pytestmark_share
def test_share_does_not_follow_a_title_that_now_names_another_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Confirmed: item-0, titled "deploy key". Afterwards item-0 is retitled "other" and a second
    # item (item-1) takes the title "deploy key". A title lookup would now pick item-1; creation
    # addresses the confirmed id, finds item-0 under a new title, and so creates nothing.
    client = _ShareClient(changing_titles=[("deploy key",), ("other", "deploy key")])
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert _LINK not in result.output


@pytestmark_share
def test_share_creates_nothing_if_the_policy_changed_while_confirming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=None)
    tty = _FakeTty()

    def answer(prompt: str) -> str:
        client.policy = _Policy(max_expiry="OneHour", default_expiry="OneHour")
        return "yes"

    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(ask=answer, ask_hidden=lambda p: "", write=tty.shown.append),
    )
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com", "--expires", "1d"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert "changed while you were confirming" in result.output  # not "lasts that long"
    assert _LINK not in result.output


@pytestmark_share
def test_share_shows_a_domain_the_policy_turned_a_recipient_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from onepassword.types import ValidRecipientDomain, ValidRecipientDomainInner

    client, tty = _ShareClient(), _FakeTty()

    async def as_domain(policy: Any, emails: list[str]) -> list[Any]:
        return [ValidRecipientDomain(parameters=ValidRecipientDomainInner(domain="example.com"))]

    client.items.shares.validate_recipients = as_domain  # type: ignore[attr-defined]
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "everyone at example.com" in " ".join(tty.shown)


@pytestmark_share
def test_a_timeout_validating_recipients_is_not_called_a_policy_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(recipient_error=TimeoutError())
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_USAGE
    assert "refused a recipient" not in result.output and "did not answer" in result.output


@pytestmark_share
def test_a_timeout_creating_the_link_says_a_link_may_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(create_error=TimeoutError())
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS
    assert "sharing history" in result.output and "two active links" in result.output
    assert "secret list" not in result.output and "duplicate" not in result.output


def test_a_hard_timeout_or_ctrl_c_during_a_share_says_a_link_may_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading as _t

    async def slow() -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(op_secrets, "HARD_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(op_secrets.SecretError) as timed_out:
        op_secrets.run_sync(slow(), link=True, wrote=True)
    assert "link may or may not" in timed_out.value.message
    assert "sharing history" in (timed_out.value.hint or "")
    real_join = _t.Thread.join

    def interrupted(self: Any, timeout: float | None = None) -> None:
        if self.name == "blumkin-onepassword":
            raise KeyboardInterrupt
        real_join(self, timeout)

    with monkeypatch.context() as mp:
        mp.setattr(_t.Thread, "join", interrupted)
        with pytest.raises(op_secrets.SecretError) as aborted:
            op_secrets.run_sync(slow(), link=True, wrote=True)
    assert "link may or may not" in aborted.value.message


@pytestmark_share
def test_an_item_note_is_scrubbed_from_a_share_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = "note-text-not-a-secret"
    client = _ShareClient(create_error=Exception(f"cannot share: {note}"), notes=note)
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS
    assert note not in result.output and _FAKE_VALUE not in result.output


def test_the_non_tty_hint_keeps_the_expiry_and_single_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=None)
    result = CliRunner().invoke(
        main, _share_args("--to", "a@example.com", "--expires", "1h", "--single-view")
    )
    assert "--expires 1h" in result.output and "--single-view" in result.output
    bad = CliRunner().invoke(main, _share_args("--to", "a@example.com", "--expires", "hunter2xyz"))
    assert "hunter2xyz" not in bad.output


@pytestmark_share
def test_the_link_is_not_printed_if_the_terminal_went_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tty = _ShareClient(), _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    calls = {"n": 0}

    def flaky(**_kw: Any) -> Any:
        calls["n"] += 1
        return tty.tty() if calls["n"] == 1 else None

    monkeypatch.setattr(op_secrets, "real_tty", flaky)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and _LINK not in result.output


@pytestmark_share
def test_share_shows_an_account_view_limit_above_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tty = _ShareClient(policy=_Policy(max_views=3)), _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    shown = " ".join(tty.shown)
    assert "at most 3 times" in shown and "any number of times" not in shown
    assert client.shared[0].one_time_only is False  # the server enforces the limit of 3


@pytestmark_share
def test_share_creates_nothing_if_only_the_item_revision_changed_while_confirming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same id, same title; the item is edited after the plan was shown, so the fetched one differs.
    client = _ShareClient()
    client.fetched_revision = "rev-2"
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert "item changed while you were confirming" in result.output
    assert _LINK not in result.output and _FAKE_VALUE not in result.output
    unchanged = _ShareClient()
    _share_env(tmp_path, monkeypatch, unchanged, tty=_FakeTty())
    ok = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert ok.exit_code == EXIT_SUCCESS, ok.output  # an unchanged item still gets its link


def test_the_non_tty_hint_keeps_the_selected_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=None)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert "blumkin --profile default secret share" in result.output


def test_a_non_tty_stderr_is_not_a_person_at_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("stdin", True), ("stdout", True), ("stderr", False)):
        monkeypatch.setattr(getattr(sys, name), "isatty", lambda value=value: value, raising=False)
    assert op_secrets.real_tty() is None


@pytestmark_share
def test_a_failed_write_after_the_link_exists_points_to_the_sharing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin import cli

    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())

    def broken(shared: Any, link: str) -> None:
        raise BrokenPipeError

    monkeypatch.setattr(cli, "_show_share_link", broken)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS
    assert "sharing history" in result.output and _LINK not in result.output


def test_a_huge_malformed_recipient_is_rejected_quickly_and_without_echo() -> None:
    import time as _time

    started = _time.monotonic()
    for bad in ("x." * 8000 + "@", "a@" + "x." * 8000 + "@", "a" * 300 + "@example.com"):
        assert not op_secrets.is_email(bad)
        with pytest.raises(op_secrets.SecretError) as caught:
            op_secrets.check_share_request([bad], None, anyone=False)
        assert bad not in caught.value.message
    assert _time.monotonic() - started < 0.5
    assert op_secrets.is_email("alex@example.com") and not op_secrets.is_email("alex@example")


@pytestmark_share
def test_a_dropped_connection_while_validating_recipients_is_not_a_policy_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(recipient_error=Exception("connection was unexpectedly dropped"))
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert (
        "refused a recipient" not in result.output
        and "check each --to" not in result.output.lower()
    )
    assert "desktop app" in result.output


@pytestmark_share
def test_an_omitted_expiry_follows_the_policy_default_if_it_changes_while_confirming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(policy=_Policy(default_expiry="SevenDays"))
    _share_env(tmp_path, monkeypatch, client, tty=None)
    tty = _FakeTty()

    def answer(prompt: str) -> str:
        client.policy = _Policy(default_expiry="OneDay")  # an admin shortens the default
        return "yes"

    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(ask=answer, ask_hidden=lambda p: "", write=tty.shown.append),
    )
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []  # 7d was confirmed, not 1d
    assert "changed while you were confirming" in result.output


@pytestmark_share
def test_a_failure_reading_the_item_shows_no_sdk_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()

    async def broken(vault_id: str, item_id: str) -> Any:
        raise Exception(f"field validation failed for value {_FAKE_VALUE}")

    client.items.get = broken  # type: ignore[attr-defined]
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert _FAKE_VALUE not in result.output and "validation failed" not in result.output


@pytestmark_share
def test_a_dropped_connection_while_creating_the_link_says_a_link_may_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient(create_error=Exception("connection was unexpectedly dropped"))
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS
    assert "sharing history" in result.output and "two active links" in result.output


@pytestmark_share
def test_the_creation_gets_exactly_the_budget_left_after_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    from blumkin import cli

    ticks = {"n": 0}

    def clock() -> float:  # the first reading starts preparation; every later one is 88 s on
        ticks["n"] += 1
        return 1000.0 if ticks["n"] == 1 else 1088.0

    monkeypatch.setattr(cli.time, "monotonic", clock)
    seen: list[float | None] = []
    real = op_secrets.run_sync

    def spy(awaitable: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("timeout"))
        return real(awaitable, **{**kwargs, "timeout": None})

    monkeypatch.setattr(op_secrets, "run_sync", spy)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert seen[0] is None and seen[1] == pytest.approx(op_secrets.HARD_TIMEOUT_SECONDS - 88)


@pytestmark_share
def test_no_creation_is_started_when_preparation_used_the_whole_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    from blumkin import cli

    ticks = {"n": 0}

    def clock() -> float:  # preparation took 100 s
        ticks["n"] += 1
        return 1000.0 if ticks["n"] == 1 else 1100.0

    monkeypatch.setattr(cli.time, "monotonic", clock)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert "no link was created" in result.output


@pytestmark_share
@pytest.mark.parametrize(
    "text", ["connection-demo", "ordinary-demo", "channel is closed with ordinary-demo"]
)
def test_no_item_read_failure_shows_sdk_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    client = _ShareClient()

    async def broken(vault_id: str, item_id: str) -> Any:
        raise Exception(f"validation failed for {text}")

    client.items.get = broken  # type: ignore[attr-defined]
    _share_env(tmp_path, monkeypatch, client, tty=_FakeTty())
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert "demo" not in result.output and "validation failed" not in result.output


def test_copy_needs_only_stdin_and_stdout_to_be_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in (("stdin", True), ("stdout", True), ("stderr", False)):
        monkeypatch.setattr(getattr(sys, name), "isatty", lambda value=value: value, raising=False)
    assert op_secrets.real_tty(needs_stderr=False) is not None  # `copy` prompts nowhere
    assert op_secrets.real_tty() is None  # `put` and `share` write their plan to stderr


def test_a_timeout_is_not_taken_for_a_dropped_connection() -> None:
    assert not op_secrets._is_transport_error(TimeoutError())
    assert op_secrets._is_transport_error(ConnectionResetError())
    assert op_secrets._is_transport_error(Exception("connection was unexpectedly dropped"))
    plain = op_secrets._share_error(TimeoutError(), [])
    assert "did not answer in time" in plain.message and "desktop app connection" not in (
        plain.hint or ""
    )


def test_copy_asks_for_a_terminal_without_requiring_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    asked: list[bool] = []

    def tty(*, needs_stderr: bool = True) -> Any:
        asked.append(needs_stderr)
        return None if needs_stderr else _FakeTty().tty()  # stderr redirected: only copy passes

    monkeypatch.setattr(op_secrets, "real_tty", tty)
    monkeypatch.setattr(op_secrets, "is_macos", lambda: True)
    monkeypatch.setattr(op_secrets, "MacPasteboard", lambda *a, **k: _FakePasteboard())
    _patch_client(monkeypatch, _FakeClient())
    result = CliRunner().invoke(main, ["secret", "copy", "op://V/item/password"])
    assert asked[0] is False
    assert result.exit_code == EXIT_SUCCESS, result.output


@pytestmark_share
def test_an_exhausted_budget_refuses_before_any_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin import cli

    client, tty = _ShareClient(), _FakeTty()
    _share_env(tmp_path, monkeypatch, client, tty=tty)
    ticks = {"n": 0}

    def clock() -> float:
        ticks["n"] += 1
        return 1000.0 if ticks["n"] == 1 else 1100.0

    monkeypatch.setattr(cli.time, "monotonic", clock)
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert tty.prompts == [] and tty.shown == []  # nobody was asked to confirm


def test_the_non_tty_hint_never_repeats_a_recipient_and_keeps_only_a_valid_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=None)
    uri = "postgres://user:hunter2xyz@db.example.com/app"
    for flags in ([], ["--json"]):
        bad = CliRunner().invoke(main, _share_args("--to", uri, "--expires", "1H", *flags))
        assert "hunter2xyz" not in bad.output and "alex" not in bad.output
        assert "--to EMAIL" in bad.output or "--json" in flags
    shown = CliRunner().invoke(main, _share_args("--to", "alex@example.com", "--expires", "1H"))
    assert "alex@example.com" not in shown.output  # not even a well-formed address is repeated
    assert "--expires DURATION" in shown.output and "1H" not in shown.output
    good = CliRunner().invoke(main, _share_args("--to", "alex@example.com", "--expires", "1h"))
    assert "--expires 1h" in good.output


def test_a_connection_string_is_not_taken_for_a_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uri = "postgres://user:hunter2xyz@db.example.com/app"
    assert not op_secrets.is_email(uri)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.check_share_request([uri], None, anyone=False)
    assert "hunter2xyz" not in caught.value.message + (caught.value.hint or "")
    assert op_secrets.is_email("alex.smith+tag@example.co.uk")


@pytestmark_share
def test_a_change_to_any_part_of_the_account_policy_stops_the_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ShareClient()
    _share_env(tmp_path, monkeypatch, client, tty=None)
    tty = _FakeTty()

    def answer(prompt: str) -> str:
        client.policy.files_allowed = True  # a field the plan does not show changes
        return "yes"

    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(ask=answer, ask_hidden=lambda p: "", write=tty.shown.append),
    )
    result = CliRunner().invoke(main, _share_args("--to", "a@example.com"))
    assert result.exit_code != EXIT_SUCCESS and client.shared == []
    assert "changed while you were confirming" in result.output


@pytestmark_share
def test_no_request_is_sent_if_the_deadline_passed_during_the_item_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    client = _ShareClient()
    plan = asyncio.run(
        op_secrets.prepare_share(
            config,
            "Engineering",
            "deploy key",
            ["a@example.com"],
            None,
            anyone=False,
            single_view=False,
            factory=_factory(client),
        )
    )
    with pytest.raises(op_secrets.SecretError) as caught:
        asyncio.run(
            op_secrets.create_share(
                config,
                "Engineering",
                plan,
                deadline=time.monotonic() - 1,
                factory=_factory(client),
            )
        )
    assert client.shared == [] and "no link was created" in caught.value.message


# --- put --from-file: a private file the person made -------------------------------------------


def test_put_from_file_creates_the_item_then_zeroes_and_deletes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path, json.dumps({"token": _FAKE_VALUE, "secret": "other-dummy"}))
    writes: list[bytes] = []
    real_write = os.write

    def spy(fd: int, data: bytes) -> int:
        writes.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", spy)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not path.exists()
    assert writes and all(chunk == bytes(len(chunk)) for chunk in writes)
    assert [field.title for field in client.created[0].fields] == ["token", "secret"]
    assert client.created[0].fields[0].value == _FAKE_VALUE
    assert len(script.prompts) == 1  # only the typed yes: no value is asked for again
    shown = "\n".join(script.shown)
    assert "token, secret" in shown and _FAKE_VALUE not in shown
    assert _FAKE_VALUE not in result.output and "other-dummy" not in result.output


def test_put_from_file_text_output_says_the_file_was_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    result = CliRunner().invoke(main, _put_args("--from-file", str(path)))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert "overwritten with zeros and deleted" in result.output
    assert "best effort" in result.output
    assert _FAKE_VALUE not in result.output


def test_put_from_file_keep_file_leaves_it_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    original = path.read_text()
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    result = CliRunner().invoke(main, _put_args("--from-file", str(path), "--keep-file"))
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert path.read_text() == original
    assert "was kept" in result.output
    assert len(client.created) == 1


def test_put_from_file_failure_leaves_the_file_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    client.existing_titles = ["api"]  # the title is taken, so the create is refused
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert result.exit_code == EXIT_USAGE
    assert path.exists() and _FAKE_VALUE in path.read_text()
    assert "was NOT changed or deleted" in json.loads(result.output)["message"]
    assert _FAKE_VALUE not in result.output


def test_put_from_file_declined_leaves_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty(answer="no").tty())
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert result.exit_code == EXIT_OTHER
    assert path.exists() and client.created == []


@pytest.mark.parametrize(
    "case",
    [
        "bad-name",
        "collision",
        "duplicate",
        "empty-object",
        "empty-value",
        "invalid-json",
        "loose-mode",
        "missing",
        "non-string",
        "not-object",
        "oversize",
    ],
)
def test_put_from_file_refuses_a_bad_file_before_anything_is_asked_or_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    path: Path | str
    if case == "loose-mode":
        path, expected = _secret_file(tmp_path, mode=0o644), "more than owner read and write"
    elif case == "missing":
        path, expected = str(tmp_path / "nope.json"), "does not exist"
    else:
        body, expected = _REFUSALS[case]
        path = _secret_file(tmp_path, body)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE, result.output
    assert expected in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []
    assert _FAKE_VALUE not in result.output and "a-dummy" not in result.output
    assert "b-dummy" not in result.output and "1 bad" not in result.output
    if isinstance(path, Path):
        assert path.exists()


def test_put_from_file_refuses_a_file_that_is_not_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    path.write_bytes(b'{"password": "\xff\xfe"}')
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "not UTF-8" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_refuses_a_symbolic_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _secret_file(tmp_path)
    link = tmp_path / "handover" / "link.json"
    link.symlink_to(target)
    result, client, script = _put_file(tmp_path, monkeypatch, link)
    assert result.exit_code == EXIT_USAGE
    assert "symbolic link" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_refuses_a_fifo_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "handover"
    folder.mkdir(mode=0o700)
    fifo = folder / "pipe.json"
    os.mkfifo(fifo, 0o600)
    result, client, script = _put_file(tmp_path, monkeypatch, fifo)
    assert result.exit_code == EXIT_USAGE
    assert "not a regular file" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_refuses_a_file_someone_else_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "not owned by you" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_refuses_a_file_inside_a_git_work_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    (tmp_path / ".git").mkdir()  # a parent that is a repository (or a worktree's .git file)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "git work tree" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_refuses_a_world_writable_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    path.parent.chmod(0o777)
    try:
        result, client, script = _put_file(tmp_path, monkeypatch, path)
    finally:
        path.parent.chmod(0o700)
    assert result.exit_code == EXIT_USAGE
    assert "others can write to" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_refuses_field_and_keep_file_misuse_and_non_terminals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    result, client, script = _put_file(tmp_path, monkeypatch, path, "--field", "token")
    assert result.exit_code == EXIT_USAGE
    assert "--field cannot be combined" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []
    again = CliRunner().invoke(main, _put_args("--json", "--keep-file"))
    assert again.exit_code == EXIT_USAGE
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: None)
    notty = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert notty.exit_code == EXIT_USAGE
    assert json.loads(notty.output)["error"] == "human_required"
    assert "--from-file FILE" in json.loads(notty.output)["hint"]
    assert path.exists() and client.created == []


def test_put_from_file_still_enforces_the_vault_allow_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, 'onepassword_account = "a"\n')
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    script = _FakeTty()
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: script.tty())
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert result.exit_code == EXIT_USAGE
    assert path.exists() and script.prompts == [] and client.created == []


def test_consume_leaves_a_file_that_was_swapped_after_it_was_read(tmp_path: Path) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    # Keep the original alive (renamed aside) so the replacement cannot reuse its inode number.
    path.rename(path.with_name("original.json"))
    path.write_text("not the file that was read")
    outcome = op_secrets.consume_secret_file(checked)
    assert outcome.state == op_secrets.CONSUMED_CHANGED
    assert path.read_text() == "not the file that was read"


def test_consume_of_a_file_already_gone_is_quiet(tmp_path: Path) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    path.unlink()
    assert op_secrets.consume_secret_file(checked).state == op_secrets.CONSUMED_MISSING


def test_put_from_file_refuses_a_group_writable_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    path.parent.chmod(0o770)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "others can write to" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_put_from_file_json_says_what_became_of_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    result, _client, _script = _put_file(tmp_path, monkeypatch, path)
    assert json.loads(result.output)["file"] == {"path": str(path), "state": "deleted"}
    kept = _secret_file(tmp_path)
    result, _client, _script = _put_file(tmp_path, monkeypatch, kept, "--keep-file")
    assert json.loads(result.output)["file"] == {"path": str(kept), "state": "kept"}


def test_put_from_file_json_reports_a_file_that_could_not_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    monkeypatch.setattr(
        op_secrets,
        "consume_secret_file",
        lambda _file: op_secrets.Consumed(op_secrets.CONSUMED_LEFT, "could not be deleted"),
    )
    result, client, _script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_SUCCESS
    assert len(client.created) == 1
    assert json.loads(result.output)["file"]["state"] == "left"
    assert _FAKE_VALUE not in result.output


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open a 0400 file for writing")
def test_put_from_file_reports_a_read_only_file_as_deleted_but_not_zeroed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path, mode=0o400)
    result, client, _script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_SUCCESS, result.output
    assert not path.exists() and len(client.created) == 1
    assert json.loads(result.output)["file"]["state"] == "deleted_unzeroed"
    assert _FAKE_VALUE not in result.output


def test_consume_deletes_a_read_only_file_that_cannot_be_overwritten(tmp_path: Path) -> None:
    path = _secret_file(tmp_path, mode=0o400)
    checked = op_secrets.read_secret_file(str(path))
    outcome = op_secrets.consume_secret_file(checked)
    assert not path.exists()
    if os.geteuid() != 0:  # root can open a 0400 file for writing, so it is zeroed there
        assert outcome.state == op_secrets.CONSUMED_UNZEROED


def test_put_from_file_refuses_a_hard_linked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    os.link(path, path.with_name("second-name.json"))
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "hard link" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_consume_leaves_a_file_whose_content_changed_after_it_was_read(tmp_path: Path) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    path.write_text(json.dumps({"password": "a-newer-dummy-value"}))
    outcome = op_secrets.consume_secret_file(checked)
    assert outcome.state == op_secrets.CONSUMED_CHANGED
    assert "a-newer-dummy-value" in path.read_text()


def test_consume_keeps_writing_after_a_short_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path, json.dumps({"password": "x" * 50}))
    size = path.stat().st_size
    real_write = os.write
    written: list[int] = []

    def short(fd: int, data: bytes) -> int:
        count = real_write(fd, data[:7])
        written.append(count)
        return count

    checked = op_secrets.read_secret_file(str(path))
    monkeypatch.setattr(os, "write", short)
    outcome = op_secrets.consume_secret_file(checked)
    assert outcome.state == op_secrets.CONSUMED_DELETED
    assert sum(written) == size and len(written) > 1


def test_consume_reports_a_write_that_makes_no_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    monkeypatch.setattr(os, "write", lambda _fd, _data: 0)
    outcome = op_secrets.consume_secret_file(checked)
    assert outcome.state == op_secrets.CONSUMED_UNZEROED
    assert not path.exists()


@pytest.mark.parametrize("mode", [0o602, 0o620, 0o700, 0o640])
def test_put_from_file_refuses_any_mode_beyond_owner_read_and_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    path = _secret_file(tmp_path, mode=mode)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "more than owner read and write" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_secret_file_repr_hides_the_values_and_the_digest(tmp_path: Path) -> None:
    checked = op_secrets.read_secret_file(str(_secret_file(tmp_path)))
    shown = repr(checked) + str(checked)
    assert _FAKE_VALUE not in shown
    assert checked.digest not in shown
    assert checked.digest not in repr([checked])


def test_put_from_file_refuses_a_file_with_an_access_control_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    monkeypatch.setattr(op_secrets, "_has_acl", lambda _path: True)
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "access control list" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


@pytest.mark.parametrize(
    ("platform", "listing", "expected"),
    [
        ("darwin", "-rw-------@ 1 me staff 9 Jan 1 00:00 f", False),
        ("darwin", "-rw-------  1 me staff 9 Jan 1 00:00 f", False),
        ("darwin", "-rw-------+ 1 me staff 9 f\n 0: user:other allow read", True),
        # An ACL on a file that also has extended attributes (`@`, not `+`) must still be seen.
        ("darwin", "-rw-------@ 1 me staff 9 f\n 0: user:other allow read", True),
        # The macOS default on the home, Downloads and Documents folders only takes rights away.
        ("darwin", "drwx------+ 5 me staff 160 f\n 0: group:everyone deny delete", False),
        (
            "darwin",
            "drwx------+ 5 me staff 160 f\n 0: group:everyone deny delete\n"
            " 1: user:other allow list,add_file",
            True,
        ),
        ("darwin", "drwx------+ 5 me staff 160 f\n 0: some entry nobody can parse", True),
        ("linux", "-rw-------  1 me staff 9 Jan 1 00:00 f", False),
        ("linux", "-rw-------+ 1 me staff 9 f", True),
    ],
)
def test_has_acl_reads_the_listing_for_the_platform_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, platform: str, listing: str, expected: bool
) -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **_k: Any) -> Any:
        calls.append(command)
        return subprocess.CompletedProcess([], 0, stdout=(listing + "\n").encode(), stderr=b"")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(subprocess, "run", run)
    assert op_secrets._has_acl("f") is expected
    assert ("-lde" in calls[0]) is (platform == "darwin")

    def broken(*_a: Any, **_k: Any) -> Any:
        raise OSError("no ls")

    monkeypatch.setattr(subprocess, "run", broken)
    assert op_secrets._has_acl("f") is True

    def failed(*_a: Any, **_k: Any) -> Any:
        return subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", failed)
    assert op_secrets._has_acl("f") is True


def test_consume_leaves_a_file_that_gained_a_hard_link_while_it_waited(tmp_path: Path) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    os.link(path, path.with_name("late-link.json"))
    outcome = op_secrets.consume_secret_file(checked)
    assert outcome.state == op_secrets.CONSUMED_CHANGED
    assert _FAKE_VALUE in path.read_text()


def test_put_from_file_does_not_collapse_dotdot_before_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    (root / "nested").mkdir(parents=True, mode=0o700)
    (root / "data.json").write_text(json.dumps({"password": "root-dummy"}))
    (root / "data.json").chmod(0o600)
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    (other / "data.json").write_text(json.dumps({"password": "other-dummy"}))
    (other / "data.json").chmod(0o600)
    (other / "link").symlink_to(root / "nested")
    monkeypatch.chdir(tmp_path)
    # The shell and the OS follow `link` first, so `link/..` is `root`, not `other`.
    checked = op_secrets.read_secret_file("other/link/../data.json")
    assert checked.fields == (("password", "root-dummy"),)


def test_put_from_file_refuses_a_folder_with_an_access_control_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    real = op_secrets._has_acl
    monkeypatch.setattr(op_secrets, "_has_acl", lambda p: p == str(path.parent) or real(p))
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "access control list" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []


def test_the_folder_acl_is_probed_once_and_the_refusal_says_it_may_be_unchecked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    asked: list[str] = []

    def probe(target: str) -> bool:
        asked.append(target)
        return target == str(path.parent.resolve())

    monkeypatch.setattr(op_secrets, "_has_acl", probe)
    result, _client, _script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "or it could not be checked" in json.loads(result.output)["message"]
    assert asked.count(str(path.parent.resolve())) == 1


def test_a_file_acl_refusal_says_it_may_be_unchecked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    monkeypatch.setattr(op_secrets, "_has_acl", lambda _path: True)
    result, _client, _script = _put_file(tmp_path, monkeypatch, path)
    assert "or it could not be checked" in json.loads(result.output)["message"]


def test_put_from_file_refuses_a_lone_surrogate_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path, '{"password": "ab\\ud800cd"}')
    result, client, script = _put_file(tmp_path, monkeypatch, path)
    assert result.exit_code == EXIT_USAGE
    assert "lone surrogate" in json.loads(result.output)["message"]
    assert script.prompts == [] and client.created == []
    pair = _secret_file(tmp_path, '{"password": "ok-\\ud83d\\ude00-dummy"}')
    assert op_secrets.read_secret_file(str(pair)).fields == (("password", "ok-\U0001f600-dummy"),)


def test_secret_put_no_terminal_hint_keeps_keep_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: None)
    result = CliRunner().invoke(
        main, _put_args("--json", "--from-file", "/x/y.json", "--keep-file")
    )
    hint = json.loads(result.output)["hint"]
    assert "--from-file FILE --keep-file" in hint and "/x/y.json" not in hint


def test_put_from_file_creates_in_the_vault_that_was_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _FakeClient()
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.run_sync(
            op_secrets.put_secret(
                _config(),
                "Engineering",
                "api",
                [("password", _FAKE_VALUE)],
                confirmed_vault_id="some-other-vault-id",
                factory=_factory(client),
            ),
            wrote=True,
        )
    assert "different one" in caught.value.message
    assert client.created == []


def test_put_from_file_reports_a_replaced_file_as_changed_not_as_removable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    monkeypatch.setattr(
        op_secrets,
        "consume_secret_file",
        lambda _file: op_secrets.Consumed(
            op_secrets.CONSUMED_CHANGED, "is no longer what was read"
        ),
    )
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    result = CliRunner().invoke(main, _put_args("--from-file", str(path)))
    assert result.exit_code == EXIT_SUCCESS
    assert "inspect it before you delete anything" in result.output
    assert "remove it yourself" not in result.output


def test_has_acl_survives_a_file_name_that_is_not_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*_a: Any, **_k: Any) -> Any:
        return subprocess.CompletedProcess(
            [], 0, stdout=b"-rw-------  1 me staff 9 Jan 1 00:00 f\xff\n", stderr=b""
        )

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", run)
    assert op_secrets._has_acl("f") is False


def test_consume_checks_the_content_on_the_descriptor_it_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    path.write_text(json.dumps({"password": "edited-later-dummy"}))
    path.chmod(0o600)
    assert op_secrets.consume_secret_file(checked).state == op_secrets.CONSUMED_CHANGED
    assert "edited-later-dummy" in path.read_text()


@pytest.mark.parametrize("stage", ["declined", "vault-unknown", "bad-title", "create-fails"])
def test_put_from_file_says_the_file_was_left_on_every_failure_after_it_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    if stage == "create-fails":
        client.existing_titles = ["api"]
    _patch_client(monkeypatch, client)
    answer = "no" if stage == "declined" else "yes"
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty(answer=answer).tty())
    args = ["secret", "put", "--vault", "Engineering", "--title", "api", "--json"]
    if stage == "vault-unknown":
        args[3] = "Nope"
        monkeypatch.setattr(
            op_secrets,
            "check_vault_allowed",
            lambda *_a, **_k: None,
        )
    if stage == "bad-title":
        args[5] = "  "
    result = CliRunner().invoke(main, [*args, "--from-file", str(path)])
    assert result.exit_code != EXIT_SUCCESS, result.output
    assert f"The file {path} was NOT changed or deleted." in json.loads(result.output)["message"]
    assert path.exists() and _FAKE_VALUE in path.read_text()
    assert _FAKE_VALUE not in result.output


def test_put_from_file_ctrl_c_at_the_yes_prompt_says_the_file_was_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    tty = _FakeTty().tty()

    def interrupt(_prompt: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(
        op_secrets,
        "real_tty",
        lambda **_kw: op_secrets.Tty(ask=interrupt, ask_hidden=tty.ask_hidden, write=tty.write),
    )
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert result.exit_code != EXIT_SUCCESS
    message = json.loads(result.output)["message"]
    assert "nothing was written" in message and "NOT changed or deleted" in message
    assert path.exists() and client.created == []
    assert _FAKE_VALUE not in result.output


def test_put_from_file_ctrl_c_while_resolving_the_vault_says_the_file_was_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())

    def interrupt(*_a: Any, **_k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(op_secrets, "run_sync", interrupt)
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert result.exit_code != EXIT_SUCCESS
    assert "NOT changed or deleted" in json.loads(result.output)["message"]
    assert path.exists() and client.created == []


def test_put_from_file_ctrl_c_during_the_create_keeps_the_unknown_outcome_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    real = op_secrets.run_sync
    calls: list[bool] = []

    def run(coro: Any, **kw: Any) -> Any:
        calls.append(bool(kw.get("wrote")))
        if kw.get("wrote"):
            coro.close()
            raise op_secrets.SecretError(
                op_secrets.KIND_ABORTED,
                "Interrupted, so the item may or may not have been created.",
            )
        return real(coro, **kw)

    monkeypatch.setattr(op_secrets, "run_sync", run)
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    message = json.loads(result.output)["message"]
    assert "may or may not have been created" in message
    assert path.exists()


def test_put_from_file_ctrl_c_during_cleanup_reports_the_created_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    client = _FakeClient()
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())

    def interrupt(_file: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(op_secrets, "consume_secret_file", interrupt)
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    assert result.exit_code != EXIT_SUCCESS
    message = json.loads(result.output)["message"]
    assert "item WAS created" in message and "item-1" in message
    assert "partly overwritten, deleted or still there" in message
    assert "NOT changed" not in message
    assert len(client.created) == 1
    assert _FAKE_VALUE not in result.output


def test_secret_put_no_terminal_hint_keeps_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, monkeypatch, _ALLOW)
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: None)
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", "/x/y.json"))
    assert (
        "blumkin --profile default secret put --vault Engineering"
        in json.loads(result.output)["hint"]
    )


def test_put_from_file_ctrl_c_right_after_the_create_uses_the_unknown_outcome_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)
    _write_config(tmp_path, monkeypatch, _ALLOW)
    _patch_client(monkeypatch, _FakeClient())
    monkeypatch.setattr(op_secrets, "real_tty", lambda **_kw: _FakeTty().tty())
    real = op_secrets.run_sync

    def run(coro: Any, **kw: Any) -> Any:
        outcome = real(coro, **kw)
        if kw.get("wrote"):
            raise KeyboardInterrupt  # after the create returned, before the result is noted
        return outcome

    monkeypatch.setattr(op_secrets, "run_sync", run)
    result = CliRunner().invoke(main, _put_args("--json", "--from-file", str(path)))
    payload = json.loads(result.output)
    assert "may or may not have been created" in payload["message"]
    assert "nothing was written" not in payload["message"]
    assert "secret list" in payload["hint"]
    assert path.exists()


def test_put_from_file_an_absolute_path_does_not_need_a_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _secret_file(tmp_path)

    def gone() -> str:
        raise FileNotFoundError("cwd removed")

    monkeypatch.setattr(os, "getcwd", gone)
    assert op_secrets.read_secret_file(str(path)).fields == (("password", _FAKE_VALUE),)
    with pytest.raises(op_secrets.SecretError) as caught:
        op_secrets.read_secret_file("relative.json")
    assert caught.value.kind == op_secrets.KIND_USAGE
    assert "working directory is gone" in caught.value.message


def test_consume_reports_a_renamed_source_as_missing_not_deleted(tmp_path: Path) -> None:
    path = _secret_file(tmp_path)
    checked = op_secrets.read_secret_file(str(path))
    path.rename(path.with_name("renamed.json"))
    outcome = op_secrets.consume_secret_file(checked)
    assert outcome.state == op_secrets.CONSUMED_MISSING
    assert "renamed file still holds the values" in outcome.detail
    assert (path.parent / "renamed.json").exists()


def test_a_failing_close_never_replaces_a_refusal_or_the_cleanup_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_close = os.close

    def bad_close(fd: int) -> None:
        real_close(fd)
        # Only blumkin's own closes fail; subprocess and the interpreter close descriptors too.
        if sys._getframe(1).f_code.co_filename.endswith("op_secrets.py"):
            raise OSError(errno.EIO, "deferred write error")

    path = _secret_file(tmp_path, '{"password": 5}')
    monkeypatch.setattr(os, "close", bad_close)
    with pytest.raises(op_secrets.SecretError) as caught:  # the refusal, not the OSError
        op_secrets.read_secret_file(str(path))
    assert "must be a string" in caught.value.message
    good = _secret_file(tmp_path)
    monkeypatch.setattr(os, "close", real_close)
    checked = op_secrets.read_secret_file(str(good))
    monkeypatch.setattr(os, "close", bad_close)
    outcome = op_secrets.consume_secret_file(checked)  # returns instead of raising
    assert outcome.state == op_secrets.CONSUMED_UNZEROED
    assert not good.exists()
