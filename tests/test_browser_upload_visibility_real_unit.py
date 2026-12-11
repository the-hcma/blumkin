"""Which file inputs count as visible, in a real Chrome (BLUMKIN_BROWSER_TESTS=1, #941)."""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("BLUMKIN_BROWSER_TESTS") != "1", reason="needs BLUMKIN_BROWSER_TESTS=1"
)

_PAGE = """
<style>body { margin: 0; }</style>
<input id="plain" type="file">
<div style="width: 100px; height: 30px; overflow: hidden">
  <div style="margin-left: 300px"><input id="clipped" type="file"></div>
</div>
<input id="offscreen" type="file" style="position: absolute; left: -5000px; top: 0">
<div style="width: 200px; height: 40px; overflow: auto"><input id="scrolled" type="file"></div>
"""


@pytest.mark.parametrize(
    ("element", "hidden"),
    [("plain", False), ("scrolled", False), ("clipped", True), ("offscreen", True)],
)
def test_the_visibility_probe_sees_what_an_ancestor_clips_or_the_page_leaves_out(
    element: str, hidden: bool
) -> None:
    from playwright.sync_api import sync_playwright

    from blumkin.browser.cdp import _UPLOAD_INFO_JS
    from blumkin.browser.discovery import resolve_browser

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(resolve_browser(None).path), headless=True, args=["--no-sandbox"]
        )
        try:
            page = browser.new_page()
            page.set_content(_PAGE)
            assert page.locator(f"#{element}").evaluate(_UPLOAD_INFO_JS) is hidden
        finally:
            browser.close()
