"""The submit guard: a browser task can fill and upload but never finalize (issue #467)."""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from blumkin.browser.cdp import (
    AccountPick,
    BrowserActionError,
    CellEdit,
    ControlInfo,
    DownloadedFile,
    FieldInspection,
    FieldReading,
    FrameCapture,
    FrameInfo,
    OptionsListing,
    PageText,
    RequestEntry,
    UploadObservation,
)
from blumkin.browser.guard import (
    DEFAULT_DENY_NAMES,
    GuardedDriver,
    GuardPolicy,
    SubmitBlockedError,
    attach_guarded,
)
from blumkin.browser.profiles import BrowserProfile

_CELL = ControlInfo(tag="div", input_type="", in_form=False)
_PLAIN = ControlInfo(tag="button", input_type="button", in_form=False)


class _Raw:
    """A stand-in for the raw driver: records what reaches the page."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        #: The names a picked tile shows the guard's vet callback.
        self.tile_names: list[str] = ["ada@example.com"]
        self.blocked_page = False
        self.controls: dict[str, ControlInfo] = {}
        #: The text of the dropdown option `edit_cell` would click, shown to the name check.
        self.cell_option: str | None = None
        self.fields: dict[str, ControlInfo] = {}
        #: What the guard's vet callback is shown when `select` clicks something.
        self.select_probe: ControlInfo | None = None
        #: The accessible name the field resolved to, shown to the guard's name check.
        self.select_field_name: str | None = None
        #: The tasks the window indicator was shown for (kept apart from `calls`).
        self.marks: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
        self.frame_chunks: tuple[str, ...] = ()
        self.net_installed = 0
        #: name -> roles a control of that name exists in.
        self.present: dict[str, tuple[str, ...]] = {}
        self.probes: list[tuple[str, tuple[str, ...], float]] = []
        #: The `nth` each lookup and each click was given.
        self.nths: list[int | None] = []
        self.prefixes: list[bool] = []
        #: The frame target each lookup and each click or pick was given (None for the page).
        self.frames: list[Any] = []
        self.url = "https://erp.example.com/expenses"

    def matching_roles(
        self,
        name: str,
        roles: Sequence[str],
        wait_s: float,
        nth: int | None = None,
        frame: Any = None,
    ) -> tuple[str, ...]:
        self.probes.append((name, tuple(roles), wait_s))
        self.frames.append(frame)
        self.nths.append(nth)
        present = self.present.get(name, tuple(roles) if len(roles) == 1 else ("button",))
        return tuple(role for role in roles if role in present)

    def checked_download(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        *,
        save_to: Path,
        timeout_s: float,
    ) -> DownloadedFile:
        vet(self.controls.get(name, _PLAIN))
        self.calls.append(("download", role, name, timeout_s))
        return DownloadedFile(url="https://a.example.com/f", filename="f.vtt", path=save_to / "x")

    def aria_snapshot(self) -> str:
        self.calls.append(("aria",))
        return '- button "Go"'

    def role_aria_snapshot(self, role: str, name: str | None = None) -> tuple[str, int] | None:
        self.calls.append(("role-aria", role, name))
        return None

    def role_count(self, role: str) -> int:
        return 0

    def set_dialog_landmarks(self, groups: Sequence[Sequence[str]]) -> None:
        self.landmarks = tuple(tuple(group) for group in groups)

    def block_form_submission(self, *, background_writes: bool = False) -> None:
        self.net_installed += 1
        self.background_writes = background_writes

    def checked_pick(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        nth: int | None = None,
        prefix: bool = False,
        frame: Any = None,
    ) -> None:
        vet(self.controls.get(name, _PLAIN))
        self.nths.append(nth)
        self.frames.append(frame)
        self.prefixes.append(prefix)
        self.calls.append(("pick", role, name))

    def checked_click(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        nth: int | None = None,
        frame: Any = None,
    ) -> None:
        vet(self.controls.get(name, _PLAIN))
        self.nths.append(nth)
        self.frames.append(frame)
        self.calls.append(("click", role, name))

    def dismiss(self) -> None:
        self.calls.append(("dismiss",))

    def close(self) -> None:
        self.calls.append(("close",))

    def describe_field(self, label: str, target: Any = None) -> ControlInfo:
        return self.fields.get(label, ControlInfo(tag="input", input_type="text", in_form=True))

    def edit_cell(
        self,
        row: str,
        column: str,
        value: str | None,
        grid: int,
        vet: Callable[[ControlInfo], None],
        vet_name: Callable[[str], None],
    ) -> CellEdit:
        vet(self.controls.get(f"cell:{row}:{column}", _CELL))
        if self.cell_option is not None:
            vet_name(self.cell_option)
        self.calls.append(("edit_cell", row, column, value, grid))
        return CellEdit(
            column=5,
            column_label="Mon,Nov 02",
            columns=17,
            edited=value is not None,
            row=2,
            row_label="2",
            rows=12,
            text="8 hours" if value is None else f"{value} hours",
        )

    def fill(self, label: str, value: str, target: object = None) -> str | None:
        self.calls.append(("fill", label, value))
        return value

    def read_field(self, label: str, target: object = None) -> FieldReading:
        self.calls.append(("read_field", label))
        return FieldReading("read", "held")

    def frame_aria_snapshot(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> str:
        self.calls.append(("frame-aria", index, is_allowed("a.example.com")))
        return '- tab "Transcript"'

    def frame_list(
        self, is_allowed: Callable[[str], bool], *, wait_s: float = 0.0
    ) -> tuple[FrameInfo, ...]:
        self.calls.append(("frames", is_allowed("a.example.com")))
        return (
            FrameInfo(allowed=True, host="a.example.com", index=1, origin="https://a.example.com"),
        )

    def goto(self, url: str) -> None:
        self.calls.append(("goto", url))

    def raw_press(self, label: str, key: str, target: Any = None) -> None:
        self.calls.append(("press", label, key))

    def press_field(self, label: str, key: str, target: Any, vet: Any) -> None:
        vet(self.describe_field(label))
        self.calls.append(("press", label, key))

    def read_frame_text(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> PageText:
        self.calls.append(("frame-text", index, is_allowed("a.example.com")))
        return PageText(text="pane", injection_warning=None)

    def read_text(self, *, collapse_options: bool = False) -> PageText:
        return PageText(text="Total 12.50", injection_warning=None)

    def scroll_frame_text(
        self, is_allowed: Callable[[str], bool], *, max_steps: int, wait_s: float
    ) -> FrameCapture:
        self.calls.append(("scroll", is_allowed("x.sharepoint.com"), max_steps))
        return FrameCapture(
            chunks=self.frame_chunks, reached_end=True, reached_top=True, steps=1, url="u"
        )

    def sign_in_pass(self, is_sign_in_host: Callable[[str], bool], is_task_host: Any = None) -> Any:
        return contextlib.nullcontext()

    def title(self) -> str:
        return "Expenses"

    def select(
        self,
        label: str,
        option: str,
        target: object = None,
        vet: Any = None,
        vet_name: Any = None,
    ) -> str | None:
        self.calls.append(("select", label, option))
        if vet_name is not None and self.select_field_name is not None:
            vet_name(self.select_field_name)
        if self.select_probe is not None and vet is not None:
            vet(self.select_probe)
        return option

    def inspect_field(self, label: str, target: object = None) -> FieldInspection:
        self.calls.append(("inspect_field", label, target))
        return FieldInspection("found", count=1, tag="input", visible=True, enabled=True)

    def list_requests(self) -> tuple[RequestEntry, ...]:
        self.calls.append(("list_requests",))
        return ()

    def list_options(
        self, label: str, target: object = None, vet: Any = None, vet_name: Any = None
    ) -> OptionsListing:
        self.calls.append(("list_options", label))
        if vet_name is not None and self.select_field_name is not None:
            vet_name(self.select_field_name)
        if self.select_probe is not None and vet is not None:
            vet(self.select_probe)
        return OptionsListing(("Regular Pay", "Holiday"))

    def upload(self, label: str, path: Path, target: object = None) -> UploadObservation:
        self.calls.append(("upload", label, str(path)))
        return UploadObservation("shown", False, (path.name,))

    def mark_window(
        self, task: str, hosts: Sequence[str] = (), blocked: Sequence[str] = ()
    ) -> None:
        self.marks.append((task, tuple(hosts), tuple(blocked)))

    def access_blocked(self, hosts: Sequence[str]) -> bool:
        self.calls.append(("access_blocked", tuple(hosts)))
        return self.blocked_page

    def pick_account(
        self,
        email: str,
        hosts: Sequence[str],
        blocked: Sequence[str],
        vet_names: Any = None,
    ) -> AccountPick:
        self.calls.append(("pick_account", email, tuple(hosts), tuple(blocked)))
        if vet_names is not None and not vet_names(self.tile_names):
            return AccountPick("denied", 1)
        return AccountPick("ok", 1)

    def wait_ms(self, milliseconds: int) -> None:
        self.calls.append(("wait_ms", milliseconds))


def _guard(
    *allowed: str,
    allow_all: bool = False,
    open_: bool = False,
    deny: tuple[str, ...] = (),
    confirm: tuple[str, ...] = (),
    draft: tuple[str, ...] = (),
    landmarks: tuple[str, ...] | tuple[tuple[str, ...], ...] = (),
    in_form: bool = False,
    links: tuple[str, ...] = (),
) -> tuple[_Raw, GuardedDriver]:
    raw = _Raw()
    policy = GuardPolicy(
        allow_all_controls=allow_all,
        allowed_controls=frozenset(allowed),
        allowed_links=frozenset(links),
        open_controls=open_,
        dialog_confirm=frozenset(confirm),
        dialog_confirm_in_form=in_form,
        dialog_landmarks=landmarks,
        draft_controls=frozenset(draft),
        extra_deny_names=deny,
    )
    return raw, GuardedDriver(raw, policy)


def test_building_a_guarded_driver_installs_the_network_safety_net_once() -> None:
    raw, _ = _guard()
    assert raw.net_installed == 1


def test_a_declared_ordinary_button_is_clicked() -> None:
    raw, driver = _guard("Add line")
    driver.click("Add line")
    assert raw.calls == [("click", "button", "Add line")]


def test_nth_reaches_the_lookup_and_the_click() -> None:
    raw, driver = _guard("More actions")
    driver.click("More actions", "button", nth=3)
    assert raw.nths == [3, 3]
    assert raw.calls == [("click", "button", "More actions")]


def test_nth_never_widens_what_a_task_may_click() -> None:
    """The name must still be declared, and a finalizing name is still refused (#573)."""
    raw, driver = _guard("Add line")
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("More actions", "button", nth=2)
    raw2, driver2 = _guard("Submit report")
    with pytest.raises(SubmitBlockedError, match="finalizing"):
        driver2.click("Submit report", "button", nth=1)
    assert raw.calls == [] and raw2.calls == []


def test_nth_without_a_role_still_asks_for_one_when_the_name_is_in_two_roles() -> None:
    raw, driver = _guard("More actions")
    raw.present["More actions"] = ("button", "link")
    with pytest.raises(BrowserActionError, match="pass --role"):
        driver.click("More actions", nth=2)
    assert raw.calls == []


def test_nth_must_be_a_positive_whole_number() -> None:
    _, driver = _guard("More actions")
    for bad in (0, -1, True, "2", 1.5):
        with pytest.raises(ValueError, match="nth"):
            driver.click("More actions", "button", nth=bad)  # type: ignore[arg-type]


def test_a_declared_button_outside_any_form_is_clicked_even_with_the_default_submit_type() -> None:
    raw, driver = _guard("Add line")
    raw.controls["Add line"] = ControlInfo(tag="button", input_type="submit", in_form=False)
    driver.click("Add line")
    assert raw.calls == [("click", "button", "Add line")]


def test_an_undeclared_control_is_refused() -> None:
    raw, driver = _guard("Add line")
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Delete everything")
    assert "not declared" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize("input_type", ["submit", "image"])
def test_a_submit_input_is_refused_even_when_declared(input_type: str) -> None:
    raw, driver = _guard("Go")
    raw.controls["Go"] = ControlInfo(tag="input", input_type=input_type, in_form=False)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Go")
    assert "submit" in str(excinfo.value).lower()
    assert raw.calls == []


def test_a_submit_button_inside_a_form_is_refused_even_when_declared() -> None:
    raw, driver = _guard("Continue")
    raw.controls["Continue"] = ControlInfo(tag="button", input_type="submit", in_form=True)
    with pytest.raises(SubmitBlockedError):
        driver.click("Continue")
    assert raw.calls == []


def test_a_control_with_a_formaction_is_refused_even_when_declared() -> None:
    raw, driver = _guard("Alt")
    raw.controls["Alt"] = ControlInfo(
        tag="button", input_type="button", in_form=True, has_formaction=True
    )
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Alt")
    assert "formaction" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize(
    "href",
    [
        "javascript:document.forms[0].submit()",
        " JavaScript:void(0)",
        "data:text/html,<form></form>",
        "vbscript:x",
        "java\tscript:alert(1)",
    ],
)
def test_a_link_that_runs_script_is_refused_even_when_declared(href: str) -> None:
    raw, driver = _guard("Continue")
    raw.controls["Continue"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Continue", "link")
    assert "script" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize("href", ["https://erp.example.com/next", "/next", "#section", ""])
def test_an_ordinary_declared_link_is_clicked(href: str) -> None:
    raw, driver = _guard("Next week")
    raw.controls["Next week"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    driver.click("Next week", "link")
    assert raw.calls == [("click", "link", "Next week")]


def test_a_control_whose_click_handler_submits_a_form_is_refused() -> None:
    raw, driver = _guard("Tidy")
    raw.controls["Tidy"] = ControlInfo(
        tag="button",
        input_type="button",
        in_form=True,
        inline_handler="document.forms[0].submit()",
    )
    with pytest.raises(SubmitBlockedError):
        driver.click("Tidy")
    assert raw.calls == []


@pytest.mark.parametrize("role", ["textbox", "heading", "row", "form", "", "BUTTON "])
def test_only_clickable_roles_are_accepted(role: str) -> None:
    raw, driver = _guard("Add line")
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Add line", role)
    assert "role" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize("role", ["button", "checkbox", "link", "menuitem", "radio", "tab"])
def test_the_clickable_roles_work(role: str) -> None:
    raw, driver = _guard("Add line")
    driver.click("Add line", role)
    assert raw.calls == [("click", role, "Add line")]


@pytest.mark.parametrize(
    "name",
    [
        "Submit",
        "SUBMIT",
        " submit ",
        "Sub\u200bmit",
        "Send report",
        "File report",
        "Confirm",
        "Confirmation",
        "Pay now",
        "Payment",
        "Save and Submit",
        "Place order",
        "Finish",
        "Complete",
        "Approve",
        "Resend",
        "Resubmit",
        "Sending",
        "Authorize",
        "Checkout",
        "Buy now",
        "Publish",
        "Register",
        "Transmit",
    ],
)
def test_a_control_named_like_a_finalizing_action_is_refused_even_when_declared(
    name: str,
) -> None:
    raw, driver = _guard(name)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click(name)
    assert "never submits" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize("name", ["Add line", "Profile", "Resubmission notes", "Next week", "Save"])
def test_ordinary_names_are_not_mistaken_for_finalizing_ones(name: str) -> None:
    raw, driver = _guard(name)
    driver.click(name)
    assert raw.calls == [("click", "button", name)]


@pytest.mark.parametrize("role", ["checkbox", "link", "option", "tab", "treeitem"])
def test_deny_list_mode_clicks_an_undeclared_navigation_control(role: str) -> None:
    raw, driver = _guard(allow_all=True)
    raw.present["10/27/2026"] = (role,)
    raw.controls["10/27/2026"] = ControlInfo(tag="a", input_type="", in_form=False, href="/x")
    assert driver.click("10/27/2026", role) == role
    assert raw.calls == [("click", role, "10/27/2026")]


@pytest.mark.parametrize("name", ["Save and Close", "Save", "Calculate", "Create Item"])
def test_deny_list_mode_never_opens_up_a_button(name: str) -> None:
    raw, driver = _guard(allow_all=True)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click(name, "button")
    assert "not declared" in str(excinfo.value)
    with pytest.raises(SubmitBlockedError):
        driver.click(name)
    assert raw.calls == []
    raw, driver = _guard(name, allow_all=True)
    assert driver.click(name) == "button"


@pytest.mark.parametrize(
    "info",
    [
        ControlInfo(tag="button", input_type="button", in_form=False),
        ControlInfo(tag="input", input_type="button", in_form=False),
    ],
)
@pytest.mark.parametrize("role", ["link", "tab", "option", "checkbox", "treeitem"])
def test_deny_list_mode_treats_a_button_element_as_a_button_whatever_its_role(
    role: str, info: ControlInfo
) -> None:
    raw, driver = _guard(allow_all=True)
    raw.present["Save"] = (role,)
    raw.controls["Save"] = info
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Save", role)
    assert "is a button" in str(excinfo.value)
    assert raw.calls == []
    raw, driver = _guard("Save", allow_all=True)
    raw.present["Save"] = (role,)
    raw.controls["Save"] = info
    assert driver.click("Save", role) == role


def test_deny_list_mode_still_clicks_a_real_link_and_a_declared_confirm_button() -> None:
    raw, driver = _guard(allow_all=True, confirm=("OK",))
    raw.present["Details"] = ("link",)
    raw.controls["Details"] = ControlInfo(tag="a", input_type="", in_form=False, href="/x")
    assert driver.click("Details", "link") == "link"
    raw.controls["OK"] = ControlInfo(
        tag="button", input_type="button", in_form=False, in_dialog=True, form_in_dialog=True
    )
    assert driver.click("OK") == "button"


def test_deny_list_mode_lets_the_found_role_decide_when_none_is_given() -> None:
    raw, driver = _guard(allow_all=True)
    raw.present["Next"] = ("link",)
    raw.controls["Next"] = ControlInfo(tag="a", input_type="", in_form=False, href="/next")
    assert driver.click("Next") == "link"
    raw.present["Go on"] = ("button",)
    with pytest.raises(SubmitBlockedError):
        driver.click("Go on")
    assert [call[2] for call in raw.calls] == ["Next"]


def test_deny_list_mode_still_refuses_a_finalizing_name() -> None:
    raw, driver = _guard(allow_all=True)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Submit")
    assert "finalizing" in str(excinfo.value)
    assert raw.calls == []


def test_deny_list_mode_honors_the_tasks_extra_deny_names() -> None:
    raw, driver = _guard(allow_all=True, deny=("release",))
    with pytest.raises(SubmitBlockedError):
        driver.click("Release now")
    assert raw.calls == []


def test_deny_list_mode_never_reaches_a_menu_item_that_is_not_declared() -> None:
    raw, driver = _guard("Open", allow_all=True)
    raw.present["Duplicate"] = ("menuitem",)
    raw.present["Open"] = ("menuitem",)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Duplicate")
    assert "not declared" in str(excinfo.value)
    assert driver.click("Open") == "menuitem"
    assert raw.calls == [("click", "menuitem", "Open")]


@pytest.mark.parametrize("name", ["Delete", "Remove row", "Discard changes", "Duplicate", "Void"])
@pytest.mark.parametrize("role", ["checkbox", "link", "option", "tab", "treeitem"])
def test_deny_list_mode_refuses_a_destructive_name_unless_it_is_listed(
    name: str, role: str
) -> None:
    raw, driver = _guard(allow_all=True)
    raw.present[name] = (role,)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click(name, role)
    assert "not declared" in str(excinfo.value)
    assert raw.calls == []
    raw, driver = _guard(name, allow_all=True)
    raw.present[name] = (role,)
    assert driver.click(name, role) == role


def test_deny_list_mode_refuses_a_destructive_name_a_pattern_does_not_name() -> None:
    raw, driver = _guard("Actions for * Report", allow_all=True)
    raw.present["Delete row"] = ("link",)
    with pytest.raises(SubmitBlockedError):
        driver.click("Delete row", "link")
    assert raw.calls == []


def test_deny_list_mode_refuses_an_undeclared_menu_item_named_by_role() -> None:
    raw, driver = _guard("Actions for * Report", allow_all=True)
    with pytest.raises(SubmitBlockedError):
        driver.check_click("Actions for Q4 Report", "menuitem")
    driver.check_click("Actions for Q4 Report", "link")


@pytest.mark.parametrize(
    "info",
    [
        ControlInfo(tag="input", input_type="submit", in_form=True),
        ControlInfo(tag="a", input_type="", in_form=True, has_formaction=True),
        ControlInfo(tag="a", input_type="", in_form=False, href="javascript:void(0)"),
        ControlInfo(
            tag="a",
            input_type="",
            in_form=True,
            inline_handler="document.forms[0].submit()",
        ),
    ],
)
def test_deny_list_mode_still_vets_the_element_that_would_be_clicked(info: ControlInfo) -> None:
    raw, driver = _guard(allow_all=True)
    raw.present["Tidy"] = ("link",)
    raw.controls["Tidy"] = info
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Tidy", "link")
    assert "not declared" not in str(excinfo.value)
    assert raw.calls == []


def test_deny_list_mode_does_not_open_up_a_download_or_a_flows_tab(tmp_path: Path) -> None:
    raw, driver = _guard("Export", allow_all=True)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.download("Download", save_to=tmp_path)
    assert "not declared" in str(excinfo.value)
    with pytest.raises(SubmitBlockedError):
        driver.check_click("Notes", "tab", declared_only=True)
    driver.check_click("Notes", "tab")
    assert raw.calls == []
    driver.download("Export", save_to=tmp_path)
    assert [call[:3] for call in raw.calls] == [("download", "button", "Export")]


def test_a_tab_named_only_as_a_dialog_confirm_is_not_a_declared_flow_tab() -> None:
    raw, driver = _guard(allow_all=True, confirm=("Notes",))
    with pytest.raises(SubmitBlockedError):
        driver.check_click("Notes", "tab", confirm_ok=False, declared_only=True)
    assert raw.calls == []


def test_deny_list_mode_leaves_dialog_confirm_and_draft_controls_as_they_are() -> None:
    raw, driver = _guard(allow_all=True, confirm=("OK",), draft=("Calculate",))
    raw.controls["OK"] = ControlInfo(
        tag="button", input_type="submit", in_form=True, in_dialog=False
    )
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("OK")
    assert "not in a dialog" in str(excinfo.value)
    raw.controls["Calculate"] = ControlInfo(tag="button", input_type="submit", in_form=True)
    driver.click("Calculate")
    assert raw.calls[-1][-1] == "Calculate"


def test_the_refusal_hint_for_a_deny_list_task_says_what_needs_declaring() -> None:
    raw, driver = _guard(allow_all=True)
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.check_click("Delete row", "button")
    assert "allow_all_controls" in str(excinfo.value)
    assert "menu item" in str(excinfo.value)


def test_a_grid_cell_is_read_without_clicking_or_typing() -> None:
    raw, driver = _guard()
    edit = driver.edit_cell("2", "Mon,Nov 02")
    assert (edit.edited, edit.text) == (False, "8 hours")
    assert raw.calls == [("edit_cell", "2", "Mon,Nov 02", None, 1)]


def test_a_grid_cell_value_is_typed_and_the_grid_number_is_passed_on() -> None:
    raw, driver = _guard()
    edit = driver.edit_cell("1", "5", "8", grid=2)
    assert (edit.edited, edit.text) == (True, "8 hours")
    assert raw.calls == [("edit_cell", "1", "5", "8", 2)]
    driver.edit_cell("1", "5", "")
    assert raw.calls[-1] == ("edit_cell", "1", "5", "", 1)


@pytest.mark.parametrize("value", ["x" * 81, "8\n", "8\t9", "a\x1bb"])
def test_a_grid_cell_value_must_be_a_short_printable_line(value: str) -> None:
    raw, driver = _guard()
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.edit_cell("1", "5", value)
    assert "80 printable characters" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize("value", ["Submit", "Pay now", "send it", "Place order"])
def test_a_grid_cell_value_that_starts_like_a_finalizing_action_is_refused(value: str) -> None:
    raw, driver = _guard()
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.edit_cell("1", "5", value)
    assert "finalizing" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize("value", ["Regular Pay", "Paid Time Off", "Holiday", "8", "休暇"])
def test_a_grid_cell_value_that_only_holds_a_finalizing_word_is_allowed(value: str) -> None:
    raw, driver = _guard()
    driver.edit_cell("1", "5", value)
    assert raw.calls == [("edit_cell", "1", "5", value, 1)]


def test_a_dropdown_option_named_like_a_finalizing_action_is_refused_by_the_guard() -> None:
    raw, driver = _guard()
    raw.cell_option = "Submit"
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.edit_cell("1", "5", "Sub")
    assert "finalizing" in str(excinfo.value)
    assert raw.calls == []
    raw.cell_option = "Paid Time Off"
    driver.edit_cell("1", "5", "Paid")
    raw.cell_option = "Regular Pay"
    driver.edit_cell("1", "5", "Regular")
    assert raw.calls == [("edit_cell", "1", "5", "Paid", 1), ("edit_cell", "1", "5", "Regular", 1)]


@pytest.mark.parametrize("grid", [0, -1, True])
def test_a_grid_number_must_be_a_positive_whole_number(grid: int) -> None:
    raw, driver = _guard()
    with pytest.raises(ValueError):
        driver.edit_cell("1", "5", "8", grid=grid)
    assert raw.calls == []


@pytest.mark.parametrize(
    "info",
    [
        ControlInfo(tag="input", input_type="submit", in_form=True),
        ControlInfo(tag="div", input_type="", in_form=True, has_formaction=True),
        ControlInfo(tag="a", input_type="", in_form=False, href="javascript:void(0)"),
    ],
)
def test_a_grid_cell_is_vetted_like_a_click_on_that_element(info: ControlInfo) -> None:
    raw, driver = _guard()
    raw.controls["cell:1:5"] = info
    with pytest.raises(SubmitBlockedError):
        driver.edit_cell("1", "5", "8")
    assert raw.calls == []


def test_the_default_is_still_deny_by_default() -> None:
    raw, driver = _guard()
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Save and Close")
    assert "not declared" in str(excinfo.value)
    assert raw.calls == []


def test_the_task_can_extend_the_deny_list() -> None:
    raw, driver = _guard("Release", deny=("release",))
    with pytest.raises(SubmitBlockedError):
        driver.click("Release")
    assert raw.calls == []


def test_declared_names_match_exactly_like_the_browser_does() -> None:
    raw, driver = _guard("Add Line")
    with pytest.raises(SubmitBlockedError):
        driver.click("add line")
    with pytest.raises(SubmitBlockedError):
        driver.click("ADD LINE")
    driver.click("Add Line")
    assert raw.calls == [("click", "button", "Add Line")]


def test_a_declared_name_with_odd_spacing_still_matches_after_normalization() -> None:
    raw, driver = _guard("Add  line")
    driver.click(" Add line ")
    assert raw.calls == [("click", "button", " Add line ")]


@pytest.mark.parametrize("key", ["Tab", "Shift+Tab", "Escape", "ArrowDown", "Backspace", "a", "7"])
def test_only_navigation_and_printable_keys_are_allowed(key: str) -> None:
    raw, driver = _guard()
    driver.press("Amount", key)
    assert raw.calls == [("press", "Amount", key)]


@pytest.mark.parametrize(
    "key",
    [
        "Enter",
        "NumpadEnter",
        "Return",
        "Control+Enter",
        "Shift+Enter",
        "Meta+Enter",
        "enter",
        "\n",
        "\r",
        " ",
        "Space",
        "Control+a",
        "Alt+Tab",
        "F5",
        "",
    ],
)
def test_enter_space_modifier_combinations_and_unknown_keys_are_refused(key: str) -> None:
    raw, driver = _guard()
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.press("Amount", key)
    assert "key" in str(excinfo.value)
    assert raw.calls == []


@pytest.mark.parametrize(
    "info",
    [
        ControlInfo(tag="button", input_type="submit", in_form=True),
        ControlInfo(tag="button", input_type="button", in_form=False),
        ControlInfo(tag="input", input_type="submit", in_form=True),
        ControlInfo(tag="input", input_type="image", in_form=True),
        ControlInfo(tag="input", input_type="button", in_form=True),
        ControlInfo(tag="input", input_type="reset", in_form=True),
        ControlInfo(tag="a", input_type="", in_form=False, href="/x"),
    ],
)
def test_a_key_is_never_pressed_on_a_button_like_element(info: ControlInfo) -> None:
    raw, driver = _guard()
    raw.fields["Go now"] = info
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.press("Go now", "a")
    assert "field" in str(excinfo.value)
    assert raw.calls == []


def test_filling_uploading_navigating_and_reading_pass_through(tmp_path: Path) -> None:
    raw, driver = _guard()
    receipt = tmp_path / "r.png"
    driver.goto("https://erp.example.com/expenses")
    driver.fill("Amount", "12.50")
    driver.upload("Receipt", receipt)
    assert driver.read_text().text == "Total 12.50"
    assert driver.title() == "Expenses"
    assert driver.url == "https://erp.example.com/expenses"
    driver.close()
    assert [c[0] for c in raw.calls] == ["goto", "fill", "upload", "close"]


def test_a_refusal_is_logged_by_control_name_only(caplog: pytest.LogCaptureFixture) -> None:
    raw, driver = _guard()
    raw.url = "https://erp.example.com/expenses?token=SECRET-PAGE-VALUE"
    with (
        caplog.at_level(logging.INFO, logger="blumkin.browser.guard"),
        pytest.raises(SubmitBlockedError),
    ):
        driver.click("Submit")
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "Submit" in messages
    assert "refused" in messages
    assert "SECRET-PAGE-VALUE" not in messages
    assert "Total 12.50" not in messages


def test_refusals_follow_the_expected_got_wording() -> None:
    _, driver = _guard()
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Submit")
    message = str(excinfo.value)
    assert message.startswith("Expected ")
    assert ", got " in message


def test_the_public_surface_has_no_way_to_finalize_a_form() -> None:
    _, driver = _guard()
    public = {name for name in dir(driver) if not name.startswith("_")}
    assert public == {
        # Drops the connection after a command's deadline ran out; it acts on no page.
        "abandon",
        "aria_snapshot",
        "check_click",
        "click",
        "dismiss",
        "download",
        "access_blocked",
        "close",
        "edit_cell",
        "fill",
        "frame_aria_snapshot",
        "frame_list",
        "goto",
        "inspect_field",
        "list_options",
        "list_requests",
        "mark_window",
        "navigations",
        "pick",
        "pick_account",
        "press",
        "read_field",
        "read_frame_text",
        "recover_stuck_page",
        "wait_for_navigation",
        "wait_network_quiet",
        "read_text",
        "role_aria_snapshot",
        "role_count",
        "scroll_frame_text",
        "select",
        "settle_page",
        "sign_in_pass",
        "title",
        "track_navigations",
        "upload",
        "url",
        "wait_ms",
    }


def test_the_default_deny_list_names_the_finalizing_words() -> None:
    for word in ("submit", "send", "file", "confirm", "pay", "finish", "complete", "approve"):
        assert word in DEFAULT_DENY_NAMES


@pytest.mark.parametrize(
    ("extra", "name"),
    [
        ("e-mail", "E-mail it"),
        ("e-mail", "Email it"),
        ("re-open", "Re-open case"),
        ("sign off", "Sign-off now"),
        ("e_sign", "E sign"),
        ("Re\u00ad-Open", "re-open"),
    ],
)
def test_a_deny_word_with_punctuation_matches_the_same_way_a_name_is_read(
    extra: str, name: str
) -> None:
    raw, driver = _guard(name, deny=(extra,))
    with pytest.raises(SubmitBlockedError):
        driver.click(name)
    assert raw.calls == []


def test_attach_guarded_closes_the_raw_driver_when_the_safety_net_cannot_be_installed() -> None:
    class _NetFails(_Raw):
        def block_form_submission(self, *, background_writes: bool = False) -> None:
            raise BrowserActionError("Expected the safety net, got an error")

    raw = _NetFails()
    with pytest.raises(BrowserActionError):
        attach_guarded(
            BrowserProfile(task="x", path=Path("/nonexistent")),
            GuardPolicy(),
            attach_raw=lambda profile, **kwargs: raw,
        )
    assert ("close",) in raw.calls


def test_frame_reads_pass_through_the_guard_with_the_hosts_check() -> None:
    raw, driver = _guard()
    assert driver.frame_list(lambda host: True)[0].host == "a.example.com"
    assert driver.read_frame_text(1, lambda host: True).text == "pane"
    assert driver.frame_aria_snapshot(1, lambda host: False) == '- tab "Transcript"'
    assert driver.aria_snapshot() == '- button "Go"'
    assert raw.calls == [
        ("frames", True),
        ("frame-text", 1, True),
        ("frame-aria", 1, False),
        ("aria",),
    ]


def test_click_without_a_role_finds_the_one_role_and_reports_it() -> None:
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("tab",)
    assert driver.click("Notes") == "tab"
    assert ("click", "tab", "Notes") in raw.calls


_TREE_ITEM = ControlInfo(tag="div", input_type="", in_form=False)


def test_click_by_name_reaches_a_navigation_item_named_with_a_noun_like_payments() -> None:
    raw, driver = _guard("Payment methods")
    raw.present["Payment methods"] = ("treeitem",)
    raw.controls["Payment methods"] = _TREE_ITEM
    assert driver.click("Payment methods") == "treeitem"
    assert ("click", "treeitem", "Payment methods") in raw.calls


def test_click_by_name_still_refuses_a_button_named_payment_methods_after_the_role_resolves() -> (
    None
):
    raw, driver = _guard("Payment methods")
    raw.present["Payment methods"] = ("button",)
    with pytest.raises(SubmitBlockedError):
        driver.click("Payment methods")
    assert not any(call[0] == "click" for call in raw.calls)


def test_click_without_a_role_refuses_an_ambiguous_name_listing_the_roles() -> None:
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("link", "tab")
    with pytest.raises(BrowserActionError, match="link, tab"):
        driver.click("Notes")
    assert not any(call[0] == "click" for call in raw.calls)


def test_click_without_a_role_fails_when_no_role_has_the_control() -> None:
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ()
    with pytest.raises(BrowserActionError, match="named 'Notes'"):
        driver.click("Notes", wait_s=2.0)
    # The wait for a control, then one look with no wait at the grid roles (for the `pick` hint).
    assert [probe[0::2] for probe in raw.probes] == [("Notes", 2.0), ("Notes", 0.0)]


def test_a_typed_role_fails_at_once_when_the_name_is_in_another_role() -> None:
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("tab",)
    with pytest.raises(
        BrowserActionError, match="link named 'Notes'.*a tab named 'Notes'.*--role tab"
    ):
        driver.click("Notes", "link", wait_s=30.0, wrong_role_fast=True)
    # a short grace in the role given, then one look at the other roles: not the whole wait
    assert [probe[0::2] for probe in raw.probes] == [("Notes", 5.0), ("Notes", 0.0)]
    assert raw.probes[0][1] == ("link",) and "link" not in raw.probes[1][1]
    assert not any(call[0] == "click" for call in raw.calls)


def test_a_recorded_role_waits_the_whole_wait_and_then_names_the_other_role() -> None:
    """A slow page can legitimately show the same name in two roles, one of them late."""
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("tab",)
    with pytest.raises(
        BrowserActionError, match="within 30 seconds, got none; a tab named 'Notes' exists"
    ) as error:
        driver.click("Notes", "link", wait_s=30.0)
    assert "--role" not in str(error.value)  # the caller has no option to change
    assert [probe[0::2] for probe in raw.probes] == [("Notes", 30.0), ("Notes", 0.0)]


def test_a_typed_role_keeps_waiting_when_the_name_is_in_no_role_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.browser import guard

    raw, driver = _guard("Notes")
    raw.present["Notes"] = ()
    clock = iter([0.0, 5.0])  # the grace probe spent its 5 seconds
    monkeypatch.setattr(guard.time, "monotonic", lambda: next(clock))
    with pytest.raises(BrowserActionError, match="within 30 seconds, got none") as error:
        driver.click("Notes", "link", wait_s=30.0, wrong_role_fast=True)
    assert "--role" not in str(error.value)
    assert [probe[0::2] for probe in raw.probes] == [
        ("Notes", 5.0),
        ("Notes", 0.0),  # nothing under another role either, so it waits on
        ("Notes", 25.0),
        ("Notes", 0.0),
    ]


def test_the_look_at_the_other_roles_counts_toward_the_wait_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from blumkin.browser import guard

    raw, driver = _guard("Notes")
    raw.present["Notes"] = ()
    clock = iter([100.0, 106.0])  # the first probe and the look at the other roles took 6 s
    monkeypatch.setattr(guard.time, "monotonic", lambda: next(clock))

    with pytest.raises(BrowserActionError, match="within 7 seconds"):
        driver.click("Notes", "link", wait_s=7.0, wrong_role_fast=True)

    waits = [probe[2] for probe in raw.probes if probe[2] > 0.0]
    assert waits == [5.0, pytest.approx(1.0)]  # 7 s asked for, 6 s already spent


def test_a_typed_role_that_shows_in_the_grace_time_does_not_look_further() -> None:
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("link",)

    driver.click("Notes", "link", wait_s=30.0, wrong_role_fast=True)

    assert [probe[0::2] for probe in raw.probes] == [("Notes", 5.0)]
    assert any(call[0] == "click" for call in raw.calls)


def test_a_typed_role_with_nth_waits_the_whole_wait_in_one_probe() -> None:
    """A list still rendering has fewer than `nth` matches for a while: that is waited out."""
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("link",)

    driver.click("Notes", "link", wait_s=30.0, nth=3, wrong_role_fast=True)

    assert [probe[0::2] for probe in raw.probes] == [("Notes", 30.0)]


def test_click_with_a_role_and_a_short_wait_probes_once_then_hints() -> None:
    raw, driver = _guard("Notes")
    raw.present["Notes"] = ("tab",)
    with pytest.raises(BrowserActionError, match="a tab named 'Notes' exists"):
        driver.click("Notes", "link", wait_s=1.0, wrong_role_fast=True)
    assert [probe[0::2] for probe in raw.probes] == [("Notes", 1.0), ("Notes", 0.0)]


def test_the_policy_is_checked_before_the_page_is_probed() -> None:
    raw, driver = _guard("Notes")
    with pytest.raises(SubmitBlockedError):
        driver.click("Submit")
    with pytest.raises(SubmitBlockedError):
        driver.click("Other")
    assert raw.calls == []
    assert raw.probes == []


def test_check_click_applies_the_policy_without_touching_the_page() -> None:
    raw, driver = _guard("Notes")
    driver.check_click("Notes", "tab")
    with pytest.raises(SubmitBlockedError):
        driver.check_click("Other", "tab")
    with pytest.raises(SubmitBlockedError):
        driver.check_click("Notes", "heading")
    assert raw.calls == [] and raw.probes == []


def test_download_applies_the_click_policy_before_the_page_is_probed(tmp_path: Path) -> None:
    raw, driver = _guard("Download")
    for bad in ("Submit", "Other"):
        with pytest.raises(SubmitBlockedError):
            driver.download(bad, save_to=tmp_path)
    assert raw.calls == [] and raw.probes == []


def test_download_finds_the_control_by_name_and_returns_the_file(tmp_path: Path) -> None:
    raw, driver = _guard("Download")
    raw.present["Download"] = ("button",)
    got = driver.download("Download", save_to=tmp_path, wait_s=3.0)
    assert got.filename == "f.vtt"
    assert raw.probes[0][2] == 3.0
    assert ("download", "button", "Download", 30.0) in raw.calls


def test_download_refuses_a_control_that_submits(tmp_path: Path) -> None:
    raw, driver = _guard("Download")
    raw.controls["Download"] = ControlInfo(tag="button", input_type="submit", in_form=True)
    with pytest.raises(SubmitBlockedError):
        driver.download("Download", save_to=tmp_path)


def test_the_guard_asks_for_the_lenient_net_unless_the_policy_is_strict() -> None:
    raw = _Raw()
    GuardedDriver(raw, GuardPolicy())
    assert raw.background_writes is False
    strict = _Raw()
    GuardedDriver(strict, GuardPolicy(block_background_writes=True))
    assert strict.background_writes is True


def test_select_passes_through_and_returns_what_the_field_shows() -> None:
    raw, driver = _guard()

    assert driver.select("Type", "Taxi") == "Taxi"
    assert raw.calls == [("select", "Type", "Taxi")]


@pytest.mark.parametrize(
    ("label", "option"), [("Type", "Submit"), ("Pay now", "Card"), ("Action", "Confirm")]
)
def test_select_refuses_a_finalizing_label_or_option_before_the_page_is_touched(
    label: str, option: str
) -> None:
    raw, driver = _guard()

    with pytest.raises(SubmitBlockedError):
        driver.select(label, option)

    assert raw.calls == []


def test_a_bad_nth_is_refused_before_the_page_is_touched() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    for target in (FieldTarget(nth=0), FieldTarget(nth=True)):
        with pytest.raises(ValueError, match="Expected"):
            driver.fill("Date", "x", target)
        with pytest.raises(ValueError, match="Expected"):
            driver.select("Type", "Taxi", target)
        with pytest.raises(ValueError, match="Expected"):
            driver.upload("File", Path("/tmp/x"), target)

    assert raw.calls == []


def test_select_hands_the_driver_a_vet_that_refuses_a_submit_control() -> None:
    raw, driver = _guard()
    raw.select_probe = ControlInfo(tag="button", input_type="submit", in_form=True)

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.select("Continue", "x")


def test_select_never_goes_through_a_clickable_role_that_is_not_a_dropdown() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    with pytest.raises(SubmitBlockedError, match="not one a dropdown has"):
        driver.select("Save draft", "x", FieldTarget(role="button"))

    assert raw.calls == []


def test_a_role_that_is_not_a_field_role_is_refused_for_fill_and_upload_too() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    with pytest.raises(ValueError, match="field role"):
        driver.fill("Date", "x", FieldTarget(role="textbx"))
    with pytest.raises(ValueError, match="field role"):
        driver.upload("File", Path("/tmp/x"), FieldTarget(role="button"))

    assert raw.calls == []


def test_select_shows_the_resolved_field_name_to_the_finalizing_check() -> None:
    raw, driver = _guard()
    raw.select_field_name = "Submit action"

    with pytest.raises(SubmitBlockedError, match="field's own name"):
        driver.select("Action", "Draft")


def test_a_harmless_resolved_field_name_passes_the_name_check() -> None:
    raw, driver = _guard()
    raw.select_field_name = "Expense type"

    assert driver.select("Type", "Taxi") == "Taxi"


# --------------------------------------------------------------------------- dialog confirm (#587)


def _ok_button(
    *,
    in_dialog: bool,
    form_in_dialog: bool,
    has_formaction: bool = False,
    inline_handler: str = "",
    dialog_controls: tuple[str, ...] = (),
    complete: bool = True,
    input_type: str = "submit",
) -> ControlInfo:
    return ControlInfo(
        tag="button",
        input_type=input_type,
        in_form=True,
        in_dialog=in_dialog,
        form_in_dialog=form_in_dialog,
        has_formaction=has_formaction,
        inline_handler=inline_handler,
        dialog_controls=dialog_controls,
        dialog_controls_complete=complete,
    )


def test_a_dialog_confirm_button_is_clicked_inside_a_dialog_with_its_own_form() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=True)

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_a_dialog_confirm_button_outside_any_dialog_is_refused() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=False, form_in_dialog=False)

    with pytest.raises(SubmitBlockedError, match="not in a dialog"):
        driver.click("OK")

    assert raw.calls == []


def test_a_dialog_nested_in_the_page_form_is_not_a_safe_place_to_confirm() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=False)

    with pytest.raises(SubmitBlockedError, match="its form is not the dialog's"):
        driver.click("OK")

    assert raw.calls == []


