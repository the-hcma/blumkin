"""`login_browser`: where `auth login` opens the sign-in page, and the printed URL (#992)."""

from __future__ import annotations

import subprocess
import webbrowser
from types import SimpleNamespace
from typing import Any, cast

import pytest

from blumkin.auth import sign_in_page
from blumkin.config import BlumkinConfig, _login_browser
from blumkin.providers.kind import ProviderConfigError

_URL = "https://login.microsoftonline.com/tenant/oauth2/v2.0/authorize?client_id=x"


def _cfg(**extra: Any) -> BlumkinConfig:
    return cast(BlumkinConfig, SimpleNamespace(email="me@example.com", **extra))


def test_unset_is_empty() -> None:
    assert _login_browser({}) == ()


def test_a_list_with_one_url_placeholder_is_accepted() -> None:
    argv = ["open", "-na", "Microsoft Edge", "--args", "--profile-directory=Profile 1", "{url}"]
    assert _login_browser({"login_browser": argv}) == tuple(argv)


@pytest.mark.parametrize(
    "bad",
    [
        "open {url}",
        [],
        ["open"],
        ["open", "{url}", "{url}"],
        ["open", "x{url}"],
        ["", "{url}"],
        ["open", 3, "{url}"],
        ["{url}"],
    ],
)
def test_anything_else_is_refused(bad: Any) -> None:
    with pytest.raises(ProviderConfigError, match="login_browser"):
        _login_browser({"login_browser": bad})


def test_the_sign_in_url_and_account_are_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url) or True)
    with sign_in_page(_cfg(login_browser=())):
        assert webbrowser.open(_URL) is True
    assert opened == [_URL]
    err = capsys.readouterr().err
    assert _URL in err and "me@example.com" in err


def test_a_login_browser_runs_the_command_with_the_url_as_one_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    class Proc:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            assert kwargs.get("shell") is not True
            calls.append(argv)

        def wait(self, timeout: float) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", Proc)
    default = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: default.append(url) or True)
    cfg = _cfg(login_browser=("open", "-na", "Edge", "{url}"))
    with sign_in_page(cfg):
        assert webbrowser.open(_URL) is True
    assert calls == [["open", "-na", "Edge", _URL]]
    assert default == []


def test_a_failing_login_browser_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Proc:
        def __init__(self, *a: Any, **k: Any) -> None: ...

        def wait(self, timeout: float) -> int:
            return 1

    monkeypatch.setattr(subprocess, "Popen", Proc)
    default = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: default.append(url) or True)
    with sign_in_page(_cfg(login_browser=("nope", "{url}"))):
        assert webbrowser.open(_URL) is True
    assert default == [_URL]
    assert "login_browser" in capsys.readouterr().err


def test_a_missing_program_falls_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("nope")

    monkeypatch.setattr(subprocess, "Popen", boom)
    default = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: default.append(url) or True)
    with sign_in_page(_cfg(login_browser=("nope", "{url}"))):
        webbrowser.open(_URL)
    assert default == [_URL]


def test_the_default_open_is_restored_after_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    original = lambda url, *a, **k: True  # noqa: E731
    monkeypatch.setattr(webbrowser, "open", original)
    with sign_in_page(_cfg(login_browser=())):
        assert webbrowser.open is not original
    assert webbrowser.open is original


def test_a_browser_that_stays_running_counts_as_launched_and_is_not_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[str] = []

    class Proc:
        def __init__(self, *a: Any, **k: Any) -> None: ...

        def wait(self, timeout: float) -> int:
            raise subprocess.TimeoutExpired("edge", timeout)

        def kill(self) -> None:
            killed.append("kill")

    monkeypatch.setattr(subprocess, "Popen", Proc)
    default = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: default.append(url) or True)
    with sign_in_page(_cfg(login_browser=("edge", "{url}"))):
        assert webbrowser.open(_URL) is True
    assert default == [] and killed == []


def test_create_credential_runs_the_interactive_login_inside_the_sign_in_page(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    from blumkin.auth import create_credential

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "profiles" / "default").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "c"\ntenant_id = "contoso.com"\n'
        'login_browser = ["edge", "{url}"]\n'
    )
    (tmp_path / "profiles" / "default" / "msal_token_cache.json").write_text("{}")
    seen: list[bool] = []
    cred = MagicMock()
    cred.authenticate.side_effect = lambda **_: seen.append(webbrowser.open.__name__ == "open_page")
    with (
        patch("blumkin.auth.InteractiveBrowserCredential", return_value=cred),
        patch("blumkin.auth._save_auth_record"),
        patch("blumkin.auth.save_token_cache"),
    ):
        create_credential(allow_interactive=True)
    assert seen == [True]
    assert webbrowser.open.__name__ != "open_page"


