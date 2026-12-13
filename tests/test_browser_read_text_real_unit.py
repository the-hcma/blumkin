"""The page-text read in a real Chrome: a native dropdown is one line, not its whole list (#933)."""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("BLUMKIN_BROWSER_TESTS") != "1", reason="needs BLUMKIN_BROWSER_TESTS=1"
)

_PAGE = """
<label for="kind">Type</label>
<select id="kind">
  <option>Airfare</option><option selected>Lodging</option><option>Meals</option>
</select>
<p>Amount 4.20</p>
<select id="plain" style="display: block !important"><option>Only</option></select>
<select id="many" multiple>
  <option selected>Red</option><option selected>Blue</option><option>Green</option>
</select>
<select id="empty"><option value="" selected></option><option>One</option></select>
<select id="invisible" style="visibility: hidden">
  <option>Ghost A</option><option>Ghost B</option>
</select>
<select id="hidden" style="display: none">
  <option>Secret A</option><option>Secret B</option>
</select>
"""


def _read(collapse: bool) -> tuple[str, str]:
    from playwright.sync_api import sync_playwright

    from blumkin.browser.cdp import _PAGE_TEXT_JS
    from blumkin.browser.discovery import resolve_browser

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(resolve_browser(None).path), headless=True, args=["--no-sandbox"]
        )
        try:
            page = browser.new_page()
            page.set_content(_PAGE)
            got = page.evaluate(_PAGE_TEXT_JS, collapse)
            text = str(got["text"])
            assert "Airfare" in got["full"] and "Meals" in got["full"]  # the scan sees it all
            after = page.evaluate("document.querySelector('#kind').getAttribute('style')")
            important = page.evaluate("document.querySelector('#plain').getAttribute('style')")
            spans = page.evaluate("document.querySelectorAll('span').length")
            # the page is left exactly as it was found: no style attribute added, one kept as is
            assert after is None and spans == 0
            assert important == "display: block !important"
            return text, page.inner_text("body")
        finally:
            browser.close()


def test_a_collapsed_read_names_the_selected_option_and_the_count_not_the_list() -> None:
    text, plain = _read(True)
    assert "[3 options, selected: Lodging]" in text
    assert "Airfare" not in text and "Meals" not in text
    assert "Amount 4.20" in text
    assert "[2 options, selected: ]" in text
    assert "Secret A" not in text  # a hidden dropdown stays out, as it does in a plain read
    assert "Ghost A" not in text and "selected: Ghost" not in text  # also visibility: hidden
    assert "[3 options, selected: Red, Blue]" in text  # a multi-select names every choice
    assert text.count("options, selected") == 4
    assert "Airfare" in plain  # the plain read really does list them


def test_an_expanded_read_is_the_plain_page_text() -> None:
    text, plain = _read(False)
    assert text == plain


def test_a_match_says_when_it_is_a_table_rows_own_field() -> None:
    from playwright.sync_api import sync_playwright

    from blumkin.browser.cdp import _MATCH_INFO_JS
    from blumkin.browser.discovery import resolve_browser

    html = (
        '<label>Date <input id="form" type="text"></label>'
        '<table><tr><td><label>Date <input id="row" type="text"></label></td></tr></table>'
        '<table role="presentation"><tr><td><label>Date <input id="layout" type="text">'
        "</label></td></tr></table>"
        '<div role="row"><label>Date <input id="aria" type="text"></label></div>'
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(resolve_browser(None).path), headless=True, args=["--no-sandbox"]
        )
        try:
            page = browser.new_page()
            page.set_content(html)
            assert page.locator("#form").evaluate(_MATCH_INFO_JS)["row"] is False
            assert page.locator("#row").evaluate(_MATCH_INFO_JS)["row"] is True
            assert page.locator("#aria").evaluate(_MATCH_INFO_JS)["row"] is True
            # a table that only lays the form out is the form, not a row of data
            assert page.locator("#layout").evaluate(_MATCH_INFO_JS)["row"] is False
        finally:
            browser.close()