def test_the_same_name_declared_only_as_a_plain_control_stays_refused_as_a_submit() -> None:
    raw, driver = _guard("OK")
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=True)

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.click("OK")


def test_a_name_that_is_not_declared_at_all_is_still_refused() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["Close"] = _ok_button(in_dialog=True, form_in_dialog=True)

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Close")


@pytest.mark.parametrize(
    "extra",
    [{"has_formaction": True}, {"inline_handler": "this.form.submit()"}],
)
def test_a_dialog_confirm_is_still_refused_with_a_formaction_or_a_submitting_handler(
    extra: dict[str, Any],
) -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=True, **extra)

    with pytest.raises(SubmitBlockedError):
        driver.click("OK")

    assert raw.calls == []


@pytest.mark.parametrize("name", ["Submit", "Pay now", "Send", "Confirm payment", "File report"])
def test_a_finalizing_name_can_never_be_a_dialog_confirm(name: str) -> None:
    with pytest.raises(SubmitBlockedError, match="not finalizing"):
        _guard(confirm=(name,))


def test_a_task_extra_deny_name_cannot_be_a_dialog_confirm_either() -> None:
    with pytest.raises(SubmitBlockedError, match="not finalizing"):
        _guard(confirm=("Release",), deny=("release",))


def test_a_dialog_confirm_never_unlocks_the_report_own_submit_button() -> None:
    raw, driver = _guard("Add line", confirm=("OK",))
    raw.controls["Submit"] = _ok_button(in_dialog=True, form_in_dialog=True)

    with pytest.raises(SubmitBlockedError):
        driver.click("Submit")

    assert raw.calls == []


