"""Optional extras: install hints match the install method, doctor lists them (#930)."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from blumkin import extras
from blumkin.install_method import (
    METHOD_EDITABLE_PIPX,
    METHOD_EDITABLE_UV,
    METHOD_PIPX,
    METHOD_SOURCE_CHECKOUT,
    METHOD_UNMANAGED,
    METHOD_UV_TOOL,
    Checkout,
    Install,
)


def _install(method: str, checkout: Path | None = None) -> Install:
    box = None
    if checkout is not None:
        box = Checkout(behind_origin=None, branch=None, dirty=None, head=None, path=checkout)
    return Install(checkout=box, managed_path=None, method=method)


@pytest.fixture(autouse=True)
def _nothing_installed(monkeypatch) -> None:
    monkeypatch.setattr(extras, "_installed_extras", lambda: [])


def test_installed_extras_ride_along(monkeypatch) -> None:
    monkeypatch.setattr(extras, "_installed_extras", lambda: ["xlsx"])
    cmd = extras.install_command(("ocr",), _install(METHOD_PIPX))
    assert cmd == "pipx install --force 'blumkin[ocr,xlsx]'"


def test_source_checkout_syncs_the_extra(tmp_path: Path) -> None:
    cmd = extras.install_command(("ocr",), _install(METHOD_SOURCE_CHECKOUT, tmp_path))
    assert shlex.split(cmd) == ["uv", "sync", "--project", str(tmp_path), "--extra", "ocr"]


def test_a_checkout_path_with_a_quote_stays_one_argument() -> None:
    path = Path("/work/Sam's/blumkin")
    cmd = extras.install_command(("ocr",), _install(METHOD_EDITABLE_UV, path))
    assert shlex.split(cmd) == [
        "uv",
        "tool",
        "install",
        "-e",
        "/work/Sam's/blumkin[ocr]",
        "--force",
    ]


def test_pipx_install_gets_a_pipx_command() -> None:
    cmd = extras.install_command(("ocr",), _install(METHOD_PIPX))
    assert cmd == "pipx install --force 'blumkin[ocr]'"


def test_uv_tool_install_gets_a_uv_command() -> None:
    cmd = extras.install_command(("xlsx",), _install(METHOD_UV_TOOL))
    assert cmd == "uv tool install --force 'blumkin[xlsx]'"


def test_editable_installs_name_their_checkout() -> None:
    path = Path("/src/blumkin")
    assert (
        extras.install_command(("ocr",), _install(METHOD_EDITABLE_PIPX, path))
        == "pipx install --editable --force '/src/blumkin[ocr]'"
    )
    assert (
        extras.install_command(("ocr",), _install(METHOD_EDITABLE_UV, path))
        == "uv tool install -e '/src/blumkin[ocr]' --force"
    )


def test_unmanaged_install_falls_back_to_pip() -> None:
    cmd = extras.install_command(("ocr",), _install(METHOD_UNMANAGED))
    assert cmd == "pip install 'blumkin[ocr]'"


def test_missing_extra_hint_uses_the_detected_install(monkeypatch) -> None:
    monkeypatch.setattr(extras, "detect_install", lambda: _install(METHOD_PIPX))
    hint = extras.missing_extra_hint("xlsx", needs="docs read")
    assert hint == "docs read needs the xlsx extra: pipx install --force 'blumkin[xlsx]'"


def test_report_lists_each_extra_with_what_it_unlocks(monkeypatch) -> None:
    monkeypatch.setattr(extras, "_module_present", lambda name: name != "pytesseract")
    monkeypatch.setattr(extras.shutil, "which", lambda name: None)
    rows = {row["name"]: row for row in extras.extras_report()}
    assert set(rows) == {"ocr", "onepassword", "xlsx"}
    assert rows["ocr"]["installed"] is False
    assert rows["ocr"]["missing_modules"] == ["pytesseract"]
    assert rows["ocr"]["missing_binaries"] == ["tesseract", "pdfinfo", "pdftoppm"]
    assert rows["xlsx"]["installed"] is True
    assert all(row["unlocks"] for row in rows.values())


def test_pdf_text_reading_needs_no_extra() -> None:
    import tomllib

    data = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    assert any(dep.startswith("pdfplumber") for dep in data["project"]["dependencies"])
    assert data["project"]["optional-dependencies"]["pdf"] == []


def test_keychain_extra_rides_along_off_macos(monkeypatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(extras.sys, "platform", "linux")
    monkeypatch.setattr(extras, "_module_present", lambda name: name == "keyring")
    assert extras._installed_extras() == ["keychain"]
