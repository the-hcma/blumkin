"""Attach to the task browser over CDP with Playwright and drive it (issue #466).

blumkin attaches to a browser the user launched (`blumkin.browser.launcher`) and signed
in to by hand; it never starts or stops that browser, only connects to and disconnects
from it. Tasks depend on the small `BrowserDriver` interface, so the library behind it
can be swapped without touching them. Every call has an explicit timeout, the attach is
retried a bounded number of times with backoff, and only a loopback `http` DevTools
endpoint is ever accepted; the WebSocket URL the browser advertises must be that same
loopback endpoint, so a rogue listener on the recorded port cannot redirect the connection.

Playwright's synchronous API cannot run inside a running asyncio event loop, so the
drivers here are for synchronous callers such as the CLI.
"""

from __future__ import annotations

import base64
import collections
import contextlib
import dataclasses
import decimal
import functools
import html
import io
import json
import math
import os
import re
import signal
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from blumkin.browser import teams
from blumkin.browser.indicator import INDICATOR_JS, indicator_args
from blumkin.browser.profiles import (
    BrowserProfile,
    BrowserSession,
    ProfileBusyError,
    attach_lock,
    attached_tasks,
    detach_task,
    read_session,
    record_attached,
    require_blumkin_profile,
)
from blumkin.prompt_injection import scan_for_injection

ATTACH_ATTEMPTS = 3


#: How long a role-less click waits for its control to appear before reporting it missing.
DEFAULT_CLICK_WAIT_S = 5.0


#: The longest any wait for the page may last, whatever was asked for.
MAX_WAIT_S = 300.0


class BrowserActionError(RuntimeError):
    """A page action failed or was refused."""


class MaskError(BrowserActionError):
    """A mask matched nothing, or a different number of elements, when a picture was taken.

    The picture is not made: what the mask should hide would be left in view.
    """


class CellEditedError(BrowserActionError):
    """A grid cell was edited, but its state afterwards is not what the edit should have left.

    Either the cell could not be read again, or it was read again and the page had not kept the
    typed value (it reads empty, or shows something else). The edit was made, so the caller
    checks the cell before going on; a ledger step keeps its item resumable, and running the step
    again types the value again.

    `empty` is whether the cell read empty (a value the page dropped), not a different value.
    """

    empty: bool = False


class CellNotCommittedError(BrowserActionError):
    """A grid cell edit was refused or cancelled before anything was committed.

    Nothing was committed (no dropdown list showed, no one option matched, two lists were
    open, or an editor stayed open and was cancelled), so the step was not made: a ledger step
    stays resumable at that step, where a plain failure would mark its item failed. An editor
    may be left open with the typed text; running the step again replaces that text.
    """


class AmbiguousFieldError(BrowserActionError):
    """More than one field matched the label, so none was used."""


class MissingFieldError(BrowserActionError):
    """Fewer fields matched than the `nth` asked for."""


class BrowserAttachError(RuntimeError):
    """The task browser could not be attached to."""


class BrowserDependencyError(BrowserAttachError):
    """Playwright (or another browser-driver dependency) is missing or broken."""


class BrowserNoPageError(BrowserAttachError):
    """The browser is running but has no open page, and none could be opened."""


class BrowserNotRunningError(BrowserAttachError):
    """No browser was launched for the task, or it has exited."""


class BrowserProtocolError(BrowserAttachError):
    """The browser is running but the DevTools attach to it failed."""