def test_a_modal_wrapped_around_the_whole_report_does_not_qualify() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(
        in_dialog=True, form_in_dialog=True, dialog_controls=("Add line", "OK", "Submit report")
    )

    with pytest.raises(SubmitBlockedError, match="finalizing control"):
        driver.click("OK")

    assert raw.calls == []


def test_a_small_dialog_with_its_own_buttons_qualifies() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(
        in_dialog=True, form_in_dialog=True, dialog_controls=("Add", "Cancel", "OK")
    )

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_a_confirm_only_name_cannot_start_a_download(tmp_path: Path) -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = ControlInfo(
        tag="button", input_type="button", in_form=False, in_dialog=True, form_in_dialog=True
    )

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.download("OK", save_to=tmp_path)

    assert raw.calls == []


def test_check_click_accepts_a_confirm_name_but_not_when_a_download_asks() -> None:
    _, driver = _guard(confirm=("OK",))

    driver.check_click("OK")
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.check_click("OK", confirm_ok=False)


def test_a_name_in_both_lists_is_spared_in_a_dialog_and_a_plain_control_elsewhere() -> None:
    raw, driver = _guard("OK", confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=True)
    driver.click("OK")
    raw.controls["OK"] = _ok_button(in_dialog=False, form_in_dialog=False)

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.click("OK")


