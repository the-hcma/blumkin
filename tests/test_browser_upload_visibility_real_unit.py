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
<div style="clip-path: inset(0)"><input id="path-whole" type="file"></div>
<input id="fixed-wide" type="file" style="position: fixed; left: 200vw; top: 20px">
<input id="fixed-below" type="file" style="position: fixed; left: 10px; top: 200vh">
<div id="host-faded" style="opacity: 0"></div>
<div id="host-cut" style="width: 100px; height: 30px; overflow: hidden"></div>
<script>
  for (const id of ["host-faded", "host-cut"]) {
    const root = document.getElementById(id).attachShadow({mode: "open"});
    root.innerHTML = `<input id="${id}-input" type="file"
      style="${id === "host-cut" ? "position: relative; left: 400px" : ""}">`;
  }
</script>
<div style="position: fixed; transform: translateX(0); width: 20px; height: 20px; top: 0; left: 0">
  <input id="fixed-in-fixed" type="file" style="position: fixed; left: 5000px; top: 0">
</div>
<div style="position: fixed; transform: translateX(0); width: 20px; height: 20px; top: 0; left: 0">
  <input id="fixed-in-fixed-near" type="file" style="position: fixed; left: 2px; top: 2px">
</div>
<div style="width: 100px; height: 30px; overflow: hidden">
  <div style="width: 100px; margin-left: 200px; overflow: hidden">
    <input id="nested-clips" type="file" style="margin-left: -200px; width: 300px">
  </div>
</div>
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
        ("container", False),  # a size container alone is not a containing block (Chromium)
        ("nested-clips", True),  # two clips that between them leave nothing of the input
        ("fixed-away", True),  # the viewport holds it, and it lies outside the viewport
        ("fixed-here", False),
        ("path-clipped", True),  # an ancestor's clip-path hides it
        ("path-whole", False),  # a clip-path that leaves the whole input
        ("fixed-wide", True),  # fixed, 200vw to the right: scrolling cannot reach it
        ("fixed-below", True),  # fixed, below the viewport
        ("host-faded-input", True),  # in a shadow root under an opacity-0 host
        ("host-cut-input", True),  # in a shadow root whose host cuts it off
        ("fixed-in-fixed", True),  # in view ancestor, but the input is far beyond the viewport
        ("fixed-in-fixed-near", False),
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
            if element.startswith("path-"):  # a clip-path is judged where the page can be asked
                page.locator(f"#{element}").evaluate("(e) => e.scrollIntoView({block: 'center'})")
            assert page.locator(f"#{element}").evaluate(_UPLOAD_INFO_JS) is hidden
        finally:
            browser.close()


def test_an_input_scrolled_up_inside_its_own_scroller_is_still_reachable() -> None:
    from playwright.sync_api import sync_playwright

    from blumkin.browser.cdp import _UPLOAD_INFO_JS
    from blumkin.browser.discovery import resolve_browser

    page_html = (
        '<div id="roller" style="width: 200px; height: 40px; overflow: auto">'
        '<input id="above" type="file"><div style="height: 400px"></div></div>'
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(resolve_browser(None).path), headless=True, args=["--no-sandbox"]
        )
        try:
            page = browser.new_page()
            page.set_content(page_html)
            page.evaluate("document.getElementById('roller').scrollTop = 300")
            # scrolled past the input, which now lies above the document's top edge
            assert page.locator("#above").evaluate(_UPLOAD_INFO_JS) is False
        finally:
            browser.close()