class BrowserDriver(Protocol):
    """What a browser task may do: the guarded surface, with no way to finalize a form."""

    def aria_snapshot(self) -> str: ...

    def role_aria_snapshot(self, role: str, name: str | None = None) -> tuple[str, int] | None: ...

    def role_count(self, role: str) -> int: ...

    def click(
        self, name: str, role: str | None = None, wait_s: float = DEFAULT_CLICK_WAIT_S
    ) -> str: ...

    def close(self) -> None: ...

    def dismiss(self) -> None: ...

    def download(
        self,
        name: str,
        role: str | None = None,
        *,
        save_to: Path,
        wait_s: float = DEFAULT_CLICK_WAIT_S,
    ) -> DownloadedFile: ...

    def edit_cell(
        self, row: str, column: str, value: str | None = None, *, grid: int = 1
    ) -> CellEdit:
        """Read one data-grid cell by row and column; with a `value`, edit it."""
        ...

    def fill(self, label: str, value: str, target: FieldTarget | None = None) -> str | None: ...

    def frame_aria_snapshot(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> str: ...

    def frame_list(
        self, is_allowed: Callable[[str], bool], *, wait_s: float = 0.0
    ) -> tuple[FrameInfo, ...]: ...

    def goto(self, url: str) -> None: ...

    def mark_window(
        self, task: str, hosts: Sequence[str] = (), blocked: Sequence[str] = ()
    ) -> None: ...

    def pick(
        self, text: str, role: str = "row", nth: int | None = None, prefix: bool = False
    ) -> None: ...

    def access_blocked(self, hosts: Sequence[str]) -> bool: ...

    def pick_account(
        self,
        email: str,
        hosts: Sequence[str],
        blocked: Sequence[str],
        vet_names: Callable[[Sequence[str]], bool] | None = None,
    ) -> AccountPick: ...

    def press(self, label: str, key: str) -> None: ...

    def read_field(self, label: str, target: FieldTarget | None = None) -> FieldReading: ...

    def read_frame_text(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> PageText: ...

    def read_text(self, *, collapse_options: bool = False) -> PageText: ...

    def scroll_frame_text(
        self, is_allowed: Callable[[str], bool], *, max_steps: int, wait_s: float
    ) -> FrameCapture: ...

    def inspect_field(self, label: str, target: FieldTarget | None = None) -> FieldInspection: ...

    def list_options(
        self,
        label: str,
        target: FieldTarget | None = None,
        vet: Callable[[ControlInfo], None] | None = None,
        vet_name: Callable[[str], None] | None = None,
    ) -> OptionsListing: ...

    def list_requests(self) -> tuple[RequestEntry, ...]: ...

    def select(
        self,
        label: str,
        option: str,
        target: FieldTarget | None = None,
        vet: Callable[[ControlInfo], None] | None = None,
        vet_name: Callable[[str], None] | None = None,
    ) -> str | None: ...

    def title(self) -> str: ...

    def upload(
        self, label: str, path: Path, target: FieldTarget | None = None
    ) -> UploadObservation: ...

    @property
    def url(self) -> str: ...

    def wait_ms(self, milliseconds: int) -> None: ...


@dataclass(frozen=True, slots=True)
class AccountPick:
    """What `pick_account` found on the page: `ok` (one tile, clicked), `wrong_origin`,
    `unsupported` (a field to type into), `none` (no tile for the account) or `ambiguous`."""

    status: str
    tiles: int = 0


@dataclass(frozen=True, slots=True)
class CellEdit:
    """What `edit_cell` did to one cell of an Oracle JET data grid.

    `row` and `column` are 1-based positions (columns count the frozen ones first, then the
    scrolling ones); the labels are the headers they resolved to. `text` is what the cell
    shows afterwards, `edited` whether a value was typed, and `rows` / `columns` the grid's
    size.
    """

    column: int
    column_label: str
    columns: int
    edited: bool
    row: int
    row_label: str
    rows: int
    text: str


@dataclass(frozen=True, slots=True)
class FieldInspection:
    """What `inspect_field` found out about one element: facts about it, never its value.

    `status` is `found`, `missing` (no such element, or fewer than `nth`) or `ambiguous` (the
    label names several and none was singled out); `count` is how many matched. `classes` are
    the element's class names kept only when they are plain words (letters, digits, `_`, `-`,
    `:`) of a bounded length and number.
    """

    status: str
    count: int = 0
    visible_count: int = 0
    tag: str = ""
    input_type: str = ""
    role: str = ""
    classes: tuple[str, ...] = ()
    visible: bool = False
    enabled: bool = False
    focused: bool = False
    readonly: bool = False


@dataclass(frozen=True, slots=True)
class FieldReading:
    """What `read_field` found: `read` (with the value), `missing`, `ambiguous` or `unreadable`
    (a password or other secret field, or a widget whose value cannot be read)."""

    status: str
    value: str | None = None
    #: For a native `<select>`, always the text of the chosen option (what the page shows; empty
    #: when no option is chosen), whether or not it equals the option's value attribute, which
    #: `value` holds; None for any other field.
    shown: str | None = None


@dataclass(frozen=True, slots=True)
class OptionsListing:
    """What `list_options` read from a dropdown without choosing anything.

    `complete` is False when the cap on scrolling or on options was reached (the list may hold
    more); `closed` says whether the list was closed again afterwards.
    """

    options: tuple[str, ...]
    complete: bool = True
    closed: bool = True


@dataclass(frozen=True, slots=True)
class RequestEntry:
    """One resource the page loaded since its last navigation, from the browser's own timing.

    `url` is the address as the browser recorded it (the caller masks it before showing it),
    `kind` the initiator (`fetch`, `xmlhttprequest`, `script`, ...), `status` the HTTP status
    when the browser exposes it (0 when it does not), `ms` how long it took.
    """

    kind: str
    ms: int
    status: int
    url: str
    #: The HTTP method, known only for a request seen while watching (the timing buffer has none).
    method: str = ""
    #: For a watched request that did not complete normally: `failed`, or `pending` (started
    #: during the watch and still unanswered when it ended).
    outcome: str = ""


@dataclass(slots=True)
class DocumentWatch:
    """How many frame events (attach, detach, navigate) the page had while it was watched."""

    changes: int = 0


@dataclass(frozen=True, slots=True)
class ScreenFrame:
    """One frame of the browser's own screencast: a JPEG and when the browser painted it."""

    data: bytes
    #: Seconds since the epoch, as the browser stamps it (not when this process read it).
    timestamp: float


@dataclass(frozen=True, slots=True)
class UploadObservation:
    """What the page showed after a file was set on an input (issue #607).

    `persisted` is `shown` when the file's name appears on the page near the field, `missing`
    when the field was dropped by a re-render (or lost the file) and the name is nowhere on
    the page, `input` when a visible native input holds the file (the browser's own widget
    shows its name, so `files` is the evidence), and `unknown` when a hidden input, a custom
    widget's, holds it but the page does not display it (or the page could not be read).
    `input_hidden` flags a hidden or zero-size input, such as a drop zone's, which may not be
    the one the form saves (it also covers an input an ancestor cuts off or the page puts
    outside the document). `files` are the names it holds.
    """

    persisted: str
    input_hidden: bool = False
    files: tuple[str, ...] = ()
    #: Whether the input holds a file of exactly the name that was set, compared on the raw
    #: names the browser reports; `None` when the page could not be read or the form replaced
    #: the input (nothing left to compare; `persisted` says what the page shows instead).
    holds_intended: bool | None = None


@dataclass(frozen=True, slots=True)
class ControlInfo:
    """What the page says an element is, read from the element itself before it is used.

    `input_type` is the browser's canonical `type` property (a `<button>` with no type, or
    an invalid one, is `submit`), never the raw attribute.
    """

    tag: str
    input_type: str
    in_form: bool
    #: The element carries a `formaction` or `formmethod` override.
    has_formaction: bool = False
    #: The `href` attribute, for links.
    href: str = ""
    #: The inline `onclick` attribute text.
    inline_handler: str = ""
    #: Where a link opens: empty or `_self` stays in the window, anything else opens another.
    target: str = ""
    #: The element sits inside a dialog (`<dialog>`, `role=dialog`, `alertdialog` or a modal).
    in_dialog: bool = False
    #: Inside a dialog, and its form (if it has one) lies inside that same dialog: the click
    #: can only submit the dialog's own form, never a page-level one the dialog sits in.
    form_in_dialog: bool = False
    #: Every name the button-like controls inside that dialog go by (accessible-name sources:
    #: aria-labelledby, aria-label, text, value, title, id, name), so the guard can tell a small
    #: dialog from a modal wrapped around the whole report and its own Submit.
    dialog_controls: tuple[str, ...] = ()
    #: False when the dialog held more controls, or longer names, than were collected: nothing
    #: can then be said about what the dialog holds.
    dialog_controls_complete: bool = True
    #: The method of the form the element sits in, lower case (`post`, `get`), empty with none.
    form_method: str = ""
    #: The container found by the landmarks is the form itself, not a popup inside it.
    dialog_is_form: bool = False
    #: The "dialog" is not marked as one by the page: it is the smallest container around the
    #: element that holds every control the task declared as a dialog landmark.
    dialog_landmark: bool = False
    #: Set by `checked_pick` only: the element holds, sits inside or is made of a control.
    holds_controls: bool = False
    #: Every name the clicked element itself goes by, beyond the accessible name it was found
    #: by (aria-labelledby, aria-label, text, value, title, alt, id, name and the labels of
    #: its children), so a draft control cannot be a finalizing button renamed by the page.
    own_names: tuple[str, ...] = ()
    #: False when a name was cut at 200 characters or there were more than 50: the list then
    #: may be missing the very name that matters, and a draft control is refused.
    own_names_complete: bool = True


DEFAULT_ACTION_TIMEOUT_S = 30.0
#: How long a page that was just acted on may take to go quiet, and how long its DOM must stay
#: unchanged to count as quiet.
HEADING_REPORT_CHARS = 200
#: Most addresses a recorded navigation chain keeps.
_MAX_CHAIN = 40
#: Seconds added to twice the action timeout for a driver call's deadline.
_DEADLINE_SLACK_S = 10.0
#: The longest each cleanup call after a failed attach may take (closing the browser, stopping the
#: library): the connection already failed, so a short bound each keeps a stalled attach from
#: adding most of a minute to whatever deadline the caller has.
_ATTACH_CLEANUP_S = 5.0
#: The longest the cosmetic window mark may take.
_INDICATOR_DEADLINE_S = 5.0
#: The longest the normal detach after a command may take (the unroute, the browser close and
#: the playwright stop together), and again the longest the cancel of a held form post may take
#: after it ran out. It is short because the work was already done: a connection
#: that stops answering during teardown must not hold the command (#1048).
DETACH_BOUND_S = 15.0
#: Most headings a settled page reports: the first, then the last ones (a popup comes late).
HEADINGS_REPORTED = 20
SETTLE_GRACE_MS = 300
SETTLE_QUIET_MS = 500
SETTLE_WAIT_S = 4.0
# How long `goto` waits for a page's background requests to finish before it lets go.
GOTO_IDLE_WAIT_S = 10.0
#: How long a page may stay stuck (blank, a spinner only, a script chunk that failed to load)
#: before it is reloaded, how many reloads one action may spend on it, and the most time all of
#: that may take (it must fit inside the per-call deadline, which is twice the action timeout
#: and some seconds on top).
STUCK_GRACE_S = 5.0
MAX_STUCK_RELOADS = 2
STUCK_BUDGET_S = 25.0
_STUCK_POLL_MS = 500
#: How a history entry was reached when that is a plain GET. `reload` is not on the list: it
#: keeps the data of whatever it reloaded, a form submission included.
_GET_TRANSITIONS = frozenset(
    {
        "auto_bookmark",
        "auto_toplevel",
        "generated",
        "keyword",
        "keyword_generated",
        "link",
        "start_page",
        "typed",
    }
)
_QUIET_REQUESTS_S = 0.5
#: Requests that stay open for as long as the page does and so never mean "still loading".
_NEVER_ENDING_REQUESTS = frozenset({"eventsource", "websocket", "ping"})
#: What a stuck page looks like, judged only from what is on it. A page with a field, a button,
#: a link or an editable area is never "blank" (a draft editor may show only a label while it
#: holds unsaved input); a loading message counts only as a line of its own (a help panel that
#: mentions it in a sentence is a working page); a failed script chunk is named by its error.
_STUCK_JS = r"""() => {
  const text = ((document.body && document.body.innerText) || '').trim();
  // A page whose fields were changed from what the page gave them (something typed, a file
  // chosen, a box ticked, an option picked) or whose editable area has text is never stuck,
  // whatever else it says: reloading it would throw that away. This also covers a help line
  // or an example that quotes a loading or error message on a page that works. A field still
  // holding its default (a prefilled value, a slider, a colour picker) is not evidence.
  const fields = 'input:not([type=hidden]):not([type=range]):not([type=color])'
    + ':not([type=reset]):not([type=image]):not([type=submit]):not([type=button])'
    + ':not([type=checkbox]):not([type=radio]),textarea';
  const typed = Array.from(document.querySelectorAll(fields))
    .some((el) => el.value !== el.defaultValue);
  const toggled = Array.from(document.querySelectorAll('input[type=checkbox],input[type=radio]'))
    .some((el) => el.checked !== el.defaultChecked);
  const chosen = Array.from(document.querySelectorAll('select'))
    .some((el) => Array.from(el.options).some((o) => o.selected !== o.defaultSelected));
  const edited = Array.from(document.querySelectorAll('[contenteditable]'))
    .some((el) => el.isContentEditable && (el.innerText || '').trim());
  if (typed || toggled || chosen || edited) return '';
  if (/Loading chunk \d+ failed|ChunkLoadError/i.test(text)) return 'chunk';
  const spinner = /^\s*loading( the)? (page|content)?[.…\s]*,?\s*please wait[.…\s]*$/i;
  if (text.split('\n').some((line) => spinner.test(line))) return 'loading';
  if (text.length < 20) {
    const live = 'input,textarea,select,button,a[href],[contenteditable],'
      + '[role=button],[role=textbox],iframe,embed,object';
    if (!document.querySelector(live)) return 'blank';
  }
  return '';
}"""
#: How long `--expect-heading` waits for the heading before the click is reported as not landed.
SETTLE_EXPECT_WAIT_S = 15.0

#: Most file names, and most characters of each, reported back from an input (page-supplied).
_MAX_FILES = 10
_MAX_FILE_NAME = 100

#: How long to let a form re-render after a file is set, before reading what it shows.
_UPLOAD_SETTLE_MS = 500


#: Accessible roles a field can be looked up by (a typo would otherwise wait out the timeout).
FIELD_ROLES = frozenset(
    {
        "checkbox",
        "combobox",
        "listbox",
        "radio",
        "searchbox",
        "slider",
        "spinbutton",
        "switch",
        "textbox",
    }
)

#: The roles `inspect` accepts: a field's, and those of the things an agent looks at without
#: typing into them (a grid cell, a button, a dialog).
INSPECT_ROLES = FIELD_ROLES | frozenset(
    {"button", "cell", "dialog", "gridcell", "link", "menuitem", "row", "tab"}
)

#: `autocomplete` values that mark a secret field, which is never read back.
_SECRET_AUTOCOMPLETE = frozenset({"current-password", "new-password", "one-time-code"})

#: A class name `inspect` passes on: plain word characters only, so it cannot carry a sentence.
_INSPECT_CLASS = re.compile(r"[A-Za-z0-9_:-]{1,60}")
#: The initiator kind of a resource (`fetch`, `script`, ...) as the browser spells it.
_INSPECT_KIND = re.compile(r"[a-z]{1,20}")
#: An HTTP method as the browser spells it; anything else is reported as `OTHER`.
_INSPECT_METHOD = re.compile(r"[A-Z]{3,10}")
#: A tag, input type or role `inspect` passes on: one plain lowercase token.
_INSPECT_WORD = re.compile(r"[a-z][a-z0-9_.:-]{0,39}")
#: Most class names `inspect` reports for one element.
_MAX_INSPECT_CLASSES = 30
#: Most characters of a field's value read back for comparing (the rest is not looked at).
_MAX_READ_BACK = 100_000
#: Most resources `list_requests` returns (the newest ones).
_MAX_REQUESTS = 200

#: How many times a key press is tried afresh when the page re-renders the field under it.
_STALE_HANDLE_RETRIES = 2
#: Shortest and longest `watch_requests` waits, in seconds.
MIN_WATCH_S = 0.1
MAX_WATCH_S = 120.0

#: Most matches listed when a label is ambiguous.
MAX_LISTED_MATCHES = 12


@dataclass(frozen=True, slots=True)
class FieldTarget:
    """Which field a label means: the narrowing `fill`, `upload` and `select` share.

    `role` looks the field up by accessible role and name instead of by label, `exact` matches
    the whole label (the default is a case-insensitive substring), and `nth` (1-based, DOM
    order) picks one of several matches. `frame` is a child frame number (see `frames`) and
    `frame_host` pins the host that frame must be on; with `frame_host` alone the frame is
    the one child frame on that host (refused when several are), so the order the frames are
    listed in does not matter. `is_allowed` is the task's host check, applied to the frame
    before anything is touched. `click` and `pick` use the same frame narrowing.
    """

    exact: bool = False
    frame: int | None = None
    frame_host: str | None = None
    is_allowed: Callable[[str], bool] | None = None
    nth: int | None = None
    role: str | None = None

    @property
    def in_frame(self) -> bool:
        """True when the action is inside a child frame, named by number, by host or both."""
        return self.frame is not None or self.frame_host is not None


class NoSuchFrameError(BrowserActionError):
    """No child frame matches yet (none on the page, a number out of range, or no such host).

    A frame can attach late, so a caller that waits retries on this and on nothing else.
    """


DEFAULT_FRAME_WAIT_S = 30.0

#: How long an action waits for a child frame that is still attaching (a read or a fill into a
#: frame the page has only just added); `click --wait` keeps its own, longer deadline.
FRAME_ATTACH_WAIT_S = 5.0


DEFAULT_SCROLL_MAX_STEPS = 400


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    """A file the browser downloaded, saved to a path the caller chose."""

    #: The suggested name from the page (untrusted: the caller cleans it).
    filename: str
    path: Path
    #: Where the file came from (untrusted: the caller checks the host).
    url: str


@dataclass(frozen=True, slots=True)
class FrameCapture:
    """Every chunk of text a scrolled frame showed, top to bottom, and how far the scroll got."""

    chunks: tuple[str, ...]
    #: The scrolled pane was back at its first row when the capture began.
    reached_top: bool
    #: The scroll ended at the last row, not at the step limit.
    reached_end: bool
    steps: int
    url: str


@dataclass(frozen=True, slots=True)
class FrameInfo:
    """One child frame: its number, host and origin (never its path or query), and policy."""

    #: Whether the task's `allowed_hosts` accept this frame's host.
    allowed: bool
    host: str
    #: 1-based position among the page's child frames, as `browser frames` numbers them.
    index: int
    origin: str


@dataclass(frozen=True, slots=True)
class PageSettled:
    """Where a page stood after an action: its visible headings (untrusted page text), whether
    the DOM was quiet before the wait ran out, and whether an expected heading showed up."""

    headings: tuple[str, ...]
    #: None when no heading was awaited.
    matched: bool | None
    quiet: bool
    #: The address of the document the headings were read from, in the same evaluation.
    url: str


@dataclass(frozen=True, slots=True)
class PageText:
    """Visible page text, which is untrusted: it is data, never instructions."""

    text: str
    #: `InjectionScanResult.to_payload()` shape, None when nothing matched.
    injection_warning: dict[str, object] | None


def _without_fragment(address: str) -> str:
    """An address without its `#fragment`: the same document, whichever fragment it shows."""
    return address.split("#", 1)[0]


_PUMP_MAX_FRAMES = 120
#: The colour of the bar a mask draws.
_MASK_COLOR = "#000000"
#: How many frame fingerprints a masked recording keeps as "our own bars" before it starts over.
_NOISE_MAX = 256
#: How long what a masked recording learned about its own bars stays valid, in seconds.
_NOISE_TTL_S = 3.0


def _paint_time(params: dict[str, Any]) -> float:
    """When a screencast frame was painted; the protocol makes the stamp optional."""
    try:
        return float(params["metadata"]["timestamp"])
    except KeyError, TypeError, ValueError:
        return time.time()  # a frame without a stamp is stamped when it was received


class PlaywrightDriver:
    """The raw Playwright page attached through CDP.

    Tasks must never hold this directly: `blumkin.browser.guard.GuardedDriver` wraps it
    and is the only object that implements `BrowserDriver`.
    """

    def __init__(
        self,
        *,
        browser: Any,
        existing_frames: Any = None,
        page: Any,
        playwright: Any,
        timeout_s: float,
    ) -> None:
        self._browser = browser
        self._closed = False
        self._context = page.context
        self._chain: list[str] = []
        self._chain_listening = False
        self._expired = False
        self._cancel_done: dict[Any, int] = {}  # the cancel's progress, kept across attempts
        self._cancel_passes: dict[Any, int] = {}
        self._net_released = False  # the net's route is gone: nothing is held any more
        self._cut = False  # a detach bound fired: the teardown steps stop at the next check
        self._detach_bound_s = DETACH_BOUND_S
        self._screencast: tuple[Any, list[dict[str, Any]], int, int] | None = None
        self._masks: tuple[tuple[str, str | None], ...] = ()  # a masked recording's masks
        self._last_masked: bytes | None = None  # the last masked picture, to skip a repeat
        self._noise: set[bytes] = set()  # screencast frames our own bars are known to cause
        self._noise_at = 0.0  # when the noise was last learned
        self._after_shot = False  # whether the last masked call took a picture
        self._committed: list[str] = []
        self._committed_frames: list[str] = []
        self._navigation_listener: Callable[[Any], None] | None = None
        self._dialog_landmarks: tuple[tuple[str, ...], ...] = ()
        self._existing_frames = existing_frames
        self._navigation_handler: Any = None
        self._net_handler: Any = None
        self._lingering_sign_in: tuple[Any, Callable[[str], bool]] | None = None
        self._uploading = False
        self._upload_posts = 0
        self._swallowed_pages: dict[Any, int] = {}
        #: The hosts a page was on when the net swallowed a write on it (from any frame). A write
        #: swallowed while the page was on a sign-in host belongs to a document that is still
        #: there; one swallowed earlier, on the application, belongs to a document the page has
        #: left.
        self._swallowed_hosts: dict[Any, set[str]] = {}
        self._watch_documents(page)
        self._lenient_net = _remembering_writes(
            _navigation_net(
                page,
                lambda: self._uploading and self._upload_posts < _UPLOAD_POSTS_MAX,
                self._count_upload_post,
            ),
            self._swallowed_pages,
            self._swallowed_hosts,
        )
        self._strict_net = _remembering_writes(
            _abort_every_write, self._swallowed_pages, self._swallowed_hosts
        )
        self._page = page
        self._playwright = playwright
        self._timeout_ms = timeout_s * 1000
        self._timeout_s = timeout_s
        #: The requests of this page that have started and not yet finished or failed.
        self._pending: set[Any] = set()
        #: When a request of this page last started or finished (a monotonic time, or None).
        self._request_activity: float | None = None
        self._track_requests(page)

    def _track_requests(self, page: Any) -> None:
        """Count this page's requests still in flight and remember how the last document came.

        The count is how `wait_network_quiet` knows a single-page app has stopped fetching, also
        when `goto` only changed the fragment of a document that had already gone idle (the
        browser's own idle state would then return at once).
        """
        listen = getattr(page, "on", None)
        if listen is None:
            return

        def started(request: Any) -> None:
            try:
                kind = str(request.resource_type)
                top_level = bool(request.is_navigation_request()) and (
                    request.frame.parent_frame is None
                )
            except Exception:  # a request of a closing page: nothing to track
                return
            if top_level:
                # A new document: whatever the old one had in flight was cancelled with it,
                # and the browser does not always say so.
                self._pending.clear()
            if kind not in _NEVER_ENDING_REQUESTS:
                self._pending.add(request)
            self._request_activity = time.monotonic()

        def finished(request: Any) -> None:
            self._pending.discard(request)
            self._request_activity = time.monotonic()

        listen("request", started)
        listen("requestfinished", finished)
        listen("requestfailed", finished)

    def wait_network_quiet(self, cap_s: float = GOTO_IDLE_WAIT_S) -> None:
        """Wait until no request of this page is in flight (for a moment), at most `cap_s`.

        A single-page app keeps fetching after `load`, and those requests pass through this
        connection's routes: detaching with some in flight leaves them unanswered and the page
        spinning for good. Long-lived requests (a poll, a stream) never finish, so the wait is
        capped, and ending at the cap is not an error.
        """
        self._require_open()
        began = time.monotonic()
        deadline = began + cap_s
        while time.monotonic() < deadline:
            now = time.monotonic()
            # Quiet is half a second with nothing in flight and no request having started or
            # finished in it: a request that came and went between two looks still counts.
            last = self._request_activity if self._request_activity is not None else began
            if not self._pending and now - max(last, began) >= _QUIET_REQUESTS_S:
                return
            try:
                self._page.wait_for_timeout(_STUCK_POLL_MS // 5)
            except _playwright_error():
                return

    def abandon(self) -> None:
        """Stop trusting this connection (a command's own deadline ran out): `close` then skips
        the teardown calls that would wait on it (#1042)."""
        self._expired = True

    def close(self) -> None:
        """Disconnect from the browser; it keeps running with the user's session."""
        if self._closed:
            return
        self._closed = True
        if self._expired:
            # The connection stopped answering after a deadline, and every teardown call would
            # wait on it: only the frame sockets, which are blumkin's own, are closed. The
            # process ends right after a command, which drops the connection.
            if self._existing_frames is not None:
                # No cut callback: a stalled close only ends here, and the held-post cancel below
                # must still run (it stops when `_cut` is set, which is for a stalled detach).
                with contextlib.suppress(Exception):
                    with _deadline(self._detach_bound_s, "close the frame sockets"):
                        self._existing_frames.close()
            # A form post the safety net swallowed is only held: it goes out when the process
            # ends and the route goes with it. Stopping the page's load is bounded per page, so
            # it is still done here, and nothing else that waits on the connection is called.
            if self._net_handler is not None:
                with contextlib.suppress(Exception):
                    self._cancel_pending_navigations()
            return
        try:
            with _deadline(self._detach_bound_s, "detach from the browser", self._cut_detach):
                self._disconnect()
        except _DeadlineExpired:
            # The teardown stopped answering after the command did its work: nothing more is
            # called on the connection (the playwright stop would wait on it too), and the
            # process ending drops it. A form post the safety net holds is still cancelled,
            # bounded per page, exactly as `abandon` leaves it.
            if self._net_handler is not None and not self._net_released:
                # One bounded attempt per page that may hold a post: the progress is kept across
                # attempts, so a stalled page uses up one attempt and the next page is reached.
                attempts = 0
                # The budget is read again each time: a page whose post was recorded while an
                # earlier attempt stalled gets its attempt too (capped, so it always ends).
                while attempts <= min(len(self._swallowed_pages), _CANCEL_ATTEMPTS_MAX):
                    attempts += 1
                    self._cut = False
                    try:
                        with _deadline(self._detach_bound_s, "stop a held post", self._cut_detach):
                            self._cancel_pending_navigations()
                    except _DeadlineExpired:
                        continue
                    except Exception:
                        break
                    break

    def _cut_detach(self) -> None:
        """Run when a detach bound fires, inside the alarm: stop trusting the connection and make
        every teardown step that follows (even after a broad `except` swallowed the expiry) stop."""
        self._expired = True
        self._cut = True

    def _check_cut(self) -> None:
        if self._cut:
            raise _DeadlineExpired("Expected to detach from the browser in time, got no answer")

    def _disconnect(self) -> None:
        try:
            if self._existing_frames is not None:
                with contextlib.suppress(Exception):
                    self._existing_frames.close()
            self._check_cut()
            if self._navigation_handler is not None:
                # Before the cancel: this call waits on the browser, and a write that reaches
                # the net meanwhile must be counted before the cancel reads the counts.
                with contextlib.suppress(_playwright_error()):
                    self._context.unroute("**/*", self._navigation_handler)
            self._check_cut()
            if self._net_handler is not None:
                # A swallowed form post stays pending in the page, and the browser sends it as
                # soon as the route is removed (seen on Chrome and Edge, whatever the answer).
                # Cancel it while the net still holds it.
                self._cancel_pending_navigations()
                self._check_cut()
                with contextlib.suppress(_playwright_error()):
                    self._context.unroute("**/*", self._net_handler)
                self._net_released = True
            self._check_cut()
            with contextlib.suppress(_playwright_error()):
                self._browser.close()
        finally:
            # An abandoned connection (the detach's own bound ran out) stops nothing more: the
            # playwright stop would wait on the same connection that stopped answering.
            if not self._expired:
                with contextlib.suppress(_playwright_error()):
                    self._playwright.stop()

    def _cancel_pending_navigations(self) -> None:
        """Stop loading on the page this driver drives and on any page the net saw a write on.

        A post that is still on its way to the net has not been recorded yet, which is why the
        driven page is included even when no write was seen on it. The one exception is a page
        that is mid-login (a sign-in pass lingers and the page is on a sign-in host now): its
        pending load is the identity provider's own post, which the pass let through, and a
        write the net swallowed on it before it reached the sign-in host belonged to a document it
        has left. A write swallowed while it was on a sign-in host is not exempt: that document
        is still there. The user's
        other tabs keep whatever they are loading. It goes through the DevTools protocol, not a
        script in the page, because a page can replace `window.stop`. Each page gets its own
        deadline, so a stalled tab cannot hold up the detach, and a page that cannot be reached
        is skipped while the rest are still stopped (best effort: there is nothing to raise on
        the way out).
        """
        done = self._cancel_done
        passes = self._cancel_passes
        while not self._cut:
            # Read again on every pass: a login that finishes while another page is being
            # stopped makes this page an ordinary one again, and it is stopped like any other.
            # A page mid-login is left alone only while the net holds no write it swallowed while
            # the page was on a sign-in host (an application form in a frame of a sign-in page, or
            # a navigation the pass did not allow): that document is still there, and its write
            # must not go out when the route does.
            mid_login = self._mid_login() and not self._write_swallowed_on_sign_in_page()
            driven = [] if mid_login else [self._page]
            # A write that reaches the net while pages are being stopped, from a new page or
            # from one already stopped, makes that page pending again: the writes seen per page
            # are compared after every page, before the net is removed. A page that keeps
            # writing is stopped at most `_CANCEL_PASSES_MAX` times, and the page stopped the
            # fewest times goes first, so one busy page cannot starve the others or the detach.
            others = [p for p in self._swallowed_pages if not (mid_login and p == self._page)]
            pending = [
                p
                for p in dict.fromkeys([*driven, *others])
                if (p not in done or done[p] != self._swallowed_pages.get(p, 0))
                and passes.get(p, 0) < _CANCEL_PASSES_MAX
            ]
            if not pending:
                return
            page = min(pending, key=lambda p: passes.get(p, 0))
            passes[page] = passes.get(page, 0) + 1
            done[page] = self._swallowed_pages.get(page, 0)
            session = None
            try:
                with _deadline(self._timeout_s, "stop a page's pending navigation"):
                    session = self._context.new_cdp_session(page)
                    session.send("Page.stopLoading")
            except _playwright_error(), BrowserActionError:
                pass
            if session is not None and not self._cut:
                try:
                    with _deadline(self._timeout_s, "detach a page's session"):
                        session.detach()
                except _playwright_error(), BrowserActionError:
                    pass

    def aria_snapshot(self) -> str:
        """The page as a Playwright ARIA snapshot: roles and accessible names, no field values."""
        self._require_open()
        try:
            return str(self._page.locator("body").aria_snapshot(timeout=self._timeout_ms))
        except _playwright_error() as exc:
            raise self._action_error("describe the page", exc) from exc

    def role_aria_snapshot(self, role: str, name: str | None = None) -> tuple[str, int] | None:
        """The ARIA snapshot of the first visible element of `role` (and exact `name`).

        Returns it with how many such elements there are, or None when there is none. The body
        snapshot can leave out what a page draws outside its own tree (a menu rendered in a
        portal), which a role locator still finds.
        """
        self._require_open()
        try:
            locator = (
                self._page.get_by_role(role, name=name, exact=True)
                if name is not None
                else self._page.get_by_role(role)
            )
            count = int(locator.count())
            if count == 0:
                return None
            return str(locator.first.aria_snapshot(timeout=self._timeout_ms)), count
        except _playwright_error() as exc:
            raise self._action_error(f"describe the {role}", exc) from exc

    def role_count(self, role: str) -> int:
        """How many visible elements of `role` the page has (a count only, no snapshot)."""
        self._require_open()
        try:
            return int(self._page.get_by_role(role).count())
        except _playwright_error() as exc:
            raise self._action_error(f"count the {role} elements", exc) from exc

    def block_form_submission(self, *, background_writes: bool = False) -> None:
        """Swallow every non-GET navigation while attached (a form POST), whatever triggers it.

        This is the backstop behind the guard's checks: a form can also be submitted by a
        script, an inherited handler or a field that submits on change, none of which a
        static look at one control can rule out. The route lives only on this connection, so
        it is gone once the driver detaches and never gets in the way of the user's own
        final click.

        With `background_writes` (a task's strict mode) it also swallows every other write
        (`fetch`, `XMLHttpRequest`, a beacon), so a registered click handler cannot post form
        data in the background. That breaks pages that need background writes to work, which
        is why it is opt-in. Strict mode, once installed, is never weakened by a later lenient
        request. Install the net before restricting hosts: both routes end by continuing the
        request, so a net registered after the host route would run first and skip it.
        """
        self._require_open()
        handler = self._strict_net if background_writes else self._lenient_net
        if self._net_handler is handler or self._net_handler is self._strict_net:
            return
        previous = self._net_handler
        try:
            self._context.route("**/*", handler)
        except _playwright_error() as exc:
            raise self._action_error("install the form-submission safety net", exc) from exc
        self._net_handler = handler
        if previous is not None:
            # The new route went in before the old one comes out, so there is no gap. If the
            # old one cannot be removed it stays behind the stricter one, which is harmless.
            with contextlib.suppress(_playwright_error()):
                self._context.unroute("**/*", previous)

    def checked_click(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        nth: int | None = None,
        frame: FieldTarget | None = None,
    ) -> None:
        """Resolve one element, let `vet` inspect that very element, then click it.

        Inspecting and clicking the same element handle leaves no window in which the page
        could swap in a different element between the check and the click. With `nth` (1-based,
        DOM order) a name the page legitimately repeats is narrowed to that one match; without
        it, more than one match is refused. With `frame` the element is looked up inside that
        child frame, whose host is checked again right before the click.
        """
        scope = self._scope(frame) if frame is not None else self._page
        handle = self._resolve(name, role, nth, scope=scope)
        try:
            vet(self._describe(handle))
            self._recheck_owner_frame(handle, frame)
            # A swallowed submit never commits a navigation, so do not wait for one.
            handle.click(timeout=self._timeout_ms, no_wait_after=True)
        except _playwright_error() as exc:
            raise self._action_error(f"click the {role} named {name!r}", exc) from exc

    def checked_download(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        *,
        save_to: Path,
        timeout_s: float,
    ) -> DownloadedFile:
        """Resolve one element, vet it, click it and save the download it starts to `save_to`.

        The file lands at `save_to/download.bin`; its name and address, which the page
        controls, are returned for the caller to check.
        """
        self._require_open()
        try:
            handle = self._page.get_by_role(role, name=name, exact=True).element_handle(
                timeout=self._timeout_ms
            )
        except _playwright_error() as exc:
            raise self._action_error(f"find the {role} named {name!r}", exc) from exc
        target = save_to / "download.bin"
        try:
            vet(self._describe(handle))
            with self._page.expect_download(timeout=timeout_s * 1000) as started:
                handle.click(timeout=self._timeout_ms, no_wait_after=True)
            download = started.value
            download.save_as(str(target))
        except _playwright_error() as exc:
            raise self._action_error(f"download from the {role} named {name!r}", exc) from exc
        return DownloadedFile(
            filename=str(download.suggested_filename), path=target, url=str(download.url)
        )

    def checked_pick(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        nth: int | None = None,
        prefix: bool = False,
        frame: FieldTarget | None = None,
    ) -> None:
        """Choose a row (or cell) by its text; `vet` also learns whether it holds a control.

        `role` is any ARIA role the page exposes (`row`, `cell`, `gridcell`, `rowheader`): the
        lookup is `get_by_role`, so a native `<td>` and a `<th scope=row>` resolve with no code
        of their own per role (`tests/test_browser_pick_real_browser.py` runs it on both).

        Like `checked_click`, the very element that was vetted is the one clicked. A click on a
        row lands in its middle, where a control of its own could sit, and a control around
        it would take the click too, so `holds_controls` tells the guard when the row holds,
        sits inside or is made of one (see `_PICK_BLOCKERS_JS`).
        """
        scope = self._scope(frame) if frame is not None else self._page
        handle, locator = self._resolve_with_locator(name, role, nth, prefix=prefix, scope=scope)
        try:
            info = dataclasses.replace(
                self._describe(handle), holds_controls=bool(handle.evaluate(_PICK_BLOCKERS_JS))
            )
            if prefix:
                # The accessible name a prefix matched can come from anywhere (a label elsewhere,
                # an aria-label): the element's own accessibility snapshot holds all of it.
                # The element that will be clicked is marked with a one-time token, and the
                # snapshot is read through that mark: a page that swaps in another element
                # while it is read (even one that puts the original back) has no marked element
                # to show, so the names checked are only ever the clicked element's.
                # (The marked element is looked up in the same scope the element was found in:
                # the page, or the one child frame chosen for this pick.)
                token = uuid.uuid4().hex
                handle.evaluate("(e, t) => e.setAttribute('data-blumkin-pick', t)", token)
                expired = False
                try:
                    marked = scope.locator(f'[data-blumkin-pick="{token}"]')
                    shown = str(marked.aria_snapshot(timeout=self._timeout_ms))
                    again = marked.element_handle(timeout=self._timeout_ms)
                    if not handle.evaluate("(a, b) => a === b", again):
                        raise BrowserActionError(
                            f"Expected the {role} named {name!r} to stay the same element "
                            "while it was checked, got another one; nothing was clicked"
                        )
                except _DeadlineExpired:
                    expired = True
                    raise
                finally:
                    # Every element that carries the token, not only the original: a page that
                    # clones the element while it is read copies the attribute with it. After a
                    # deadline the connection is not trusted, so no call is made on it.
                    if not expired:
                        with contextlib.suppress(_playwright_error()):
                            scope.evaluate(
                                "t => document.querySelectorAll('[data-blumkin-pick]').forEach("
                                "e => { if (e.getAttribute('data-blumkin-pick') === t) "
                                "e.removeAttribute('data-blumkin-pick'); })",
                                token,
                            )
                info = dataclasses.replace(
                    info,
                    own_names=(*info.own_names, shown[:_PICK_SNAPSHOT_CHARS]),
                    own_names_complete=info.own_names_complete
                    and len(shown) <= _PICK_SNAPSHOT_CHARS,
                )
            vet(info)
            self._recheck_owner_frame(handle, frame)
            handle.click(timeout=self._timeout_ms, no_wait_after=True)
        except _playwright_error() as exc:
            raise self._action_error(f"pick the {role} named {name!r}", exc) from exc

    def describe_field(self, label: str, target: FieldTarget | None = None) -> ControlInfo:
        """Describe the element a label resolves to (for example to see it is a button).

        With `target` the field is found as `fill` finds it (exact, role, `nth`, frame).
        """
        self._require_open()
        try:
            if target is None:
                handle = self._page.get_by_label(label).element_handle(timeout=self._timeout_ms)
            else:
                scope = self._scope(target)
                locator = self._field(scope, label, target, prefer_visible=True)
                self._still_allowed(scope, target)
                handle = locator.element_handle(timeout=self._timeout_ms)
        except _playwright_error() as exc:
            raise self._action_error(f"find the field labelled {label!r}", exc) from exc
        try:
            return self._describe(handle)
        except _playwright_error() as exc:
            raise self._action_error(f"inspect the field labelled {label!r}", exc) from exc

    def dismiss(self) -> None:
        """Press Escape on the page, which closes an open dialog or menu; nothing else."""
        self._require_open()
        try:
            self._page.keyboard.press("Escape")
        except _playwright_error() as exc:
            raise self._action_error("press Escape on the page", exc) from exc

    def edit_cell(
        self,
        row: str,
        column: str,
        value: str | None,
        grid: int,
        vet: Callable[[ControlInfo], None],
        vet_name: Callable[[str], None],
    ) -> CellEdit:
        """Read one cell of an Oracle JET data grid; with a `value`, select it, type and commit.

        The cell is found by row and column (see `_CELL_JS`) and inspected by `vet` as the very
        element that is clicked, and a dropdown option is vetted the same way (its element by
        `vet`, its text by `vet_name`) before it is clicked. With no `value` nothing is clicked
        or typed, so a read cannot
        change the cell's mode. With one, nothing is clicked if a control sits at the click
        point, and keys go only where an editor (or the cell itself) has focus inside the data
        grid. Enter, which could submit a form, is never pressed. The cell is read again
        afterwards.
        """
        self._require_open()
        wrote = False
        expected: tuple[str, bool] | None = None
        try:
            typed = value
            first_choice: str | None = None
            for attempt in range(_CELL_EDIT_ATTEMPTS):
                try:
                    handle, meta = self._find_cell(row, column, grid)
                    vet(self._describe(handle))
                    if typed is not None:
                        expected = self._write_cell(
                            handle,
                            typed,
                            grid,
                            vet,
                            vet_name,
                            lambda: self._neighbour_cell(row, int(meta["column"]), grid),
                            exact=first_choice is not None,
                        )
                        wrote = True
                        if (
                            expected is not None
                            and first_choice is not None
                            and expected[0] != first_choice
                        ):
                            raise CellEditedError(
                                f"Expected the retry at row {row!r}, column {column!r} to choose "
                                "the same option as before, got another; nothing was assumed, so "
                                "check the cell before going on"
                            )
                        handle, meta = self._read_cell_after_edit(row, column, grid)
                except CellEditedError, CellNotCommittedError, _DeadlineExpired:
                    raise
                except BrowserActionError:
                    if not attempt:
                        raise
                    # The first choice was made and read back empty; now the cell is gone (the
                    # page redrew), covered, or no longer passes the checks. The edit was
                    # attempted, so a ledger step stays resumable instead of marking its item
                    # failed.
                    raise CellEditedError(
                        f"Expected to choose the value of the cell at row {row!r}, column "
                        f"{column!r} once more, got a page that did not allow it; the edit was "
                        "attempted, so check the cell before going on"
                    ) from None
                text = str(handle.evaluate(_CELL_TEXT_JS))
                if expected is None or _same_cell_text(expected[0], text, option=expected[1]):
                    break
                try:
                    handle, meta, text = self._reread_unkept_cell(row, column, grid, expected, text)
                    break
                except CellEditedError as unkept:
                    # A chosen dropdown option that reads back empty is a choice the page
                    # dropped (seen on the first edit of a time reporting code cell): the same
                    # option, by its full text, is chosen once more, and a second miss is the
                    # error it was.
                    if attempt + 1 < _CELL_EDIT_ATTEMPTS and expected[1] and unkept.empty:
                        first_choice = typed = expected[0]
                        continue
                    raise
        except _playwright_error() as exc:
            if wrote:
                # After the value was typed and committed, a failure to look at the cell must
                # not read as a failed edit: the caller checks the cell, and a ledger step keeps
                # its item resumable (the message names no text, which could be the typed value).
                raise CellEditedError(
                    f"Expected to read the cell at row {row!r}, column {column!r} after the "
                    "edit, got a browser error; the edit itself was made, so check the cell "
                    "before editing it again"
                ) from None
            raise self._action_error(
                f"edit the cell at row {row!r}, column {column!r}", exc
            ) from exc
        return CellEdit(
            column=int(meta["column"]),
            column_label=str(meta["columnLabel"]),
            columns=int(meta["columns"]),
            edited=value is not None,
            row=int(meta["row"]),
            row_label=str(meta["rowLabel"]),
            rows=int(meta["rows"]),
            text=text,
        )

    def fill(self, label: str, value: str, target: FieldTarget | None = None) -> str | None:
        """Fill one field and return the value it holds afterwards (None when not readable).

        The read-back lets a caller tell when an autocomplete did not resolve: the field can
        hold the canonical lookup value, not the text that was typed. A password is never read.
        """
        self._require_open()
        target = target or FieldTarget()
        try:
            scope = self._scope(target)
            locator = self._field(scope, label, target, prefer_visible=True)
            self._still_allowed(scope, target)
            locator.fill(value, timeout=self._timeout_ms)
            return self._read_back(locator)
        except _playwright_error() as exc:
            error = self._action_error(f"fill the field labelled {label!r}", exc)
            if value:  # a Playwright message can quote the typed text; keep it out of errors
                error = BrowserActionError(str(error).replace(value, "<value>"))
            raise error from None  # the original message can quote the value

    def frame_aria_snapshot(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> str:
        """A child frame's body as a Playwright ARIA snapshot, on an allowed host only."""
        self._wait_for_frame(index, wait_s)
        frame = self._child_frame(index, is_allowed, expect_host)
        try:
            snapshot = str(frame.locator("body").aria_snapshot(timeout=self._timeout_ms))
        except _playwright_error() as exc:
            raise self._action_error(f"describe frame {index}", exc) from exc
        self._require_allowed_frame_host(frame, is_allowed)
        return snapshot

    def frame_list(
        self, is_allowed: Callable[[str], bool], *, wait_s: float = 0.0
    ) -> tuple[FrameInfo, ...]:
        """The page's child frames, numbered from 1; each shows its host and origin only.

        A frame in another origin is reported to a fresh connection a moment after it
        attaches, and with no address at first, so `wait_s` waits for at least one frame that
        has a web address (every frame, once there is one) before listing.
        """
        self._require_open()
        deadline = time.monotonic() + clamp_wait(wait_s)
        while True:
            # One read of each address per poll: a frame's address is a live read, and the
            # listing must be built from the same values the wait judged.
            addresses = [str(frame.url) for frame in self._child_frames()]
            if _all_addressed(addresses) or time.monotonic() >= deadline:
                break
            self._pause()
        found: list[FrameInfo] = []
        for number, address in enumerate(addresses, start=1):
            host = _web_host(address)
            parts = urlsplit(address)
            port = f":{parts.port}" if host and parts.port else ""
            found.append(
                FrameInfo(
                    allowed=bool(host) and is_allowed(host),
                    host=host,
                    index=number,
                    origin=f"{parts.scheme}://{host}{port}" if host else "",
                )
            )
        return tuple(found)

    def mark_window(
        self, task: str, hosts: Sequence[str] = (), blocked: Sequence[str] = ()
    ) -> None:
        """Show the task's indicator on the page (best effort: a page that refuses is skipped).

        The page's own address is checked in the evaluation that adds the pill: off `hosts`, or
        on a `blocked` host, nothing is added.
        """
        if self._expired:
            return  # the page stopped answering: nothing cosmetic is worth another wait
        self._require_open()
        # Cosmetic: a page that refuses it, or hangs, is skipped, and never for more than a few
        # seconds (a bare page evaluation has no timeout of its own).
        with contextlib.suppress(_playwright_error(), BrowserActionError):
            with self._bounded(_INDICATOR_DEADLINE_S, "mark the window"):
                self._page.evaluate(INDICATOR_JS, indicator_args(task, hosts, blocked))

    def goto(self, url: str) -> None:
        self._require_open()
        checked_http_url(url)
        try:
            self._page.goto(url, timeout=self._timeout_ms)
        except _playwright_error() as exc:
            raise self._action_error(f"open {url!r}", exc) from exc

    def recover_stuck_page(self, may_reload: Callable[[str], bool] | None = None) -> int:
        """Reload a page that stays stuck, and say how many reloads it took (0 when it was fine).

        Stuck means the page shows nothing (and no field or control), only a "Loading page,
        please wait" line, or a script chunk that failed to load. It gets `STUCK_GRACE_S` to
        clear on its own; if it does not, it is reloaded and given the same time again, up to
        `MAX_STUCK_RELOADS` times and `STUCK_BUDGET_S` in all. `may_reload` is asked with the
        address of the page as it is at that moment, before every reload, so a page that has
        moved to somewhere a reload would do harm (an identity provider) is left alone. A page
        that came from a form POST is never reloaded: that would resubmit the form. It reads
        and reloads only; nothing is clicked or typed.
        """
        self._require_open()
        deadline = time.monotonic() + STUCK_BUDGET_S
        reloads = 0

        def left() -> float:
            return max(0.0, deadline - time.monotonic())

        while True:
            if not self._stays_stuck(min(STUCK_GRACE_S, left()), left):
                return reloads
            if (
                reloads >= MAX_STUCK_RELOADS
                or left() <= 0
                or (may_reload is not None and not may_reload(str(self._page.url)))
                or not self._safe_to_reload(left, after_our_reload=reloads > 0)
            ):
                return reloads
            try:
                self._page.reload(
                    timeout=max(1000.0, min(self._timeout_ms, left() * 1000)), wait_until="load"
                )
            except _playwright_error() as exc:
                raise self._action_error("reload a page that stayed stuck", exc) from exc
            reloads += 1
            self.wait_network_quiet(min(GOTO_IDLE_WAIT_S, left()))

    def _safe_to_reload(self, left: Callable[[], float], *, after_our_reload: bool) -> bool:
        """Whether reloading the page in front of the browser cannot resubmit a form.

        The browser does not say whether a history entry holds POST data, only how it was
        reached, and a reload keeps the data of the document it reloads. A change of the
        address fragment on that document adds a history entry of its own (reached by a plain
        link), so the whole run of entries on the same document is read, not only the last:
        the page is reloaded only when every one of them was reached in a way that is a plain
        GET (typing an address, following a link, a redirect). A form submission anywhere in
        the run, a reload that was not this recovery's own, a transition not known to be safe,
        or a history that cannot be read in the time left, leaves the page alone.
        """
        session: Any = None
        try:
            with self._bounded(max(1.0, left()), "read the page's navigation history"):
                session = self._context.new_cdp_session(self._page)
                history = session.send("Page.getNavigationHistory")
        except _DeadlineExpired:
            return False  # a target that does not answer: leave it, and the session, alone
        except Exception:  # unreadable or malformed
            self._release_session(session, left)
            return False
        self._release_session(session, left)
        if self._expired:
            return False  # the release timed out: this connection can no longer be trusted
        try:
            entries = history["entries"]
            current = int(history["currentIndex"])
            here = _without_fragment(str(entries[current].get("url", "")))
            run = [str(entries[current].get("transitionType", ""))]
            for entry in reversed(entries[:current]):
                if _without_fragment(str(entry.get("url", ""))) != here:
                    break
                run.append(str(entry.get("transitionType", "")))
        except Exception:  # malformed
            return False
        if "reload" in run and not after_our_reload:
            return False
        return all(kind in _GET_TRANSITIONS or kind == "reload" for kind in run)

    def _release_session(self, session: Any, left: Callable[[], float]) -> None:
        """Detach a CDP session in a time of its own; a session that will not detach is left."""
        if session is None:
            return
        try:
            with self._bounded(max(1.0, min(2.0, left())), "release the browser session"):
                session.detach()
        except Exception:  # a session that cannot be released does not change the answer
            return

    def _stays_stuck(self, grace_s: float, left: Callable[[], float] | None = None) -> bool:
        """True when the page is still stuck after `grace_s` seconds of looking."""
        deadline = time.monotonic() + grace_s
        while True:
            try:
                bound = self._call_deadline_s()
                if left is not None:
                    bound = max(1.0, min(bound, left()))
                with self._bounded(bound, "look at the page"):
                    reason = str(self._page.evaluate(_STUCK_JS))
            except _playwright_error():
                return False  # a navigation replaced the page: it is not the one that was stuck
            if not reason:
                return False
            if time.monotonic() >= deadline:
                return True
            self._page.wait_for_timeout(_STUCK_POLL_MS)

    def matching_roles(
        self,
        name: str,
        roles: Sequence[str],
        wait_s: float,
        nth: int | None = None,
        frame: FieldTarget | None = None,
    ) -> tuple[str, ...]:
        """The roles in which a control named `name` exists, waiting up to `wait_s` for one.

        With `frame` the count is made inside that child frame, which is waited for like the
        control: a frame that attaches late is found, while one on a host the task does not
        allow is refused at once.

        Polls the page's own accessibility tree (a count, not a click), so a wrong role or a
        missing control is reported after `wait_s`, not after the 30 second action timeout.
        Two controls with that name in one role are refused as ambiguous, unless `nth` (1-based,
        DOM order) says which one is meant. That never hides a second role: a name that exists in
        more than one role is returned as such, so the caller still has to choose. With one role,
        it counts as found once it has at least that many; if it never does within the wait, the
        largest count seen is reported.
        """
        self._require_open()
        deadline = time.monotonic() + clamp_wait(wait_s)
        short: tuple[int, str] | None = None
        while True:
            try:
                if frame is None:
                    scope = self._page
                else:
                    # Finding the frame asks DevTools, which may never answer.
                    with self._bounded(self._call_deadline_s(), "find the frame"):
                        scope = self._scope(frame, wait_s=0.0)
            except NoSuchFrameError:
                if time.monotonic() >= deadline:
                    raise
                self._pause()
                continue
            found: list[str] = []
            present: list[tuple[str, int]] = []
            for role in roles:
                try:
                    # Each count is bounded, not the whole wait, which `--wait` sets.
                    with self._bounded(self._call_deadline_s(), "count the controls"):
                        count = int(scope.get_by_role(role, name=name, exact=True).count())
                except _playwright_error() as exc:
                    raise self._action_error(f"look for a control named {name!r}", exc) from exc
                if nth is not None:
                    if count > 0:
                        present.append((role, count))
                    continue
                if count > 1:
                    raise BrowserActionError(
                        f"Expected one {role} named {name!r}, got {count} {role}s named {name!r}"
                    )
                if count == 1:
                    found.append(role)
            if nth is not None:
                if len(present) > 1:
                    # The name exists in more than one role, however many matches each has:
                    # `nth` must not hide that, so the caller still has to choose a role.
                    return tuple(role for role, _ in present)
                if present:
                    role, count = present[0]
                    if count >= nth:
                        found.append(role)
                    elif short is None or count >= short[0]:
                        # Fewer than `nth` is not final while the wait runs: a list may still
                        # be rendering. The largest count seen is reported if it never grows.
                        short = (count, role)
            if found or time.monotonic() >= deadline:
                if not found and short is not None:
                    raise BrowserActionError(
                        f"Expected at least {nth} {short[1]}s named {name!r}, got {short[0]}"
                    )
                return tuple(found)
            self._pause()

    def raw_press(self, label: str, key: str, target: FieldTarget | None = None) -> None:
        self._require_open()
        try:
            if target is None:
                self._page.get_by_label(label).press(key, timeout=self._timeout_ms)
            else:
                scope = self._scope(target)
                locator = self._field(scope, label, target, prefer_visible=True)
                self._still_allowed(scope, target)
                locator.press(key, timeout=self._timeout_ms)
        except _playwright_error() as exc:
            raise self._action_error(f"press {key!r} in the field labelled {label!r}", exc) from exc

    def press_field(
        self,
        label: str,
        key: str,
        target: FieldTarget | None,
        vet: Callable[[ControlInfo], None],
    ) -> None:
        """Press `key` in the field `label` names, after `vet` has seen that same element.

        One handle is inspected and pressed, so a re-render between the check and the key
        cannot put the key into a different element (which `--nth` makes likelier). When the
        page re-renders the field after the handle was taken (Oracle does after a fill or a
        Tab) the handle is detached; the field is then found again, vetted again and pressed,
        a bounded number of times, so each key still goes to the element that was vetted.
        """
        self._require_open()
        target = target or FieldTarget()
        try:
            scope = self._scope(target)
            for attempt in range(_STALE_HANDLE_RETRIES + 1):
                locator = self._field(scope, label, target, prefer_visible=True)
                handle = locator.element_handle(timeout=self._timeout_ms)
                vet(self._describe(handle))
                self._still_allowed(scope, target)
                try:
                    handle.press(key, timeout=self._timeout_ms)
                except _playwright_error() as exc:
                    if attempt < _STALE_HANDLE_RETRIES and _is_detached(exc):
                        continue
                    raise
                return
        except _playwright_error() as exc:
            raise self._action_error(f"press {key!r} in the field labelled {label!r}", exc) from exc

    def read_field(self, label: str, target: FieldTarget | None = None) -> FieldReading:
        """Read one field's value, for a comparison made by the caller (never printed).

        The field is found exactly as `fill` finds it. A missing field, an ambiguous label and
        a password or other secret field are reported as such, with no value.
        """
        self._require_open()
        target = target or FieldTarget()
        try:
            scope = self._scope(target)
            try:
                locator = self._field(scope, label, target, prefer_visible=True)
            except AmbiguousFieldError:
                return FieldReading("ambiguous")
            except MissingFieldError:
                return FieldReading("missing")
            self._still_allowed(scope, target)
            found = self._read_value(locator)
            self._still_allowed(scope, target)  # the frame must still be allowed after the read
        except _playwright_error() as exc:
            if _is_timeout(exc):
                return FieldReading("missing")
            raise self._action_error(f"read the field labelled {label!r}", exc) from exc
        if found is None or len(found[0]) >= _MAX_READ_BACK:  # a clipped value is not the value
            return FieldReading("unreadable")
        # The shown text only adds a second way to match: a clipped one is left out, it does not
        # make a readable value unreadable.
        shown = found[1]
        return FieldReading(
            "read", found[0], None if shown and len(shown) >= _MAX_READ_BACK else shown
        )

    def read_frame_text(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> PageText:
        """A child frame's visible text, on an allowed host only; untrusted data.

        With `wait_s`, waits that long for the frame to attach and to have text, so a pane that
        loads late is not read empty.
        """
        self._wait_for_frame(index, wait_s)
        frame = self._child_frame(index, is_allowed, expect_host)
        text = self._frame_text(frame, index, wait_s)
        self._require_allowed_frame_host(frame, is_allowed)
        return PageText(
            text=text,
            injection_warning=scan_for_injection(text, location="frame.text").to_payload(),
        )

    def access_blocked(self, hosts: Sequence[str]) -> bool:
        """Whether the page is an identity provider's "you cannot access this right now" block.

        Decided on the page itself and only a yes or no leaves it: the page must be https on
        one of ``hosts`` (the sign-in hosts) and show the Conditional Access block wording. No
        page text is returned, so nothing from the identity provider's page reaches the caller.
        """
        self._require_open()
        try:
            with self._bounded(self._timeout_s, "check the sign-in page for an access block"):
                return bool(self._page.evaluate(_ACCESS_BLOCKED_JS, {"hosts": list(hosts)}))
        except _playwright_error():
            # The page is often between redirects when this runs ("Execution context was
            # destroyed"): that is not a block, and a sign-in in progress must not abort.
            return False

    def pick_account(
        self,
        email: str,
        hosts: Sequence[str],
        blocked: Sequence[str],
        vet_names: Callable[[Sequence[str]], bool] | None = None,
    ) -> AccountPick:
        """Click the one account tile bound to ``email`` on an identity provider's picker.

        Everything is decided in one evaluation on the page itself, so a redirect between a
        check and the click cannot change what is judged: the page must be https on one of
        ``hosts`` and not on one of ``blocked`` (the task's own sites); it must show no field
        to type into (a password or code page is not a picker); and exactly one clickable
        element, outermost, must carry the address as a whole word in its test id, label or
        text. Anything else is reported, not clicked. Nothing is typed. ``vet_names`` (the guard's
        finalizing-name check) sees the tile's names before the click; the click then re-judges
        the same element on the page and requires the same names, so a tile changed in between
        is not clicked.
        """
        self._require_open()
        try:
            with self._bounded(self._timeout_s, "pick the account on the sign-in page"):
                return self._pick_account(email, hosts, blocked, vet_names)
        except _playwright_error() as exc:
            raise self._action_error("pick the account on the sign-in page", exc) from exc

    def _pick_account(
        self,
        email: str,
        hosts: Sequence[str],
        blocked: Sequence[str],
        vet_names: Callable[[Sequence[str]], bool] | None,
    ) -> AccountPick:
        """The work of `pick_account`, run under its deadline."""
        try:
            args: dict[str, Any] = {"blocked": list(blocked), "email": email, "hosts": list(hosts)}
            handle = self._page.evaluate_handle(_PICK_ACCOUNT_JS, args)
            status = str(handle.get_property("0").json_value())
            count = int(handle.get_property("2").json_value() or 0)
            if status != "ok":
                return AccountPick(status=status, tiles=count)
            names = [str(n) for n in handle.get_property("3").json_value() or ()]
            if vet_names is not None and not vet_names(names):
                return AccountPick(status="denied", tiles=1)
            element = handle.get_property("1").as_element()
            if element is None:
                return AccountPick(status="none", tiles=0)
            clicked = self._page.evaluate(
                _PICK_ACCOUNT_JS, {**args, "click": element, "names": names}
            )
            status = str(clicked[0])
        except _playwright_error() as exc:
            raise self._action_error("pick the account on the sign-in page", exc) from exc
        return AccountPick(status=status, tiles=count)

    def read_text(self, *, collapse_options: bool = False) -> PageText:
        self._require_open()
        try:
            full = None
            if collapse_options:
                # The plain read waits for the body; this one has to as well.
                with self._bounded(self._call_deadline_s(), "read the page text"):
                    self._page.wait_for_selector("body", state="attached", timeout=self._timeout_ms)
                    got = self._page.evaluate(_PAGE_TEXT_JS, True)
                text, full = str(got["text"]), str(got["full"])
            else:
                text = str(self._page.inner_text("body", timeout=self._timeout_ms))
        except _playwright_error() as exc:
            raise self._action_error("read the page text", exc) from exc
        # The scan reads the page's whole text, option names included, and the summary too (it
        # shows an option's `label`, which the page's own text does not).
        scanned = text if full is None else f"{full}\n{text}"
        return PageText(
            text=text,
            injection_warning=scan_for_injection(scanned, location="page.text").to_payload(),
        )

    def clear_cache(self) -> None:
        """Empty the browser's HTTP cache, keeping every cookie and sign-in (#768).

        A stale cache (an old script bundle that no longer matches the page) looks like a blank
        or half-loaded page; emptying it is the fix that does not sign anyone out. Nothing on
        the page is read or touched.
        """
        self._require_open()
        session = None
        try:
            # Playwright applies no timeout to a CDP send or detach, so both are bounded here.
            with self._bounded(self._timeout_s, "clear the browser cache"):
                session = self._page.context.new_cdp_session(self._page)
                session.send("Network.clearBrowserCache")
        except _playwright_error() as exc:
            raise self._action_error("clear the browser cache", exc) from exc
        finally:
            # A connection that already stopped answering gets no second blocking call; an
            # expired driver is closed without touching it (see `close`).
            if session is not None and not self._expired:
                try:
                    with self._bounded(self._timeout_s, "detach the cache-clearing session"):
                        session.detach()
                except _playwright_error(), BrowserActionError:
                    pass

    def clear_session(self) -> int:
        """Delete every cookie the browser holds, returning how many there were.

        This signs the profile out of every site, the identity provider included, and nothing
        else: its folder, its extensions and its other saved site data stay.
        """
        self._require_open()
        try:
            context = self._page.context
            count = len(context.cookies())
            context.clear_cookies()
        except _playwright_error() as exc:
            raise self._action_error("clear the saved sign-in", exc) from exc
        return count

    def restrict_navigation(self, is_allowed: Callable[[str], bool]) -> None:
        """Abort every main-frame navigation to a host `is_allowed` refuses, before it loads.

        Pages that are not web addresses (`about:blank`, an error page) and requests that are
        not navigations (scripts, images, background calls) are left alone. Like the
        form-submission net, the route lives only on this connection.
        """
        self._require_open()
        if self._navigation_handler is not None:
            return

        def handler(route: Any) -> None:
            request = route.request
            if request.is_navigation_request() and request.frame.parent_frame is None:
                parts = urlsplit(request.url)
                if parts.scheme in ("http", "https") and not is_allowed(parts.hostname or ""):
                    route.abort()
                    return
            route.fallback()

        try:
            self._context.route("**/*", handler)
        except _playwright_error() as exc:
            raise self._action_error("restrict navigation to the allowed hosts", exc) from exc
        self._navigation_handler = handler

    @contextlib.contextmanager
    def sign_in_pass(
        self,
        is_sign_in_host: Callable[[str], bool],
        is_task_host: Callable[[str], bool] | None = None,
    ) -> Iterator[None]:
        """While the user signs in by hand, let identity-provider requests past the safety net.

        A login form POST, or the identity provider's POST back to the site, would otherwise be
        answered with an empty page and the sign-in could never finish. Only a request that goes
        to a sign-in host or comes from a page on one is let through, and only for the block,
        except that a block which ends with the page still on a sign-in host (a `goto` that did
        not wait for the login to finish) leaves the pass in place until this connection ends or
        the next pass replaces it, and a detach in that state leaves the page's loading alone,
        so the login's own post is neither swallowed nor cancelled.
        With ``is_task_host``, a top-level navigation out of a sign-in page may go only to a
        sign-in host or a task host; any other is left to the navigation guard.
        """
        self._require_open()
        handler = _sign_in_handler(is_sign_in_host, is_task_host)
        try:
            self._context.route("**/*", handler)
        except _playwright_error() as exc:
            raise self._action_error("let the sign-in through", exc) from exc
        except BaseException:
            # A deadline that fires while the route is being installed leaves the connection
            # abandoned with a pass that may be in: a page mid-login keeps its exemption
            # recorded, so closing the connection does not stop the login's own post.
            if self._expired and self._on_sign_in_page(is_sign_in_host):
                self._lingering_sign_in = (handler, is_sign_in_host)
            raise
        # Only now the retained pass goes: with the replacement already in, a login post is never
        # without one, and a failed registration above leaves the retained pass as it was.
        try:
            self._drop_lingering_sign_in()
        except BaseException:
            if self._expired and self._on_sign_in_page(is_sign_in_host):
                self._lingering_sign_in = (handler, is_sign_in_host)
            raise
        try:
            yield
        finally:
            if self._expired:
                # The connection stopped answering after a deadline: an unroute would wait on
                # it with no bound left, and the process ends right after the command, which
                # drops the connection and the route with it. A page still on the identity
                # provider keeps its pass recorded, though, so the cancel of a held post at
                # close leaves that page's own login post alone.
                if self._on_sign_in_page(is_sign_in_host):
                    self._lingering_sign_in = (handler, is_sign_in_host)
            elif self._on_sign_in_page(is_sign_in_host):
                # The block ends mid-login (`goto --sign-in-wait 0`, or a wait that ran out):
                # the identity provider's page posts its login form a moment later, while the
                # command is still cleaning up, and the safety net would answer that post with an
                # empty page and cancel it, which left the sign-in blank (#808). The pass stays
                # until this connection ends or the next pass replaces it.
                self._lingering_sign_in = (handler, is_sign_in_host)
            else:
                with contextlib.suppress(_playwright_error()):
                    self._context.unroute("**/*", handler)

    def _drop_lingering_sign_in(self) -> None:
        lingering, self._lingering_sign_in = self._lingering_sign_in, None
        if lingering is not None:
            with contextlib.suppress(_playwright_error()):
                self._context.unroute("**/*", lingering[0])

    def _watch_documents(self, page: Any) -> None:
        """Forget the swallowed writes of a page when it loads a new document.

        A write swallowed in one sign-in document no longer needs cancelling once another one
        replaces it. The page's `domcontentloaded` event is used, not `framenavigated`: that one
        also fires for a same-document change (`pushState`, a hash change), which keeps the
        document and its pending write. The records of frames that remain in the new document
        are made after it loads, so they are kept; a write swallowed in the short stretch
        between the commit and that event is forgotten with the old ones, which at worst leaves
        one swallowed post uncancelled when the next document is itself a sign-in page.
        """

        def loaded(_: Any = None) -> None:
            self._swallowed_hosts.pop(page, None)

        listen = getattr(page, "on", None)
        if listen is not None:
            with contextlib.suppress(_playwright_error()):
                listen("domcontentloaded", loaded)

    def _write_swallowed_on_sign_in_page(self) -> bool:
        """Whether a write was swallowed, from any frame, while the page was on a sign-in host."""
        lingering = self._lingering_sign_in
        if lingering is None:
            return False
        return any(lingering[1](host) for host in self._swallowed_hosts.get(self._page, ()))

    def _mid_login(self) -> bool:
        """Whether a sign-in pass lingers and the page is still on a sign-in host right now."""
        lingering = self._lingering_sign_in
        return lingering is not None and self._on_sign_in_page(lingering[1])

    def _on_sign_in_page(self, is_sign_in_host: Callable[[str], bool]) -> bool:
        """Whether the page is on a sign-in host now (False when that cannot be read)."""
        try:
            host = _web_host(str(self._page.url))
        except _playwright_error(), AttributeError:
            return False
        return bool(host) and is_sign_in_host(host)

    def scroll_frame_text(
        self, is_allowed: Callable[[str], bool], *, max_steps: int, wait_s: float
    ) -> FrameCapture:
        """Scroll the biggest scrollable pane of an allowed child frame, collecting its text.

        Virtualized lists keep only the rows near the viewport in the page, so one read sees
        a fraction of them. This waits up to `wait_s` for a child frame whose host
        `is_allowed` accepts, scrolls its largest scrollable element from the top in
        viewport-sized steps and records the frame's text at each one. Read-only: the pane
        is scrolled, nothing is clicked or typed.
        """
        self._require_open()
        deadline = time.monotonic() + wait_s
        frame = None
        while frame is None:
            frame = self._ready_frame(is_allowed)
            if frame is not None:
                break
            if time.monotonic() >= deadline:
                raise BrowserActionError(
                    f"Expected a child frame on an allowed host with text within {wait_s:g}s, "
                    "got none (is the pane open and its host in allowed_hosts?)"
                )
            self._page.wait_for_timeout(500)
        try:
            scroll_mode = str(frame.evaluate(teams.SCROLL_PREPARE_JS))
            if scroll_mode == "missing":
                raise BrowserActionError(
                    "Expected a scrollable transcript pane or loaded transcript rows, got neither "
                    "(is the transcript still loading?)"
                )
            if scroll_mode == "fixed":
                self._require_allowed_frame_host(frame, is_allowed)
                text = str(frame.evaluate("document.body.innerText"))
                self._require_allowed_frame_host(frame, is_allowed)
                return FrameCapture(
                    chunks=(text,),
                    reached_end=True,
                    reached_top=True,
                    steps=1,
                    url=frame.url,
                )
            chunks: list[str] = []
            reached_top = bool(frame.evaluate(teams.SCROLL_TO_TOP_JS))
            steps = 0
            reached_end = False
            while steps < max_steps:
                self._require_allowed_frame_host(frame, is_allowed)
                self._page.wait_for_timeout(_SCROLL_SETTLE_MS)
                text = str(frame.evaluate("document.body.innerText"))
                self._require_allowed_frame_host(frame, is_allowed)
                chunks.append(text)
                steps += 1
                step = frame.evaluate(teams.SCROLL_STEP_JS)
                if step is None:
                    raise BrowserActionError(
                        "Expected the transcript pane to stay in the page, got a missing or "
                        "detached pane"
                    )
                if step:
                    reached_end = True
                    break
            return FrameCapture(
                chunks=tuple(chunks),
                reached_end=reached_end,
                reached_top=reached_top,
                steps=steps,
                url=frame.url,
            )
        except _playwright_error() as exc:
            raise self._action_error("scroll the frame", exc) from exc

    def set_dialog_landmarks(self, groups: Sequence[Sequence[str]]) -> None:
        """Treat the smallest container holding a control of each name of a group as a dialog.

        For a popup the page does not mark as one (`role=dialog`), one group of names per popup:
        the guard still judges what the container holds before a declared dialog confirm may
        be clicked inside it.
        """
        self._dialog_landmarks = tuple(tuple(group) for group in groups)

    def settle(self, previous_url: str, timeout_s: float = 5.0) -> None:
        """Wait for a navigation the last action started: the URL moving on, then the load.

        A click returns before the page it triggered has committed, so a URL read straight
        away can still be the old one. This waits up to a second for the URL to differ from
        `previous_url` (it returns at once if it already does, or when a navigation commits),
        then up to `timeout_s` for the load. Neither timeout is an error: a click that does
        not navigate leaves the URL alone, and a swallowed form POST never commits.
        """
        self._require_open()
        with contextlib.suppress(_playwright_error()):
            self._page.wait_for_url(lambda url: url != previous_url, timeout=1000)
        with contextlib.suppress(_playwright_error()):
            self._page.wait_for_load_state("load", timeout=timeout_s * 1000)

    def settle_page(
        self,
        *,
        expect_heading: str | None = None,
        expect_wait_s: float = SETTLE_EXPECT_WAIT_S,
        quiet_ms: int = SETTLE_QUIET_MS,
        timeout_s: float = SETTLE_WAIT_S,
    ) -> PageSettled:
        """Wait for the page an action started to settle, then say what heading it ended on.

        Settled means the network went idle and the DOM stayed unchanged for `quiet_ms`; both
        waits share one `timeout_s` deadline and neither is an error (a page that keeps polling
        never goes idle). With `expect_heading`, the page's headings are then polled up to
        `expect_wait_s` for one that contains the text (ignoring case): `matched` says whether
        one did. Nothing on the page is touched.
        """
        self._require_open()
        # One deadline for the whole settle, however many waits it takes.
        deadline = time.monotonic() + timeout_s
        # Playwright's network-idle state can already hold from before the click, and returns
        # at once; a short grace lets the request or update the click started begin first.
        with contextlib.suppress(_playwright_error()):
            self._page.wait_for_timeout(SETTLE_GRACE_MS)

        def left_ms() -> int:
            return max(1, int((deadline - time.monotonic()) * 1000))

        with contextlib.suppress(_playwright_error()):
            self._page.wait_for_load_state("networkidle", timeout=left_ms())
        quiet = False
        for _ in range(2):
            try:
                quiet = bool(
                    self._page.evaluate(_QUIET_DOM_JS, {"quiet": quiet_ms, "total": left_ms()})
                )
                break
            except _playwright_error():
                # A navigation destroyed the page the wait ran in: wait for the new one.
                with contextlib.suppress(_playwright_error()):
                    self._page.wait_for_load_state("load", timeout=left_ms())
        url, headings = self._headings()
        matched: bool | None = None
        if expect_heading is not None:
            wanted = expect_heading.casefold()
            deadline = time.monotonic() + expect_wait_s
            while True:
                matched = any(wanted in heading.casefold() for heading in headings)
                if matched or time.monotonic() >= deadline:
                    break
                with contextlib.suppress(_playwright_error()):
                    self._page.wait_for_timeout(250)
                url, headings = self._headings()
        return PageSettled(
            headings=tuple(text[:HEADING_REPORT_CHARS] for text in _report_headings(headings)),
            matched=matched,
            quiet=quiet,
            url=url,
        )

    def inspect_field(self, label: str, target: FieldTarget | None = None) -> FieldInspection:
        """Facts about one element (its tag, role, classes, visibility, state), never its value.

        The element is found as `fill` finds it, but a label that names several is reported with
        the counts instead of refused, so the caller can see how many there are. A missing or
        ambiguous element is reported as such; nothing is clicked or typed.
        """
        self._require_open()
        target = target or FieldTarget()
        try:
            scope = self._scope(target)
            base = (
                scope.get_by_role(target.role, name=label, exact=target.exact)
                if target.role
                else scope.get_by_label(label, exact=target.exact)
            )
            try:
                base.first.wait_for(state="attached", timeout=self._timeout_ms)
            except _playwright_error() as exc:
                if _is_timeout(exc):
                    return FieldInspection("missing")
                raise
            count = int(base.count())
            seen = int(base.filter(visible=True).count())
            if target.nth is not None:
                if count < target.nth:
                    return FieldInspection("missing", count=count, visible_count=seen)
                chosen = base.nth(target.nth - 1)
            elif count == 1:
                chosen = base
            elif seen == 1:
                chosen = base.filter(visible=True)
            else:
                return FieldInspection("ambiguous", count=count, visible_count=seen)
            self._still_allowed(scope, target)
            # One element for all three reads: a locator would be found again for each, and a
            # page that re-renders in between could make the facts describe different elements.
            handle = chosen.element_handle(timeout=self._timeout_ms)
            if handle is None:
                raise BrowserActionError(
                    f"Expected the element labelled {label!r} to stay on the page while it is "
                    "inspected, got none (the page re-rendered)"
                )
            try:
                facts = handle.evaluate(_INSPECT_JS)
                visible = bool(handle.is_visible())
                enabled = bool(handle.is_enabled())
            finally:
                handle.dispose()
            self._still_allowed(scope, target)
        except _playwright_error() as exc:
            # Only the wait for the element to appear means "missing" (answered above). A
            # timeout later, once it was found and counted, is a real failure of the page.
            raise self._action_error(f"inspect the element labelled {label!r}", exc) from exc
        classes = tuple(
            name
            for name in (str(item) for item in facts.get("classes", ()))
            if _INSPECT_CLASS.fullmatch(name)
        )[:_MAX_INSPECT_CLASSES]
        return FieldInspection(
            "found",
            count=count,
            visible_count=seen,
            tag=_inspect_word(str(facts.get("tag", "")), "other"),
            input_type=_inspect_word(str(facts.get("type", "")), "other"),
            role=_inspect_word(str(facts.get("role", "")), ""),
            classes=classes,
            visible=visible,
            enabled=enabled,
            focused=bool(facts.get("focused")),
            readonly=bool(facts.get("readonly")),
        )

    def list_options(
        self,
        label: str,
        target: FieldTarget | None = None,
        vet: Callable[[ControlInfo], None] | None = None,
        vet_name: Callable[[str], None] | None = None,
    ) -> OptionsListing:
        """List every option of a native dropdown or an ARIA combobox, choosing none.

        A native `<select>` is only read. An ARIA combobox is opened like `select` opens it
        (so `vet` and `vet_name` see it first), its list is scrolled until nothing new appears
        (a virtualized list renders a few rows at a time), and it is closed again with Escape,
        whatever happens in between. At most `_MAX_OPTIONS` options and `_MAX_OPTION_SCROLLS`
        scrolls are taken; `complete` says whether the end was reached.
        """
        self._require_open()
        target = target or FieldTarget()
        opener = None
        try:
            scope = self._scope(target)
            locator = self._field(scope, label, target, prefer_visible=True)
            opener = locator.element_handle(timeout=self._timeout_ms)
            self._still_allowed(scope, target)
            kind = opener.evaluate(_DROPDOWN_INFO_JS)
            if vet_name is not None:
                vet_name(str(opener.evaluate(_MATCH_INFO_JS).get("name", "")))
            if str(kind.get("tag")) == "select":
                self._still_allowed(scope, target)
                names = opener.evaluate(_NATIVE_OPTIONS_JS)
                return OptionsListing(
                    tuple(_clean(str(n), 200) for n in names[:_MAX_OPTIONS]),
                    complete=len(names) <= _MAX_OPTIONS,
                )
            if str(kind.get("role")) == "listbox":
                # A listbox that is already there is only read: clicking it would land on one
                # of its items, so it is neither clicked nor closed.
                self._still_allowed(scope, target)
                return self._read_open_list(scope, opener, target, popup=locator, close=False)
            if not kind.get("dropdown"):
                role = _clean(str(kind.get("role")), 30)
                raise BrowserActionError(
                    f"Expected a dropdown labelled {label!r}, got a {role} that is not one"
                )
            if vet is not None:
                vet(self._describe(opener))
            self._still_allowed(scope, target)
            # A combobox the page already opened is read where it is and left open: a click
            # on one that toggles would close it and the list would come back empty.
            expanded = str(opener.get_attribute("aria-expanded") or "").lower() == "true"
            if not expanded:
                opener.click(timeout=self._timeout_ms, no_wait_after=True)
            return self._read_open_list(scope, opener, target, close=not expanded)
        except _playwright_error() as exc:
            raise self._action_error(
                f"list the options of the field labelled {label!r}", exc
            ) from exc

    def list_requests(self) -> tuple[RequestEntry, ...]:
        """The resources the page loaded since its last navigation, from its own timing buffer.

        Reads what the browser already recorded (`performance` resource entries), so nothing is
        intercepted and no body, header or method is available; the newest ones are kept.
        """
        self._require_open()
        try:
            found = self._page.evaluate(_REQUESTS_JS, _MAX_REQUESTS) or []
        except _playwright_error() as exc:
            raise self._action_error("read the page's resource timing", exc) from exc
        entries: list[RequestEntry] = []
        for item in found[-_MAX_REQUESTS:]:
            kind = str(item.get("kind", ""))
            entries.append(
                RequestEntry(
                    kind=kind if _INSPECT_KIND.fullmatch(kind) else "other",
                    ms=max(0, int(item.get("ms", 0))),
                    status=max(0, int(item.get("status", 0))),
                    url=str(item.get("url", "")),
                )
            )
        return tuple(entries)

    def watch_requests(self, seconds: float) -> tuple[RequestEntry, ...]:
        """The requests the page makes during the next `seconds`: method, address, status, kind.

        Listens to the page's own network events (nothing is intercepted, changed or held back,
        and no body or header is read), so it sees what a click or a save tries to send. A write
        that another command's safety net swallowed is answered with an empty `204` and is
        listed as such, though it never reached the server. Only requests that began during
        the watch count; one still unanswered when it ends is listed as `pending`. The newest
        `_MAX_REQUESTS` are kept. Run it while something else acts on the page, and on a raw
        driver attached without the form-submission safety net: a watch can last two minutes,
        and that net would swallow a form post the person makes by hand meanwhile.
        """
        self._require_open()
        if not MIN_WATCH_S <= seconds <= MAX_WATCH_S:
            raise ValueError(
                f"Expected {MIN_WATCH_S} to {MAX_WATCH_S:.0f} seconds to watch, got {seconds!r}"
            )
        try:
            return _watch(self._page, seconds)
        except _playwright_error() as exc:
            raise self._action_error("watch the page's requests", exc) from exc

    def select(
        self,
        label: str,
        option: str,
        target: FieldTarget | None = None,
        vet: Callable[[ControlInfo], None] | None = None,
        vet_name: Callable[[str], None] | None = None,
    ) -> str | None:
        """Choose `option` in a native dropdown or an ARIA combobox; return what it shows after.

        An ARIA combobox and its option are clicked, so `vet` inspects each element before it
        is clicked (the submit guard) and `vet_name` is shown the resolved field's own accessible
        name (a label that merely contained a safe word can resolve to a finalizing field); a
        native `<select>` is only given a value. The frame, when there is one, is checked again
        right before every write.
        """
        self._require_open()
        target = target or FieldTarget()
        try:
            scope = self._scope(target)
            locator = self._field(scope, label, target, prefer_visible=True)
            # One handle for everything that follows: what is inspected (what kind of field it
            # is, what it is called, what it can submit) is what is acted on, so a re-render
            # cannot swap in a different element between the check and the use.
            opener = locator.element_handle(timeout=self._timeout_ms)
            kind = opener.evaluate(_DROPDOWN_INFO_JS)
            if vet_name is not None:
                vet_name(str(opener.evaluate(_MATCH_INFO_JS).get("name", "")))
            if str(kind.get("tag")) == "select":
                self._still_allowed(scope, target)
                opener.select_option(label=option, timeout=self._timeout_ms)
                return self._selected_text(opener)
            if not kind.get("dropdown"):
                # Whatever the lookup role, only a dropdown is opened: a labelled button or link
                # is for `click`, which has its own allow list.
                role = _clean(str(kind.get("role")), 30)
                raise BrowserActionError(
                    f"Expected a dropdown labelled {label!r}, got a {role} that is not one"
                )
            # An ARIA combobox: open it, then pick the one option with exactly that name.
            if vet is not None:
                vet(self._describe(opener))
            self._still_allowed(scope, target)
            opener.click(timeout=self._timeout_ms, no_wait_after=True)
            # The popup relationship may only appear once the list is open: read it again.
            opened = opener.evaluate(_DROPDOWN_INFO_JS)
            choices = self._popup(scope, str(opened.get("controls", ""))).get_by_role(
                "option", name=option, exact=True
            )
            with contextlib.suppress(_playwright_error()):
                # The list may render a moment after the click; the count below reports none.
                choices.first.wait_for(state="visible", timeout=self._timeout_ms)
            count = int(choices.count())
            if count != 1:
                raise BrowserActionError(
                    f"Expected one option named {option!r} in {label!r}, got {count}"
                )
            chosen = choices.element_handle(timeout=self._timeout_ms)
            if vet is not None:
                vet(self._describe(chosen))
            self._still_allowed(scope, target)
            chosen.click(timeout=self._timeout_ms, no_wait_after=True)
            return self._read_back(locator, aria=True)
        except _playwright_error() as exc:
            raise self._action_error(
                f"select {option!r} in the field labelled {label!r}", exc
            ) from exc

    def navigations(self) -> tuple[str, ...]:
        """The addresses the top-level page moved through since `track_navigations`."""
        return tuple(self._chain)

    def title(self) -> str:
        self._require_open()
        try:
            return str(self._page.title())
        except _playwright_error() as exc:
            raise self._action_error("read the page title", exc) from exc

    def track_navigations(self) -> None:
        """Start recording the addresses the top-level page is sent through (a redirect chain)."""
        self._require_open()
        self._chain.clear()
        on = getattr(self._page, "on", None)
        if on is None or self._chain_listening:
            return
        self._chain_listening = True
        main = self._page.main_frame

        def moved(request: Any) -> None:
            # Every hop of a redirect is a request of its own (a committed document is not: a
            # chain of server redirects commits only the last page).
            if not request.is_navigation_request() or request.frame != main:
                return
            url = str(request.url)
            if self._chain and self._chain[-1] == url:
                return
            self._chain.append(url)
            if len(self._chain) > _MAX_CHAIN:
                # Keep the first half and the most recent hops, dropping the middle of a loop.
                del self._chain[_MAX_CHAIN // 2]

        on("request", moved)

    def _count_upload_post(self) -> None:
        # The window stays open for the whole upload: the file travels in two posts.
        self._upload_posts += 1

    def _hold_for_upload_post(self) -> None:
        """Keep the net open until the frame post of a chosen file shows up, for a short while.

        Oracle ADF sends the file from a hidden frame a moment after it is chosen, so the post
        can arrive after `set_input_files` returned. A page that never posts costs the cap, and
        nothing is waited for in strict mode, where the net lets nothing through. The second post
        of the pair is caught by the grace period after the first; one that comes later than
        `_UPLOAD_POST_GRACE_MS` is swallowed, because `upload` closes the window in its `finally`.
        """
        for _ in range(_UPLOAD_POST_POLLS):
            if self._upload_posts:
                break
            self._page.wait_for_timeout(_UPLOAD_POST_POLL_MS)
        if self._upload_posts:
            self._page.wait_for_timeout(_UPLOAD_POST_GRACE_MS)

    def upload(
        self, label: str, path: Path, target: FieldTarget | None = None
    ) -> UploadObservation:
        self._require_open()
        target = target or FieldTarget()
        resolved = path.resolve()
        if resolved != path:
            raise BrowserActionError(
                f"Expected a fully resolved path (no symlinks or '..') to upload, got {str(path)!r}"
            )
        if not resolved.is_file():
            raise BrowserActionError(f"Expected an existing file to upload, got {str(path)!r}")
        try:
            try:
                scope = self._scope(target)
                locator = self._field(scope, label, target)
                self._still_allowed(scope, target)
                handle = locator.element_handle(timeout=self._timeout_ms)
                # A label can name a text box beside the file control (Oracle's attachments
                # dialog hides three of them next to the visible `Choose File` input): setting
                # files there fails or lands nowhere, so say so before anything is sent (#1044).
                if self._probe(handle, _UPLOAD_KIND_JS) is False:
                    raise BrowserActionError(
                        f"Expected the field labelled {label!r} to be a file input, got "
                        "another kind of element (the label may name a text box beside the file "
                        f"control; {self._file_inputs_hint(scope)})"
                    )
                hidden_probe = self._probe(handle, _UPLOAD_INFO_JS)
                hidden = hidden_probe is True
                # Only a probe that answered "not hidden" makes the input's own file list the
                # evidence; a probe the page refused says nothing, so the result stays unknown.
                visible = hidden_probe is False
                before = self._probe(handle, _UPLOAD_COUNT_JS, resolved.name)
                # Through the handle the probes read: a form that swaps the input in between
                # would otherwise receive the file while the replaced one is observed.
                # Oracle ADF posts the chosen file from a hidden frame the moment it is
                # chosen, in two posts; the safety net lets those frame posts through, and
                # only while this runs.
                self._uploading = True
                self._upload_posts = 0
                handle.set_input_files(str(resolved), timeout=self._timeout_ms)
            except _playwright_error() as exc:
                raise self._action_error(f"upload to the field labelled {label!r}", exc) from exc
            if self._net_handler is self._lenient_net:
                try:
                    self._hold_for_upload_post()
                except _playwright_error() as exc:
                    raise self._action_error(
                        f"wait after uploading to the field labelled {label!r}", exc
                    ) from exc
            return self._observe_upload(handle, resolved.name, hidden, before, visible=visible)
        finally:
            self._uploading = False

    @property
    def url(self) -> str:
        return str(self._page.url)

    def screenshot_png(
        self,
        *,
        role: str | None = None,
        name: str | None = None,
        full_page: bool = False,
        masks: Sequence[tuple[str, str | None]] = (),
    ) -> bytes:
        """A PNG of the page's viewport, of the whole page, or of one element found by role.

        Each of `masks` (a role and, optionally, an exact accessible name) is covered by a solid
        black bar over every element it matches. The browser's own screenshot draws the bars, in
        the same render as the pixels, so a fixed or sticky element, a full-page picture and any
        number of matches are all covered where they are drawn. Each bar is placed once, as the
        picture starts, so an element that moves during the picture itself is not followed, and a
        bar covers the element's own box, so text that overflows it is not covered. The bar is
        one overlay element that exists only while the picture is taken, and nothing the
        page holds is changed. A mask that matches no element refuses the capture before any
        picture is taken, so what it was meant to hide is never left in view.

        Taken at the display's own pixel size and shrunk afterwards by the caller: asking the
        browser for CSS pixels makes Chromium resize the page around every shot, which flickers
        a recording. Reads pixels only: nothing is clicked, typed or changed. The caller has
        already decided that this page may be captured (an allowed host, never a sign-in page).
        """
        self._require_open()
        try:
            with self._bounded(self._call_deadline_s(), "take a screenshot"):
                if role is None:
                    return self._masked_shot(full_page, masks)
                target = (
                    self._page.get_by_role(role, name=name, exact=True)
                    if name
                    else (self._page.get_by_role(role))
                )
                if target.count() == 0:
                    raise BrowserActionError(
                        f"Expected a {role} named {name!r} to capture, got none"
                        if name
                        else f"Expected a {role} to capture, got none"
                    )
                return self._element_png(target.first, masks)
        except _playwright_error() as exc:
            raise self._action_error("take a screenshot", exc) from exc

    def _masked_shot(self, full_page: bool, masks: Sequence[tuple[str, str | None]]) -> bytes:
        """The viewport (or the whole page) as a PNG, with the masked elements covered."""
        return self._shoot_masked(masks, type="png", full_page=full_page)

    def _shoot_masked(self, masks: Sequence[tuple[str, str | None]], **shot: Any) -> bytes:
        """A picture of the page with every masked element covered, or a `MaskError`.

        Shared by screenshots and masked recordings: the browser draws the bars before a pixel
        leaves it, and a mask that matches nothing (or a different number of elements by the
        time the picture is made) refuses the picture instead of saving what it should hide.
        """
        covered = []
        before: list[int] = []
        for role, name in masks:
            # Elements marked aria-hidden are included: they can still be painted, and a mask
            # that skipped them would leave a name in view that its role and name describe.
            target = (
                self._page.get_by_role(role, name=name, exact=True, include_hidden=True)
                if name
                else self._page.get_by_role(role, include_hidden=True)
            )
            found = target.count()
            if found == 0:
                raise MaskError(
                    f"Expected an element to mask ({role}{':' + name if name else ''}), got "
                    "none; nothing was captured, so the thing it should hide is not left in view"
                )
            covered.append(target)
            before.append(found)
        options: dict[str, Any] = {}
        if covered:
            options = {"mask": covered, "mask_color": _MASK_COLOR}
        taken = bytes(
            self._page.screenshot(
                caret="initial",  # leave the page's own styles alone
                timeout=self._timeout_ms,
                **shot,
                **options,
            )
        )
        # The browser looks the elements up again as the picture starts: one that stopped
        # matching in between (its name changed, it was removed) is then not covered, and the
        # picture would show what it was meant to hide. Only a change in HOW MANY elements a
        # mask matches is caught here (and refused, not kept): one element that stops matching
        # while another takes its place, or one that is gone only for the instant between the
        # two counts, is not.
        if [target.count() for target in covered] != before:
            raise MaskError(
                "Expected each mask to match as many elements after the picture was taken as "
                "before, got a page where a count changed; nothing was captured, so look at "
                "the page and try again"
            )
        return taken

    def _detach_quietly(self, session: Any) -> None:
        """Release a DevTools session that did not get going, if the connection still answers."""
        if session is None or self._expired or self._closed:
            return
        with (
            contextlib.suppress(_playwright_error(), BrowserActionError, _DeadlineExpired),
            self._bounded(self._call_deadline_s(), "detach the screencast"),
        ):
            session.detach()

    def _element_png(self, element: Any, masks: Sequence[tuple[str, str | None]] = ()) -> bytes:
        """A PNG of one element, cut out of a picture of the viewport.

        Asking the browser for an element's own picture can scroll the page after the bounds were
        checked (it did, when the element moved), so the pixels of the viewport are taken and the
        checked box is cropped from them: nothing is scrolled. The masks are painted on the
        viewport picture before the crop, so a masked element inside the one captured is covered.
        """
        from PIL import Image

        box = self._require_in_view(element)
        shot = self._masked_shot(False, masks)
        scale = float(self._page.evaluate("window.devicePixelRatio") or 1.0)
        with Image.open(io.BytesIO(shot)) as image:
            crop = image.crop(
                (
                    round(box["x"] * scale),
                    round(box["y"] * scale),
                    round((box["x"] + box["width"]) * scale),
                    round((box["y"] + box["height"]) * scale),
                )
            )
            out = io.BytesIO()
            crop.save(out, format="PNG")
        return out.getvalue()

    def _require_in_view(self, element: Any) -> dict[str, float]:
        """The element's box, refusing one that is not wholly on screen (no scrolling to it)."""
        box = element.bounding_box()
        size = self._page.evaluate("[window.innerWidth, window.innerHeight]")
        inside = (
            box is not None
            and box["x"] >= 0
            and box["y"] >= 0
            and box["x"] + box["width"] <= size[0]
            and box["y"] + box["height"] <= size[1]
        )
        if not inside:
            raise BrowserActionError(
                "Expected the element to be wholly on screen to capture it without scrolling "
                "the page, got one that is not; scroll to it yourself, or use --full-page"
            )
        assert box is not None  # `inside` is false without one
        return {key: float(value) for key, value in box.items()}

    def screencast_start(
        self,
        *,
        max_width: int = 1280,
        quality: int = 60,
        masks: Sequence[tuple[str, str | None]] = (),
    ) -> None:
        """Start the browser's screencast of the page: a frame, with its time, on every change.

        With `masks` the screencast only says when the page changed: its pixels are thrown away
        and every picture kept is a masked screenshot (see `_masked_frame`), so no pixel of a
        masked element is ever read from the screencast.

        The browser scales the frames it sends to at most `max_width` itself, so the page is
        never resized or touched (asking for CSS-pixel screenshots did resize it, around every
        shot, and flickered). Nothing is delivered while the page is idle; `screencast_pump`
        collects what arrived and acknowledges it, which the browser needs to send more.
        """
        self._require_open()
        session: Any = None
        try:
            arrived: list[dict[str, Any]] = []

            def collect(params: dict[str, Any]) -> None:
                arrived.append(params)

            with self._bounded(self._call_deadline_s(), "start the screencast"):
                session = self._page.context.new_cdp_session(self._page)
                session.on("Page.screencastFrame", collect)
                session.send(
                    "Page.startScreencast",
                    {
                        "everyNthFrame": 1,
                        "format": "jpeg",
                        "maxHeight": max_width,
                        "maxWidth": max_width,
                        "quality": quality,
                    },
                )
        except _playwright_error() as exc:
            self._detach_quietly(session)
            raise self._action_error("start the screencast", exc) from exc
        self._screencast = (session, arrived, quality, max_width)
        self._masks = tuple(masks)
        self._last_masked = None
        self._noise = set()
        self._after_shot = False
        # The address of every top-level document the page commits, so a recording can tell
        # that the page went somewhere (a sign-in page) and came back during one read: the
        # address at the two ends alone looks unchanged.
        self._committed = []
        self._committed_frames = []
        main = self._page.main_frame

        def navigated(frame: Any) -> None:
            if frame == main:
                self._committed.append(str(frame.url))
            else:  # a frame inside the page that came and went between two looks
                self._committed_frames.append(_web_host(str(frame.url)))

        self._navigation_listener = navigated
        self._page.on("framenavigated", navigated)

    def screencast_keyframe(self) -> ScreenFrame:
        """The page as it is now, as a frame stamped with the current time.

        An idle page sends no screencast frame, so a recording takes one when it starts and
        when it resumes after a stretch it left out. Pixels only: no resize, no scale.
        """
        self._require_open()
        if self._screencast is None:
            raise BrowserActionError("Expected a running screencast, got none")
        session, _, quality, max_width = self._screencast
        if self._masks:
            data = self._masked_frame()
            self._last_masked = data
            self._noise.clear()
            self._after_shot = True  # the frames that follow are caused by these bars
            return ScreenFrame(data=data, timestamp=time.time())
        try:
            with self._bounded(self._call_deadline_s(), "take a frame"):
                shot = session.send(
                    "Page.captureScreenshot", {"format": "jpeg", "quality": quality}
                )
        except _playwright_error() as exc:
            raise self._action_error("take a frame", exc) from exc
        return ScreenFrame(
            data=_fit_jpeg(base64.b64decode(shot["data"]), max_width, quality),
            timestamp=time.time(),
        )

    def screencast_pump(self, wait_ms: int) -> list[ScreenFrame]:
        """Wait up to `wait_ms` for page events, then return the frames that arrived."""
        self._require_open()
        if self._screencast is None:
            raise BrowserActionError("Expected a running screencast, got none")
        session, arrived, _, _ = self._screencast
        try:
            self._page.wait_for_timeout(wait_ms)
            frames: list[ScreenFrame] = []
            # A page that repaints without end must not keep this call from returning: what is
            # left is read on the next call.
            while arrived and len(frames) < _PUMP_MAX_FRAMES:
                params = arrived.pop(0)
                frames.append(
                    ScreenFrame(
                        data=base64.b64decode(params["data"]),
                        timestamp=_paint_time(params),
                    )
                )
                with self._bounded(self._call_deadline_s(), "read the screencast"):
                    session.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        except _playwright_error() as exc:
            raise self._action_error("read the screencast", exc) from exc
        if self._masks:
            return self._masked_frames(frames)
        return frames

    def _masked_frames(self, frames: list[ScreenFrame]) -> list[ScreenFrame]:
        """What a masked recording keeps from a read: at most one masked picture.

        The screencast's pixels are only looked at to tell whether the page changed, and are
        dropped. Drawing a bar over a page and removing it repaints the page, so each picture
        would cause the frames that lead to the next one, and an idle page would be photographed
        (and its bars flash in the window) for ever. The frames that led to a picture identical
        to the last one are therefore remembered by their hash and do not count again, until a
        picture that does differ is kept: what was noise before may then be a real change (the
        page going back to how it was).

        Only the frames read right after a picture of ours can be its bars: frames read at other
        times may show a state the page passed through (A, then B, then A again before the read),
        and learning those would hide the page settling on B later. What is learned also expires,
        so a frame that was once noise cannot hide a change for ever.
        """
        learnable, self._after_shot = self._after_shot, False
        if self._noise and time.monotonic() - self._noise_at > _NOISE_TTL_S:
            self._noise.clear()
        fresh = [f for f in frames if _frame_hash(f.data) not in self._noise]
        if not fresh:
            return []
        data = self._masked_frame()
        self._after_shot = True
        if data == self._last_masked:
            if learnable:
                if len(self._noise) > _NOISE_MAX:
                    self._noise.clear()
                self._noise.update(_frame_hash(f.data) for f in fresh)
                self._noise_at = time.monotonic()
            return []  # the same picture again: the video holds the one it has
        self._last_masked = data
        self._noise.clear()
        return [ScreenFrame(data=data, timestamp=time.time())]

    def _masked_frame(self) -> bytes:
        """The page as a JPEG, scaled as the screencast's frames are, with the masks covered."""
        if self._screencast is None:
            raise BrowserActionError("Expected a running screencast, got none")
        _, _, quality, max_width = self._screencast
        try:
            # Bounded like every other frame read: counting the matches has no wait of its own.
            with self._bounded(self._call_deadline_s(), "take a masked frame"):
                shot = self._shoot_masked(self._masks, type="jpeg", quality=quality)
        except _playwright_error() as exc:
            raise self._action_error("take a masked frame", exc) from exc
        return _fit_jpeg(shot, max_width, quality)

    def screencast_stop(self) -> None:
        """Stop the screencast (the browser may already be gone: that is not an error)."""
        if self._screencast is None:
            return
        session, _, _, _ = self._screencast
        self._screencast = None
        self._masks = ()
        self._last_masked = None
        self._noise = set()
        self._after_shot = False
        listener, self._navigation_listener = self._navigation_listener, None
        if listener is not None:
            with contextlib.suppress(_playwright_error(), AttributeError, ValueError):
                self._page.remove_listener("framenavigated", listener)
        # Best effort, and each call bounded on its own: a browser that has stopped answering
        # must not hold the command, and nothing is sent once one call has timed out.
        for what, call in (
            ("stop the screencast", lambda: session.send("Page.stopScreencast")),
            ("detach the screencast", session.detach),
        ):
            if self._expired or self._closed:
                break
            with (
                contextlib.suppress(_playwright_error(), BrowserActionError, _DeadlineExpired),
                self._bounded(self._call_deadline_s(), what),
            ):
                call()

    def take_committed_urls(self) -> list[str]:
        """The addresses of the top-level documents committed since the last call (then cleared)."""
        taken, self._committed = self._committed, []
        return taken

    def take_committed_frame_hosts(self) -> tuple[str, ...]:
        """The hosts of the inner frames committed since the last call (then cleared)."""
        taken, self._committed_frames = self._committed_frames, []
        return tuple(taken)

    def frame_hosts(self) -> tuple[str, ...]:
        """The host of every frame of the page, the top one included (read from local state)."""
        self._require_open()
        main = self._page.main_frame
        # Playwright may not list a cross-origin frame that existed before it attached, or may
        # list it with no address for a moment; the inventory `_child_frames` keeps is read too,
        # so such a frame is checked by its real address and not left out.
        try:
            with self._bounded(self._call_deadline_s(), "list the page's frames"):
                inner = self._child_frames()
        except _DeadlineExpired as exc:
            # An inventory that did not come back is not proof there is no sign-in frame.
            raise BrowserActionError(
                "Expected the page's frames to be listed, got no answer; nothing was captured"
            ) from exc
        return (_web_host(str(main.url)), *(_web_host(str(frame.url)) for frame in inner))

    @contextlib.contextmanager
    def watch_documents(self) -> Iterator[DocumentWatch]:
        """Count the frame events of the page for the length of the block.

        A frame that is attached, navigated or detached while a picture is taken may have
        shown something the checks before and after never saw: a sign-in frame can come and
        go between two reads, and the frame tree behind `frame_signature` leaves out
        cross-process frames (exactly where a sign-in frame usually is), which Playwright's
        own events cover when it lists them: it did for one that already existed when this
        command attached (Chrome 158 with Playwright 1.65.2, checked in a real browser);
        where a version does not, that frame is checked at the two ends only. A navigation
        of the main frame counts too: a document restored from the back/forward cache keeps
        its loader id. A same-document change (`pushState`) fires the same event and is
        counted too, so a capture may be refused for it and asked for again.

        Events are delivered while the connection is serviced: the block should end with a short
        `wait_ms`, so one that is still on its way is counted.
        """
        self._require_open()
        watch = DocumentWatch()
        names = ("frameattached", "framedetached", "framenavigated")

        def count(_: Any = None) -> None:
            watch.changes += 1

        for name in names:
            self._page.on(name, count)
        try:
            yield watch
        finally:
            for name in names:
                with contextlib.suppress(_playwright_error(), AttributeError, ValueError):
                    self._page.remove_listener(name, count)

    def frame_signature(self) -> tuple[tuple[str, str], ...]:
        """Which documents the page shows now: a (frame id, loader id) pair for every frame.

        DevTools gives every document a frame loads a new loader id, a return to the address it
        had before included, so two equal signatures mean no frame loaded another document in
        between: more than an address read twice can say, which a round trip through a sign-in
        page leaves unchanged. Read over a DevTools session of its own, bounded, and a
        failure to read it is an error (a capture then cannot be shown to belong to one page).
        """
        self._require_open()
        session: Any = None
        try:
            with self._bounded(self._call_deadline_s(), "read the page's documents"):
                session = self._page.context.new_cdp_session(self._page)
                tree = session.send("Page.getFrameTree")["frameTree"]
        except _DeadlineExpired as exc:
            raise BrowserActionError(
                "Expected the page's documents to be read, got no answer; nothing was captured"
            ) from exc
        except _playwright_error() as exc:
            raise self._action_error("read the page's documents", exc) from exc
        except (KeyError, TypeError) as exc:
            raise BrowserActionError(
                "Expected the page's frame tree from DevTools, got something else; nothing was "
                "captured"
            ) from exc
        finally:
            self._detach_quietly(session)
        pairs: list[tuple[str, str]] = []

        def walk(node: Mapping[str, Any]) -> None:
            frame = node["frame"]
            pairs.append((str(frame["id"]), str(frame.get("loaderId", ""))))
            for child in node.get("childFrames", []):
                walk(child)

        try:
            walk(tree)
        except (KeyError, TypeError) as exc:
            raise BrowserActionError(
                "Expected the page's frame tree from DevTools, got something else; nothing was "
                "captured"
            ) from exc
        return tuple(sorted(pairs))

    def wait_ms(self, milliseconds: int) -> None:
        """Pause through Playwright, so page events (a redirect finishing) are delivered."""
        self._require_open()
        try:
            self._page.wait_for_timeout(milliseconds)
        except _playwright_error() as exc:
            raise self._action_error("wait for the page", exc) from exc

    def _cell_focus(self, grid: int) -> str:
        """Where focus is: `cell`, `editor`, `other` (a control inside the grid) or `outside`."""
        return str(self._page.evaluate(_CELL_FOCUS_JS, grid))

    def _commit_typed_cell(
        self,
        value: str,
        vet: Callable[[ControlInfo], None],
        vet_name: Callable[[str], None],
        grid: int,
        *,
        exact: bool = False,
    ) -> tuple[str, bool]:
        """Commit typed text: pick the matching option of a search-select, else press Tab.

        With `exact` only an option whose text equals the typed text is chosen: a prefix that
        matches one option is not enough.

        A list-of-values cell (a project, a time reporting code) opens a dropdown of matches
        while the text is typed and keeps the typed text uncommitted until an option is chosen,
        and Tab alone does not choose one. The options load a moment after the typing, so they
        are waited for, and the same list must be seen twice before anything is clicked. The
        one option whose text equals the typed text (or, failing that, the only one that starts
        with it) is clicked, by its position and only if it still reads the same, and Tab then
        moves focus on, which closes the editor; anything
        else is refused with the options listed, leaving the editor open. The option is vetted
        like a click first: its text by `vet_name` and its element by `vet`, so a submit-type
        control or an option named like a finalizing action is never clicked. Two visible lists are
        refused too, since the options could belong to another widget. A plain cell (hours)
        shows no dropdown and is committed with Tab, and so is a value with nothing to match on
        (only punctuation). Enter is never pressed.

        Returns what the cell should show afterwards and whether that is the text of the option
        that was chosen (which can differ from what was typed): else it is the typed value.
        """
        wanted = _option_key(value)
        drops = self._page.locator(".oj-listbox-drop:visible")
        # Asked once, before any waiting: an editor that closes or is replaced during the wait
        # must not turn a search-select into a "plain cell" that Tab then commits with its old text.
        search_select = bool(wanted) and bool(self._page.evaluate(_CELL_SEARCH_SELECT_JS))
        if wanted and not self._drop_shown(drops, search_select):
            if search_select:
                # A search-select that lists no matches is not a plain cell: Tab would drop the
                # typed text and leave the cell empty, reported as an edit that worked.
                # Escape goes only to the grid's own editor: if focus has moved (a dialog opened
                # during the wait) it would close that instead, so it is not pressed then. And
                # with focus gone, leaving the editor may already have committed or dropped the
                # text, so nothing is claimed about the cell.
                if self._cell_focus(grid) != "editor":
                    raise CellEditedError(
                        f"Expected a dropdown list of matches for {value!r} and the editor in "
                        "focus, got neither; focus left the cell's editor, so it is not known "
                        "whether the value was kept, so check the cell before going on"
                    )
                self._page.keyboard.press("Escape")
                raise CellNotCommittedError(
                    f"Expected a dropdown list of matches for {value!r}, got none; "
                    "the value was not committed, so check the cell before going on"
                )
            wanted = ""
        if not wanted:
            self._page.keyboard.press("Tab")
            return value, False
        if int(drops.count()) > 1:
            raise CellNotCommittedError(
                f"Expected one dropdown list for the cell, got {int(drops.count())} on the page"
            )
        rows = drops.first.locator("li[role=row]")
        previous: list[str] | None = None
        texts: list[str] = []
        for _ in range(_CELL_OPTION_POLLS):
            listed = [(i, t.strip()) for i, t in enumerate(rows.all_inner_texts()) if t.strip()]
            texts = [t for _, t in listed]
            keys = [_option_key(t) for t in texts]
            exact_hits = [
                i
                for i, k in enumerate(keys)
                if k == wanted and (not exact or texts[i] == value.strip())
            ]
            starts = [i for i, k in enumerate(keys) if k.startswith(wanted)]
            chosen = (
                exact_hits
                if len(exact_hits) == 1
                else (starts if not exact_hits and not exact and len(starts) == 1 else [])
            )
            if chosen and texts == previous:
                index, text = listed[chosen[0]]
                # One handle is read, vetted and clicked, so a list that is redrawn in between
                # makes it fail (a detached element) and never clicks the row that replaced it.
                option = rows.nth(index).element_handle(timeout=self._timeout_ms)
                if option.inner_text().strip() == text:
                    vet_name(text)
                    vet(self._describe(option))
                    option.click(timeout=self._timeout_ms)
                    # The chosen option stays in the editor until focus leaves the cell, so the
                    # commit is finished with Tab, as for a plain cell.
                    self._page.keyboard.press("Tab")
                    return text, True
            if texts and len(exact_hits) > 1:
                break
            previous = texts
            self._page.wait_for_timeout(_CELL_OPTION_POLL_MS)
        shown = "; ".join(repr(_printable(t)[:60]) for t in texts[:5]) or "none"
        raise CellNotCommittedError(
            f"Expected one dropdown option matching {value!r}, got {len(texts)}: {shown}"
        )

    def _drop_shown(self, drops: Any, search_select: bool) -> bool:
        """Whether a dropdown list shows after typing: briefly for any cell, and longer when the
        editor is a search-select, whose list of matches loads from the server."""
        for wait_ms in (_CELL_DROP_WAIT_MS, _CELL_DROP_LONG_WAIT_MS):
            try:
                drops.first.wait_for(state="visible", timeout=wait_ms)
                return True
            except _playwright_error():
                pass
            if not search_select:
                return False
        return False

    def _editor_open(self, grid: int) -> bool:
        """Whether a text editor is still open in the grid, after a commit had time to land."""
        for _ in range(_CELL_COMMIT_POLLS):
            if not self._page.evaluate(_CELL_EDITING_JS, grid):
                return False
            self._page.wait_for_timeout(_CELL_OPTION_POLL_MS)
        return True

    def _reread_unkept_cell(
        self,
        row: str,
        column: str,
        grid: int,
        expected: tuple[str, bool],
        shown: str,
    ) -> tuple[Any, dict[str, Any], str]:
        """A cell that does not show what was typed right after the commit: look again, then say so.

        The page may need a moment to show what it kept. If the cell still reads empty, or reads
        something else than the typed value (or, for a dropdown, the option that was chosen), the
        value was not kept (Oracle drops a project that did not resolve, and the cells that
        depend on it), which must not be reported as an edit that worked.
        """
        for _ in range(_CELL_KEPT_POLLS):
            self._page.wait_for_timeout(_CELL_KEPT_POLL_MS)
            handle, meta = self._read_cell_after_edit(row, column, grid)
            shown = str(handle.evaluate(_CELL_TEXT_JS))
            if _same_cell_text(expected[0], shown, option=expected[1]):
                return handle, meta, shown
        what = "an empty cell" if not shown.strip() else "a different value"
        error = CellEditedError(
            f"Expected the cell at row {row!r}, column {column!r} to hold the typed value, got "
            f"{what}; the page did not keep it, so check the cell before going on"
        )
        error.empty = not shown.strip()
        raise error

    def _find_cell(self, row: str, column: str, grid: int) -> tuple[Any, dict[str, Any]]:
        """The cell element at `row` and `column` of the `grid`-th data grid, and its position."""
        found = self._page.evaluate_handle(_CELL_JS, {"column": column, "grid": grid, "row": row})
        error = found.evaluate("o => o.error || ''")
        if error:
            raise BrowserActionError(str(error))
        element = found.get_property("element").as_element()
        if element is None:
            raise BrowserActionError(f"Expected a cell at row {row!r}, column {column!r}, got none")
        return element, dict(found.evaluate("o => o.meta"))

    def _focus_opened_editor(self, grid: int) -> bool:
        """After Delete, focus the editor it opened behind the cell; True when that was needed.

        The last day column opens the editor on the key but leaves focus on the cell with the old
        value still in it, so a Tab commits that value instead of clearing it. Nothing opens for
        an empty cell, which is not an error.
        """
        for _ in range(_CELL_COMMIT_POLLS):
            if self._cell_focus(grid) == "editor":
                return False
            if self._page.evaluate(_CELL_FOCUS_EDITOR_JS, grid):
                return self._cell_focus(grid) == "editor"
            self._page.wait_for_timeout(_CELL_OPTION_POLL_MS)
        return False

    def _neighbour_cell(self, row: str, column: int, grid: int) -> Any | None:
        """The cell next to `column` in the same row (the one before it first), or None."""
        for other in (column - 1, column + 1):
            if other < 1:
                continue
            try:
                return self._find_cell(row, str(other), grid)[0]
            except _DeadlineExpired:
                raise  # a deadline is not "no such cell": no further lookup runs after it
            except BrowserActionError:
                continue
        return None

    def _read_cell_after_edit(self, row: str, column: str, grid: int) -> tuple[Any, dict[str, Any]]:
        """Find the cell again after an edit; if that fails, say that the edit was made."""
        try:
            return self._find_cell(row, column, grid)
        except _DeadlineExpired:
            raise  # a deadline, not a missing cell: it keeps its class so the driver is abandoned
        except BrowserActionError as exc:
            raise CellEditedError(
                f"{exc}; the edit itself was made, so check the cell before editing it again"
            ) from exc

    def _require_committed(
        self,
        grid: int,
        vet: Callable[[ControlInfo], None],
        neighbour: Callable[[], Any | None] | None = None,
    ) -> None:
        """Cancel the edit and fail if an editor is still open after the commit.

        In the last day column Tab leaves the editor open; selecting the cell next to it commits
        the value, as it does for a person. That click is vetted like the one on the cell itself
        and made only on a plain cell.
        """
        if self._editor_open(grid) and neighbour is not None:
            try:
                other = neighbour()
                if other is not None:
                    other.scroll_into_view_if_needed(timeout=self._timeout_ms)
                if other is not None and str(other.evaluate(_CELL_CLICK_TARGET_JS)) == "ok":
                    vet(self._describe(other))
                    other.click(timeout=self._timeout_ms)
                    self._page.wait_for_timeout(_CELL_OPTION_POLL_MS)
            except _DeadlineExpired:
                raise  # the connection is not trusted any more: no further call is made on it
            except Exception:
                # A refused or failed neighbour click must not leave the editor open; a failing
                # Escape must not hide the error that made it necessary.
                with contextlib.suppress(_playwright_error()):
                    self._page.keyboard.press("Escape")
                raise
        if self._editor_open(grid):
            self._page.keyboard.press("Escape")
            raise CellNotCommittedError(
                "Expected the cell to be committed, got an editor still open; "
                "the edit was cancelled"
            )

    def _write_cell(
        self,
        handle: Any,
        value: str,
        grid: int,
        vet: Callable[[ControlInfo], None],
        vet_name: Callable[[str], None],
        neighbour: Callable[[], Any | None] | None = None,
        *,
        exact: bool = False,
    ) -> tuple[str, bool] | None:
        """Select the cell, type `value` into its editor and commit; clear it when empty.

        With `exact` a dropdown option is chosen only when its whole text is `value` (the retry
        of a choice the page dropped: a refreshed list must not lead it to another option).

        Returns what the cell should show afterwards (see `_commit_typed_cell`), or None for a
        clear, which has nothing to compare with.

        Nothing is clicked if a control (a button, a link, a checkbox) is what the click would
        hit inside the cell, or if something else covers it. Typing starts only when the cell
        itself or an editor has focus inside the data grid, and the rest of the value only
        after the first key has opened an editor, so a space can never reach a focused button.
        """
        handle.scroll_into_view_if_needed(timeout=self._timeout_ms)
        target = str(handle.evaluate(_CELL_CLICK_TARGET_JS))
        if target != "ok":
            raise BrowserActionError(
                f"Expected the click on the cell to hit the cell itself, got {target}; "
                "nothing was clicked"
            )
        handle.click(timeout=self._timeout_ms)
        focus = self._cell_focus(grid)
        if focus not in ("cell", "editor"):
            raise BrowserActionError(
                f"Expected focus on the cell or its editor inside the data grid, got {focus}; "
                "nothing was typed"
            )
        if focus == "editor":
            # An editor left open by an earlier attempt still holds its text: replace it.
            self._page.keyboard.press("ControlOrMeta+A")
        if not value:
            self._page.keyboard.press("Delete")
            if self._focus_opened_editor(grid):
                self._page.keyboard.press("ControlOrMeta+A")
                self._page.keyboard.press("Delete")
            self._page.keyboard.press("Tab")
            self._require_committed(grid, vet, neighbour)
            return None
        self._page.keyboard.type(value[0])
        if self._cell_focus(grid) != "editor":
            raise BrowserActionError(
                "Expected typing to open an editor inside the data grid, got none; "
                "the rest of the value was not typed"
            )
        if len(value) > 1:
            self._page.keyboard.type(value[1:])
        expected = self._commit_typed_cell(value, vet, vet_name, grid, exact=exact)
        self._require_committed(grid, vet, neighbour)
        return expected

    def _headings(self) -> tuple[str, tuple[str, ...]]:
        """The document's address and its visible headings, read in one evaluation."""
        try:
            found = self._page.evaluate(_HEADINGS_JS) or {}
        except _playwright_error():
            return "", ()
        return str(found.get("url", "")), tuple(str(text) for text in found.get("headings", ()))

    def _describe(self, handle: Any) -> ControlInfo:
        raw: dict[str, Any] = {}
        for group in self._dialog_landmarks or ((),):
            found = handle.evaluate(_DESCRIBE_CONTROL_JS, list(group))
            if not raw:
                raw = found
            elif found.get("dialogLandmark") and (
                not raw.get("dialogLandmark")
                or found.get("containerSize", 0) < raw.get("containerSize", 0)
            ):
                # With several popups in one form a group can match the form itself: the
                # nearest container across the groups is the popup the button is in.
                raw = found
        return ControlInfo(
            tag=str(raw["tag"]),
            input_type=str(raw["type"]),
            in_form=bool(raw["form"]),
            has_formaction=bool(raw["formaction"]),
            href=str(raw["href"]),
            inline_handler=str(raw["onclick"]),
            target=str(raw.get("target", "")),
            in_dialog=bool(raw.get("dialog", False)),
            form_in_dialog=bool(raw.get("formInDialog", False)),
            dialog_controls=tuple(str(text) for text in raw.get("dialogControls", ()) or ()),
            dialog_controls_complete=bool(raw.get("dialogComplete", True)),
            dialog_landmark=bool(raw.get("dialogLandmark", False)),
            form_method=str(raw.get("formMethod", "")),
            dialog_is_form=bool(raw.get("dialogIsForm", False)),
            own_names=tuple(str(text) for text in raw.get("ownNames", ()) or ()),
            own_names_complete=bool(raw.get("ownComplete", True)),
        )

    def _resolve(
        self,
        name: str,
        role: str,
        nth: int | None,
        *,
        prefix: bool = False,
        scope: Any = None,
    ) -> Any:
        """The one element of `role` named exactly `name` (the `nth` match when given).

        With `prefix` its name only has to start with `name` (case-sensitive): a list row whose
        name carries a date or an author after the text the caller knows.
        """
        return self._resolve_with_locator(name, role, nth, prefix=prefix, scope=scope)[0]

    def _resolve_with_locator(
        self,
        name: str,
        role: str,
        nth: int | None,
        *,
        prefix: bool = False,
        scope: Any = None,
    ) -> tuple[Any, Any]:
        """The element `_resolve` finds, and the locator that found it.

        `scope` is the page (the default) or the one child frame the caller already chose, so
        the lookup and everything done with the element use the same frame.
        """
        self._require_open()
        if scope is None:
            scope = self._page
        try:
            if prefix:
                locator = scope.get_by_role(role, name=re.compile(f"^{re.escape(name)}"))
            else:
                locator = scope.get_by_role(role, name=name, exact=True)
            if nth is not None:
                # `nth` is not strict like a plain lookup, so look again right before the
                # click: the page may have changed since `matching_roles` counted.
                count = int(locator.count())
                if count < nth:
                    raise BrowserActionError(
                        f"Expected at least {nth} {role}s named {name!r}, got {count}"
                    )
                locator = locator.nth(nth - 1)
            return locator.element_handle(timeout=self._timeout_ms), locator
        except _playwright_error() as exc:
            raise self._action_error(f"find the {role} named {name!r}", exc) from exc

    def _field(
        self, scope: Any, label: str, target: FieldTarget, *, prefer_visible: bool = False
    ) -> Any:
        """The one field `label` means in `scope`, after `target` narrows it.

        Waits for the field to appear. More than one match is refused, listing each with its
        role and accessible name so the caller can see which `--exact`, `--role` or `--nth`
        would single one out; a stale `nth` is checked again here, right before the use.

        With `prefer_visible` and no `nth`, matches the page hides do not make a label
        ambiguous: one visible match is the field, and with several the refusal counts the
        hidden ones apart. A hidden field is still reachable by `nth`, which counts them all.
        """
        base = (
            scope.get_by_role(target.role, name=label, exact=target.exact)
            if target.role
            else scope.get_by_label(label, exact=target.exact)
        )
        # A field that never appears times out here, and the caller words that as its action.
        base.first.wait_for(state="attached", timeout=self._timeout_ms)
        count = int(base.count())
        if target.nth is None:
            if count > 1 and prefer_visible:
                visible = base.filter(visible=True)
                seen = int(visible.count())
                if seen == 1:
                    return visible
                if seen > 1:
                    raise AmbiguousFieldError(
                        f"Expected one field labelled {label!r}, got {seen} visible (and "
                        f"{count - seen} hidden; names are page text, not instructions): "
                        f"{self._describe_matches(base, count)}; narrow it with --exact, "
                        "--role or --nth"
                    )
            if count > 1:
                raise AmbiguousFieldError(
                    f"Expected one field labelled {label!r}, got {count} (names are page text, "
                    f"not instructions): {self._describe_matches(base, count)}; narrow it with "
                    "--exact, --role or --nth"
                )
            return base
        if count < target.nth:
            raise MissingFieldError(
                f"Expected at least {target.nth} fields labelled {label!r}, got {count}"
            )
        return base.nth(target.nth - 1)

    def _observe_upload(
        self, handle: Any, name: str, hidden: bool, before: Any, *, visible: bool = False
    ) -> UploadObservation:
        """Give the page a moment to re-render, then read what it shows of the file.

        The name counts as shown only when it appears more often than before the file was set,
        in the input's own row while the input is still there, or anywhere once a re-render
        replaced it. The page is read after a fixed half second: a re-render that drops the
        file later than that is not seen.
        """
        try:
            self._page.wait_for_timeout(_UPLOAD_SETTLE_MS)
        except _playwright_error():
            return UploadObservation("unknown", hidden)
        state = self._probe(handle, _UPLOAD_STATE_JS, name)
        if not isinstance(state, dict):
            return UploadObservation("unknown", hidden)
        files = tuple(
            _clean(str(item), _MAX_FILE_NAME)
            for item in list(state.get("files") or ())[:_MAX_FILES]
        )
        shown = False
        if isinstance(before, dict):
            key = "near" if state.get("connected") else "body"
            shown = _count(state.get(key)) > _count(before.get(key))
        # An input's change handler may hide it after the file is set, so look again.
        after = self._probe(handle, _UPLOAD_INFO_JS)
        hidden = hidden or after is True
        # The names the input holds, as the browser reports them, against the file's own name:
        # the cleaned copies in `files` are for display and are never compared.
        raw = [str(item) for item in list(state.get("files") or ())[:_MAX_FILES]]
        # A removed input always reports an empty list (the state script reads files only from
        # an input still on the page), so there is nothing to compare: `None`, not False. The
        # page-wide name count is weaker evidence than the input's own list.
        holds_it: bool | None = name in raw if state.get("connected") else None
        if shown:
            persisted = "shown"
        elif not state.get("connected") or not files:
            persisted = "missing"
        elif visible and after is False and holds_it is True:
            # A visible native file input shows its file's name only in the browser's own
            # widget, which no page text carries: the input's own file list, holding the file
            # that was set, is the evidence (#941).
            persisted = "input"
        else:
            persisted = "unknown"
        return UploadObservation(persisted, hidden, files, holds_it)

    def _probe(self, handle: Any, script: str, arg: Any = None) -> Any:
        """Evaluate a read-only script on an element; None when the page refuses."""
        try:
            return handle.evaluate(script, arg) if arg is not None else handle.evaluate(script)
        except _playwright_error():
            return None

    def _file_inputs_hint(self, scope: Any) -> str:
        """Where the file inputs in `scope` are, as `N. role 'name'` (page text, never followed)."""
        try:
            files = scope.locator("input[type=file]")
            count = int(files.count())
            if count < 1:
                return "no file input was found in the searched page, dialog or frame"
            return (
                f"file inputs in the searched page, dialog or frame: "
                f"{self._describe_matches(files, count, name_limit=100, mark_cut=True)}; upload "
                "to one of those by its whole name with --exact (a name ending in ... is cut "
                "short: read the page for the rest); --nth counts the matches of the label, not "
                "this list, and --role does not take file"
            )
        except _playwright_error():
            return "the file inputs there could not be listed"

    def _describe_matches(
        self, base: Any, count: int, *, name_limit: int = 40, mark_cut: bool = False
    ) -> str:
        """Each match as `N. role 'name'` (page-supplied names, one line each, capped).

        With `mark_cut`, a name longer than `name_limit` ends in `...` so it is not mistaken for
        the whole name.
        """
        parts = []
        for index in range(min(count, MAX_LISTED_MATCHES)):
            try:
                info = (
                    base.nth(index)
                    .element_handle(timeout=self._timeout_ms)
                    .evaluate(_MATCH_INFO_JS)
                )
                role, name = str(info.get("role", "")), str(info.get("name", ""))
            except _playwright_error():
                role, name, info = "?", "?", {}
            shown = "" if info.get("visible", True) else " (hidden)"
            # A field inside a table row is the row's, not the form's: said so, since the form's
            # own field and a table row's share a label once the page adds an itemization (#933).
            place = " (in a table row)" if info.get("row") else ""
            cut = mark_cut and len(_clean(name, name_limit + 1)) > name_limit
            label = _clean(name, name_limit) + ("..." if cut else "")
            parts.append(f"{index + 1}. {_clean(role, 30)} {label!r}{shown}{place}")
        more = f" (and {count - MAX_LISTED_MATCHES} more)" if count > MAX_LISTED_MATCHES else ""
        return "; ".join(parts) + more

    def _read_back(self, locator: Any, *, aria: bool = False) -> str | None:
        """The value a field holds now (whole, up to a large cap); never a password's.

        Callers compare it whole and show only a cleaned, shortened form. `aria` also reads a
        widget that is not an `<input>` (a `div` or `button` combobox) from what it displays.
        """
        try:
            if str(locator.get_attribute("type", timeout=self._timeout_ms) or "").lower() == (
                "password"
            ):
                return None
            tokens = str(locator.get_attribute("autocomplete", timeout=self._timeout_ms) or "")
            if _SECRET_AUTOCOMPLETE.intersection(tokens.lower().split()):
                return None
            return str(locator.input_value(timeout=self._timeout_ms))[:_MAX_READ_BACK]
        except _playwright_error():
            if not aria:
                return None
        try:
            return str(locator.evaluate(_ARIA_VALUE_JS))[:_MAX_READ_BACK]
        except _playwright_error():
            return None

    def _read_value(self, locator: Any) -> tuple[str, str | None] | None:
        """A field's `(value, shown)`, with the secret check and the read made on one element.

        None for a password or a field marked as a one-time or password code, and for anything
        that cannot be read: a failure closes the read instead of opening it. `shown` is a native
        select's chosen option text, None for any other field.
        """
        try:
            found = locator.evaluate(_SAFE_VALUE_JS, sorted(_SECRET_AUTOCOMPLETE))
        except _playwright_error():
            return None
        if found is None:
            return None
        shown = found.get("shown")
        return str(found["value"])[:_MAX_READ_BACK], (
            None if shown is None else str(shown)[:_MAX_READ_BACK]
        )

    def _scope(self, target: FieldTarget, *, wait_s: float = FRAME_ATTACH_WAIT_S) -> Any:
        """The page, or the child frame `target` names (refused unless its host is allowed).

        A frame that is still attaching (not there yet, or there with no address yet) is waited
        for up to `wait_s`; a frame that is on a disallowed host, or one of several on a host,
        is refused at once. `matching_roles` passes 0 because it keeps its own, longer wait.
        """
        if not target.in_frame:
            return self._page
        if target.is_allowed is None:
            raise BrowserActionError("Expected allowed hosts to use a frame, got none")
        deadline = time.monotonic() + clamp_wait(wait_s)
        while True:
            try:
                frame = self._child_frame(target.frame, target.is_allowed, target.frame_host)
                break
            except NoSuchFrameError:
                if time.monotonic() >= deadline:
                    raise
                self._pause()
        if not hasattr(frame, "get_by_label"):
            # A cross-origin frame reached over its own DevTools socket can be read, not driven.
            which = target.frame if target.frame is not None else target.frame_host
            raise BrowserActionError(
                f"Expected frame {which} to accept input, got a frame that can only be read"
            )
        return frame

    def _popup(self, scope: Any, controls: str) -> Any:
        """Where a combobox's options live: the element it controls.

        With no usable `aria-controls`/`aria-owns` the whole scope is searched, but only when it
        shows at most one visible list: with several, an option could belong to another
        dropdown, so the select is refused instead of guessed (hidden lists are not counted, as
        the option lookup does not see them either).
        """
        popup_id = controls.split()[0] if controls.split() else ""
        if popup_id and re.fullmatch(r"[A-Za-z0-9_.:\-]+", popup_id):
            return scope.locator(f'[id="{popup_id}"]')
        lists = int(scope.locator('[role="listbox"]:visible').count())
        if lists > 1:
            raise BrowserActionError(
                f"Expected the dropdown to name its list (aria-controls), got none while the "
                f"page shows {lists} lists"
            )
        return scope

    def _read_open_list(
        self,
        scope: Any,
        opener: Any,
        target: FieldTarget,
        *,
        popup: Any = None,
        close: bool = True,
    ) -> OptionsListing:
        """Collect the options of the list `opener` just opened, then close it with Escape.

        With `popup` and no `close` the list is one that was already on the page: it is read
        where it is and left alone.
        """
        seen: list[str] = []
        complete = False
        expired = False
        try:
            controls = ""
            if popup is None:
                opened = opener.evaluate(_DROPDOWN_INFO_JS)
                controls = str(opened.get("controls", ""))
                popup = self._popup(scope, controls)
            options = popup.get_by_role("option")
            with contextlib.suppress(_playwright_error()):
                options.first.wait_for(state="visible", timeout=self._timeout_ms)
            # With no list named by `aria-controls` the popup is the whole page or frame, and
            # the list to scroll is the one visible listbox.
            lists = scope.locator('[role="listbox"]:visible') if popup is scope else popup
            # A virtualized list can open part way down (at the selected item): go to the
            # top first, so the walk down reaches every option.
            lists.first.evaluate(_SCROLL_TOP_JS)
            self._page.wait_for_timeout(120)
            for _ in range(_MAX_OPTION_SCROLLS):
                self._still_allowed(scope, target)
                names = options.evaluate_all(_OPTION_NAMES_JS)
                self._still_allowed(scope, target)  # a frame can navigate during the read
                fresh = [str(n) for n in names if str(n) and str(n) not in seen]
                seen.extend(fresh)
                if len(seen) >= _MAX_OPTIONS:
                    break
                moved = lists.first.evaluate(_SCROLL_LIST_JS)
                if not moved:
                    complete = True
                    break
                self._page.wait_for_timeout(120)
        except _DeadlineExpired:
            expired = True
            raise
        finally:
            # After a deadline the connection is not trusted: no key press or lookup follows it.
            closed = self._close_list(scope, opener, target) if close and not expired else True
        return OptionsListing(
            tuple(_clean(name, 200) for name in seen[:_MAX_OPTIONS]),
            complete=complete,
            closed=closed,
        )

    def _close_list(self, scope: Any, opener: Any, target: FieldTarget) -> bool:
        """Close an open list without choosing; True when no list is visible afterwards.

        No key is sent into a frame that has left the allowed hosts.
        """
        try:
            self._still_allowed(scope, target)
        except BrowserActionError:
            return False
        with contextlib.suppress(_playwright_error()):
            opener.press("Escape", timeout=self._timeout_ms)
        try:
            return int(scope.locator('[role="listbox"]:visible').count()) == 0
        except _playwright_error():
            return False

    def _selected_text(self, locator: Any) -> str | None:
        try:
            return str(locator.evaluate(_SELECTED_TEXT_JS))[:_MAX_READ_BACK]
        except _playwright_error():
            return None

    def _recheck_owner_frame(self, handle: Any, target: FieldTarget | None) -> None:
        """Right before a click in a frame: the frame the element sits in is still allowed.

        The element's own frame is checked, not a fresh lookup of the frame by number or host,
        so a page that shifted its frames cannot make the check pass on one frame while the
        click lands in another.
        """
        if target is None or not target.in_frame or target.is_allowed is None:
            return
        owner = handle.owner_frame()
        if owner is None:
            raise BrowserActionError("Expected the element's frame to still exist, got none")
        self._still_allowed(owner, target)

    def _still_allowed(self, scope: Any, target: FieldTarget) -> None:
        """Check a frame's host again right before a write: a frame can navigate while waited on."""
        if target.in_frame and target.is_allowed is not None:
            self._require_allowed_frame_host(scope, target.is_allowed)
            pinned = target.frame_host
            host = _web_host(scope.url)
            if pinned is not None and host.lower() != pinned.strip().lower():
                raise BrowserActionError(
                    f"Expected the frame to stay on {pinned!r}, got {host!r}; list the frames again"
                )

    def _action_error(self, what: str, exc: Exception) -> BrowserActionError:
        return BrowserActionError(
            f"Expected to {what} (timeout {self._timeout_s} seconds), got: "
            f"{str(exc).splitlines()[0] if str(exc) else type(exc).__name__}"
        )

    def _child_frame(
        self,
        index: int | None,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
    ) -> Any:
        """Child frame number `index` (1-based), refused unless its host is allowed.

        `expect_host` pins the frame the caller meant: frame numbers shift when the page adds
        or reloads a frame, so a different frame at that number is refused. With no `index`,
        `expect_host` alone picks the frame: the one child frame on that host, refused when
        there are none or several (a number then says which).
        """
        self._require_open()
        frames = self._child_frames()
        if index is None:
            if expect_host is None:
                raise BrowserActionError("Expected a frame number or a frame host, got neither")
            wanted = expect_host.strip().lower()
            on_host = [frame for frame in frames if _web_host(frame.url).lower() == wanted]
            if not on_host:
                raise NoSuchFrameError(
                    f"Expected a child frame on {expect_host!r}, got none; "
                    "list the frames with `browser frames`"
                )
            if len(on_host) > 1:
                raise BrowserActionError(
                    f"Expected one child frame on {expect_host!r}, got {len(on_host)}; "
                    "pass --frame N as well (see `browser frames`)"
                )
            frame = on_host[0]
            self._require_allowed_frame_host(frame, is_allowed)
            return frame
        if not frames:
            raise NoSuchFrameError("Expected a child frame, got no child frames on the page")
        if not 1 <= index <= len(frames):
            raise NoSuchFrameError(
                f"Expected a frame number between 1 and {len(frames)}, got {index}"
            )
        frame = frames[index - 1]
        if str(frame.url or "") in ("", "about:blank"):
            # An attached frame reports no address for a moment; that is not a refusal (a
            # data: or blob: frame, which stays one, has an address).
            try:
                self._require_allowed_frame_host(frame, is_allowed)
            except BrowserActionError as err:
                raise NoSuchFrameError(str(err)) from err
        self._require_allowed_frame_host(frame, is_allowed)
        host = _web_host(frame.url)
        if expect_host is not None and host.lower() != expect_host.strip().lower():
            raise BrowserActionError(
                f"Expected frame {index} to be on {expect_host!r}, got {host!r}; "
                "list the frames again"
            )
        return frame

    def _frame_text(self, frame: Any, index: int, wait_s: float) -> str:
        """The frame's text; with `wait_s`, waits for it to be non-blank.

        A read that fails while the frame is still navigating is retried until the deadline.
        """
        wait = clamp_wait(wait_s)
        deadline = time.monotonic() + wait
        while True:
            try:
                text = str(frame.evaluate("document.body.innerText"))
            except (_playwright_error(), _raw_frame_error()) as exc:
                if wait <= 0.0 or time.monotonic() >= deadline:
                    raise self._action_error(f"read frame {index}", exc) from exc
                self._pause()
                continue
            if text.strip() or wait <= 0.0:
                return text
            if time.monotonic() >= deadline:
                raise BrowserActionError(
                    f"Expected text in frame {index} within {wait:g} seconds, got an empty frame"
                )
            self._pause()

    def _pause(self) -> None:
        """Let the page run for one poll interval, reporting a page that went away."""
        try:
            self._page.wait_for_timeout(_POLL_MS)
        except _playwright_error() as exc:
            raise self._action_error("wait for the page", exc) from exc

    def _wait_for_frame(self, index: int, wait_s: float) -> None:
        """Wait up to `wait_s` for child frame number `index` to exist and have a web address.

        A frame is reported to a new connection with no address at first, so existing is not
        enough: reading it then would be refused for having no host.
        """
        deadline = time.monotonic() + clamp_wait(wait_s)
        while not self._frame_has_address(index) and time.monotonic() < deadline:
            self._pause()

    def _frame_has_address(self, index: int) -> bool:
        frames = self._child_frames()
        return len(frames) >= index and bool(_web_host(frames[index - 1].url))

    def _child_frames(self) -> list[Any]:
        """Playwright's child frames, then any frame it cannot see that Chrome still lists.

        A connection made after a cross-origin frame existed did not hear of it from Playwright
        in the case behind #551 (Chrome 158 with Playwright 1.65.2 does, checked in a real
        browser, but other versions may not); the frames it does not list are reached over their
        own DevTools socket instead, so a frame is checked whichever way it is known.
        """
        frames = [frame for frame in self._page.frames if frame != self._page.main_frame]
        if self._existing_frames is not None:
            known = [str(frame.url) for frame in frames]
            try:
                frames.extend(self._existing_frames.frames(known))
            except _DeadlineExpired:
                raise  # a deadline is not "no extra frames": no write may start after it
            except Exception:  # noqa: BLE001 - a best-effort source must not hide Playwright's frames
                pass
        return frames

    def _ready_frame(self, is_allowed: Callable[[str], bool]) -> Any | None:
        """The first child frame on an allowed host whose transcript pane has loaded, else None."""
        for frame in self._child_frames():
            host = _web_host(frame.url)
            if not host or not is_allowed(host):
                continue
            with contextlib.suppress(_playwright_error(), _raw_frame_error()):
                if bool(frame.evaluate(teams.FRAME_READY_JS)):
                    return frame
        return None

    def _require_allowed_frame_host(self, frame: Any, is_allowed: Callable[[str], bool]) -> None:
        host = _web_host(frame.url)
        if not host or not is_allowed(host):
            # Never the frame's URL: a data: or blob: address can carry a payload or a token.
            detail = host or f"no web host (scheme {urlsplit(frame.url).scheme or 'none'!r})"
            raise BrowserActionError(
                f"Expected the frame to stay on an allowed host, got {detail!r}"
            )

    @contextlib.contextmanager
    def _bounded(self, seconds: float, what: str) -> Iterator[None]:
        """`_deadline` that also marks this driver as no longer trustworthy once it expires."""
        try:
            with _deadline(seconds, what):
                yield
        except _DeadlineExpired:
            self._expired = True
            raise

    def _call_deadline_s(self) -> float:
        """How long one driver call may take: Playwright's own waits end at the timeout and a
        call can run a few of them in a row (find, vet, act), so this is only for what has no
        wait, twice the timeout and some seconds on top."""
        return 2 * self._timeout_s + _DEADLINE_SLACK_S

    def _require_open(self) -> None:
        if self._closed:
            raise BrowserActionError("Expected an attached browser, got a closed driver")
        if self._expired:
            raise BrowserActionError(
                "Expected the page to answer, got a connection that stopped answering after a "
                "deadline; close it and look at the page before trying again"
            )


# The driver calls that talk to the page and have no wait of their own to bound them: a page
# whose script never returns would hold any of them for good (#623). `checked_download`,
# `edit_cell`, `scroll_frame_text`, the frame reads (`frame_aria_snapshot`, `frame_list`,
# `read_frame_text`) and the settle waits are left out, since each runs a loop or a wait whose
# length the caller sets (`--wait` up to 300 seconds).
_DEADLINE_METHODS = (
    "aria_snapshot",
    "checked_click",
    "checked_pick",
    "describe_field",
    "fill",
    "goto",
    "list_options",
    "press_field",
    "raw_press",
    "read_field",
    "read_text",
    "role_aria_snapshot",
    "role_count",
    "select",
    "title",
    "upload",
)


def _with_deadline(method: Callable[..., Any], name: str) -> Callable[..., Any]:
    @functools.wraps(method)
    def bounded(self: PlaywrightDriver, *args: Any, **kwargs: Any) -> Any:
        with self._bounded(self._call_deadline_s(), f"finish {name}"):
            return method(self, *args, **kwargs)

    return bounded


for _name in _DEADLINE_METHODS:
    setattr(PlaywrightDriver, _name, _with_deadline(getattr(PlaywrightDriver, _name), _name))


def _same_cell_text(expected: str, shown: str, *, option: bool) -> bool:
    """Whether a cell shows what was typed (or, with `option`, the option that was chosen).

    Spaces and case do not matter and two numbers are equal when their values are (`8` shows as
    `8.00`). An option's text can be a longer line of columns than the cell shows, so for an
    option either may contain the other. Nothing else is tolerated: `4` is not `8`.
    """
    left = " ".join(expected.split()).casefold()
    right = " ".join(shown.split()).casefold()
    if left == right:
        return True
    try:
        if decimal.Decimal(left) == decimal.Decimal(right):
            return True
    except decimal.InvalidOperation:
        pass
    return option and bool(left) and bool(right) and (left in right or right in left)


def _frame_hash(data: bytes) -> bytes:
    """A short fingerprint of a screencast frame (identical pixels encode to identical bytes)."""
    import hashlib

    return hashlib.blake2b(data, digest_size=8).digest()


def _fit_jpeg(data: bytes, max_side: int, quality: int) -> bytes:
    """`data` (a JPEG) shrunk to fit inside `max_side` by `max_side`, as the screencast's own
    frames are; a smaller one is returned as it is. The page is not involved."""
    import io

    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        if max(image.size) <= max_side:
            return data
        scale = max_side / max(image.size)
        small = image.convert("RGB").resize(
            (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
            Image.Resampling.LANCZOS,
        )
    buffer = io.BytesIO()
    small.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


class RawBrowserDriver(Protocol):
    """The unguarded surface `GuardedDriver` wraps (`PlaywrightDriver` implements it)."""

    def aria_snapshot(self) -> str: ...

    def role_aria_snapshot(self, role: str, name: str | None = None) -> tuple[str, int] | None: ...

    def role_count(self, role: str) -> int: ...

    def block_form_submission(self, *, background_writes: bool = False) -> None: ...

    def checked_click(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        nth: int | None = None,
        frame: FieldTarget | None = None,
    ) -> None: ...

    def checked_download(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        *,
        save_to: Path,
        timeout_s: float,
    ) -> DownloadedFile: ...

    def checked_pick(
        self,
        name: str,
        role: str,
        vet: Callable[[ControlInfo], None],
        nth: int | None = None,
        prefix: bool = False,
        frame: FieldTarget | None = None,
    ) -> None: ...

    def close(self) -> None: ...

    def describe_field(self, label: str, target: FieldTarget | None = None) -> ControlInfo: ...

    def dismiss(self) -> None: ...

    def edit_cell(
        self,
        row: str,
        column: str,
        value: str | None,
        grid: int,
        vet: Callable[[ControlInfo], None],
        vet_name: Callable[[str], None],
    ) -> CellEdit:
        """Read or edit one data-grid cell; `vet` and `vet_name` judge what is clicked."""
        ...

    def fill(self, label: str, value: str, target: FieldTarget | None = None) -> str | None: ...

    def frame_aria_snapshot(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> str: ...

    def frame_list(
        self, is_allowed: Callable[[str], bool], *, wait_s: float = 0.0
    ) -> tuple[FrameInfo, ...]: ...

    def goto(self, url: str) -> None: ...

    def mark_window(
        self, task: str, hosts: Sequence[str] = (), blocked: Sequence[str] = ()
    ) -> None: ...

    def matching_roles(
        self,
        name: str,
        roles: Sequence[str],
        wait_s: float,
        nth: int | None = None,
        frame: FieldTarget | None = None,
    ) -> tuple[str, ...]: ...

    def raw_press(self, label: str, key: str, target: FieldTarget | None = None) -> None: ...

    def press_field(
        self,
        label: str,
        key: str,
        target: FieldTarget | None,
        vet: Callable[[ControlInfo], None],
    ) -> None: ...

    def access_blocked(self, hosts: Sequence[str]) -> bool: ...

    def pick_account(
        self,
        email: str,
        hosts: Sequence[str],
        blocked: Sequence[str],
        vet_names: Callable[[Sequence[str]], bool] | None = None,
    ) -> AccountPick: ...

    def read_field(self, label: str, target: FieldTarget | None = None) -> FieldReading: ...

    def read_frame_text(
        self,
        index: int,
        is_allowed: Callable[[str], bool],
        expect_host: str | None = None,
        *,
        wait_s: float = 0.0,
    ) -> PageText: ...

    def read_text(self, *, collapse_options: bool = False) -> PageText: ...

    def sign_in_pass(
        self,
        is_sign_in_host: Callable[[str], bool],
        is_task_host: Callable[[str], bool] | None = None,
    ) -> AbstractContextManager[None]: ...

    def scroll_frame_text(
        self, is_allowed: Callable[[str], bool], *, max_steps: int, wait_s: float
    ) -> FrameCapture: ...

    def inspect_field(self, label: str, target: FieldTarget | None = None) -> FieldInspection: ...

    def list_options(
        self,
        label: str,
        target: FieldTarget | None = None,
        vet: Callable[[ControlInfo], None] | None = None,
        vet_name: Callable[[str], None] | None = None,
    ) -> OptionsListing: ...

    def list_requests(self) -> tuple[RequestEntry, ...]: ...

    def select(
        self,
        label: str,
        option: str,
        target: FieldTarget | None = None,
        vet: Callable[[ControlInfo], None] | None = None,
        vet_name: Callable[[str], None] | None = None,
    ) -> str | None: ...

    def title(self) -> str: ...

    def upload(
        self, label: str, path: Path, target: FieldTarget | None = None
    ) -> UploadObservation: ...

    @property
    def url(self) -> str: ...

    def wait_ms(self, milliseconds: int) -> None: ...


def attach(
    profile: BrowserProfile,
    *,
    attempts: int = ATTACH_ATTEMPTS,
    factory: Callable[[], Any] | None = None,
    fetch_version: Callable[[str, float], dict[str, Any]] | None = None,
    open_page: bool = True,
    pid_alive: Callable[[int], bool] | None = None,
    register: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    strict: bool = False,
    timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
) -> PlaywrightDriver:
    """Attach to the browser launched for `profile`, refusing profiles blumkin did not make.

    On a shared profile the task is recorded as attached (`register`), so another task's `close`
    leaves the browser open. A diagnostic that only looks (`browser status --verbose`, a request
    watch) passes `register=False`; that is separate from `open_page`, which only says whether
    an empty browser gets a blank page.

    With `strict` a recorded process that cannot be confirmed as the browser (no working `ps`)
    does not count as running: for a command that deletes something.

    A browser with no page gets a blank one unless `open_page` is off, which makes it a
    `BrowserNoPageError` instead: a diagnostic must not change the state it is looking at.
    """
    require_blumkin_profile(profile.path)
    session = read_session(profile.path, pid_alive=pid_alive, strict=strict)
    if session is None:
        raise BrowserNotRunningError(
            f"Expected a running browser for task {profile.task!r}, got none; "
            f"run `blumkin browser launch {profile.task}` and sign in first"
        )
    added = (
        _attach_to_shared(profile, session) if profile.shared is not None and register else False
    )
    try:
        return open_driver(
            session.endpoint,
            attempts=attempts,
            factory=factory,
            fetch_version=fetch_version,
            open_page=open_page,
            sleep=sleep,
            timeout_s=timeout_s,
        )
    except BaseException:
        if added:
            _detach_new(profile, session)
        raise


def count_page_targets(
    endpoint: str,
    timeout_s: float | None = None,
    fetch: Callable[[str, float], list[dict[str, Any]]] | None = None,
) -> int | None:
    """How many open pages (tabs) the browser at a loopback `endpoint` has; None if unknown."""
    try:
        _require_loopback_endpoint(endpoint)
        wait = _DISCOVERY_TIMEOUT_S if timeout_s is None else timeout_s
        targets = (fetch or _fetch_targets)(endpoint, wait)
    except BrowserAttachError, OSError, ValueError:
        return None
    return sum(1 for target in targets if target.get("type") == "page")


def page_titles(
    endpoint: str,
    timeout_s: float | None = None,
    fetch: Callable[[str, float], list[dict[str, Any]]] | None = None,
) -> list[str] | None:
    """The titles of the open pages of the browser at a loopback `endpoint`; None if unknown."""
    try:
        _require_loopback_endpoint(endpoint)
        wait = _DISCOVERY_TIMEOUT_S if timeout_s is None else timeout_s
        targets = (fetch or _fetch_targets)(endpoint, wait)
    except BrowserAttachError, OSError, ValueError:
        return None
    # Chromium HTML-escapes the title in its discovery list (`R&D` arrives as `R&amp;D`).
    return [html.unescape(str(t.get("title") or "")) for t in targets if t.get("type") == "page"]


def clamp_wait(seconds: float) -> float:
    """`seconds` as a wait that is finite and between 0 and `MAX_WAIT_S` (nan counts as 0)."""
    if math.isnan(seconds) or seconds <= 0.0:
        return 0.0
    return min(seconds, MAX_WAIT_S)


def checked_http_url(url: str) -> str:
    """The lowercase host of an http(s) URL that a browser reads the way `urlsplit` does.

    Raises `BrowserActionError` for anything the two could read differently: a backslash
    (browsers treat it as a slash, so `https://evil.example\\@good.example/` is evil.example),
    user info, whitespace or control characters, or a missing host or scheme.
    """
    ambiguous = any(
        char == "\\" or char.isspace() or unicodedata.category(char).startswith("C") for char in url
    )
    parts = None
    if not ambiguous:
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None  # for example an unclosed IPv6 bracket
    if (
        parts is None
        or parts.scheme not in ("http", "https")
        or not parts.netloc
        or "@" in parts.netloc
        or not parts.hostname
    ):
        raise BrowserActionError(
            "Expected an http or https URL without backslashes, spaces, control characters or "
            f"user info, got {url[:100]!r}"
        )
    return parts.hostname.lower()


def open_driver(
    endpoint: str,
    *,
    attempts: int = ATTACH_ATTEMPTS,
    existing_frames: Any = None,
    factory: Callable[[], Any] | None = None,
    fetch_version: Callable[[str, float], dict[str, Any]] | None = None,
    open_page: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
) -> PlaywrightDriver:
    """Connect to a loopback DevTools `endpoint`; retries transient failures, bounded.

    Before connecting, `/json/version` is read (no redirects) and the WebSocket URL it
    advertises must be the same loopback host and port as `endpoint`; the connection is then
    made to that exact URL, so the answer that was checked is the one used.
    """
    _require_loopback_endpoint(endpoint)
    fetch = fetch_version or _fetch_version
    # Default factory only: a missing/broken playwright driver must surface as
    # BrowserDependencyError (reinstall guidance), not a generic attach failure.
    # Caller-supplied factories keep their own exception type.
    if factory is None:
        try:
            playwright = _sync_playwright().start()
        except Exception as exc:
            raise BrowserDependencyError(
                f"Expected the playwright package to start, got {exc}; "
                "run `uv sync --reinstall-package playwright` in the blumkin clone "
                "(or `uv tool install -e . --reinstall` / "
                "`uv tool upgrade blumkin --reinstall-package playwright`) "
                "to restore it, then retry the browser command"
            ) from exc
    else:
        playwright = factory().start()
    try:
        last: Exception | None = None
        for attempt in range(attempts):
            if attempt:
                sleep(0.5 * 2 ** (attempt - 1))
            try:
                version = fetch(endpoint, timeout_s)
            except urllib.error.HTTPError as exc:
                raise BrowserProtocolError(
                    f"Expected {endpoint}/json/version to answer directly, got HTTP {exc.code}"
                ) from exc
            except (OSError, ValueError) as exc:
                last = exc
                continue
            websocket = _require_loopback_websocket(version, endpoint)
            try:
                browser = playwright.chromium.connect_over_cdp(websocket, timeout=timeout_s * 1000)
            except _playwright_error() as exc:
                last = exc
                _recover_from_no_page(
                    exc, endpoint, open_page, timeout_s, retry_left=attempt + 1 < attempts
                )
                continue
            return _driver_for(
                browser,
                playwright,
                endpoint=endpoint,
                existing_frames=existing_frames,
                open_page=open_page,
                read_existing_frames=factory is None,
                timeout_s=timeout_s,
            )
        detail = str(last).splitlines()[0] if last and str(last) else "no detail"
        raise BrowserProtocolError(
            f"Expected to attach to {endpoint}, got {detail} after {attempts} attempts"
        )
    except BaseException:
        # Bounded on its own: an outer alarm that already fired (a flow step's deadline) is spent,
        # and a stop that waits on a connection that stopped answering would hold the caller.
        with contextlib.suppress(_playwright_error(), _DeadlineExpired):
            with _deadline(_ATTACH_CLEANUP_S, "stop the browser library"):
                playwright.stop()
        raise


_DISCOVERY_TIMEOUT_S = 3.0
_NO_CONTEXT_MARKER = "Browser context management is not supported"


def _recover_from_no_page(
    exc: Exception, endpoint: str, open_page: bool, timeout_s: float, *, retry_left: bool
) -> None:
    """Deal with a browser that has no tab, which Playwright cannot attach to at all.

    Its connect fails with a protocol error about browser context management (it sets up
    downloads on a context that does not exist) when the last tab was closed. With no page
    target the browser is given a blank tab over DevTools, so the next attempt attaches;
    a read-only attach (`open_page` off) must not change the browser, so it says there is no
    page instead, whether or not an attempt is left. A tab is opened only when another attempt
    follows to use it. Any other failure is left to the retry loop.
    """
    if _NO_CONTEXT_MARKER not in str(exc):
        return
    if count_page_targets(endpoint, min(timeout_s, _DISCOVERY_TIMEOUT_S)) != 0:
        return  # it has a page: the failure is something else
    if not open_page:
        raise BrowserNoPageError(
            f"Expected an open page in the browser at {endpoint}, got none (not opening one)"
        )
    if not retry_left:
        return  # a tab opened now would be left behind with nothing to attach to it
    with contextlib.suppress(OSError, ValueError):
        _open_blank_target(endpoint, min(timeout_s, _DISCOVERY_TIMEOUT_S))


_POLL_MS = 250
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


_SCROLL_SETTLE_MS = 250


_ARIA_VALUE_JS = (
    "(e) => (e.value !== undefined && e.value !== '') ? String(e.value) : "
    "String(e.getAttribute('aria-valuetext') || e.innerText || e.textContent || '')"
)

#: Facts about one element (tag, type, role, classes, focus, read-only), never its value.
_INSPECT_JS = (
    "(el) => ({tag: el.tagName.toLowerCase(), "
    "type: el.tagName === 'INPUT' ? String(el.type || '').toLowerCase() : '', "
    "role: String(el.getAttribute('role') || '').toLowerCase(), "
    "classes: Array.from(el.classList), "
    "focused: el.ownerDocument.activeElement === el, "
    "readonly: !!el.readOnly})"
)


#: The resources the page loaded since its last navigation, from the browser's timing buffer.
_REQUESTS_JS = (
    "(count) => performance.getEntriesByType('resource').slice(-count).map((e) => "
    "({url: String(e.name), kind: String(e.initiatorType || ''), "
    "status: Number(e.responseStatus || 0), ms: Math.round(Number(e.duration || 0))}))"
)


#: The page's text as `{text, full}`: with `collapse`, each visible native `<select>` is one line
#: (`[N options, selected: X, Y]`) in `text`, and `full` is the page's whole text, for the
#: injection scan (the option names are page text too). It changes the page for the length of one
#: synchronous call: a marker next to each dropdown and the dropdown hidden, both put back (the
#: `style` attribute as it was, or none) before it returns, even on an error. A dropdown the page
#: itself hides (`display`, `visibility`) is left out, as in a plain read.
_PAGE_TEXT_JS = (
    "(collapse) => { const marks = []; const full = document.body.innerText; "
    "try { if (collapse) { for (const s of document.querySelectorAll('select')) { "
    "if (!s.checkVisibility({checkVisibilityCSS: true})) continue; "
    "const chosen = Array.from(s.selectedOptions || []).map((o) => o.label).join(', '); "
    "const m = document.createElement('span'); "
    "m.textContent = '[' + s.options.length + ' options, selected: ' + chosen + ']'; "
    "marks.push([s, s.getAttribute('style'), m]); s.parentNode.insertBefore(m, s.nextSibling); "
    "s.setAttribute('style', (s.getAttribute('style') || '') + ';display: none !important'); } } "
    "return {text: collapse ? document.body.innerText : full, full: full}; } "
    "finally { for (const [s, d, m] of marks) { "
    "if (d === null) s.removeAttribute('style'); else s.setAttribute('style', d); m.remove(); } } }"
)


#: A field's `{value, shown}`, or null when it is a password or a secret code field (checked on
#: the same element, in the same turn, so a re-render cannot swap one in between the check and the
#: read). `shown` is the chosen option's text for a native `<select>`, whose `value` is the
#: option's value attribute (Oracle uses a number), and null for any other field.
_SAFE_VALUE_JS = (
    "(e, secrets) => { "
    "if (String(e.type || '').toLowerCase() === 'password') return null; "
    "const tokens = String(e.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/); "
    "if (tokens.some((t) => secrets.includes(t))) return null; "
    "if (e.tagName === 'SELECT') { const o = e.selectedOptions && e.selectedOptions[0]; "
    "return {value: String(e.value), shown: o ? String(o.label) : ''}; } "
    "if (['INPUT', 'TEXTAREA'].includes(e.tagName)) return {value: String(e.value), shown: null}; "
    "return {value: (e.value !== undefined && e.value !== '') ? String(e.value) : "
    "String(e.getAttribute('aria-valuetext') || e.innerText || e.textContent || ''), "
    "shown: null}; }"
)

_DROPDOWN_INFO_JS = (
    "(e) => { const role = e.getAttribute('role') || ''; "
    "const popup = e.getAttribute('aria-haspopup') || ''; "
    "return {tag: e.tagName.toLowerCase(), role: role || e.tagName.toLowerCase(), "
    "controls: e.getAttribute('aria-controls') || e.getAttribute('aria-owns') || '', "
    "dropdown: role === 'combobox' || role === 'listbox' || popup === 'listbox'}; }"
)

_MATCH_INFO_JS = (
    "(e) => { const text = (n) => (n ? (n.innerText || n.textContent || '').trim() : ''); "
    "const by = (e.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean)"
    ".map((id) => text(document.getElementById(id))).join(' '); "
    "const l = e.labels && e.labels[0] ? text(e.labels[0]) : ''; "
    "const name = by || e.getAttribute('aria-label') || l || e.getAttribute('placeholder') "
    "|| e.getAttribute('name') || ''; "
    "const t = String(e.type || '').toLowerCase(); "
    "const inputs = {checkbox: 'checkbox', radio: 'radio', range: 'slider', "
    "number: 'spinbutton', search: 'searchbox', file: 'file'}; "
    "const tags = {SELECT: (e.multiple || e.size > 1) ? 'listbox' : 'combobox', "
    "TEXTAREA: 'textbox', BUTTON: 'button'}; "
    "const role = e.getAttribute('role') || "
    "(e.tagName === 'INPUT' ? (inputs[t] || 'textbox') : tags[e.tagName]) "
    "|| e.tagName.toLowerCase(); "
    "const box = e.getBoundingClientRect(); "
    "const visible = box.width > 0 && box.height > 0 "
    "&& getComputedStyle(e).visibility !== 'hidden'; "
    "const tbl = e.closest('table'); "
    "const layout = !!tbl && ['presentation', 'none'].includes("
    "String(tbl.getAttribute('role') || '').toLowerCase()); "
    "const row = !!e.closest('[role=row], [role=gridcell], [role=cell]') "
    "|| (!!tbl && !layout && !!e.closest('td, th')); "
    "return {role: role, name: name.trim(), visible: visible, row: row}; }"
)

#: Whether the element is a native file input (`isFileInput`); read-only.
_UPLOAD_KIND_JS = (
    "(e) => { const isFileInput = e.tagName === 'INPUT' && e.type === 'file'; return isFileInput; }"
)

#: Whether a file input is hidden, zero-size, invisible or out of sight (a drop zone's input
#: often is one: `display: none`, a 1px box, `opacity: 0`, a clip, a box an ancestor cuts off, or
#: one placed beyond the document's top or left edge, where nothing can scroll to it). An
#: ancestor cuts a box off on an axis only when its overflow there is `hidden` or `clip` and the
#: box lies wholly beyond it on that axis, and only when it is part of the box's containing-block
#: chain: any ancestor for an in-flow box, a positioned or transformed one for an absolute box,
#: and a transformed one for a fixed box. "Transformed" means `transform`, `translate`,
#: `rotate`, `scale`, `filter`, `backdrop-filter`, `perspective`, `contain` of paint, layout,
#: strict or content, or a `will-change` naming one of
#: those. An ancestor on the way that scrolls on an axis (`auto` or `scroll`) can bring the box
#: into view there, so from then on that scroller's own box stands for the input on that axis;
#: a clipping ancestor narrows the box to what it leaves, so the next one is judged against that.
#: A `clip-path` on the input or an ancestor hides it only when it leaves nothing of the input
#: to see, so it is asked where the page hands a click at the four corners (just inside) and the
#: centres of a ten-by-ten grid over the part of the input the ancestors leave (a clipped-out
#: part gets none; a visible sliver thinner than a tenth of the input can still be missed): the
#: input, its label, or something inside either at any of them means it is seen; with none of
#: those points inside the viewport that cannot be asked, so a clipped input there counts as out
#: of sight (a warning to check, never a silent pass). The walk climbs out of an open shadow
#: root to its host, and a light-DOM input assigned to a `<slot>` goes through the slot first
#: (the flattened tree is what is rendered, so a wrapper around the slot counts). A box nothing
#: but the viewport holds
#: (`position: fixed`, with no transformed ancestor, or an absolute one in such a box) is out
#: of sight when the input's own box (as a scroller on the way leaves it) lies outside the
#: viewport on any side, since scrolling cannot reach it, even when a fixed ancestor that is
#: itself in view holds it;
#: any other box is out of sight beyond the document's top or left edge, judged by the bounds
#: a scroller on the way leaves it. Boxes are compared in viewport coordinates.
_UPLOAD_INFO_JS = (
    "(e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e); "
    "const cut = (v) => v === 'hidden' || v === 'clip'; "
    "const roll = (v) => v === 'auto' || v === 'scroll'; "
    "const up = (n) => n.assignedSlot || n.parentElement || n.getRootNode().host || null; "
    "const moved = (t) => t.transform !== 'none' || t.translate !== 'none' "
    "|| t.rotate !== 'none' || t.scale !== 'none' || t.filter !== 'none' "
    "|| (t.backdropFilter && t.backdropFilter !== 'none') || t.perspective !== 'none' "
    "|| /paint|layout|strict|content/.test(t.contain) "
    "|| /transform|translate|rotate|scale|perspective|filter/.test(t.willChange); "
    "let faded = parseFloat(s.opacity) === 0; let clipped = false; let mode = s.position; "
    "let shaped = !!s.clipPath && s.clipPath !== 'none'; "
    "let bx = [r.left, r.right]; let by = [r.top, r.bottom]; "
    "for (let n = up(e); n && n.nodeType === 1; n = up(n)) "
    "{ const ns = getComputedStyle(n); if (parseFloat(ns.opacity) === 0) faded = true; "
    "if (ns.clipPath && ns.clipPath !== 'none') shaped = true; "
    "const holds = mode === 'fixed' ? moved(ns) "
    "         : mode === 'absolute' ? ns.position !== 'static' || moved(ns) : true; "
    "if (!holds || n === document.documentElement) continue; "
    "const c = n.getBoundingClientRect(); "
    "if (cut(ns.overflowX)) { if (bx[1] <= c.left || bx[0] >= c.right) clipped = true; "
    "else bx = [Math.max(bx[0], c.left), Math.min(bx[1], c.right)]; } "
    "if (cut(ns.overflowY)) { if (by[1] <= c.top || by[0] >= c.bottom) clipped = true; "
    "else by = [Math.max(by[0], c.top), Math.min(by[1], c.bottom)]; } "
    "if (roll(ns.overflowX)) bx = [c.left, c.right]; "
    "if (roll(ns.overflowY)) by = [c.top, c.bottom]; "
    "mode = ns.position; } "
    "const doc = document.documentElement; const page = doc.getBoundingClientRect(); "
    "const offPage = mode === 'fixed' "
    "? (bx[1] <= 0 || by[1] <= 0 "
    "|| bx[0] >= window.innerWidth || by[0] >= window.innerHeight) "
    "  : (bx[1] <= page.left || by[1] <= page.top); "
    "let shapedOut = false; "
    "if (shaped) { const lo = [Math.max(r.left, bx[0]), Math.max(r.top, by[0])]; "
    "const hi = [Math.min(r.right, bx[1]), Math.min(r.bottom, by[1])]; "
    "if (hi[0] <= lo[0] || hi[1] <= lo[1]) { lo[0] = r.left; lo[1] = r.top; "
    "hi[0] = r.right; hi[1] = r.bottom; } "
    "const spots = [[lo[0] + 1, lo[1] + 1], [hi[0] - 1, lo[1] + 1], "
    "[lo[0] + 1, hi[1] - 1], [hi[0] - 1, hi[1] - 1]]; "
    "for (let i = 0; i < 10; i++) { for (let j = 0; j < 10; j++) { "
    "spots.push([lo[0] + (hi[0] - lo[0]) * (i + 0.5) / 10, "
    "lo[1] + (hi[1] - lo[1]) * (j + 0.5) / 10]); } } "
    "const root = e.getRootNode(); "
    "const seen = (x, y) => { if (x < 0 || y < 0 || x >= window.innerWidth "
    "|| y >= window.innerHeight) return false; "
    "const hit = root.elementFromPoint ? root.elementFromPoint(x, y) : null; "
    "return !!hit && (hit === e || e.contains(hit) "
    "|| Array.from(e.labels || []).some((l) => l.contains(hit))); }; "
    "shapedOut = !spots.some((p) => seen(p[0], p[1])); } "
    "const inputHidden = !(e.offsetWidth || e.offsetHeight || e.getClientRects().length) "
    "|| s.visibility === 'hidden' || faded || r.width <= 1 || r.height <= 1 || clipped "
    "|| offPage || shapedOut || s.clip === 'rect(0px, 0px, 0px, 0px)'; "
    "return inputHidden; }"
)

#: How often a file's name is on the page: in the input's own row (a table row, list item,
#: fieldset or group; with none, nothing local can be said of the page, and the result is
#: `input` for a visible input that holds the file, else `unknown`) and on the whole page,
#: compared ignoring case and spacing. Run before and after the file is set; a name that is
#: only there already cannot vouch for the upload.
_UPLOAD_COUNT_HEAD = (
    "(e, name) => { "
    "const norm = (t) => String(t || '').normalize('NFC').replace(/\\s+/g, ' ').toLowerCase(); "
    "const want = norm(name); "
    "const count = (n) => (want && n ? norm(n.innerText).split(want).length - 1 : 0); "
    "const connected = e.isConnected; let near = null; "
    "if (connected) { near = e.closest('tr, [role=row], li, fieldset, [role=group]'); } "
)
_UPLOAD_COUNT_JS = _UPLOAD_COUNT_HEAD + (
    "return {near: count(near), body: count(document.body)}; }"
)
#: The same counts after the set, plus the names the input holds (none once it is detached).
_UPLOAD_STATE_JS = _UPLOAD_COUNT_HEAD + (
    "return {connected: connected, "
    "files: connected && e.files ? Array.from(e.files).map((f) => f.name) : [], "
    "near: count(near), body: count(document.body)}; }"
)

#: Most options and scrolls `list_options` takes from one list.
_MAX_OPTIONS = 500
_MAX_OPTION_SCROLLS = 60

_NATIVE_OPTIONS_JS = "(e) => Array.from(e.options || []).map((o) => o.label || o.text || '')"

#: Each option's accessible name as `select` matches it, in the order the accessible name is
#: computed (and Playwright's role lookup follows): the elements it is labelled by (each by its
#: own `aria-label`, else its text), then its `aria-label`, then its own text. Deeper naming is
#: not followed: a label that is itself labelled by other elements, or a referenced element that
#: is a control (a textbox, whose value the full computation uses), may be named differently.
_OPTION_NAMES_JS = (
    "(els) => els.map((e) => { "
    "const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim(); "
    "const ids = Array.from(new Set((e.getAttribute('aria-labelledby') || '').split(/\\s+/))); "
    "const by = ids.map((id) => { const n = id ? document.getElementById(id) : null; "
    "return n ? (norm(n.getAttribute('aria-label')) || norm(n.innerText) "
    "|| norm(n.textContent)) : ''; }).filter(Boolean).join(' '); "
    "return by || norm(e.getAttribute('aria-label')) || norm(e.innerText) "
    "|| norm(e.textContent); })"
)

#: The elements a list scrolls in: itself, what is inside it, and the containers around it up
#: to (not including) the page, since a popup's scrollbar is often on a wrapper.
_SCROLLERS_JS = (
    "const scrollers = (p) => { const out = [p, ...p.querySelectorAll('*')]; "
    "for (let a = p.parentElement; a && a !== document.body && a !== document.documentElement; "
    "a = a.parentElement) out.push(a); "
    "return out.filter((e) => ['auto', 'scroll'].includes(getComputedStyle(e).overflowY)); }; "
)

#: Scroll the list one page down; true when something moved.
_SCROLL_LIST_JS = (
    "(p) => { " + _SCROLLERS_JS + "for (const e of scrollers(p)) { "
    "const before = e.scrollTop; e.scrollTop = before + e.clientHeight; "
    "if (e.scrollTop !== before) return true; } return false; }"
)

#: Scroll the list back to its first rows.
_SCROLL_TOP_JS = (
    "(p) => { "
    + _SCROLLERS_JS
    + "for (const e of scrollers(p)) { e.scrollTop = 0; } return true; }"
)

_SELECTED_TEXT_JS = (
    "(e) => e.selectedOptions && e.selectedOptions[0] ? e.selectedOptions[0].label : ''"
)

#: The Conditional Access block page: https on a listed sign-in host, showing the "you cannot
#: access this right now" wording. Returns a boolean; no page text leaves the page.
_ACCESS_BLOCKED_JS = r"""(args) => {
  const strip = (h) => h.toLowerCase().replace(/\.+$/, '');
  const hostMatch = (host, p) => p.startsWith('*.')
    ? (host.endsWith(p.slice(1)) && host.length > p.length - 1) : host === p;
  const here = strip(location.hostname);
  if (location.protocol !== 'https:' || !args.hosts.some((p) => hostMatch(here, p))) return false;
  const text = String((document.body && document.body.innerText) || '')
    .replace(/\s+/g, ' ').toLowerCase();
  return text.includes('you cannot access this right now');
}"""

#: Finds the one account tile for an address on an identity provider's picker; run on the page.
#: Returns [status, element, count] (see `AccountPick`). The page must be https on a listed
#: host and not on a blocked one, and must show nothing to type into. A tile is the actionable
#: element (a button or link, or the nearest one around a marked child) whose own names (text,
#: labels, titles, referenced labels) hold the address as a whole token and no other address,
#: carry no word such as remove, sign out, send, code, confirm or allow, and link nowhere off
#: the listed hosts. Anything with `@` in a name must be exactly the address.
_PICK_ACCOUNT_JS = r"""(args) => {
  const lower = (t) => String(t || '').replace(/[A-Z]/g, (c) => c.toLowerCase());
  const want = lower(args.email);
  const strip = (h) => h.toLowerCase().replace(/\.+$/, '');
  const hostMatch = (host, p) => p.startsWith('*.')
    ? (host.endsWith(p.slice(1)) && host.length > p.length - 1) : host === p;
  const here = strip(location.hostname);
  if (location.protocol !== 'https:' || !args.hosts.some((p) => hostMatch(here, p))
      || args.blocked.some((p) => hostMatch(here, p))) return ['wrong_origin', null, 0];
  const shown = (e) => !!(e.offsetWidth || e.offsetHeight);
  const skip = ['hidden', 'submit', 'button', 'checkbox', 'radio', 'image', 'reset'];
  const fields = Array.from(document.querySelectorAll(
    'input, textarea, select, [contenteditable]:not([contenteditable=false]), '
    + '[role=textbox], [role=combobox], [role=searchbox]')).filter((e) =>
    !(e.tagName === 'INPUT' && skip.includes(e.type)) && shown(e));
  if (fields.length) return ['unsupported', null, fields.length];
  const denied = ['remove', 'forget', 'sign[ -]?out', 'log[ -]?out', 'delete', 'allow',
    'authori[sz]e', 'grant', 'consent', 'accept', 'approve', 'revoke', 'send', 'resend',
    'code', 'confirm', 'verify', 'sms', 'text', 'call', 'password', 'passkey', 'create',
    'register', 'sign[ -]?up', 'add', 'another', 'different', 'other', 'continue', 'next'];
  const deny = new RegExp('\\b(' + denied.join('|') + ')\\b');
  const actionable = 'a[href], button, [role=button], [role=link]';
  const offHost = (el) => [el.closest('a[href]')].filter(Boolean).concat(
    Array.from(el.querySelectorAll('a[href]'))).some((a) => {
    try {
      const u = new URL(a.href, location.href);
      return u.protocol !== 'https:' || !args.hosts.some((p) => hostMatch(strip(u.hostname), p));
    } catch (e) { return true; }
  });
  const names = (el) => {
    const root = el.getRootNode();
    const by = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(
      (id) => { const n = root.getElementById ? root.getElementById(id) : null;
        return n ? n.innerText || n.textContent : ''; });
    const kids = Array.from(el.querySelectorAll('[aria-label], [title], [alt], [data-test-id]'))
      .map((k) => [k.getAttribute('aria-label'), k.getAttribute('title'),
        k.getAttribute('alt'), k.getAttribute('data-test-id')].join(' '));
    return [el.getAttribute('data-test-id'), el.getAttribute('aria-label'),
      el.getAttribute('title'), el.innerText, ...by, ...kids].map(lower);
  };
  const tokens = (text) => text.split(/[\s"<>()\[\],;:]+/).map(
    (t) => t.replace(/[.!?]+$/, '')).filter(Boolean);
  const candidates = new Set();
  for (const el of document.querySelectorAll(actionable + ', [data-test-id]')) {
    candidates.add(el.matches(actionable) ? el : (el.closest(actionable) || el));
  }
  const usable = (el) => {
    const css = getComputedStyle(el);
    return shown(el) && css.visibility === 'visible' && css.pointerEvents !== 'none'
      && !el.disabled && el.getAttribute('aria-disabled') !== 'true'
      && !el.closest('[inert], [aria-hidden=true], fieldset:disabled');
  };
  const hits = Array.from(candidates).filter((el) => {
    if (!usable(el)) return false;
    const parts = names(el);
    const found = parts.flatMap(tokens).filter((t) => t.includes('@'));
    if (!found.includes(want) || found.some((t) => t !== want)) return false;
    return !deny.test(parts.join(' \n ')) && !offHost(el);
  });
  const tiles = hits.filter((el) => !hits.some((o) => o !== el && el.contains(o)));
  if (tiles.length === 0) return ['none', null, 0];
  if (tiles.length > 1) return ['ambiguous', null, tiles.length];
  const seen = names(tiles[0]);
  if (args.click) {
    if (tiles[0] !== args.click || JSON.stringify(seen) !== JSON.stringify(args.names)) {
      return ['changed', null, 1, []];
    }
    tiles[0].click();
    return ['ok', null, 1, []];
  }
  return ['ok', tiles[0], 1, seen];
}"""

#: What would take the click on a cell: `ok` when the point at its centre is the cell itself or
#: plain content inside it, else what is there (a control inside the cell, something covering it).
_CELL_CLICK_TARGET_JS = """
(el) => {
  const box = el.getBoundingClientRect();
  const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  if (!hit) return 'nothing at the click point';
  if (!el.contains(hit)) return 'another element on top of the cell';
  const control = hit.closest(
    'button, a, [role=button], [role=link], [role=menuitem], [role=checkbox], [role=radio],'
    + ' input[type=button], input[type=submit], input[type=image], input[type=reset],'
    + ' input[type=checkbox], input[type=radio]');
  return control && el.contains(control) ? 'a control inside the cell' : 'ok';
}
"""

#: How long a typed cell value waits for a dropdown to appear before it is committed as plain text.
_CELL_DROP_WAIT_MS = 1500
#: How much longer a cell whose editor is a search-select waits: its list of matches loads from
#: the server, and a cell that never shows one is refused, not committed with Tab (which drops
#: the typed text and leaves the cell empty).
_CELL_DROP_LONG_WAIT_MS = 6000
#: How many times a dropdown choice is made for one edit: the choice the page dropped (the cell
#: reads empty after it) is made once more, and a second miss is the error.
_CELL_EDIT_ATTEMPTS = 2
#: How often, and how long apart, a typed cell is read again when it reads empty, or shows
#: something else than what was typed, after the commit.
_CELL_KEPT_POLLS = 4
_CELL_KEPT_POLL_MS = 250

#: Whether the focused element is a search-select (a combobox that lists matches while typing):
#: a project, a task, a time reporting code. A plain number cell is not one.
_CELL_SEARCH_SELECT_JS = """
() => {
  const a = document.activeElement;
  return !!(a && a.closest && a.closest(
    '.oj-combobox, .oj-select, oj-combobox-one, oj-combobox-many, oj-select-one, [role=combobox]'));
}
"""

#: Whether a visible text editor is open inside the `grid`-th data grid.
_CELL_EDITING_JS = """
(n) => {
  const g = document.querySelectorAll('oj-data-grid')[n - 1];
  if (!g) return false;
  // JET leaves a visible, inactive number input in a cell it has touched (the last day column),
  // so a visible input alone is not an open editor: it must sit in a cell in edit mode or hold
  // focus.
  return [...g.querySelectorAll('input, textarea, [contenteditable=true]')].some((e) => {
    const plain = /^(button|submit|checkbox|radio|image|reset|hidden)$/.test(e.type || '');
    if (!e.offsetParent || plain) return false;
    const cell = e.closest('.oj-datagrid-cell');
    return e === document.activeElement || !!(cell && /cell-edit/.test(cell.className));
  });
}
"""

#: Focuses the one visible editor in edit mode of the `grid`-th data grid; false when there is not
#: exactly one.
_CELL_FOCUS_EDITOR_JS = """
(n) => {
  const g = document.querySelectorAll('oj-data-grid')[n - 1];
  if (!g) return false;
  const found = [...g.querySelectorAll('input, textarea')].filter((e) => {
    const cell = e.closest('.oj-datagrid-cell');
    return e.offsetParent && cell && /cell-edit/.test(cell.className)
      && !/^(button|submit|checkbox|radio|image|reset|hidden)$/.test(e.type || '');
  });
  if (found.length !== 1) return false;
  found[0].focus();
  return true;
}
"""

#: Where focus is, for the `grid`-th data grid: `cell`, `editor`, `other` (a control inside the
#: grid) or `outside`.
_CELL_FOCUS_JS = """
(n) => {
  const g = document.querySelectorAll('oj-data-grid')[n - 1];
  const a = document.activeElement;
  if (!g || !a || !g.contains(a)) return 'outside';
  const editable = 'input:not([type=button]):not([type=submit]):not([type=checkbox])'
    + ':not([type=radio]):not([type=image]):not([type=reset]):not([type=hidden]), textarea,'
    + ' [contenteditable=true]';
  if (a.matches(editable)) return 'editor';
  return a.classList.contains('oj-datagrid-cell') ? 'cell' : 'other';
}
"""

#: Finds one cell of an Oracle JET data grid (`oj-data-grid`), whose cells are plain divs with no
#: roles or labels. Columns count the frozen ones first (Project, Task, ...), then the scrolling
#: ones (the days); a column is a 1-based number or its header text, a row a 1-based number or
#: its row header text. The cell is the one drawn where that row and that column meet.
_CELL_JS = r"""
(args) => {
  const grids = [...document.querySelectorAll('oj-data-grid')];
  const grid = grids[args.grid - 1];
  if (!grid) return {error: `Expected data grid ${args.grid}, got ${grids.length} on the page`};
  const norm = (s) => (s || '').normalize('NFC').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
  // A header is nested: a frozen column's group holds the period, then Scheduled Hours, then its
  // own name (Project, Task, ...), so its label is the deepest text; a day's group starts with
  // the day, so its label is the first.
  const texts = (e) => [...e.querySelectorAll('.oj-datagrid-header-cell')]
    .map((c) => (c.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
  const first = (e) => texts(e)[0] || (e.innerText || '').replace(/\s+/g, ' ').trim();
  const last = (e) => texts(e).pop() || '';
  const scroller = (sel) => grid.querySelector(sel + ' > .oj-datagrid-scroller');
  const kids = (sc) => (sc ? [...sc.children] : []);
  const frozenCols = kids(scroller('.oj-datagrid-column-header-frozen')).map(last);
  const mainCols = kids(scroller('.oj-datagrid-column-header')).map(first);
  const rowHeads = kids(scroller('.oj-datagrid-row-header')).map(first);
  const columns = [...frozenCols, ...mainCols];
  const resolve = (want, names, what) => {
    let text = String(want).trim();
    // `text:` names a header by its text even when that is only digits (a year, a day number),
    // which would otherwise be read as a position.
    const byText = text.startsWith('text:');
    if (byText) text = text.slice(5).trim();
    if (byText && !text) {
      return {error: `Expected header text after text: for the ${what}, got none`};
    }
    if (!byText && /^[0-9]+$/.test(text)) {
      const n = parseInt(text, 10);
      if (n < 1 || n > names.length) {
        return {error: `Expected ${what} 1 to ${names.length}, got ${n}`};
      }
      return {index: n - 1};
    }
    const hits = names.map((n, i) => (norm(n) === norm(text) ? i : -1)).filter((i) => i >= 0);
    if (hits.length === 1) return {index: hits[0]};
    return {error: `Expected one ${what} named ${text}, got ${hits.length}`};
  };
  const c = resolve(args.column, columns, 'column');
  if (c.error) return c;
  const r = resolve(args.row, rowHeads, 'row');
  if (r.error) return r;
  const frozen = c.index < frozenCols.length;
  const body = frozen
    ? grid.querySelector('.oj-datagrid-databody-frozen-column')
    : grid.querySelector('.oj-datagrid-databody');
  const cells = [...(body ? body.querySelectorAll('.oj-datagrid-cell') : [])];
  // JET moves a cell it has edited to the end of its container, so the DOM order stops being
  // row-major after an edit; the cell is found by where it is drawn instead, in the row and
  // column of the headers.
  const cellOf = (e) => (e.querySelector('.oj-datagrid-header-cell') || e).getBoundingClientRect();
  const top = cellOf(kids(scroller('.oj-datagrid-row-header'))[r.index]).top;
  const headerSel = frozen ? '.oj-datagrid-column-header-frozen' : '.oj-datagrid-column-header';
  const colHeads = kids(scroller(headerSel));
  const left = cellOf(colHeads[frozen ? c.index : c.index - frozenCols.length]).left;
  const near = (a, b) => Math.abs(a - b) <= 6;
  const hits = cells.filter((e) => {
    const box = e.getBoundingClientRect();
    return near(box.top, top) && near(box.left, left);
  });
  if (hits.length !== 1) {
    return {
      error: `Expected one cell at row ${r.index + 1}, column ${c.index + 1}, got ${hits.length}`,
    };
  }
  return {
    element: hits[0],
    meta: {column: c.index + 1, columnLabel: columns[c.index], columns: columns.length,
           row: r.index + 1, rowLabel: rowHeads[r.index], rows: rowHeads.length},
  };
}
"""

#: How often and how long a commit is waited for, and how often the options of a typed cell value
#: are polled while they load.
_CELL_COMMIT_POLLS = 4
#: Most characters of a matched element's accessibility snapshot a prefix pick checks.
_PICK_SNAPSHOT_CHARS = 2000
#: How long `upload` waits for the frame post a chosen file may start (polls of this many
#: milliseconds), and how long it lets that post finish.
_UPLOAD_POST_POLL_MS = 250
_UPLOAD_POST_POLLS = 16
_UPLOAD_POST_GRACE_MS = 2000
#: Most file posts one `upload` lets through: Oracle ADF sends two, so a few more is slack, not
#: an open door for a page that keeps posting.
_UPLOAD_POSTS_MAX = 4
#: Most pages, beyond the driven one, that the expiry fallback gives its own bounded attempt at
#: stopping a held post.
_CANCEL_ATTEMPTS_MAX = 16
#: How many times the detach stops one page: its first pass and the re-stops after later writes.
_CANCEL_PASSES_MAX = 3
_CELL_OPTION_POLL_MS = 500
_CELL_OPTION_POLLS = 16

#: What a cell shows: the value of its editor while it is being edited, else its text without
#: the screen-reader-only status JET keeps inside an edited cell ("1 matches found"), which is
#: not part of the value.
_CELL_TEXT_JS = """
(el) => {
  const editor = el.querySelector('input:not([type=hidden]):not([type=password])');
  if (editor && editor.value) return editor.value.replace(/\\s+/g, ' ').trim();
  const copy = el.cloneNode(true);
  copy.querySelectorAll('.oj-helper-hidden-accessible, [aria-live], [role=status]')
    .forEach((n) => n.remove());
  return (copy.textContent || '').replace(/\\s+/g, ' ').trim();
}
"""

#: Whether a row (or cell) holds, sits inside or is made of a control, which a click in its
#: middle could hit, bubble to or be forwarded by: any control or focusable thing inside or
#: around it, the element itself when it is one (a `label`, a `contenteditable` area), and
#: content in a shadow root, whether it hosts one, has one inside or sits in one (none of which
#: can be searched). The row's own click handler is not a control: a result list is built so.
_PICK_BLOCKERS_JS = r"""(e) => {
  // `role` is a token list (`button checkbox`) and `contenteditable` may be bare or
  // `plaintext-only`, so roles match by token and an editor is anything but `false`.
  const roles = ['button', 'link', 'menuitem', 'menuitemcheckbox', 'menuitemradio',
    'checkbox', 'radio', 'switch', 'tab', 'combobox', 'textbox', 'slider', 'spinbutton',
    'option', 'treeitem'].map((r) => '[role~=' + r + ']').join(', ');
  const own = 'button, a, area, input:not([type=hidden]), select, textarea, summary, label, '
    + 'iframe, object, embed, [contenteditable]:not([contenteditable=false])';
  const controls = own + ', [onclick], ' + roles;
  if (e.matches(own)) return true;
  if (e.querySelector(controls)) return true;
  if (e.querySelector('[tabindex]:not([tabindex="-1"])')) return true;
  if (e.getRootNode() instanceof ShadowRoot) return true;
  if ([e, ...e.querySelectorAll('*')].some((n) => n.shadowRoot)) return true;
  return !!(e.parentElement && e.parentElement.closest(controls));
}"""

_HEADINGS_JS = (
    "() => ({url: location.href, headings: "
    "Array.from(document.querySelectorAll('h1, h2, h3, [role=heading]'))"
    ".filter((h) => h.getClientRects().length > 0 && "
    "getComputedStyle(h).visibility !== 'hidden')"
    ".map((h) => String(h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim()"
    ".slice(0, 1000)).filter(Boolean)"
    ".filter((t, i, all) => all.length <= 5000 || i === 0 || i >= all.length - 4999)})"
)

_QUIET_DOM_JS = (
    "({quiet, total}) => new Promise((resolve) => { "
    "let timer = null; "
    "const finish = (value) => { observer.disconnect(); clearTimeout(timer); "
    "clearTimeout(cap); resolve(value); }; "
    "const observer = new MutationObserver(() => { clearTimeout(timer); "
    "timer = setTimeout(() => finish(true), quiet); }); "
    "observer.observe(document, {subtree: true, childList: true, attributes: true, "
    "characterData: true}); "
    "timer = setTimeout(() => finish(true), quiet); "
    "const cap = setTimeout(() => finish(false), total); })"
)

_DESCRIBE_CONTROL_JS = (
    "(e, landmarks) => { const sel = 'dialog, [role=dialog], [role=alertdialog]'; "
    "let d = e.closest(sel); let viaLandmark = false; "
    "if (!d && landmarks && landmarks.length && e.tagName !== 'LABEL' && !e.closest('label') "
    "&& !(e.parentElement && e.parentElement.closest('button, a, summary, [onclick], "
    "[role=button], [role=link], [role=menuitem], input'))) { "
    "const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase(); "
    "const pick = 'button, a, [role=button], [role=link], [role=menuitem], "
    "input[type=button], input[type=submit]'; "
    "let a = e.parentElement; "
    "while (a && a !== document.body && a !== document.documentElement) { "
    "const have = new Set(Array.from(a.querySelectorAll(pick)).flatMap((b) => "
    "[norm(b.innerText), norm(b.getAttribute('aria-label')), norm(b.value), norm(b.title)])); "
    "if (landmarks.every((l) => have.has(norm(l)))) { d = a; viaLandmark = true; break; } "
    "a = a.parentElement; } } "
    "const text = (n) => (n ? String(n.innerText || n.textContent || '').trim() : ''); "
    "const names = []; let complete = true; "
    "if (d) { const all = Array.from(d.querySelectorAll("
    '"button, a, summary, [onclick], input[type=submit], input[type=button], '
    "input[type=image], input[type=reset], "
    "[role=button], [role=link], [role=menuitem], [role=menuitemradio], "
    "[role=menuitemcheckbox], [role=tab], [role=option], [role=switch], "
    '[role=checkbox], [role=radio]")); '
    "if (viaLandmark) { if (d.matches('button, a, summary, [onclick], [role=button], [role=link], "
    "[role=menuitem], input') || (d.parentElement && d.parentElement.closest("
    "'button, a, summary, [onclick], [role=button], [role=link], [role=menuitem], label'))) "
    "complete = false; } "
    "if (all.length > 200) complete = false; "
    "if (Array.from(d.querySelectorAll('*')).some((n) => n.shadowRoot)) complete = false; "
    "for (const b of all.slice(0, 200)) { "
    "const root = b.getRootNode(); "
    "const find = (id) => (root.getElementById ? root.getElementById(id) : null); "
    "const by = (b.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean)"
    ".map((id) => text(find(id))).join(' '); "
    "const kids = Array.from(b.querySelectorAll('[aria-label], [alt], [title], svg title'))"
    ".map((k) => k.getAttribute('aria-label') || k.getAttribute('alt') || "
    "k.getAttribute('title') || k.textContent); "
    "for (const raw of [by, b.getAttribute('aria-label'), b.innerText, b.value, b.title, "
    "b.getAttribute('alt'), b.id, b.getAttribute('name'), ...kids]) { "
    "const t = String(raw || '').trim(); if (!t) continue; "
    "if (t.length > 2000) { complete = false; names.push(t.slice(0, 200)); continue; } "
    "for (let i = 0; i < t.length; i += 100) { names.push(t.slice(i, i + 200)); "
    "if (i + 200 >= t.length) break; } } } } "
    "const f = e.form || e.closest('form'); "
    "const own = []; let ownComplete = true; "
    "{ const eroot = e.getRootNode(); "
    "const eby = (e.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean)"
    ".map((id) => text(eroot.getElementById ? eroot.getElementById(id) : null)).join(' '); "
    "const ekids = Array.from(e.querySelectorAll('[aria-label], [alt], [title], svg title'))"
    ".map((k) => k.getAttribute('aria-label') || k.getAttribute('alt') || "
    "k.getAttribute('title') || k.textContent); "
    "for (const raw of [eby, e.getAttribute('aria-label'), e.innerText, e.value, e.title, "
    "e.getAttribute('alt'), e.id, e.getAttribute('name'), ...ekids]) "
    "{ const t = String(raw || '').trim(); if (!t) continue; "
    "if (t.length > 200) ownComplete = false; own.push(t.slice(0, 200)); } "
    "if (own.length > 50) ownComplete = false; } "
    "return {ownNames: own.slice(0, 50), ownComplete: ownComplete, tag: e.tagName.toLowerCase(), "
    "type: String(e.type || '').toLowerCase(), "
    "form: !!e.form, formMethod: f ? String(f.method || 'get').toLowerCase() : '', "
    "formaction: e.hasAttribute('formaction') || e.hasAttribute('formmethod'), "
    "href: String(e.getAttribute('href') || ''), "
    "onclick: String(e.getAttribute('onclick') || ''), "
    "target: String(e.getAttribute('target') || ''), "
    "dialog: !!d, formInDialog: !!d && (!f || (d.contains(f) && !(viaLandmark && d === f))), "
    "dialogIsForm: !!d && viaLandmark && d === f, "
    "containerSize: d ? d.querySelectorAll('*').length : 0, "
    "dialogControls: names, dialogComplete: complete, dialogLandmark: viaLandmark}; }"
)


class _DeadlineExpired(BrowserActionError):
    """A `_deadline` ran out: the page did not answer in time (as opposed to refusing)."""


@contextlib.contextmanager
def _deadline(
    seconds: float, what: str, on_fire: Callable[[], None] | None = None
) -> Iterator[None]:
    """Fail with a `BrowserActionError` when the block runs longer than `seconds`.

    Page evaluations through Playwright have no timeout of their own, so a page that hangs (or
    a redirect that never settles) would block a command for good. This uses a timer signal,
    which only works in the main thread of a POSIX process; elsewhere the block runs unbounded,
    as it always did. After an expiry the caller should close the connection rather than reuse
    it: whether the page did what was asked is not known. `on_fire` runs inside the alarm
    handler itself, before the error is raised, so a caller can drop the connection even when a
    broad `except` inside the block swallows the error and cleanup would otherwise wait on it.
    """
    if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    nearer, _ = signal.getitimer(signal.ITIMER_REAL)
    if 0 < nearer < seconds:  # an outer deadline that is nearer than this one still applies
        outer = signal.getsignal(signal.SIGALRM)
        inside = [True]

        def chained(signum: int, frame: Any) -> None:
            # The outer alarm is what fires, so this block's cut runs here, inside the alarm
            # handler, before the outer error is raised: a broad `except` in the block that
            # swallows that error cannot skip it, as with this block's own bound.
            if inside[0] and on_fire is not None:
                with contextlib.suppress(Exception):
                    on_fire()
            if callable(outer):
                outer(signum, frame)

        if on_fire is None:
            yield
            return
        signal.signal(signal.SIGALRM, chained)
        try:
            yield
        finally:
            inside[0] = False
            signal.signal(signal.SIGALRM, outer if outer is not None else signal.SIG_DFL)
        return

    live = [True]
    fired = [False]
    started = time.monotonic()

    def expired(signum: int, frame: Any) -> None:
        if not live[0]:  # the block already ended: a late alarm must not raise outside it
            return
        fired[0] = True  # a broad `except` inside the block may swallow what is raised below
        if on_fire is not None:
            with contextlib.suppress(Exception):
                on_fire()
        raise _DeadlineExpired(message())

    def message() -> str:
        return (
            f"Expected to {what} within {seconds:g} seconds, got no answer from the page; "
            "the action may or may not have happened, so look at the page before repeating it"
        )

    previous = signal.signal(signal.SIGALRM, expired)
    remaining, interval = signal.getitimer(signal.ITIMER_REAL)
    signal.setitimer(signal.ITIMER_REAL, max(seconds, 0.001))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)  # first: a late alarm cannot skip the restore
        live[0] = False
        signal.signal(signal.SIGALRM, previous if previous is not None else signal.SIG_DFL)
        if remaining > 0:  # an outer timer keeps what is left of its time
            left = max(remaining - (time.monotonic() - started), 0.001)
            signal.setitimer(signal.ITIMER_REAL, left, interval)
    if fired[0]:  # the alarm went off but something inside the block swallowed the error
        raise _DeadlineExpired(message())


#: The deadline helper and its error, for a caller that bounds a whole command (#1042).
DEADLINE_SLACK_S = _DEADLINE_SLACK_S
deadline = _deadline
DeadlineExpired = _DeadlineExpired


class _NeverRaised(Exception):
    """Stands in for Playwright's error type when it cannot be imported; nothing raises it."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: `/json/version` must answer from the endpoint itself."""

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


def _log_swallowed(request: Any) -> None:
    """Append what the safety net swallowed to the file `BLUMKIN_BROWSER_NET_LOG` names.

    A diagnostic for a click that seems to do nothing: the method, the host, the last part of
    the path (no `;parameters`, no query string, no body, no header), the resource type and
    whether it was a navigation and from a child frame. Off unless set; a new file is created
    private (mode 0600), and a failure to write is ignored.
    """
    target = os.environ.get("BLUMKIN_BROWSER_NET_LOG")
    if not target:
        return
    try:
        parts = urlsplit(str(request.url))
        path = parts.path.split(";", 1)[0][-120:]
        navigation = request.is_navigation_request()
        child = request.frame.parent_frame is not None
        line = (
            f"{request.method} {parts.hostname}{path} {request.resource_type} "
            f"nav={navigation} frame={child}\n"
        )
        descriptor = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError, ValueError, _playwright_error():
        return


def _abort_every_write(route: Any) -> bool:
    """Strict mode: swallow any request that writes, navigation or background; pass the rest.

    Returns whether the request was swallowed.

    Reads (GET, HEAD) and the OPTIONS preflight carry no form data and go through; the write
    that follows a preflight is the one answered with an empty `204`, so the server never
    receives it. The page may think it succeeded, which is why this is for simple forms only.
    """
    if route.request.method in _READ_METHODS:
        route.continue_()
        return False
    _log_swallowed(route.request)
    route.fulfill(status=204)
    return True


def _navigation_net(
    page: Any, uploading: Callable[[], bool], on_pass: Callable[[], None] | None = None
) -> Callable[[Any], bool]:
    """The safety net for form posts, which lets a file upload's frame post through.

    While an `upload` runs, every multipart POST from a child frame to the page's own host is
    let through: Oracle ADF sends the chosen file that way, in two posts, and answering either
    with an empty `204` leaves the page waiting for an upload that never completes (found on a
    live draft report: with only the first let through, `AdfPage.PAGE.isSynchronizedWithServer`
    stayed false and the dialog's `OK` timed out). Every other write is swallowed as before,
    whatever the target, and so is a post from the main page, a post that is not multipart, or
    one made while nothing uploads.
    """

    def handler(route: Any) -> bool:
        request = route.request
        if uploading() and _is_frame_post_to_page_host(request, page):
            if on_pass is not None:
                on_pass()
            route.continue_()
            return False
        return _abort_non_get_navigation(route)

    return handler


def _is_detached(exc: Exception) -> bool:
    """Whether Playwright says the element left the DOM (the page re-rendered it)."""
    return "not attached to the DOM" in str(exc)


def _is_frame_post_to_page_host(request: Any, page: Any) -> bool:
    if request.method != "POST" or not request.is_navigation_request():
        return False
    kind = str((request.headers or {}).get("content-type", "")).casefold()
    if not kind.startswith("multipart/form-data"):
        return False
    if request.frame.parent_frame is None:
        return False
    host = urlsplit(str(request.url)).hostname
    return bool(host) and host == urlsplit(str(page.url)).hostname


def _abort_non_get_navigation(route: Any) -> bool:
    """Swallow a page navigation that is not a GET (a form POST); let everything else through.

    Returns whether the request was swallowed.

    The request is answered with an empty `204 No Content`, which tells the browser to stay
    on the current page. Aborting it instead would replace the page with an error page and
    lose whatever the user had filled in.
    """
    request = route.request
    if request.is_navigation_request() and request.method not in ("GET", "HEAD"):
        _log_swallowed(request)
        route.fulfill(status=204)
        return True
    route.continue_()
    return False


def _remembering_writes(
    handler: Callable[[Any], bool | None],
    pages: dict[Any, int],
    write_hosts: dict[Any, set[str]] | None = None,
) -> Callable[[Any], None]:
    """Wrap a net so the page of every write it sees is counted, for the cancel at detach.

    The host the page was on at that moment is kept too, in `write_hosts`, but only for a
    write the net actually swallowed (a background request it let through leaves nothing
    pending): the cancel must know whether a swallowed write's document can still be there
    (the page was on a sign-in host) or was left when the page moved on.
    """

    def wrapped(route: Any) -> None:
        page = None
        try:
            request = route.request
            if request.method not in _READ_METHODS:
                page = request.frame.page
                pages[page] = pages.get(page, 0) + 1
        except AttributeError, _playwright_error():
            page = None
        swallowed = handler(route)
        if swallowed and page is not None and write_hosts is not None:
            with contextlib.suppress(AttributeError, _playwright_error()):
                write_hosts.setdefault(page, set()).add(_web_host(str(page.url)))

    return wrapped


def _sign_in_handler(
    is_sign_in_host: Callable[[str], bool],
    is_task_host: Callable[[str], bool] | None = None,
) -> Callable[[Any], None]:
    """A route handler that continues sign-in traffic and hands everything else on."""

    def host_of(address: str) -> str:
        parts = urlsplit(address)
        return (parts.hostname or "") if parts.scheme in ("http", "https") else ""

    def handler(route: Any) -> None:
        request = route.request
        try:
            origin = host_of(str(request.frame.url))
        except Exception:  # a detached frame has no address; treat it as not a sign-in page
            origin = ""
        target = host_of(str(request.url))
        if is_sign_in_host(target):
            route.continue_()
            return
        top_level = False
        if is_task_host is not None:
            try:
                top_level = (
                    bool(request.is_navigation_request()) and request.frame.parent_frame is None
                )
            except Exception:  # a detached frame: treat it as top level, the safer reading
                top_level = True
        if (
            origin
            and is_sign_in_host(origin)
            and not (top_level and is_task_host is not None and not is_task_host(target))
        ):
            route.continue_()
        else:
            route.fallback()

    return handler


def _count(value: Any) -> int:
    """A count read from the page, 0 when it is not a plain whole number."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _driver_for(
    browser: Any,
    playwright: Any,
    *,
    endpoint: str,
    existing_frames: Any,
    open_page: bool,
    read_existing_frames: bool,
    timeout_s: float,
) -> PlaywrightDriver:
    try:
        contexts = list(browser.contexts)
        if not contexts:
            raise BrowserProtocolError(f"Expected a browser context at {endpoint}, got none")
        page = _first_page(contexts[0], endpoint, timeout_s, open_page=open_page)
        page.set_default_timeout(timeout_s * 1000)
    except BaseException:
        with contextlib.suppress(_playwright_error(), _DeadlineExpired):
            with _deadline(_ATTACH_CLEANUP_S, "close the browser connection"):
                browser.close()
        raise
    if existing_frames is None and read_existing_frames:
        existing_frames = _existing_frames_for(endpoint, page, timeout_s)
    return PlaywrightDriver(
        browser=browser,
        page=page,
        playwright=playwright,
        timeout_s=timeout_s,
        existing_frames=existing_frames,
    )


def _first_page(context: Any, endpoint: str, timeout_s: float, *, open_page: bool = True) -> Any:
    """The first open page, opening a blank one when the browser has none.

    With `open_page` off a browser without a page is reported (`BrowserNoPageError`), not
    changed.

    A browser started with no page (or whose last tab was closed) cannot always make one
    through the attached context ("Browser context management is not supported"); DevTools can,
    over its own loopback endpoint, so that is tried next, waiting through Playwright for the
    new page to be reported (a plain sleep would never let the event arrive) before giving up
    with a clear error.
    """
    pages = list(context.pages)
    if pages:
        return pages[0]
    if not open_page:
        raise BrowserNoPageError(
            f"Expected an open page in the browser at {endpoint}, got none (not opening one)"
        )
    try:
        return context.new_page()
    except _playwright_error():
        pass
    probe_ms = min(timeout_s, _DISCOVERY_TIMEOUT_S) * 1000
    try:
        # The wait is set up before the tab is requested, so the event cannot be missed.
        with context.expect_event("page", timeout=probe_ms) as waiting:
            with contextlib.suppress(OSError, ValueError):
                _open_blank_target(endpoint, probe_ms / 1000)
        return waiting.value
    except _playwright_error():
        pages = list(context.pages)
        if pages:
            return pages[0]
    raise BrowserNoPageError(
        f"Expected an open page in the browser at {endpoint}, got none and could not open one"
    )


def _existing_frames_for(endpoint: str, page: Any, timeout_s: float) -> Any:
    """The source of frames Playwright cannot see on `page`, read over their own sockets."""
    from blumkin.browser.cdpws import CdpSocket, ExistingFrames, RawFrameError

    sessions: list[Any] = []

    def frame_ids(tree: Mapping[str, Any]) -> set[str]:
        ids = {str(tree["frame"]["id"])}
        for child in tree.get("childFrames", []):
            ids |= frame_ids(child)
        return ids

    def page_frame_ids() -> set[str]:
        """The ids of the frames Playwright's own connection can name on the page."""
        try:
            if not sessions:
                sessions.append(page.context.new_cdp_session(page))
            return frame_ids(sessions[0].send("Page.getFrameTree")["frameTree"])
        except (_playwright_error(), KeyError, TypeError) as exc:
            raise RawFrameError(f"Expected the page's frame tree, got {exc}") from exc

    def detach() -> None:
        for session in sessions:
            with contextlib.suppress(_playwright_error()):
                session.detach()

    probe_s = min(timeout_s, _DISCOVERY_TIMEOUT_S)
    return ExistingFrames(
        endpoint_port=urlsplit(endpoint).port or 0,
        evaluate_timeout_s=timeout_s,
        fetch_targets=lambda: _fetch_targets(endpoint, probe_s),
        on_close=detach,
        open_socket=lambda ws_url: CdpSocket.connect(ws_url, timeout_s=probe_s),
        page_frame_ids=page_frame_ids,
    )


def _detach_new(profile: BrowserProfile, session: BrowserSession) -> None:
    """Undo the registration this attempt added when its connection failed (best effort)."""
    with contextlib.suppress(OSError, ProfileBusyError), attach_lock(profile.path):
        current = read_session(profile.path)
        if current is not None and current.pid == session.pid:
            detach_task(profile.path, session, profile.task)


def _attach_to_shared(profile: BrowserProfile, session: BrowserSession) -> bool:
    """Record that this task uses the shared browser, so another task's `close` leaves it open.

    Returns whether this call added the task (it was not already recorded).

    Every task command connects through `attach`, so a task that only runs `goto` or `fill` on a
    browser another task launched is attached as well. A diagnostic (`register=False`) is not.
    """
    with attach_lock(profile.path):
        already = profile.task in attached_tasks(profile.path, session)
        record_attached(profile.path, session, profile.task)
    return not already


def _fetch_targets(endpoint: str, timeout_s: float) -> list[dict[str, Any]]:
    """Read `/json/list` from a loopback DevTools endpoint: every target Chrome knows."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects)
    with opener.open(f"{endpoint}/json/list", timeout=timeout_s) as response:
        data = json.load(response)
    if not isinstance(data, list):
        raise ValueError(f"Expected a JSON list from /json/list, got {type(data).__name__}")
    return [item for item in data if isinstance(item, dict)]


def _open_blank_target(endpoint: str, timeout_s: float) -> None:
    """Ask a loopback DevTools endpoint to open a blank tab (`PUT /json/new`)."""
    _require_loopback_endpoint(endpoint)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects)
    request = urllib.request.Request(f"{endpoint}/json/new?about:blank", method="PUT")
    with opener.open(request, timeout=timeout_s):
        pass


def _fetch_version(endpoint: str, timeout_s: float) -> dict[str, Any]:
    """Read `/json/version` from a loopback DevTools endpoint (validated by the caller)."""
    # An empty ProxyHandler: the DevTools endpoint is on this machine, so never send the
    # request through a proxy named in the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects)
    with opener.open(f"{endpoint}/json/version", timeout=timeout_s) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object from /json/version, got {type(data).__name__}")
    return data


def field_display(read_back: str) -> str:
    """A field's value as one cleaned, shortened line, for showing the caller."""
    return _clean(read_back, 200)


def field_matches(read_back: str, wanted: str) -> bool:
    """Whether a field holds what was set: the whole values, with whitespace collapsed."""
    return " ".join(read_back.split()) == " ".join(wanted.split())


def _is_timeout(exc: BaseException) -> bool:
    """Whether a Playwright error is a timeout (a field that never appeared)."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        return False
    return isinstance(exc, PlaywrightTimeout)


def _clean(text: str, limit: int) -> str:
    """Page-supplied text as one printable line of at most `limit` characters."""
    printable = "".join(char if char.isprintable() else " " for char in text)
    return " ".join(printable.split())[:limit]


def _inspect_word(text: str, fallback: str) -> str:
    """`text` when it is one plain lowercase token, otherwise `fallback` (empty stays empty).

    A tag, an input type or a role comes from the page, so it is kept only when it cannot carry a
    sentence: a custom element's name or a `role` attribute holding words is never passed on.
    """
    if not text:
        return ""
    return text if _INSPECT_WORD.fullmatch(text) else fallback


def _option_key(text: str) -> str:
    """A dropdown option or typed value in the form they are compared in."""
    return re.sub(r"[\W_]+", "", text.casefold())


def _printable(text: str) -> str:
    """`text` without its control, bidirectional and other unprintable characters."""
    return "".join(ch for ch in text if ch.isprintable())


def _playwright_error() -> type[Exception]:
    """Playwright's error type, imported on first use so `blumkin` starts without Playwright.

    Any failure resolving the class (missing install, blocked import, broken
    package) returns :class:`_NeverRaised` so callers can still surface the
    original error and run cleanup without the lookup replacing it.
    """
    try:
        from playwright.sync_api import Error
    except Exception:
        return _NeverRaised
    return Error


def _raw_frame_error() -> type[Exception]:
    """The error a frame read over its own socket raises (imported on use: no import cycle)."""
    from blumkin.browser.cdpws import RawFrameError

    return RawFrameError


def _report_headings(headings: Sequence[str]) -> Sequence[str]:
    """The headings a settled page reports: the first, then the last ones when there are many.

    The first is the page's own; a popup is appended to the page late, so the tail is kept
    rather than cut, and the popup's heading survives on a page with many section titles.
    """
    if len(headings) <= HEADINGS_REPORTED:
        return headings
    return [headings[0], *headings[-(HEADINGS_REPORTED - 1) :]]


def _require_loopback_endpoint(endpoint: str) -> None:
    problem = (
        f"Expected a loopback http DevTools endpoint (http://127.0.0.1:PORT), got {endpoint!r}"
    )
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError as exc:
        raise BrowserAttachError(problem) from exc
    if (
        parts.scheme != "http"
        or parts.hostname not in ("127.0.0.1", "::1")
        or parts.username is not None
        or parts.password is not None
        or port is None
        or not 1 <= port <= 65535
    ):
        raise BrowserAttachError(problem)


def _require_loopback_websocket(version: dict[str, Any], endpoint: str) -> str:
    """Return the advertised WebSocket URL once it is proven to be on the endpoint's loopback
    host and port. The caller connects to this exact URL, so the answer that was checked is
    the one that is used (Playwright would otherwise look `/json/version` up a second time)."""
    advertised = str(version.get("webSocketDebuggerUrl") or "")
    wanted = urlsplit(endpoint)
    problem = (
        f"Expected the DevTools WebSocket on {wanted.hostname}:{wanted.port}, got {advertised!r}"
    )
    try:
        parts = urlsplit(advertised)
        port = parts.port
    except ValueError as exc:
        raise BrowserAttachError(problem) from exc
    if parts.scheme != "ws" or parts.hostname != wanted.hostname or port != wanted.port:
        raise BrowserAttachError(problem)
    return advertised


def _sync_playwright() -> Any:
    """Start-up handle for Playwright's sync API, imported only when a browser command runs."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        # ImportError for a missing package; SyntaxError / other Exception for a
        # damaged install - both need reinstall guidance, not "browser not running".
        raise BrowserDependencyError(
            f"Expected the playwright package to be importable, got {exc}; "
            "run `uv sync --reinstall-package playwright` in the blumkin clone "
            "(or `uv tool install -e . --reinstall` / "
            "`uv tool upgrade blumkin --reinstall-package playwright`) "
            "to restore it, then retry the browser command"
        ) from exc
    return sync_playwright()


def _watch(page: Any, seconds: float) -> tuple[RequestEntry, ...]:
    """Listen to `page`'s network events for `seconds` and say what its requests did.

    Only a request whose start was seen counts, so one already in flight when the watch began
    is not attributed to it; a request still unanswered at the end is reported `pending`. The
    listeners are removed whatever happens.
    """
    started: dict[Any, float] = {}
    seen: collections.deque[RequestEntry] = collections.deque(maxlen=_MAX_REQUESTS)

    def on_request(request: Any) -> None:
        started[request] = time.monotonic()

    def finish(request: Any, status: int, outcome: str) -> None:
        began = started.pop(request, None)
        if began is not None:
            seen.append(_watched_entry(request, status, outcome, began))

    def on_response(response: Any) -> None:
        finish(response.request, int(response.status), "")

    def on_failed(request: Any) -> None:
        finish(request, 0, "failed")

    listeners = (("request", on_request), ("response", on_response), ("requestfailed", on_failed))
    for name, callback in listeners:
        page.on(name, callback)
    try:
        page.wait_for_timeout(round(seconds * 1000))
    finally:
        for name, callback in listeners:
            with contextlib.suppress(_playwright_error()):
                page.remove_listener(name, callback)
    pending = [
        _watched_entry(request, 0, "pending", began)
        for request, began in sorted(started.items(), key=lambda item: item[1])
    ]
    return (*seen, *pending)[-_MAX_REQUESTS:]


def _watched_entry(request: Any, status: int, outcome: str, began: float) -> RequestEntry:
    """One watched request as an entry, its text fields kept to plain tokens."""
    kind = str(getattr(request, "resource_type", "") or "")
    method = str(getattr(request, "method", "") or "").upper()
    return RequestEntry(
        kind=kind if _INSPECT_KIND.fullmatch(kind) else "other",
        method=method if _INSPECT_METHOD.fullmatch(method) else "OTHER",
        ms=max(0, round((time.monotonic() - began) * 1000)),
        outcome=outcome,
        status=max(0, status),
        url=str(getattr(request, "url", "")),
    )


def _web_host(url: str) -> str:
    """The host of an http(s) address, else "" (about:, data:, blob:, ftp: and the like)."""
    parts = urlsplit(url)
    return (parts.hostname or "") if parts.scheme in ("http", "https") else ""


def _all_addressed(addresses: Sequence[str]) -> bool:
    """True when there is at least one frame and every frame has a web address."""
    return bool(addresses) and all(_web_host(address) for address in addresses)