def test_a_submit_input_in_a_dialog_is_spared_like_a_submit_button() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = ControlInfo(
        tag="input", input_type="submit", in_form=True, in_dialog=True, form_in_dialog=True
    )

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_nth_picks_a_match_but_each_match_is_vetted_on_its_own() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=False, form_in_dialog=False)

    with pytest.raises(SubmitBlockedError, match="not in a dialog"):
        driver.click("OK", nth=2)

    assert not any(call[0] == "click" for call in raw.calls)


# --------------------------------------------------------------------------- review (#587)


def test_a_confirm_only_ok_that_is_a_plain_button_still_needs_the_dialogs_own_form() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=False, input_type="button")

    with pytest.raises(SubmitBlockedError, match="its form is not the dialog's"):
        driver.click("OK")

    assert raw.calls == []


def test_a_name_that_is_also_a_plain_control_keeps_the_ordinary_rules_for_a_plain_button() -> None:
    raw, driver = _guard("OK", confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=False, input_type="button")

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_a_dialog_with_more_controls_than_could_be_collected_does_not_qualify() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(
        in_dialog=True, form_in_dialog=True, dialog_controls=("Add", "OK"), complete=False
    )

    with pytest.raises(SubmitBlockedError, match="more controls than can be checked"):
        driver.click("OK")

    assert raw.calls == []


@pytest.mark.parametrize(
    "names",
    [
        ("OK", "Submit report"),
        ("OK", "\u2713", "Submit"),  # an icon button whose aria-label is the finalizing word
        ("OK", "pay-button"),  # an id or name that says what the button does
        ("OK", "Cancel", "Send for approval"),
    ],
)
def test_any_name_a_dialog_control_goes_by_that_is_finalizing_disqualifies_the_dialog(
    names: tuple[str, ...],
) -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(in_dialog=True, form_in_dialog=True, dialog_controls=names)

    with pytest.raises(SubmitBlockedError, match="finalizing control"):
        driver.click("OK")


def test_an_icon_only_control_with_no_finalizing_name_does_not_disqualify_the_dialog() -> None:
    raw, driver = _guard(confirm=("OK",))
    raw.controls["OK"] = _ok_button(
        in_dialog=True, form_in_dialog=True, dialog_controls=("OK", "\u00d7", "Close", "close-x")
    )

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


# --------------------------------------------------------------------------- patterns (#588)


@pytest.mark.parametrize(
    "name",
    ["Actions for Trip to Lisbon Report", "Actions for Q3 Offsite Report", "Actions for A Report"],
)
def test_a_declared_pattern_matches_any_trip_name(name: str) -> None:
    raw, driver = _guard("Actions for * Report")

    driver.click(name)

    assert [call[2] for call in raw.calls] == [name]


def test_a_pattern_matches_the_whole_name_and_keeps_its_fixed_text_and_case() -> None:
    _, driver = _guard("Actions for * Report")

    for bad in (
        "Actions for Trip",
        "actions for Trip Report",
        "Trip Actions for X Report",
        "Actions for Report",
        "Open",
    ):
        with pytest.raises(SubmitBlockedError, match="not declared"):
            driver.click(bad)


def test_pattern_characters_other_than_the_star_are_literal() -> None:
    raw, driver = _guard("Row (1) *")

    driver.click("Row (1) details")
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Row 1 details")


def test_a_pattern_never_reaches_a_finalizing_name() -> None:
    raw, driver = _guard("Actions for *")

    for name in ("Actions for Submit Report", "Actions for Payment Report"):
        with pytest.raises(SubmitBlockedError, match="finalizing"):
            driver.click(name)

    assert raw.calls == []


def test_menu_items_stay_individually_declared() -> None:
    raw, driver = _guard("Actions for * Report", "Open")

    driver.click("Open")
    for item in ("Submit", "Delete", "Duplicate"):
        with pytest.raises(SubmitBlockedError):
            driver.click(item)


def test_a_matched_control_is_still_vetted_like_any_other() -> None:
    raw, driver = _guard("Actions for * Report")
    raw.controls["Actions for Trip Report"] = ControlInfo(
        tag="button", input_type="submit", in_form=True
    )

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.click("Actions for Trip Report")

    assert raw.calls == []


@pytest.mark.parametrize(
    "pattern",
    ["*", "**", "a*", "* *", "Submit *", "* Pay", "Send * now", "*Report", "* Report"],
)
def test_a_pattern_that_is_too_loose_or_finalizing_is_refused_up_front(pattern: str) -> None:
    with pytest.raises(SubmitBlockedError, match="control pattern"):
        _guard(pattern)


