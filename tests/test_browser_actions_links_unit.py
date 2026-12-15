"""A task that declares only `allowed_links` has chosen its controls (#990)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from blumkin.browser.actions import _declares_no_controls, _policy_for
from blumkin.browser.guard import SubmitBlockedError
from blumkin.config import BrowserTaskPolicy


def test_a_task_with_only_allowed_links_is_not_in_open_mode() -> None:
    assert not _declares_no_controls(BrowserTaskPolicy(allowed_links=("Time Period *",)))


def test_a_task_with_no_control_setting_is_in_open_mode() -> None:
    assert _declares_no_controls(BrowserTaskPolicy())


def _setup(policy: BrowserTaskPolicy) -> Any:
    return SimpleNamespace(browser=SimpleNamespace(tasks={"t": policy}))


def test_the_guard_policy_carries_the_tasks_allowed_links() -> None:
    policy = _policy_for(_setup(BrowserTaskPolicy(allowed_links=("Time Period *",))), "t")
    assert policy.allowed_links == frozenset({"Time Period *"})
    assert policy.open_controls is False


def test_a_finalizing_link_pattern_is_refused_when_the_task_is_loaded() -> None:
    with pytest.raises(SubmitBlockedError):
        _policy_for(_setup(BrowserTaskPolicy(allowed_links=("Submit *",))), "t")