def test_a_stale_record_prompt_inside_get_token_also_goes_through_the_sign_in_page(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    from blumkin.auth import create_credential

    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "profiles" / "default").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "c"\ntenant_id = "contoso.com"\n'
        'login_browser = ["edge", "{url}"]\n'
    )
    (tmp_path / "profiles" / "default" / "msal_token_cache.json").write_text("{}")
    (tmp_path / "profiles" / "default" / "auth_record.json").write_text("record")
    wrapped: list[bool] = []
    cred = MagicMock()
    cred.get_token.side_effect = lambda *_: wrapped.append(webbrowser.open.__name__ == "open_page")
    with (
        patch("blumkin.auth.AuthenticationRecord.deserialize", return_value=MagicMock()),
        patch("blumkin.auth.InteractiveBrowserCredential", return_value=cred),
        patch("blumkin.auth.save_token_cache"),
        patch("blumkin.auth.secret_store.save_after_refresh"),
    ):
        create_credential(allow_interactive=True)
    assert wrapped == [True]


def test_google_gets_no_browser_when_login_browser_is_unset() -> None:
    from blumkin.auth import google_login_browser

    assert google_login_browser(_cfg(login_browser=())) is None


def test_google_opens_the_consent_page_through_login_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.auth import google_login_browser

    calls: list[list[str]] = []

    class Proc:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            calls.append(argv)

        def wait(self, timeout: float) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", Proc)
    name = google_login_browser(_cfg(login_browser=("edge", "--profile=P", "{url}")))
    assert name
    assert webbrowser.get(name).open(_URL, new=1, autoraise=True) is True
    assert calls == [["edge", "--profile=P", _URL]]


def test_google_falls_back_to_the_default_when_login_browser_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from blumkin.auth import google_login_browser

    def boom(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("nope")

    monkeypatch.setattr(subprocess, "Popen", boom)
    default: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: default.append(url) or True)
    name = google_login_browser(_cfg(login_browser=("nope", "{url}")))
    assert name
    assert webbrowser.get(name).open(_URL, new=1, autoraise=True) is True
    assert default == [_URL]
    assert "login_browser" in capsys.readouterr().err


def test_the_google_consent_flow_is_given_the_login_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from unittest.mock import MagicMock, patch

    from google.oauth2.credentials import Credentials

    from blumkin.providers import google_auth

    flow = MagicMock()
    flow.run_local_server.return_value = Credentials(token="t")
    cfg = _cfg(login_browser=("edge", "{url}"))
    with (
        patch.object(google_auth, "_client_config", return_value={}),
        patch.object(google_auth.InstalledAppFlow, "from_client_config", return_value=flow),
    ):
        google_auth._consent_once(cfg, force_consent=False)
    assert flow.run_local_server.call_args.kwargs["browser"]
    flow.reset_mock()
    cfg2 = _cfg(login_browser=())
    with (
        patch.object(google_auth, "_client_config", return_value={}),
        patch.object(google_auth.InstalledAppFlow, "from_client_config", return_value=flow),
    ):
        google_auth._consent_once(cfg2, force_consent=False)
    assert flow.run_local_server.call_args.kwargs["browser"] is None


def test_google_fallback_does_not_recurse_when_no_default_browser_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.auth import google_login_browser

    def boom(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("nope")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(webbrowser, "_tryorder", [], raising=False)
    name = google_login_browser(_cfg(login_browser=("nope", "{url}")))
    assert name
    browser = webbrowser.get(name)
    # The default lookup walks the registry, which holds this controller: it must decline.
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0, autoraise=True: browser.open(url))
    assert browser.open(_URL) is False


def test_two_google_attempts_get_their_own_browser_names() -> None:
    from blumkin.auth import google_login_browser

    a = google_login_browser(_cfg(login_browser=("a", "{url}")))
    b = google_login_browser(_cfg(login_browser=("b", "{url}")))
    assert a and b and a != b