def test_a_task_extra_deny_word_cannot_hide_in_a_pattern() -> None:
    with pytest.raises(SubmitBlockedError, match="finalizing"):
        _guard("Release *", deny=("release",))


def test_the_refusal_lists_what_the_task_declares() -> None:
    _, driver = _guard("Add line", "Actions for * Report")

    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Delete everything")

    message = str(excinfo.value)
    assert "'Add line'" in message
    assert "'Actions for * Report'" in message
    assert "`*` stands for any text" in message


def test_the_refusal_says_so_when_nothing_is_declared() -> None:
    _, driver = _guard()

    with pytest.raises(SubmitBlockedError, match="declares no controls"):
        driver.click("Anything")


def test_the_refusal_says_the_task_is_in_strict_mode_and_how_to_get_open_mode() -> None:
    _, driver = _guard("Add line")

    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Anything")

    message = str(excinfo.value)
    assert "has a control setting" in message  # why the click is refused
    assert "open mode" in message and "remove" in message  # and the way out


def test_a_task_that_names_a_control_key_with_nothing_in_it_is_told_it_is_strict() -> None:
    _, driver = _guard()  # strict: it chose its controls, and chose none

    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Anything")

    message = str(excinfo.value)
    assert "declares no controls" in message
    assert "strict mode" in message and "open mode" in message


def test_the_deny_list_flag_with_no_list_is_also_told_how_to_leave_strict_mode() -> None:
    _, driver = _guard(allow_all=True)

    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Anything", role="button")

    message = str(excinfo.value)
    assert "allow_all_controls" in message and "strict mode" in message


def test_a_long_declared_list_is_cut_short_in_the_refusal() -> None:
    names = tuple(f"Control {number:02d}" for number in range(15))
    _, driver = _guard(*names)

    with pytest.raises(SubmitBlockedError, match="and 5 more"):
        driver.click("Other")


def test_a_pattern_does_not_make_a_download_or_a_confirm_easier() -> None:
    raw, driver = _guard("Actions for * Report", confirm=("OK",))
    raw.controls["OK"] = ControlInfo(tag="button", input_type="button", in_form=False)

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.download("OK", save_to=Path("/tmp"))


def test_a_pattern_may_hold_at_most_two_stars() -> None:
    _guard("Actions for * Report *")
    with pytest.raises(SubmitBlockedError, match="at most 2"):
        _guard("Actions * for * Report *")


def test_a_pattern_with_many_stars_cannot_hang_on_a_long_hostile_name() -> None:
    import time

    _, driver = _guard("aaaa*a*a")
    started = time.monotonic()

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("a" * 5000 + "b")

    assert time.monotonic() - started < 1.0


def test_consecutive_stars_count_as_one() -> None:
    raw, driver = _guard("Actions for ** Report")

    driver.click("Actions for Trip Report")

    assert [call[2] for call in raw.calls] == ["Actions for Trip Report"]


def test_a_name_longer_than_the_cap_is_never_matched_by_a_pattern() -> None:
    _, driver = _guard("Actions for * Report")

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Actions for " + "x" * 400 + " Report")


def test_a_fullwidth_star_is_not_a_wildcard() -> None:
    raw, driver = _guard("Actions for \uff0a Report")

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Actions for Trip Report")


def test_dialog_confirm_names_are_listed_apart_and_a_star_in_one_is_literal() -> None:
    raw, driver = _guard("Add line", confirm=("OK *",))

    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Other")

    message = str(excinfo.value)
    assert "dialog confirms: 'OK *'" in message
    assert "a `*` stands for any text" not in message
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("OK whatever")


def test_the_star_note_appears_only_when_a_pattern_is_declared() -> None:
    _, plain = _guard("Add line")
    _, patterned = _guard("Actions for * Report")

    with pytest.raises(SubmitBlockedError) as plain_error:
        plain.click("Other")
    with pytest.raises(SubmitBlockedError) as patterned_error:
        patterned.click("Other")

    assert "stands for any text" not in str(plain_error.value)
    assert "stands for any text" in str(patterned_error.value)


def test_a_pattern_can_have_a_leading_and_trailing_fixed_part() -> None:
    raw, driver = _guard("Actions for * Report (draft)")

    driver.click("Actions for Trip Report (draft)")

    assert [call[2] for call in raw.calls] == ["Actions for Trip Report (draft)"]


@pytest.mark.parametrize("role", ["menuitem", "menuitemcheckbox", "menuitemradio"])
def test_a_pattern_never_authorizes_a_menu_item(role: str) -> None:
    raw, driver = _guard("Dupl*")

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Duplicate", role)

    assert not any(call[0] == "click" for call in raw.calls)


def test_a_pattern_does_not_authorize_a_menu_item_found_when_no_role_is_given() -> None:
    raw, driver = _guard("Dupl*")
    raw.present["Duplicate"] = ("menuitem",)

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Duplicate")

    assert not any(call[0] == "click" for call in raw.calls)


def test_a_menu_item_declared_by_its_exact_name_is_still_clicked() -> None:
    raw, driver = _guard("Open", "Actions for * Report")
    raw.present["Open"] = ("menuitem",)

    assert driver.click("Open") == "menuitem"


def test_a_fullwidth_star_in_a_pattern_is_literal_text_not_a_wildcard() -> None:
    raw, driver = _guard("Item * (＊)")

    driver.click("Item row (*)")
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Item row (unrelated)")

    assert [call[2] for call in raw.calls] == ["Item row (*)"]


def test_only_ascii_stars_count_against_the_star_limit() -> None:
    from blumkin.browser.guard import validate_control_patterns

    validate_control_patterns(["Actions for * Report ＊＊＊"])


def test_a_pattern_cannot_open_a_confirm_only_name_outside_a_dialog() -> None:
    raw, driver = _guard("Clos*", confirm=("Close",))
    raw.present["Close"] = ("menuitem",)
    raw.controls["Close"] = ControlInfo(tag="div", input_type="", in_form=False)

    with pytest.raises(SubmitBlockedError, match="not in a dialog"):
        driver.click("Close")

    assert not any(call[0] == "click" for call in raw.calls)


def test_a_private_use_character_in_a_pattern_is_refused() -> None:
    from blumkin.browser.guard import validate_control_patterns

    with pytest.raises(SubmitBlockedError, match="private-use"):
        validate_control_patterns(["Item * ()"])


# --------------------------------------------------------------------------- draft controls (#614)


def _calculate_button(**kwargs: object) -> ControlInfo:
    """A page-level submit-type `Calculate` button in the report's own form (not in a dialog)."""
    fields: dict[str, object] = {"tag": "button", "input_type": "submit", "in_form": True}
    fields.update(kwargs)
    return ControlInfo(**fields)  # type: ignore[arg-type]


def test_a_declared_draft_control_may_be_a_submit_type_button_in_the_page_form() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button()

    driver.click("Calculate")

    assert raw.calls == [("click", "button", "Calculate")]


def test_the_same_button_is_refused_when_it_is_not_declared_as_a_draft_control() -> None:
    raw, driver = _guard("Calculate")
    raw.controls["Calculate"] = _calculate_button()

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.click("Calculate")

    assert not any(call[0] == "click" for call in raw.calls)


def test_a_draft_control_needs_no_allowed_controls_entry() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(input_type="button")

    driver.click("Calculate")

    assert raw.calls == [("click", "button", "Calculate")]


def test_other_buttons_stay_refused_next_to_a_declared_draft_control() -> None:
    raw, driver = _guard("Save", draft=("Calculate",))
    raw.controls["Save"] = _calculate_button()

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.click("Save")


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"has_formaction": True}, "formaction"),
        ({"href": "javascript:save()", "tag": "a", "input_type": ""}, "must be a button"),
        ({"inline_handler": "this.form.submit()"}, "click handler submits"),
    ],
)
def test_a_draft_control_is_still_refused_when_it_is_deceptive(
    extra: dict[str, object], reason: str
) -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(**extra)

    with pytest.raises(SubmitBlockedError, match=reason):
        driver.click("Calculate")

    assert not any(call[0] == "click" for call in raw.calls)


@pytest.mark.parametrize("name", ["Submit", "Pay now", "Send", "Confirm", "Submit and calculate"])
def test_a_finalizing_name_can_never_be_declared_as_a_draft_control(name: str) -> None:
    with pytest.raises(SubmitBlockedError, match="draft_controls"):
        _guard(draft=(name,))


def test_a_draft_control_name_cannot_hold_a_wildcard() -> None:
    with pytest.raises(SubmitBlockedError, match="draft_controls"):
        _guard(draft=("Calc*",))


def test_a_task_extra_deny_word_also_blocks_a_draft_control_name() -> None:
    with pytest.raises(SubmitBlockedError, match="draft_controls"):
        _guard(draft=("Release hold",), deny=("release",))


def test_a_control_that_merely_starts_with_a_draft_name_is_not_a_draft_control() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate Total"] = _calculate_button()

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Calculate Total")


def test_a_draft_name_is_refused_when_the_clicked_name_is_finalizing() -> None:
    raw, driver = _guard(draft=("Calculate",))

    with pytest.raises(SubmitBlockedError, match="finalizing"):
        driver.click("Calculate Submit")


def test_a_draft_control_cannot_start_a_download() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button()

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.download("Calculate", save_to=Path("/tmp"))


def test_a_draft_control_is_vetted_per_match_when_a_nth_is_given() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(has_formaction=True)

    with pytest.raises(SubmitBlockedError, match="formaction"):
        driver.click("Calculate", nth=2)


def test_the_form_submission_net_is_installed_whatever_the_draft_controls() -> None:
    raw, _ = _guard(draft=("Calculate",))

    assert raw.net_installed == 1


@pytest.mark.parametrize(
    "own",
    [
        ("Calculate", "Submit expense report"),
        ("Calculate", "submitReport"),
        ("Calculate", "Pay now"),
        ("Calculate", "S\u200bubmit"),
    ],
)
def test_a_page_cannot_pass_its_real_submit_off_as_a_draft_control(own: tuple[str, ...]) -> None:
    """The accessible name is `Calculate`, but the element's text, value or id says otherwise."""
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(own_names=own)

    with pytest.raises(SubmitBlockedError, match="also goes by"):
        driver.click("Calculate")

    assert not any(call[0] == "click" for call in raw.calls)


def test_a_draft_control_whose_other_names_are_harmless_is_clicked() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(own_names=("Calculate", "calcButton"))

    driver.click("Calculate")

    assert raw.calls == [("click", "button", "Calculate")]


@pytest.mark.parametrize(
    "extra",
    [{"tag": "input", "input_type": "image"}, {"tag": "a", "input_type": ""}, {"tag": "div"}],
)
def test_only_a_real_button_can_be_a_draft_control(extra: dict[str, object]) -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(**extra)

    with pytest.raises(SubmitBlockedError, match="must be a button"):
        driver.click("Calculate")


@pytest.mark.parametrize("role", ["link", "tab", "menuitem", "checkbox"])
def test_a_draft_name_does_not_authorize_a_click_in_another_role(role: str) -> None:
    raw, driver = _guard(draft=("Calculate",))

    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Calculate", role)


@pytest.mark.parametrize("name", ["", "   ", "\u200b", "\u200b \u200b"])
def test_a_draft_name_that_is_empty_once_normalized_is_refused(name: str) -> None:
    with pytest.raises(SubmitBlockedError, match="draft_controls"):
        _guard(draft=(name,))


def test_a_fullwidth_or_zero_width_finalizing_draft_name_is_refused() -> None:
    for name in ("\uff33ubmit", "Su\u200bbmit"):
        with pytest.raises(SubmitBlockedError, match="draft_controls"):
            _guard(draft=(name,))


