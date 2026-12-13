"""How a refusal for an ambiguous label lists its matches (#933)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from blumkin.browser.cdp import PlaywrightDriver


class _Handle:
    def __init__(self, info: dict[str, Any]) -> None:
        self._info = info

    def element_handle(self, timeout: int) -> _Handle:
        return self

    def evaluate(self, script: str) -> dict[str, Any]:
        return self._info


class _Base:
    def __init__(self, infos: list[dict[str, Any]]) -> None:
        self._infos = infos

    def nth(self, index: int) -> _Handle:
        return _Handle(self._infos[index])


def _describe(infos: list[dict[str, Any]]) -> str:
    owner = SimpleNamespace(_timeout_ms=1000)
    return PlaywrightDriver._describe_matches(owner, _Base(infos), len(infos))  # type: ignore[arg-type]


def test_a_match_inside_a_table_row_is_marked_so_the_forms_own_field_can_be_told_apart() -> None:
    text = _describe(
        [
            {"role": "textbox", "name": "Date", "visible": True, "row": False},
            {"role": "textbox", "name": "Date", "visible": True, "row": True},
        ]
    )

    assert text == "1. textbox 'Date'; 2. textbox 'Date' (in a table row)"


def test_a_hidden_match_in_a_row_says_both() -> None:
    text = _describe([{"role": "textbox", "name": "Amount", "visible": False, "row": True}])

    assert text == "1. textbox 'Amount' (hidden) (in a table row)"
