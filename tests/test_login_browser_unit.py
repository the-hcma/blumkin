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

    def run(argv: list[str], **kwargs: Any) -> Any:
        assert kwargs.get("shell") is not True and kwargs["timeout"] > 0
        calls.append(argv)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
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
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    default = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: default.append(url) or True)
    with sign_in_page(_cfg(login_browser=("nope", "{url}"))):
        assert webbrowser.open(_URL) is True
    assert default == [_URL]
    assert "login_browser" in capsys.readouterr().err


def test_a_missing_program_falls_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("nope")

    monkeypatch.setattr(subprocess, "run", boom)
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