def test_a_draft_name_in_allowed_controls_too_still_cannot_download_a_submit_control() -> None:
    raw, driver = _guard("Calculate", draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button()

    with pytest.raises(SubmitBlockedError, match="submit control"):
        driver.download("Calculate", save_to=Path("/tmp"))


def test_a_draft_control_with_names_that_could_not_all_be_checked_is_refused() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(
        own_names=("Calculate",), own_names_complete=False
    )

    with pytest.raises(SubmitBlockedError, match="more names than can be checked"):
        driver.click("Calculate")

    assert not any(call[0] == "click" for call in raw.calls)


def test_a_reset_button_is_not_a_draft_control() -> None:
    raw, driver = _guard(draft=("Calculate",))
    raw.controls["Calculate"] = _calculate_button(input_type="reset")

    with pytest.raises(SubmitBlockedError, match="must be a button"):
        driver.click("Calculate")


@pytest.mark.parametrize("name", ["Submit ada@example.com", "Complete ada@example.com", "Pay now"])
def test_pick_account_refuses_a_tile_named_like_a_finalizing_action(name: str) -> None:
    raw, driver = _guard()
    raw.tile_names = ["Ada", name]

    assert driver.pick_account("ada@example.com", ["login.example.net"], []).status == "denied"


def test_pick_account_honours_the_tasks_extra_deny_names() -> None:
    raw, driver = _guard(deny=("Approve",))
    raw.tile_names = ["Approve ada@example.com"]

    assert driver.pick_account("ada@example.com", ["login.example.net"], []).status == "denied"


def test_pick_account_lets_a_plain_account_tile_through() -> None:
    raw, driver = _guard()
    raw.tile_names = ["Ada Lovelace\nada@example.com"]

    assert driver.pick_account("ada@example.com", ["login.example.net"], []).status == "ok"


def test_list_options_refuses_a_finalizing_label_before_the_page_is_touched() -> None:
    raw, driver = _guard()

    with pytest.raises(SubmitBlockedError):
        driver.list_options("Submit")

    assert raw.calls == []


def test_list_options_vets_the_combobox_like_a_select() -> None:
    raw, driver = _guard()
    raw.select_field_name = "Submit action"

    with pytest.raises(SubmitBlockedError, match="field's own name"):
        driver.list_options("Action")


def test_list_options_rejects_a_role_a_dropdown_does_not_have() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    with pytest.raises(SubmitBlockedError, match="not one a dropdown has"):
        driver.list_options("Code", FieldTarget(role="button"))


def test_press_with_a_target_describes_and_presses_the_narrowed_field() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    driver.press("Regular Pay", "Tab", FieldTarget(nth=2))

    assert ("press", "Regular Pay", "Tab") in raw.calls


def test_pick_refuses_a_role_that_is_a_control_and_a_bad_nth() -> None:
    raw, driver = _guard()
    for role in ("button", "option", "treeitem"):
        with pytest.raises(SubmitBlockedError):
            driver.pick("Save", role)
    with pytest.raises(ValueError, match="positive whole number"):
        driver.pick("Boston", "row", 0)
    assert raw.calls == []


def test_a_private_select_names_no_option_in_its_refusal(caplog: pytest.LogCaptureFixture) -> None:
    _, driver = _guard()

    with caplog.at_level("INFO"), pytest.raises(SubmitBlockedError) as plain:
        driver.select("Type", "Submit report")
    with caplog.at_level("INFO"), pytest.raises(SubmitBlockedError) as hidden:
        driver.select("Type", "Submit report", None, True)

    assert "Submit report" in str(plain.value)
    assert "Submit report" not in str(hidden.value)
    assert "Submit report" not in " ".join(
        record.getMessage() for record in caplog.records if "an option in" in record.getMessage()
    )


def test_a_prefix_pick_reaches_the_driver_and_checks_the_whole_name() -> None:
    raw, driver = _guard()
    raw.controls["blumkin-probe"] = ControlInfo(
        tag="div",
        input_type="",
        in_form=False,
        own_names=("blumkin-probe Created By Henrique 11/06/2026",),
    )
    driver.pick("blumkin-probe", "gridcell", None, True)
    assert raw.prefixes == [True]

    raw.controls["Template"] = ControlInfo(
        tag="div",
        input_type="",
        in_form=False,
        own_names=("Template then Submit now",),
    )
    with pytest.raises(SubmitBlockedError, match="full text"):
        driver.pick("Template", "gridcell", None, True)
    # An exact pick looks only at the text it was given, as before.
    driver.pick("Template", "gridcell")

    raw.controls["Long"] = ControlInfo(
        tag="div", input_type="", in_form=False, own_names=("Long",), own_names_complete=False
    )
    with pytest.raises(SubmitBlockedError, match="more names than can be checked"):
        driver.pick("Long", "gridcell", None, True)


def test_pick_refuses_a_finalizing_text_and_needs_no_declaration() -> None:
    raw, driver = _guard()
    raw.controls["Boston, MA"] = ControlInfo(tag="tr", input_type="", in_form=False)
    with pytest.raises(SubmitBlockedError):
        driver.pick("Submit report")
    driver.pick("Boston, MA")
    assert raw.calls == [("pick", "row", "Boston, MA")]


# ------------------------------------------------------- popups found by landmarks (#624)


def _landmark_ok(
    *,
    submit: bool,
    dialog_controls: tuple[str, ...] = ("Add", "Delete", "OK"),
    form_method: str = "post",
    dialog_is_form: bool = False,
):
    return ControlInfo(
        form_method=form_method,
        dialog_is_form=dialog_is_form,
        tag="button" if submit else "a",
        input_type="submit" if submit else "",
        in_form=submit,
        in_dialog=True,
        form_in_dialog=False,
        dialog_landmark=True,
        dialog_controls=dialog_controls,
    )


def test_the_landmarks_are_handed_to_the_driver_only_when_declared() -> None:
    raw, _ = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    assert raw.landmarks == (("Add", "Delete"),)
    plain, _ = _guard(confirm=("OK",))
    assert not hasattr(plain, "landmarks")


def test_a_confirm_that_cannot_submit_is_clicked_in_a_popup_found_by_its_landmarks() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    raw.controls["OK"] = _landmark_ok(submit=False)

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_a_submit_type_confirm_in_a_landmark_popup_inside_the_page_form_is_refused() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    raw.controls["OK"] = _landmark_ok(submit=True)

    with pytest.raises(SubmitBlockedError, match="its form is not the dialog's"):
        driver.click("OK")

    assert raw.calls == []


def test_a_task_that_opted_in_clicks_a_submit_type_confirm_in_a_landmark_popup() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"), in_form=True)
    raw.controls["OK"] = _landmark_ok(submit=True)

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_the_opt_in_never_spares_a_popup_in_a_form_that_submits_by_get() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"), in_form=True)
    raw.controls["OK"] = _landmark_ok(submit=True, form_method="get")

    with pytest.raises(SubmitBlockedError, match="form is not the dialog's"):
        driver.click("OK")

    assert raw.calls == []


def test_the_opt_in_never_spares_a_container_that_is_the_form_itself() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"), in_form=True)
    raw.controls["OK"] = _landmark_ok(submit=True, dialog_is_form=True)

    with pytest.raises(SubmitBlockedError, match="form is not the dialog's"):
        driver.click("OK")

    assert raw.calls == []


def test_the_opt_in_never_spares_a_popup_that_holds_submit_or_a_script_handler() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"), in_form=True)
    raw.controls["OK"] = _landmark_ok(submit=True, dialog_controls=("Add", "Delete", "Submit"))
    with pytest.raises(SubmitBlockedError, match="finalizing control"):
        driver.click("OK")

    submitting = dataclasses.replace(_landmark_ok(submit=True), inline_handler="doSubmit()")
    raw.controls["OK"] = submitting
    with pytest.raises(SubmitBlockedError, match="submits a form"):
        driver.click("OK")

    outside = dataclasses.replace(_landmark_ok(submit=True), dialog_landmark=False)
    raw.controls["OK"] = outside
    with pytest.raises(SubmitBlockedError, match="form is not the dialog's"):
        driver.click("OK")

    assert raw.calls == []


@pytest.mark.parametrize(
    ("name", "denied"),
    [
        ("File Name or URL", False),
        ("File name", False),
        ("File", True),
        ("File report", True),
        ("File name and file report", True),
        ("Submit", True),
    ],
)
def test_file_before_a_noun_is_a_column_not_the_filing_action(name: str, denied: bool) -> None:
    from blumkin.browser.guard import DEFAULT_DENY_NAMES, _deny_stems, _is_denied

    assert _is_denied(name, _deny_stems(DEFAULT_DENY_NAMES)) is denied


def test_a_task_deny_name_with_file_before_a_noun_still_matches() -> None:
    from blumkin.browser.guard import DEFAULT_DENY_NAMES, _deny_stems, _is_denied

    stems = _deny_stems((*DEFAULT_DENY_NAMES, "file type"))

    assert _is_denied("File Type", stems) is True
    assert _is_denied("File Name or URL", stems) is False


@pytest.mark.parametrize("value", [("Add", ("x", "y")), (("Add",), ()), (("Add", 1),), ((),)])
def test_a_mixed_or_malformed_landmark_value_is_refused(value: tuple[object, ...]) -> None:
    from blumkin.browser.guard import landmark_groups

    with pytest.raises(SubmitBlockedError, match="dialog_landmarks"):
        landmark_groups(value)  # type: ignore[arg-type]


def test_a_landmark_popup_with_a_file_name_column_still_qualifies() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"), in_form=True)
    raw.controls["OK"] = _landmark_ok(
        submit=True, dialog_controls=("Add", "Delete", "File Name or URL", "OK")
    )

    driver.click("OK")

    assert raw.calls == [("click", "button", "OK")]


def test_a_landmark_container_that_also_holds_submit_never_qualifies() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    raw.controls["OK"] = _landmark_ok(submit=False, dialog_controls=("Add", "Delete", "Submit"))

    with pytest.raises(SubmitBlockedError, match="finalizing control"):
        driver.click("OK")

    assert raw.calls == []


def test_a_landmark_container_too_big_to_check_never_qualifies() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    info = _landmark_ok(submit=False)
    raw.controls["OK"] = dataclasses.replace(info, dialog_controls_complete=False)

    with pytest.raises(SubmitBlockedError, match="more controls than can be checked"):
        driver.click("OK")


def test_without_a_dialog_or_a_landmark_container_the_confirm_is_still_refused() -> None:
    raw, driver = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    raw.controls["OK"] = ControlInfo(tag="a", input_type="", in_form=False, in_dialog=False)

    with pytest.raises(SubmitBlockedError, match="not in a dialog"):
        driver.click("OK")


@pytest.mark.parametrize(
    "names",
    [("Add",), ("Add", "Add"), ("Add", "add"), ("Add", "Submit"), ("Add", "Del*"), ("Add", " ")],
)
def test_dialog_landmarks_need_two_distinct_exact_non_finalizing_names(
    names: tuple[str, ...],
) -> None:
    with pytest.raises(SubmitBlockedError, match="dialog_landmarks"):
        _guard(confirm=("OK",), landmarks=names)


def test_dialog_landmarks_are_passed_to_the_driver_as_one_group_per_popup() -> None:
    flat, _ = _guard(confirm=("OK",), landmarks=("Add", "Delete"))
    several, _ = _guard(confirm=("OK",), landmarks=(("Add", "Delete"), ("Reset", "Search")))

    assert flat.landmarks == (("Add", "Delete"),)
    assert several.landmarks == (("Add", "Delete"), ("Reset", "Search"))


def test_every_dialog_landmark_group_is_checked_on_its_own() -> None:
    with pytest.raises(SubmitBlockedError, match="dialog_landmarks"):
        _guard(confirm=("OK",), landmarks=(("Add", "Delete"), ("Reset", "Submit")))


def test_dialog_landmarks_without_a_dialog_confirm_are_refused() -> None:
    with pytest.raises(SubmitBlockedError, match="alongside dialog_landmarks"):
        _guard(landmarks=("Add", "Delete"))


def test_settle_page_only_reads_and_is_none_for_a_driver_that_cannot_settle() -> None:
    _, driver = _guard()

    assert driver.settle_page() is None


def test_inspect_accepts_a_role_a_field_does_not_have_and_passes_the_target_on() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    found = driver.inspect_field("Save", FieldTarget(role="button", nth=2))

    assert found.status == "found"
    name, _label, passed = raw.calls[-1]
    assert name == "inspect_field" and isinstance(passed, FieldTarget) and passed.role == "button"


def test_inspect_rejects_an_unknown_role_and_a_bad_nth_before_the_page_is_touched() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard()

    with pytest.raises(ValueError, match="Expected a role of"):
        driver.inspect_field("Save", FieldTarget(role="banner"))
    with pytest.raises(ValueError, match="positive whole number"):
        driver.inspect_field("Save", FieldTarget(nth=0))
    assert raw.calls == []


def test_inspect_of_a_field_named_like_a_finalizing_action_is_allowed_because_it_only_reads() -> (
    None
):
    raw, driver = _guard()

    assert driver.inspect_field("Submit").status == "found"
    assert [call[0] for call in raw.calls] == ["inspect_field"]


# ------------------------------------------------------- open controls (#768)


def test_open_mode_clicks_a_button_and_a_menu_item_nobody_declared() -> None:
    raw, driver = _guard(open_=True)
    raw.present["Billing"] = ("menuitem",)
    raw.present["Your products"] = ("button",)
    assert driver.click("Billing") == "menuitem"
    assert driver.click("Your products") == "button"


@pytest.mark.parametrize(
    "name",
    ["Submit", "Pay now", "Checkout", "Place order", "Send", "Confirm"],
)
def test_open_mode_still_refuses_a_finalizing_name(name: str) -> None:
    raw, driver = _guard(open_=True)
    with pytest.raises(SubmitBlockedError, match="finalizing"):
        driver.click(name, "button")
    assert raw.calls == []


@pytest.mark.parametrize(
    "name",
    [
        "Delete user",
        "Remove license",
        "Purchase services",
        "Add to cart",
        "Cancel subscription",
        "Bulk update",
        "Apply to all users",
        "Renew now",
    ],
)
def test_open_mode_hands_destructive_purchase_and_bulk_buttons_to_the_user(name: str) -> None:
    raw, driver = _guard(open_=True)
    with pytest.raises(SubmitBlockedError, match="destructive, purchasing or bulk"):
        driver.click(name, "button")
    with pytest.raises(SubmitBlockedError, match="destructive, purchasing or bulk"):
        driver.click(name, "menuitem")
    assert raw.calls == []


def test_open_mode_lets_navigation_links_and_tabs_through_by_name() -> None:
    raw, driver = _guard(open_=True)
    raw.present["Purchase services"] = ("link",)
    raw.present["Deleted users"] = ("tab",)
    raw.controls["Purchase services"] = ControlInfo(tag="a", input_type="", in_form=False)
    raw.controls["Deleted users"] = ControlInfo(tag="div", input_type="", in_form=False)
    assert driver.click("Purchase services") == "link"
    assert driver.click("Deleted users") == "tab"


def test_open_mode_still_applies_the_task_s_own_deny_names() -> None:
    raw, driver = _guard(open_=True, deny=("release",))
    with pytest.raises(SubmitBlockedError, match="finalizing"):
        driver.click("Release", "button")


def test_open_mode_does_not_open_downloads_which_stay_declared() -> None:
    raw, driver = _guard(open_=True)
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.download("Export", "button", save_to=Path("/tmp/x"))


def test_declaring_controls_keeps_the_strict_mode() -> None:
    raw, driver = _guard("Add line")
    with pytest.raises(SubmitBlockedError, match="not declared"):
        driver.click("Your products", "button")


def test_open_mode_checks_a_gated_name_after_a_role_less_lookup() -> None:
    raw, driver = _guard(open_=True)
    raw.present["Delete user"] = ("button",)
    with pytest.raises(SubmitBlockedError, match="destructive, purchasing or bulk"):
        driver.click("Delete user")
    assert raw.calls == []


def test_open_mode_judges_the_element_not_the_role_the_page_gave_it() -> None:
    raw, driver = _guard(open_=True)
    raw.present["Delete user"] = ("link",)
    raw.controls["Delete user"] = ControlInfo(tag="button", input_type="button", in_form=False)
    with pytest.raises(SubmitBlockedError, match="destructive, purchasing or bulk"):
        driver.click("Delete user")


def test_open_mode_wins_over_the_legacy_button_rule_of_allow_all_controls() -> None:
    raw, driver = _guard(open_=True, allow_all=True)
    raw.present["Your products"] = ("button",)
    raw.controls["Your products"] = ControlInfo(tag="button", input_type="button", in_form=False)
    assert driver.click("Your products") == "button"


def test_strict_allow_all_still_needs_a_button_declared() -> None:
    raw, driver = _guard("Save", allow_all=True)
    raw.present["Your products"] = ("button",)
    raw.controls["Your products"] = ControlInfo(tag="button", input_type="button", in_form=False)
    with pytest.raises(SubmitBlockedError, match="not declared|must be declared"):
        driver.click("Your products")


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("Payment methods", "treeitem"),
        ("Bills & payments", "link"),
        ("Registered devices", "link"),
        ("Publisher", "tab"),
        ("Confirmation settings", "link"),
    ],
)
def test_a_navigation_control_named_with_a_noun_that_starts_like_a_finalizing_word_is_clickable(
    name: str, role: str
) -> None:
    from blumkin.browser import guard

    stems = guard._deny_stems(guard.DEFAULT_DENY_NAMES)
    assert not guard._is_denied(
        name, stems, navigation=role in guard._NAVIGATION_ROLES, noun_ok=guard._BUILTIN_STEMS
    )


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("Pay now", "link"),
        ("Pay invoice", "treeitem"),
        ("Make a payment", "link"),
        ("Make payment", "tab"),
        ("Payment", "button"),
        ("Payment methods", "button"),
        ("Payment methods", "menuitem"),
        ("Submit", "link"),
        ("Confirm", "tab"),
        ("Place order", "link"),
    ],
)
def test_an_action_or_a_button_named_like_a_finalizing_word_is_still_refused(
    name: str, role: str
) -> None:
    from blumkin.browser import guard

    stems = guard._deny_stems(guard.DEFAULT_DENY_NAMES)
    assert guard._is_denied(
        name, stems, navigation=role in guard._NAVIGATION_ROLES, noun_ok=guard._BUILTIN_STEMS
    )


