"""`read_field` in a real Chrome (opt-in: BLUMKIN_BROWSER_TESTS=1, #617)."""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("BLUMKIN_BROWSER_TESTS") != "1", reason="needs BLUMKIN_BROWSER_TESTS=1"
)

_PAGE = """
<label>Card <input id=a value="4111 1111"></label>
<label>Pass <input type=password value="hunter2"></label>
<label>Code <input autocomplete="one-time-code" value="123456"></label>
<label>Tokens <input autocomplete="section-b current-password" value="s3cret"></label>
<label>Cleared <textarea id=cleared>12.50</textarea></label>
<label>Long <input id=long></label>
<label>Type <select id=type><option value="">-</option>
<option value="14">Ground Transportation</option>
<option value="15">Lodging</option><option value="16" id=wide>W</option></select></label>
<label>Twin <input value="x"></label><label>Twin <input value="y"></label>
"""


def test_read_field_reports_each_outcome_in_a_real_page() -> None:
    from playwright.sync_api import sync_playwright

    from blumkin.browser.cdp import FieldTarget, PlaywrightDriver
    from blumkin.browser.discovery import resolve_browser

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(resolve_browser(None).path), headless=True, args=["--no-sandbox"]
        )
        try:
            page = browser.new_page()
            page.set_content(_PAGE)
            driver = PlaywrightDriver(browser=browser, page=page, playwright=None, timeout_s=1)

            found = driver.read_field("Card")
            assert (found.status, found.value) == ("read", "4111 1111")
            assert driver.read_field("Pass").status == "unreadable"
            assert driver.read_field("Code").status == "unreadable"
            assert driver.read_field("Tokens").status == "unreadable"
            assert driver.read_field("Twin").status == "ambiguous"
            assert driver.read_field("Twin", FieldTarget(nth=3)).status == "missing"
            page.evaluate("document.getElementById('long').value = 'a'.repeat(100001)")
            assert driver.read_field("Long").status == "unreadable"
            page.evaluate("document.getElementById('cleared').value = ''")
            cleared = driver.read_field("Cleared")
            assert (cleared.status, cleared.value) == ("read", "")
            assert driver.read_field("Nothing here").status == "missing"
            page.select_option("#type", label="Ground Transportation")
            chosen = driver.read_field("Type")
            assert (chosen.value, chosen.shown) == ("14", "Ground Transportation")
            assert driver.read_field("Card").shown is None
            page.evaluate("document.getElementById('wide').label = 'a'.repeat(100001)")
            page.select_option("#type", value="16")
            wide = driver.read_field("Type")
            assert (wide.status, wide.value, wide.shown) == ("read", "16", None)
        finally:
            browser.close()
