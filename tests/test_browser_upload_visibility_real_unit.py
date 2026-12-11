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
<div style="width: 200px; height: 40px; overflow: auto">
  <div style="height: 300px"></div><input id="scrolled-away" type="file">
</div>
<div style="width: 100px; height: 30px; overflow: hidden">
  <input id="escaping" type="file" style="position: absolute; left: 400px; top: 200px">
</div>
<div style="width: 100px; height: 30px; overflow: hidden; position: relative">
  <input id="held" type="file" style="position: absolute; left: 400px; top: 0">
</div>
<div style="width: 200px; height: 40px; overflow-x: hidden; overflow-y: auto">
  <div style="height: 300px"></div><input id="one-axis" type="file">
</div>
<div style="width: 100px; height: 30px; overflow: hidden; transform: translateX(0)">
  <input id="moved" type="file" style="position: absolute; left: 400px; top: 0">
</div>
<div style="width: 100px; height: 30px; overflow: hidden; transform: translateX(0)">
  <input id="fixed-moved" type="file" style="position: fixed; left: 400px; top: 0">
</div>
<div style="width: 100px; height: 30px; overflow: hidden">
  <input id="fixed-free" type="file" style="position: fixed; left: 50px; top: 60px">
</div>
<div style="width: 100px; height: 30px; overflow: hidden; contain: paint">
  <input id="contained" type="file" style="position: absolute; left: 400px; top: 0">
</div>
<div style="width: 200px; height: 40px; overflow: hidden">
  <div style="height: 40px; overflow: auto">
    <div style="height: 300px"></div><input id="nested-scroller" type="file">
  </div>
</div>
<div style="width: 100px; height: 30px; overflow: hidden; translate: 0 0">
  <input id="translated" type="file" style="position: absolute; left: 400px; top: 0">
</div>
<div style="width: 100px; height: 30px; overflow: hidden; container-type: inline-size">
  <input id="container" type="file" style="position: absolute; left: 400px; top: 0">
</div>
<input id="fixed-away" type="file" style="position: fixed; left: 5000px; top: 0">
<input id="fixed-here" type="file" style="position: fixed; left: 10px; top: 10px">
<div style="clip-path: inset(100%)"><input id="path-clipped" type="file"></div>
<input id="wide" type="file" style="margin-left: 3000px">
<div style="height: 3000px"></div>
"""


@pytest.mark.parametrize(
    ("element", "hidden"),
    [
        ("plain", False),
        ("scrolled", False),
        ("scrolled-away", False),  # reachable by scrolling its container
        ("escaping", False),  # absolute, so a non-positioned clipping ancestor does not cut it
        ("held", True),  # absolute inside a positioned clipping ancestor, cut off by it
        ("one-axis", False),  # only x is cut off, and the input is scrolled away on y
        ("wide", False),  # beyond the viewport, but on a page that scrolls there
        ("moved", True),  # a transformed ancestor is the containing block of an absolute input
        ("fixed-moved", True),  # and of a fixed one
        ("fixed-free", False),  # a fixed input with no transformed ancestor is not clipped
        ("contained", True),  # `contain: paint` makes an ancestor one too
        ("nested-scroller", False),  # a scroller inside a clipping shell can bring it into view
        ("translated", True),  # `translate` alone makes a containing block
        ("container", True),  # so does a size container
        ("fixed-away", True),  # the viewport holds it, and it lies outside the viewport
        ("fixed-here", False),
        ("path-clipped", True),  # an ancestor's clip-path hides it
        ("clipped", True),
        ("offscreen", True),
    ],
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
            page.evaluate("window.scrollTo(0, 800)")  # a scrolled page moves boxes up
            assert page.locator(f"#{element}").evaluate(_UPLOAD_INFO_JS) is hidden
        finally:
            browser.close()