def test_a_native_button_in_a_form_reported_as_a_tab_is_judged_as_the_button_it_is() -> None:
    raw, driver = _guard("Payment methods")
    raw.present["Payment methods"] = ("tab",)
    raw.controls["Payment methods"] = ControlInfo(tag="button", input_type="button", in_form=True)
    with pytest.raises(SubmitBlockedError):
        driver.click("Payment methods", "tab")
    assert not any(call[0] == "click" for call in raw.calls)


def test_a_native_button_tab_outside_any_form_stays_reachable() -> None:
    raw, driver = _guard("Payment methods")
    raw.present["Payment methods"] = ("tab",)
    raw.controls["Payment methods"] = ControlInfo(tag="button", input_type="button", in_form=False)
    assert driver.click("Payment methods", "tab") == "tab"


def test_a_tasks_own_deny_name_still_applies_to_a_navigation_item_with_that_noun() -> None:
    raw, driver = _guard("Payment methods", deny=("payment",))
    raw.present["Payment methods"] = ("treeitem",)
    raw.controls["Payment methods"] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click("Payment methods", "treeitem")


@pytest.mark.parametrize(
    "name", ["Make the payment", "Make your payment", "Make this payment", "Make payments"]
)
def test_imperative_payment_phrasing_is_refused_on_a_navigation_item(name: str) -> None:
    raw, driver = _guard(name)
    raw.present[name] = ("link",)
    raw.controls[name] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click(name, "link")


@pytest.mark.parametrize("own_rule", ["pay", "payment", "publish"])
def test_a_task_that_lists_a_built_in_word_itself_lets_no_noun_past_it(own_rule: str) -> None:
    name = "Publisher" if own_rule == "publish" else "Payment methods"
    raw, driver = _guard(name, deny=(own_rule,))
    raw.present[name] = ("treeitem",)
    raw.controls[name] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click(name, "treeitem")


def test_download_refuses_a_native_button_in_a_form_named_like_a_finalizing_action() -> None:
    raw, driver = _guard("Payment methods")
    raw.present["Payment methods"] = ("tab",)
    raw.controls["Payment methods"] = ControlInfo(tag="button", input_type="button", in_form=True)
    with pytest.raises(SubmitBlockedError):
        driver.download("Payment methods", "tab", save_to=Path("/tmp"))
    assert not any(call[0] == "download" for call in raw.calls)


def test_download_keeps_a_native_button_tab_outside_any_form_reachable() -> None:
    raw, driver = _guard("Payment methods")
    raw.present["Payment methods"] = ("tab",)
    raw.controls["Payment methods"] = ControlInfo(tag="button", input_type="button", in_form=False)
    driver.download("Payment methods", "tab", save_to=Path("/tmp"))
    assert any(call[0] == "download" for call in raw.calls)


@pytest.mark.parametrize("name", ["Pay-as-you-go", "Pay as you go", "pay-as-you-go billing"])
@pytest.mark.parametrize("role", ["treeitem", "link", "tab"])
def test_a_navigation_item_named_pay_as_you_go_is_clickable(name: str, role: str) -> None:
    raw, driver = _guard(name)
    raw.present[name] = (role,)
    raw.controls[name] = _TREE_ITEM
    assert driver.click(name, role) == role


@pytest.mark.parametrize("role", ["button", "menuitem"])
def test_a_button_or_menu_item_named_pay_as_you_go_is_still_refused(role: str) -> None:
    raw, driver = _guard("Pay-as-you-go")
    raw.present["Pay-as-you-go"] = (role,)
    with pytest.raises(SubmitBlockedError):
        driver.click("Pay-as-you-go", role)


def test_a_tasks_own_pay_rule_still_refuses_pay_as_you_go_on_a_navigation_item() -> None:
    raw, driver = _guard("Pay-as-you-go", deny=("pay",))
    raw.present["Pay-as-you-go"] = ("treeitem",)
    raw.controls["Pay-as-you-go"] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click("Pay-as-you-go", "treeitem")


@pytest.mark.parametrize("name", ["Pay-as-you-go pay now", "Pay now", "Make a payment"])
def test_an_action_next_to_or_instead_of_pay_as_you_go_is_still_refused(name: str) -> None:
    raw, driver = _guard(name)
    raw.present[name] = ("link",)
    raw.controls[name] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click(name, "link")


@pytest.mark.parametrize(
    "name", ["Make a pay-as-you-go payment", "Make your pay-as-you-go payment", "Make payment"]
)
def test_an_action_that_contains_pay_as_you_go_is_still_refused_on_a_navigation_item(
    name: str,
) -> None:
    raw, driver = _guard(name)
    raw.present[name] = ("link",)
    raw.controls[name] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click(name, "link")


def test_a_native_form_button_reporting_a_link_role_is_refused_by_its_own_vetting() -> None:
    raw, driver = _guard("Pay-as-you-go")
    raw.present["Pay-as-you-go"] = ("link",)
    raw.controls["Pay-as-you-go"] = ControlInfo(tag="button", input_type="button", in_form=True)
    with pytest.raises(SubmitBlockedError):
        driver.click("Pay-as-you-go", "link")
    assert not any(call[0] == "click" for call in raw.calls)


def test_a_native_button_outside_any_form_reporting_a_link_role_stays_reachable() -> None:
    raw, driver = _guard("Pay-as-you-go")
    raw.present["Pay-as-you-go"] = ("link",)
    raw.controls["Pay-as-you-go"] = ControlInfo(tag="button", input_type="button", in_form=False)
    assert driver.click("Pay-as-you-go", "link") == "link"


@pytest.mark.parametrize(
    "name",
    [
        "Make a one-time pay-as-you-go payment",
        "Make a quick one-off payment",
        "Process payments",
        "Initiate payment",
        "Process the pay-as-you-go payment",
    ],
)
def test_a_label_that_tells_you_to_pay_is_refused_however_it_is_dressed(name: str) -> None:
    raw, driver = _guard(name)
    raw.present[name] = ("link",)
    raw.controls[name] = _TREE_ITEM
    with pytest.raises(SubmitBlockedError):
        driver.click(name, "link")


@pytest.mark.parametrize("name", ["Payment methods", "Payments report", "Pay-as-you-go billing"])
def test_the_labels_of_things_stay_clickable_with_no_payment_verb_in_them(name: str) -> None:
    raw, driver = _guard(name)
    raw.present[name] = ("treeitem",)
    raw.controls[name] = _TREE_ITEM
    assert driver.click(name, "treeitem") == "treeitem"


_HEADER_CELL = ControlInfo(tag="th", input_type="", in_form=False)


@pytest.mark.parametrize("role", ["row", "gridcell", "cell", "rowheader"])
def test_pick_chooses_a_grid_row_cell_or_row_header_by_its_text(role: str) -> None:
    raw, driver = _guard()
    raw.controls["Microsoft Entra ID P1"] = _HEADER_CELL
    driver.pick("Microsoft Entra ID P1", role)
    assert raw.calls == [("pick", role, "Microsoft Entra ID P1")]


@pytest.mark.parametrize("role", ["columnheader", "listitem", "grid", "table"])
def test_pick_still_takes_only_rows_cells_and_row_headers(role: str) -> None:
    raw, driver = _guard()
    with pytest.raises(SubmitBlockedError):
        driver.pick("Microsoft Entra ID P1", role)
    assert raw.calls == []


def test_pick_refuses_a_row_header_that_holds_a_control_of_its_own() -> None:
    raw, driver = _guard()
    raw.controls["Ada Lovelace"] = ControlInfo(
        tag="th", input_type="", in_form=False, holds_controls=True
    )
    with pytest.raises(SubmitBlockedError):
        driver.pick("Ada Lovelace", "rowheader")
    assert raw.calls == []


def test_pick_refuses_a_row_header_whose_text_is_a_finalizing_action() -> None:
    raw, driver = _guard()
    with pytest.raises(SubmitBlockedError):
        driver.pick("Submit report", "rowheader")
    assert raw.calls == []


def test_a_click_that_finds_nothing_points_at_pick_when_a_grid_element_has_the_text() -> None:
    from blumkin.browser.cdp import BrowserActionError

    raw, driver = _guard("Microsoft Entra ID P1")
    raw.present["Microsoft Entra ID P1"] = ("rowheader",)
    with pytest.raises(BrowserActionError) as error:
        driver.click("Microsoft Entra ID P1")
    message = str(error.value)
    assert "got none" in message
    assert "blumkin browser pick TASK TEXT --role rowheader" in message
    assert not any(call[0] == "click" for call in raw.calls)


