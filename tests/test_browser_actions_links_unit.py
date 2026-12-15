"""A task that declares only `allowed_links` has chosen its controls (#990)."""

from __future__ import annotations

from blumkin.browser.actions import _declares_no_controls
from blumkin.config import BrowserTaskPolicy


def test_a_task_with_only_allowed_links_is_not_in_open_mode() -> None:
    assert not _declares_no_controls(BrowserTaskPolicy(allowed_links=("Time Period *",)))


def test_a_task_with_no_control_setting_is_in_open_mode() -> None:
    assert _declares_no_controls(BrowserTaskPolicy())