def test_a_click_that_finds_nothing_says_nothing_about_pick_when_no_grid_element_matches() -> None:
    from blumkin.browser.cdp import BrowserActionError

    raw, driver = _guard("Nothing here")
    raw.present["Nothing here"] = ()
    with pytest.raises(BrowserActionError) as error:
        driver.click("Nothing here")
    assert "pick" not in str(error.value)


def test_a_click_with_a_role_given_adds_no_pick_hint() -> None:
    from blumkin.browser.cdp import BrowserActionError

    raw, driver = _guard("Microsoft Entra ID P1")
    raw.present["Microsoft Entra ID P1"] = ("rowheader",)
    with pytest.raises(BrowserActionError) as error:
        driver.click("Microsoft Entra ID P1", "button")
    assert "pick" not in str(error.value)


def test_click_and_pick_pass_the_frame_target_to_the_page_and_never_loosen_the_policy() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard("Add filter")
    target = FieldTarget(frame_host="a.example.com", is_allowed=lambda _host: True)

    raw.controls["Boston"] = ControlInfo(tag="tr", input_type="", in_form=False)

    driver.click("Add filter", "button", 0.0, frame=target)
    driver.pick("Boston", "row", frame=target)

    assert raw.frames.count(target) >= 3  # the lookup, the click and the pick
    assert [c[0] for c in raw.calls if c[0] in ("click", "pick")] == ["click", "pick"]


def test_a_finalizing_control_is_refused_in_a_frame_before_the_page_is_touched() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard("Submit report")
    target = FieldTarget(frame=1, is_allowed=lambda _host: True)

    with pytest.raises(SubmitBlockedError):
        driver.click("Submit report", "button", 0.0, frame=target)

    assert [c for c in raw.calls if c[0] == "click"] == []


def test_the_role_and_pick_hints_look_in_the_same_frame_as_the_click() -> None:
    from blumkin.browser.cdp import FieldTarget

    raw, driver = _guard("Add filter")
    target = FieldTarget(frame_host="a.example.com", is_allowed=lambda _host: True)
    raw.present["Add filter"] = ()  # no such control anywhere: the click fails and hints

    with pytest.raises(BrowserActionError):
        driver.click("Add filter", None, 0.0, frame=target)

    # The lookup and both hint probes (other roles, grid rows) all searched that frame.
    assert raw.frames and all(found is target for found in raw.frames)


def test_a_frame_that_attaches_after_the_role_grace_is_still_waited_for() -> None:
    from blumkin.browser.cdp import FieldTarget, NoSuchFrameError

    raw, driver = _guard("Add filter")
    target = FieldTarget(frame_host="a.example.com", is_allowed=lambda _host: True)
    calls: list[float] = []
    real = raw.matching_roles

    def late(name: str, roles: Any, wait_s: float, nth: Any = None, frame: Any = None) -> Any:
        calls.append(wait_s)
        if len(calls) == 1:
            raise NoSuchFrameError("Expected a child frame on 'a.example.com', got none")
        return real(name, roles, wait_s, nth, frame)

    raw.matching_roles = late  # type: ignore[method-assign]
    found = driver.click("Add filter", "button", 30.0, wrong_role_fast=True, frame=target)

    assert found == "button"
    # The grace first, then (after a no-wait look at other roles) what is left of the wait.
    assert calls[0] == 5.0 and calls[-1] > 20.0


def test_a_frame_that_never_attaches_says_so_after_the_whole_wait() -> None:
    from blumkin.browser.cdp import FieldTarget, NoSuchFrameError

    raw, driver = _guard("Add filter")
    target = FieldTarget(frame_host="a.example.com", is_allowed=lambda _host: True)

    def never(*_args: Any, **_kwargs: Any) -> Any:
        raise NoSuchFrameError("Expected a child frame on 'a.example.com', got none")

    raw.matching_roles = never  # type: ignore[method-assign]
    with pytest.raises(NoSuchFrameError):
        driver.click("Add filter", "button", 30.0, wrong_role_fast=True, frame=target)


# --------------------------------------------------------------------------- allowed_links (#990)

_RECORD_HREF = "javascript:openRecord('2026-12-14')"


def test_a_declared_record_link_that_runs_script_is_clicked() -> None:
    raw, driver = _guard("Back", links=("Time Period 2026-12-14",))
    raw.controls["Time Period 2026-12-14"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF
    )
    driver.click("Time Period 2026-12-14", "link")
    assert raw.calls == [("click", "link", "Time Period 2026-12-14")]


def test_a_link_pattern_reaches_every_row_and_nothing_else() -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    for name in ("Time Period 2026-12-14", "Time Period 2026-12-21"):
        raw.controls[name] = ControlInfo(tag="a", input_type="", in_form=False, href=_RECORD_HREF)
    raw.controls["Other row"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF
    )
    driver.click("Time Period 2026-12-14", "link")
    driver.click("Time Period 2026-12-21", "link")
    with pytest.raises(SubmitBlockedError):
        driver.click("Other row", "link")
    assert len(raw.calls) == 2


def test_a_script_link_that_is_not_declared_stays_refused() -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    raw.controls["Open"] = ControlInfo(tag="a", input_type="", in_form=False, href=_RECORD_HREF)
    with pytest.raises(SubmitBlockedError):
        driver.click("Open", "link")
    assert raw.calls == []


def test_allowed_controls_alone_still_refuse_a_script_link() -> None:
    raw, driver = _guard("Time Period 2026-12-14")
    raw.controls["Time Period 2026-12-14"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF
    )
    with pytest.raises(SubmitBlockedError, match="script"):
        driver.click("Time Period 2026-12-14", "link")


@pytest.mark.parametrize(
    "href",
    [
        "javascript:document.forms[0].submit()",
        "javascript:doSubmit()",
        "data:text/html,<form></form>",
        "vbscript:x",
    ],
)
def test_a_declared_link_still_cannot_submit_or_use_another_scheme(href: str) -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    raw.controls["Time Period 1"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    with pytest.raises(SubmitBlockedError, match="script"):
        driver.click("Time Period 1", "link")
    assert raw.calls == []


def test_a_declared_link_with_a_submitting_handler_or_formaction_is_refused() -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    raw.controls["Time Period 1"] = ControlInfo(
        tag="a",
        input_type="",
        in_form=False,
        href=_RECORD_HREF,
        inline_handler="this.form.submit()",
    )
    raw.controls["Time Period 2"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF, has_formaction=True
    )
    for name in ("Time Period 1", "Time Period 2"):
        with pytest.raises(SubmitBlockedError):
            driver.click(name, "link")
    assert raw.calls == []


def test_a_declared_link_pattern_cannot_name_a_finalizing_action() -> None:
    with pytest.raises(SubmitBlockedError):
        _guard("Back", links=("Submit *",))


def test_a_link_declaration_does_not_open_a_button() -> None:
    raw, driver = _guard("Back", links=("Actions for *",))
    raw.controls["Actions for 2026-12-14"] = ControlInfo(
        tag="button", input_type="button", in_form=False
    )
    with pytest.raises(SubmitBlockedError):
        driver.click("Actions for 2026-12-14", "button")
    assert raw.calls == []


def test_a_finalizing_link_name_is_refused_even_when_declared_exactly() -> None:
    raw, driver = _guard("Back", links=("Submit report",))
    raw.controls["Submit report"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF
    )
    with pytest.raises(SubmitBlockedError):
        driver.click("Submit report", "link")
    assert raw.calls == []


@pytest.mark.parametrize(
    "href",
    [
        "javascript:document.forms[0].%73ubmit()",
        "javascript:document.forms[0].%2573ubmit()",
        "javascript:go('sub'+'mit')",
        "javascript:open\\u0073ubmit()",
        "javascript:a();b()",
        "javascript:window['sub'+'mit']()",
        "javascript:document.forms.report.save.click()",
        "javascript:document.forms.report.elements.btn.click()",
        "javascript:a.b.c()",
        "javascript:setInterval('document.forms[0][String.fromCharCode(115,117,98)]()')",
        "javascript:open('javascript:document.forms[0].x()','_self')",
        "javascript:open('/record/3')",
        "javascript:window.open(3)",
        "javascript:openRecord(TRUE)",
        "javascript:openRecord(Null)",
        "javascript:openRecord(False)",
        "javascript:axios.delete('record')",
        "javascript:superagent.del('record')",
        "javascript:navigation.back()",
        "javascript:$.post('/api/report/finalize')",
        "javascript:axios.post('api')",
        "javascript:jQuery.ajax('api')",
        "javascript:app.fetch('api')",
        "javascript:app.send(3)",
        "javascript:openRecord('/record/3')",
        "javascript:navigator.sendBeacon('/api/report/finalize')",
        "javascript:history.go(3)",
        "javascript:console.log(3)",
        "javascript:app.localStorage(3)",
        "javascript:openRecord('a\tb')",
        "javascript:openRecord('a\nb')",
        "javascript:setinterval('go', 3)",
        "javascript:app.eval('save')",
        "javascript:fetch('/api/record/3')",
        "javascript:setTimeout('go', 3)",
        "javascript:openRecord('a(b)')",
        "javascript:openRecord('a:b')",
        "javascript:openRecord('a=b')",
        "javascript:openRecord(x)",
        "javascript:go(a.b)",
        "javascript:go(save)",
        "javascript:go(1+1)",
        "javascript:submitForm(3)",
        "javascript:app.submit_form(3)",
        "javascript:openRecord('submit')",
        "javascript:go('a\\'b')",
        "javascript:app.click()",
        "javascript:document.save()",
        "javascript:this.save()",
        "javascript:",
    ],
)
def test_a_declared_link_script_must_be_a_plain_call_that_never_says_submit(href: str) -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    raw.controls["Time Period 1"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    with pytest.raises(SubmitBlockedError, match="script"):
        driver.click("Time Period 1", "link")
    assert raw.calls == []


@pytest.mark.parametrize(
    "href",
    [
        "javascript:openRecord('2026-12-14')",
        "javascript:app.open(7, 'a b')",
        "javascript:void(0)",
        "javascript:openRecord(3);",
        "javascript:showTopic(3)",
        "javascript: openRecord(7)",
        "javascript:openRecord (7)",
        "javascript:openPlatform(1)",
        "javascript:openRecord('Information', true, null, -4, 2.5)",
        "javascript:postcodeLookup(3)",
        "javascript:openRecord('2026-12-14')",
        "javascript:openRecord( 'a' , 'b' )",
        "  JavaScript:open_record(3)",
    ],
)
def test_a_plain_call_is_accepted_on_a_declared_link(href: str) -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    raw.controls["Time Period 1"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    driver.click("Time Period 1", "link")
    assert raw.calls == [("click", "link", "Time Period 1")]


def test_a_native_button_with_a_link_role_is_not_declared_by_allowed_links() -> None:
    raw, driver = _guard("Back", links=("Time Period *",))
    raw.controls["Time Period 1"] = ControlInfo(tag="button", input_type="button", in_form=False)
    with pytest.raises(SubmitBlockedError, match="must be declared in allowed_controls"):
        driver.click("Time Period 1", "link")
    assert raw.calls == []


def test_a_refusal_for_a_task_that_declares_only_links_lists_them() -> None:
    raw, driver = _guard(links=("Time Period *",))
    with pytest.raises(SubmitBlockedError) as excinfo:
        driver.click("Elsewhere", "link")
    text = str(excinfo.value)
    assert "declared links: 'Time Period *'" in text
    assert "declares no controls" not in text


def test_a_declared_link_named_with_a_destructive_word_is_refused() -> None:
    raw, driver = _guard("Back", links=("Remove *",))
    raw.controls["Remove row 3"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF
    )
    with pytest.raises(SubmitBlockedError):
        driver.click("Remove row 3", "link")
    assert raw.calls == []


def test_a_destructive_link_declared_in_both_lists_gets_no_script_pass() -> None:
    raw, driver = _guard("Time Period *", links=("Time Period *",))
    raw.controls["Time Period Remove 3"] = ControlInfo(
        tag="a", input_type="", in_form=False, href=_RECORD_HREF
    )
    with pytest.raises(SubmitBlockedError, match="script"):
        driver.click("Time Period Remove 3", "link")
    assert raw.calls == []


def test_a_very_long_address_is_refused_quickly_not_matched() -> None:
    import time

    raw, driver = _guard("Back", links=("Time Period *",))
    href = "javascript:openRecord(" + " " * 100_000 + "!"
    raw.controls["Time Period 1"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    started = time.monotonic()
    with pytest.raises(SubmitBlockedError, match="script"):
        driver.click("Time Period 1", "link")
    assert time.monotonic() - started < 1.0


def test_whitespace_runs_inside_the_length_cap_do_not_blow_up() -> None:
    import time

    raw, driver = _guard("Back", links=("Time Period *",))
    href = "javascript:openRecord(" + " " * 250 + "!"
    raw.controls["Time Period 1"] = ControlInfo(tag="a", input_type="", in_form=False, href=href)
    started = time.monotonic()
    with pytest.raises(SubmitBlockedError, match="script"):
        driver.click("Time Period 1", "link")
    assert time.monotonic() - started < 1.0
