"""The task instance ledger: what has been filed for one run of a browser task (issue #488).

An instance is a task plus a key (this pay period's time sheet, that trip's expense report).
Its state is an append-only journal of JSON lines under
`<config dir>/browser-tasks/<task>/<instance>/journal.jsonl`, so the question "what is filed
so far?" has an answer that survives a restarted session. Each item (a day, a receipt) goes
staged, then filled, then verified (read back from the page) or failed; a failed item can be
staged again. The ledger behaves like a transaction that accumulates changes until the user
submits: recording that the user submitted is its own explicit call and nothing infers it.

Entries are appended under an exclusive lock with one write and an fsync, so concurrent
writers cannot interleave and a crash leaves at most a torn last line. A reader ignores a
torn last line, and the next writer cuts it off; a damaged line anywhere else is an error
rather than a silently skipped one. The journal holds identifiers, states, model versions and
file hashes, plus the short notes of the decisions and answers (one line each; a best-effort
check refuses the common ways of writing an amount and instruction-like wording, and the rule
stays the writer's: never an amount), never a field value or a path (the report's total is
therefore recorded only as "confirmed with the user", never as an amount). It is kept private
(`0700` directories, `0600` file).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from blumkin.browser.profiles import BrowserProfileError, ensure_private_dir, validate_task_name
from blumkin.prompt_injection import scan_for_injection

#: Why a person leaves an item out of the report: fixed words, never free text.
EXCLUDE_REASONS = ("duplicate", "not-an-expense", "other", "personal")


class ItemKind(StrEnum):
    """What kind of thing is being filed."""

    DAY = "day"
    RECEIPT = "receipt"


@dataclass(frozen=True, slots=True)
class ItemRecord:
    """One item as the journal last left it."""

    at: str
    item: str
    kind: ItemKind
    model_version: int | None
    sha256: str | None
    state: ItemState
    # Receipt filed from a best reading with a low-confidence field (issue #504). A flag
    # only: the journal never holds the reading itself. None means never recorded.
    low_confidence: bool | None = None
    #: Where a flow stopped part way for this staged item: the flow and the step to go on from
    #: (see `record_resume`). Any later change of the item's state clears it.
    resume_flow: str | None = None
    resume_step: int | None = None
    #: The stop was a timeout: the step may have taken effect, so even a stop at step 1 refuses a
    #: plain re-run (a step that was definitely not made does not).
    resume_unsure: bool = False
    #: Why an `excluded` item was left out, one of `EXCLUDE_REASONS` (never free text).
    excluded_reason: str | None = None
    #: The hashes of the other files that support this receipt (the invoice is `sha256`, a
    #: payment screenshot is one of these), in the order they were given (issue #932).
    also_sha256: tuple[str, ...] = ()


class ItemState(StrEnum):
    """Where an item is: staged, filled into the form, then verified or failed.

    `excluded` is the person's decision to leave the item out of the report (a duplicate, for
    example): nothing stages or applies it again until `include_item` takes it back.
    """

    EXCLUDED = "excluded"
    STAGED = "staged"
    FILLED = "filled"
    VERIFIED = "verified"
    FAILED = "failed"


class LedgerError(ValueError):
    """A name, a state change or a journal is not acceptable."""


class LedgerClosedError(LedgerError):
    """The instance was submitted or discarded, so it takes no more entries."""


class LedgerJournalError(LedgerError):
    """The journal is damaged somewhere other than a torn last line."""


class LedgerNotFoundError(LookupError):
    """The task has no such instance."""


@dataclass(frozen=True, slots=True)
class LedgerStatus:
    """The folded state of one instance."""

    expected: Mapping[ItemKind, int]
    instance: str
    items: tuple[ItemRecord, ...]
    phase: Phase
    task: str
    decisions: tuple[DecisionRecord, ...] = ()
    report: ReportRecord | None = None
    session: SessionRecord | None = None

    def open_decisions(self) -> tuple[DecisionRecord, ...]:
        """The questions still waiting for an answer, oldest first."""
        return tuple(d for d in self.decisions if d.answer is None)

    def on_server(self) -> tuple[ItemRecord, ...]:
        """Items filled into the form and read back from the page."""
        return tuple(i for i in self.items if i.state is ItemState.VERIFIED)

    def local_only(self) -> tuple[ItemRecord, ...]:
        """Items staged or filled but not (yet) read back: nothing confirms them on the server."""
        return tuple(i for i in self.items if i.state in (ItemState.STAGED, ItemState.FILLED))

    def resume_hint(self) -> str | None:
        """What to do to carry on a pending instance, or None when there is nothing to resume."""
        if self.phase is not Phase.OPEN or self.session is None:
            return None
        if self.session.outcome is not SessionOutcome.PENDING:
            return None
        report = self.report
        if report is not None and report.draft_saved:
            where = (
                f"reopen the saved report {report.report_id}"
                if report.report_id
                else "reopen the saved report"
            )
        elif report is not None and report.report_id:
            where = (
                f"look for report {report.report_id} on the server (no draft is recorded as "
                "saved), or start from the form"
            )
        else:
            where = "start from the form"
        return (
            f"pending: {where}, then reconcile the ledger with the page "
            f"(`blumkin browser ledger reconcile {self.task} {self.instance} ...`) before "
            "filing more"
        )

    def count(self, kind: ItemKind, state: ItemState) -> int:
        """How many items of `kind` are in `state`."""
        return sum(1 for i in self.items if i.kind is kind and i.state is state)

    def summary(self) -> str:
        """One line, for example `3 of 10 days filed, 4 receipts filed, not submitted`.

        More filed than expected reads `10 days filed (3 expected)`, not `10 of 3 days filed`.
        """
        parts: list[str] = []
        for kind in ItemKind:
            total = self.expected.get(kind)
            seen = any(i.kind is kind for i in self.items)
            if total is None and not seen:
                continue
            filed = self.count(kind, ItemState.VERIFIED)
            if total is None:
                parts.append(f"{filed} {_noun(kind, filed)} filed")
            elif filed > total:
                # More were filed than the plan said (the plan changed after `ledger begin`):
                # "10 of 3 days filed" reads as nonsense, so say what happened in words.
                parts.append(f"{filed} {_noun(kind, filed)} filed ({total} expected)")
            else:
                parts.append(f"{filed} of {total} {_noun(kind, total)} filed")
        if not parts:
            parts.append("nothing filed yet")
        pending = sum(1 for i in self.items if i.state in (ItemState.STAGED, ItemState.FILLED))
        failed = sum(1 for i in self.items if i.state is ItemState.FAILED)
        excluded = sum(1 for i in self.items if i.state is ItemState.EXCLUDED)
        if pending:
            parts.append(f"{pending} in progress")
        if failed:
            parts.append(f"{failed} failed")
        if excluded:
            parts.append(f"{excluded} excluded")
        waiting = len(self.open_decisions())
        if waiting:
            parts.append(f"{waiting} open decision{'' if waiting == 1 else 's'}")
        if self.report is not None:
            parts.append(_report_text(self.report))
        if self.session is not None:
            parts.append(f"session {self.session.outcome.value}")
        parts.append(_PHASE_TEXT[self.phase])
        return ", ".join(parts)


class Phase(StrEnum):
    """Whether the instance still accepts changes."""

    OPEN = "open"
    SUBMITTED = "submitted"
    DISCARDED = "discarded"


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """A question left for the person (`d1`, `d2`, ...), open until it is answered.

    The text and the answer are short single lines. The writer refuses the common ways of
    writing an amount and instruction-like wording, but that check is a heuristic: the rule
    (never an amount) stays the writer's. They are the person's and the agent's own notes, and
    still data to whoever reads them later.
    """

    at: str
    id: str
    text: str
    answer: str | None = None


@dataclass(frozen=True, slots=True)
class ReportRecord:
    """The report itself, as far as the ledger knows: its server-side id and whether a draft is
    saved there. Never an amount."""

    at: str
    #: A draft of the report is saved on the server.
    draft_saved: bool
    #: The report number the server gave it (an identifier, not a value from the form).
    report_id: str | None
    #: The user confirmed the report's total (the amount itself is never recorded).
    total_confirmed: bool


class SessionOutcome(StrEnum):
    """How a session on an instance ended: the trip is done, or the instance stays pending."""

    DONE = "done"
    PENDING = "pending"


@dataclass(frozen=True, slots=True)
class SessionRecord:
    at: str
    outcome: SessionOutcome


def attach_supporting(
    config_dir: Path,
    task: str,
    instance: str,
    kind: ItemKind,
    item: str,
    also_sha256: Sequence[str],
) -> ItemRecord:
    """Record the supporting files of a staged receipt that has none yet, and nothing else.

    A flow can pause after its first steps, so the files are on the ledger before it runs. The
    same files again are a no-op; any other list, or an item that is not staged, is refused.
    """
    _check_task(task)
    _check_instance(instance)
    also = _check_also(kind, None, also_sha256)
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "record supporting files")
        held = folded.items.get((kind, item))
        if held is None or held.state is not ItemState.STAGED:
            raise LedgerError(
                f"Expected a staged {kind.value} {item!r} to take supporting files, got "
                f"{'none' if held is None else held.state.value}"
            )
        _check_supporting(folded, held, item, held.state, None, also)
        if not also or held.also_sha256:
            return held
        _append(
            journal,
            {"event": "attach", "item": item, "kind": kind.value, "also_sha256": list(also)},
        )
        return replace(held, also_sha256=also)


def begin_instance(
    config_dir: Path,
    task: str,
    instance: str,
    *,
    expected: Mapping[ItemKind, int] | None = None,
) -> LedgerStatus:
    """Start an instance, optionally saying how many items of each kind to expect."""
    _check_task(task)
    _check_instance(instance)
    totals = _check_expected(expected or {})
    directory = _ensure_instance_dir(config_dir, task, instance)
    with _writing(directory) as journal:
        if _fold(_read(journal, task, instance), task, instance) is not None:
            raise LedgerError(
                f"Expected a new instance, got {instance!r} which already exists for task {task!r}"
            )
        _append(journal, {"event": "begin", "expected": {k.value: n for k, n in totals.items()}})
        _fsync_dir(directory)
        return _status(journal, task, instance)


def check_item_id(item: str) -> None:
    """Refuse an item id the ledger would refuse when the item is staged, writing nothing."""
    if not _ITEM.fullmatch(item):
        raise LedgerError(
            "Expected an item id of 1-64 lowercase letters, digits, '.', '_' or '-' starting "
            f"with a letter or digit, got {item!r}"
        )


def check_receipt_hash(kind: ItemKind, sha256: str | None) -> None:
    """Refuse a file hash the ledger would refuse when the item is staged, writing nothing."""
    if sha256 is not None and (kind is not ItemKind.RECEIPT or not _SHA256.fullmatch(sha256)):
        raise LedgerError(
            "Expected a sha256 of 64 lowercase hex digits for a receipt only, "
            f"got {sha256!r} for a {kind.value}"
        )


def check_supporting(
    config_dir: Path,
    task: str,
    instance: str,
    kind: ItemKind,
    item: str,
    *,
    sha256: str | None,
    also_sha256: Sequence[str],
) -> None:
    """Refuse supporting files the ledger would refuse, without writing anything.

    `apply` calls it before the browser is touched, so a bad list never gets as far as a step.
    """
    _check_task(task)
    _check_instance(instance)
    also = _check_also(kind, sha256, also_sha256)
    directory = _existing_instance_dir(config_dir, task, instance)
    # A new receipt's own file is checked too (it may be an excluded item's), though it has no
    # supporting files: `stage` refuses it in the same way.
    if directory is None or not (also or (kind is ItemKind.RECEIPT and sha256 is not None)):
        return
    with _reading(directory):
        folded = _fold(_read(directory / _JOURNAL_FILENAME, task, instance), task, instance)
    if folded is not None:
        _check_supporting(
            folded, folded.items.get((kind, item)), item, ItemState.FILLED, sha256, also
        )


def discard_instance(config_dir: Path, task: str, instance: str) -> LedgerStatus:
    """Close the instance as discarded; the journal is kept."""
    return _close(config_dir, task, instance, "discarded", "discard")


def exclude_item(
    config_dir: Path, task: str, instance: str, kind: ItemKind, item: str, reason: str
) -> LedgerStatus:
    """Record that the person deliberately left an item out, so no later session files it again.

    The item must already be in the ledger and not read back from the page (a verified item is
    on the server: delete it there first). `stage` and `apply` refuse an excluded item and its
    receipt file until `include_item` takes it back; `reason` is one of `EXCLUDE_REASONS`.
    """
    _check_task(task)
    _check_instance(instance)
    if reason not in EXCLUDE_REASONS:
        raise LedgerError(f"Expected a reason of {', '.join(EXCLUDE_REASONS)}, got {reason!r}")
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "exclude an item")
        held = folded.items.get((kind, item))
        if held is None or held.state in (ItemState.EXCLUDED, ItemState.VERIFIED):
            raise LedgerError(
                f"Expected a staged, filled or failed {kind.value} {item!r} to exclude, got "
                f"{'none' if held is None else held.state.value}"
            )
        _append(
            journal,
            {"event": "exclude", "item": item, "kind": kind.value, "reason": reason},
        )
        return _status(journal, task, instance)


def expect_items(
    config_dir: Path, task: str, instance: str, expected: Mapping[ItemKind, int]
) -> LedgerStatus:
    """Change how many items of each kind an open instance expects (the other kinds stay).

    Plans change while a period is worked: more days get staged than were expected at the
    start, and the instance would end at "10 days filed (3 expected)". The change is a journal
    entry of its own, so the history shows what was expected and when it changed.
    """
    _check_task(task)
    _check_instance(instance)
    if not expected:
        raise LedgerError("Expected at least one KIND=COUNT to change, got none")
    totals = _check_expected(expected)
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "change what is expected")
        _append(journal, {"event": "expect", "expected": {k.value: n for k, n in totals.items()}})
        return _status(journal, task, instance)


def record_resume(
    config_dir: Path,
    task: str,
    instance: str,
    kind: ItemKind,
    item: str,
    flow: str,
    step: int,
    *,
    unsure: bool = False,
) -> LedgerStatus:
    """Remember that a flow stopped part way for a staged item, and the step to go on from.

    A flow stops without failing the item when it hands a step to the person or a step's
    condition does not hold after the step was made. What was done is not undone, so running
    the flow again from its first step would repeat it: with this entry `ledger apply` refuses
    a plain re-run and names the step to resume from. The entry is cleared by the item's next
    change of state (filled, failed), and a later stop replaces it.
    """
    _check_task(task)
    _check_instance(instance)
    _check_resume(flow, step)
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "record where a flow stopped")
        held = folded.items.get((kind, item))
        if held is None or held.state is not ItemState.STAGED:
            raise LedgerError(
                f"Expected a staged {kind.value} {item!r} to record where a flow stopped, got "
                f"{'none' if held is None else held.state.value}"
            )
        _append(
            journal,
            {
                # A timeout has its own event name, so a blumkin from before it refuses the
                # journal outright, instead of reading it as a stop that is safe to repeat.
                "event": "resume_unsure" if unsure else "resume",
                "flow": flow,
                "item": item,
                "kind": kind.value,
                "step": step,
            },
        )
        return _status(journal, task, instance)


def include_item(
    config_dir: Path, task: str, instance: str, kind: ItemKind, item: str
) -> LedgerStatus:
    """Take an excluded item back: it is staged again, as if the person had changed their mind."""
    _check_task(task)
    _check_instance(instance)
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "include an item")
        held = folded.items.get((kind, item))
        if held is None or held.state is not ItemState.EXCLUDED:
            raise LedgerError(
                f"Expected an excluded {kind.value} {item!r} to include, got "
                f"{'none' if held is None else held.state.value}"
            )
        _append(journal, {"event": "include", "item": item, "kind": kind.value})
        return _status(journal, task, instance)


def instance_status(config_dir: Path, task: str, instance: str) -> LedgerStatus:
    """The folded state of one instance."""
    _check_task(task)
    _check_instance(instance)
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _reading(directory):
        return _status(directory / _JOURNAL_FILENAME, task, instance)


def list_instances(config_dir: Path, task: str) -> list[tuple[str, Phase]]:
    """The task's instances with their phase, sorted by name."""
    _check_task(task)
    root = config_dir / _STORE_DIRNAME / task
    if not root.is_dir() or root.is_symlink():
        return []
    found: list[tuple[str, Phase]] = []
    for child in sorted(root.iterdir()):
        if not _INSTANCE.fullmatch(child.name) or child.is_symlink() or not child.is_dir():
            continue
        with contextlib.suppress(LedgerNotFoundError):
            found.append((child.name, instance_status(config_dir, task, child.name).phase))
    return found


def mark_submitted(config_dir: Path, task: str, instance: str) -> LedgerStatus:
    """Record that the user submitted the form; nothing else ever infers it."""
    return _close(config_dir, task, instance, "submitted", "mark submitted")


def record_decisions(
    config_dir: Path, task: str, instance: str, texts: Sequence[str]
) -> LedgerStatus:
    """Keep questions for the person in the ledger, so the next session knows what is open.

    A text that is already an open decision is not recorded twice. Each text is one short
    line, with no amount and nothing that reads as an instruction, and an instance holds at
    most `_MAX_OPEN_DECISIONS` open at once (and `_MAX_DECISIONS` numbers over its life).
    """
    _check_task(task)
    _check_instance(instance)
    checked = [_check_note(text, "decision") for text in texts]
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "record a decision")
        waiting = {d.text for d in folded.decisions.values() if d.answer is None}
        fresh = list(dict.fromkeys(text for text in checked if text not in waiting))
        # Everything is checked before the first line is written: a refused call keeps nothing.
        if len(waiting) + len(fresh) > _MAX_OPEN_DECISIONS:
            raise LedgerError(
                f"Expected at most {_MAX_OPEN_DECISIONS} open decisions in an instance, got "
                f"{len(waiting) + len(fresh)}; answer some with `ledger decide` first"
            )
        count = len(folded.decisions)
        if count + len(fresh) > _MAX_DECISIONS:
            raise LedgerError(
                f"Expected an instance to use at most {_MAX_DECISIONS} decision numbers, got "
                "more (answered ones keep theirs); start a new instance"
            )
        for text in fresh:
            count += 1
            _append(journal, {"event": "decision", "id": f"d{count}", "text": text})
        return _status(journal, task, instance)


def record_item(
    config_dir: Path,
    task: str,
    instance: str,
    kind: ItemKind,
    item: str,
    state: ItemState,
    *,
    low_confidence: bool | None = None,
    model_version: int | None = None,
    sha256: str | None = None,
    also_sha256: Sequence[str] | None = None,
) -> ItemRecord:
    """Move one item to `state`; a receipt carries the SHA-256 of its file from the start.

    `also_sha256` lists the hashes of further files that support the same receipt. They are
    given while the receipt is staged (or when it is first staged), are recorded as their own
    `attach` entry, then stay as they are; a call that omits them keeps them, and verifying the
    receipt needs each one passed again.

    `low_confidence` marks a receipt filed from a best reading; a later call that omits it
    keeps the last recorded value.
    """
    _check_task(task)
    _check_instance(instance)
    if not _ITEM.fullmatch(item):
        raise LedgerError(
            "Expected an item id of 1-64 lowercase letters, digits, '.', '_' or '-' starting "
            f"with a letter or digit, got {item!r}"
        )
    if model_version is not None and (
        isinstance(model_version, bool) or not isinstance(model_version, int) or model_version < 1
    ):
        raise LedgerError(f"Expected a model version of 1 or more, got {model_version!r}")
    if sha256 is not None and (kind is not ItemKind.RECEIPT or not _SHA256.fullmatch(sha256)):
        raise LedgerError(
            "Expected a sha256 of 64 lowercase hex digits for a receipt only, "
            f"got {sha256!r} for a {kind.value}"
        )
    also = _check_also(kind, sha256, also_sha256)
    if low_confidence is not None and (
        kind is not ItemKind.RECEIPT or not isinstance(low_confidence, bool)
    ):
        raise LedgerError(
            f"Expected a boolean low_confidence for a receipt only, got {low_confidence!r} "
            f"for a {kind.value}"
        )
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "record an item")
        previous = folded.items.get((kind, item))
        attaching = bool(also) and (previous is None or not previous.also_sha256)
        _check_supporting(folded, previous, item, state, sha256, also)
        entry = _item_entry(kind, item, state, previous, model_version, sha256, low_confidence)
        attach = {"event": "attach", "item": item, "kind": kind.value, "also_sha256": list(also)}
        # A new item is written first and the files after it; for one that is already staged the
        # files go first, since they attach only while it is staged. A crash between the
        # two leaves a staged receipt that takes its files at its next move (`record filled`,
        # `apply` or `verify`).
        attach_first = previous is not None and previous.state is ItemState.STAGED
        if attaching and attach_first:
            _append(journal, attach)
        _append(journal, entry)
        if attaching and not attach_first:
            _append(journal, attach)
        return replace(
            _record(entry, _now()),
            also_sha256=also if attaching else (previous.also_sha256 if previous else ()),
        )


def record_report(
    config_dir: Path,
    task: str,
    instance: str,
    *,
    draft_saved: bool | None = None,
    report_id: str | None = None,
    total_confirmed: bool | None = None,
) -> LedgerStatus:
    """Record what is known of the report itself; a field left out keeps its last value.

    `report_id` is the number the server gave the report, `draft_saved` that a draft of it is
    saved there, `total_confirmed` that the user confirmed its total. Never an amount.
    """
    _check_task(task)
    _check_instance(instance)
    if report_id is not None and not _REPORT_ID.fullmatch(report_id):
        raise LedgerError(
            "Expected a report id of 1-64 letters, digits, '.', '_' or '-' starting with a "
            f"letter or digit, got {report_id!r}"
        )
    for name, value in (("draft_saved", draft_saved), ("total_confirmed", total_confirmed)):
        if value is not None and not isinstance(value, bool):
            raise LedgerError(f"Expected {name} to be true or false, got {value!r}")
    if report_id is None and draft_saved is None and total_confirmed is None:
        raise LedgerError(
            "Expected a report id, draft_saved or total_confirmed to record, got none"
        )
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "record the report")
        before = folded.report
        _append(
            journal,
            {
                "draft_saved": draft_saved
                if draft_saved is not None
                else (before.draft_saved if before else False),
                "event": "report",
                "report_id": report_id
                if report_id is not None
                else (before.report_id if before else None),
                "total_confirmed": total_confirmed
                if total_confirmed is not None
                else (before.total_confirmed if before else False),
            },
        )
        return _status(journal, task, instance)


def record_session(
    config_dir: Path, task: str, instance: str, outcome: SessionOutcome
) -> LedgerStatus:
    """Record how the session ended: the trip is `done`, or the instance stays `pending`."""
    _check_task(task)
    _check_instance(instance)
    if not isinstance(outcome, SessionOutcome):
        raise LedgerError(f"Expected a session outcome of done or pending, got {outcome!r}")
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "close the session")
        _append(journal, {"event": "session", "outcome": outcome.value})
        return _status(journal, task, instance)


def resolve_decision(
    config_dir: Path, task: str, instance: str, decision_id: str, answer: str
) -> LedgerStatus:
    """Answer an open decision, in a short line of the person's words (no amount)."""
    _check_task(task)
    _check_instance(instance)
    if not _DECISION_ID.fullmatch(decision_id):
        raise LedgerError(f"Expected a decision id such as d1, got {decision_id!r}")
    checked = _check_note(answer, "answer")
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, "answer a decision")
        held = folded.decisions.get(decision_id)
        if held is None or held.answer is not None:
            raise LedgerError(
                f"Expected an open decision {decision_id!r} to answer, got "
                f"{'none' if held is None else 'one that is already answered'}"
            )
        _append(journal, {"answer": checked, "event": "decided", "id": decision_id})
        return _status(journal, task, instance)


def _append(journal: Path, entry: dict[str, Any]) -> None:
    """Write one entry after cutting off a torn last line; the lock is held."""
    fd = os.open(journal, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        data = _read_fd(fd)
        complete = data[: data.rfind(b"\n") + 1]
        if len(complete) != len(data):
            os.ftruncate(fd, len(complete))
        seq = complete.count(b"\n") + 1
        line = json.dumps({"at": _now(), "seq": seq, **entry}, sort_keys=True) + "\n"
        payload = line.encode("utf-8")
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_note(text: Any, what: str) -> str:
    """A decision or an answer: one short printable line, refused when it looks like an amount
    or reads as an instruction (both best-effort, not a guarantee).

    The amount check and the scan are the writer's only: the fold checks the shape alone, so a
    journal never becomes unreadable because a later blumkin scans differently.
    """
    if not isinstance(text, str) or not text.strip():
        raise LedgerError(f"Expected a {what} of some text, got a blank one")
    line = text.strip()
    if len(line) > _MAX_NOTE or not line.isprintable():
        raise LedgerError(
            f"Expected a {what} of one printable line of at most {_MAX_NOTE} characters, got "
            "one that is longer or has a line break or control character"
        )
    if _AMOUNT.search(line):
        raise LedgerError(
            f"Expected a {what} with no amount (a number with cents or a currency sign), got "
            "one; describe it without the figure instead (a date as 2026-11-09, a time as 14:30)"
        )
    if scan_for_injection(line, location=what).matched:
        raise LedgerError(f"Expected a {what} that reads as a note, got instruction-like wording")
    return line


def _check_resume(flow: Any, step: Any) -> None:
    """Refuse a flow name that is not a logical name or a step outside a flow's length."""
    if not isinstance(flow, str) or not _FLOW_NAME.fullmatch(flow):
        raise LedgerError(f"Expected a flow name of lowercase words, got {flow!r}")
    if isinstance(step, bool) or not isinstance(step, int) or not 1 <= step <= _MAX_STEP:
        raise LedgerError(f"Expected a step to resume from between 1 and {_MAX_STEP}, got {step!r}")


def _check_also(
    kind: ItemKind, sha256: str | None, also_sha256: Sequence[str] | None
) -> tuple[str, ...]:
    """The supporting hashes as a tuple: a receipt only, each valid, none repeated."""
    if also_sha256 is None:
        return ()
    also = tuple(also_sha256)
    if also and (
        kind is not ItemKind.RECEIPT
        or isinstance(also_sha256, str)
        or not all(isinstance(h, str) and _SHA256.fullmatch(h) for h in also)
        or len({*also, *([] if sha256 is None else [sha256])})
        != len(also) + (0 if sha256 is None else 1)
    ):
        raise LedgerError(
            "Expected also_sha256 to be distinct 64-digit lowercase hex hashes, other than the "
            f"receipt's own, for a receipt only, got {list(also)!r} for a {kind.value}"
        )
    return also


def _check_expected(expected: Mapping[ItemKind, int]) -> dict[ItemKind, int]:
    checked: dict[ItemKind, int] = {}
    for kind, total in expected.items():
        if isinstance(total, bool) or not isinstance(total, int) or not 1 <= total <= _MAX_EXPECTED:
            raise LedgerError(
                f"Expected a total of 1-{_MAX_EXPECTED} {kind.value} items, got {total!r}"
            )
        checked[ItemKind(kind)] = total
    return checked


def _check_instance(instance: str) -> None:
    if not _INSTANCE.fullmatch(instance):
        raise LedgerError(
            "Expected an instance name of 1-64 lowercase letters, digits, '-' or '_' starting "
            f"and ending with a letter or digit, got {instance!r}"
        )


def _check_supporting(
    folded: _Folded,
    previous: ItemRecord | None,
    item: str,
    state: ItemState,
    sha256: str | None,
    also: tuple[str, ...],
) -> None:
    """The rules for a receipt's supporting files against what the journal already holds."""
    held = previous.also_sha256 if previous else ()
    new_files = {*also, *([sha256] if previous is None and sha256 is not None else [])}
    if new_files and (previous is None or not held):
        for other in folded.items.values():
            if other.state is ItemState.EXCLUDED and new_files & {other.sha256, *other.also_sha256}:
                raise LedgerError(
                    f"Expected a receipt file that was not excluded, got the file of "
                    f"{other.item!r} (excluded: {other.excluded_reason}); run `ledger include` "
                    "for it first if the person changed their mind"
                )
    primary = sha256 if sha256 is not None else (previous.sha256 if previous else None)
    if primary in also:
        raise LedgerError(
            f"Expected also_sha256 of {item!r} to differ from the receipt's own sha256, got the "
            "same hash"
        )
    if also and set(also) != set(held):
        if held or (
            previous is not None and previous.state not in (ItemState.STAGED, ItemState.FAILED)
        ):
            raise LedgerError(
                f"Expected the also_sha256 of {item!r} to stay as recorded, got "
                f"{'another list' if held else 'new files'}; supporting files are given while "
                "the receipt is staged (or staged again after a failure)"
            )
    if state is ItemState.VERIFIED and held and set(held) != set(also):
        raise LedgerError(
            f"Expected {item!r} to be verified with each of its {len(held)} supporting files "
            f"confirmed on the page (pass each with also_sha256), got {len(set(also))}"
        )


def _check_task(task: str) -> None:
    try:
        validate_task_name(task)
    except BrowserProfileError as exc:
        raise LedgerError(str(exc)) from exc


def _close(config_dir: Path, task: str, instance: str, event: str, action: str) -> LedgerStatus:
    _check_task(task)
    _check_instance(instance)
    directory = _existing_instance_dir(config_dir, task, instance)
    if directory is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    with _writing(directory) as journal:
        folded = _fold(_read(journal, task, instance), task, instance)
        if folded is None:
            raise LedgerNotFoundError(
                f"Expected an instance {instance!r} of task {task!r}, got none"
            )
        _require_open(folded, action)
        _append(journal, {"event": event})
        return _status(journal, task, instance)


def _ensure_instance_dir(config_dir: Path, task: str, instance: str) -> Path:
    try:
        path = config_dir
        for part in (_STORE_DIRNAME, task, instance):
            path = ensure_private_dir(path / part)
    except BrowserProfileError as exc:
        raise LedgerError(str(exc)) from exc
    return path


def _existing_instance_dir(config_dir: Path, task: str, instance: str) -> Path | None:
    path = config_dir / _STORE_DIRNAME / task / instance
    if path.is_symlink():
        raise LedgerError(f"Expected a real directory at {path}, got a symlink")
    return path if path.is_dir() else None


def _fold(data: bytes, task: str, instance: str) -> _Folded | None:
    """The state the journal describes, or None when it holds no `begin` yet."""
    folded: _Folded | None = None
    lines = data.split(b"\n")
    complete = lines[:-1]  # the last piece has no newline: empty, or a torn write
    for number, raw in enumerate(complete, start=1):
        try:
            entry = json.loads(raw, parse_constant=_no_constants)
            if not isinstance(entry, dict):
                raise ValueError("not an object")
            if entry.get("seq") != number:
                raise ValueError("out of sequence")
            folded = _apply(folded, entry)
        except (ValueError, KeyError, TypeError, LedgerError) as exc:
            newer = (
                "; an event this blumkin does not know can come from a newer blumkin that "
                "wrote this journal"
                if str(exc) == "unknown event"
                else ""
            )
            raise LedgerJournalError(
                f"Expected a valid journal entry on line {number} of the journal for "
                f"{task!r}/{instance!r}, got {type(exc).__name__}{newer}"
            ) from exc
    return folded


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _item_entry(
    kind: ItemKind,
    item: str,
    state: ItemState,
    previous: ItemRecord | None,
    model_version: int | None,
    sha256: str | None,
    low_confidence: bool | None = None,
) -> dict[str, Any]:
    if previous is None:
        if state is not ItemState.STAGED:
            raise LedgerError(
                f"Expected a new {kind.value} {item!r} to be staged first, got {state.value}"
            )
        if kind is ItemKind.RECEIPT and sha256 is None:
            raise LedgerError(f"Expected a sha256 for the new receipt {item!r}, got none")
    else:
        if previous.state is ItemState.EXCLUDED:
            raise LedgerError(
                f"Expected {item!r} to stay out of the report (excluded: "
                f"{previous.excluded_reason}), got a change to {state.value}; run `ledger "
                "include` first if the person changed their mind"
            )
        if state not in _NEXT[previous.state]:
            raise LedgerError(
                f"Expected {item!r} to go from {previous.state.value} to one of "
                f"{', '.join(s.value for s in _NEXT[previous.state]) or 'nothing'}, "
                f"got {state.value}"
            )
        if sha256 is not None and sha256 != previous.sha256:
            raise LedgerError(f"Expected the sha256 of {item!r} to stay the same, got another")
    entry: dict[str, Any] = {
        "event": "item",
        "item": item,
        "kind": kind.value,
        "model_version": model_version
        if model_version is not None
        else (previous.model_version if previous else None),
        "sha256": sha256 if sha256 is not None else (previous.sha256 if previous else None),
        "state": state.value,
    }
    flag = (
        low_confidence
        if low_confidence is not None
        else (previous.low_confidence if previous else None)
    )
    # Written only when known, so journals that never use the flag stay byte-identical.
    if flag is not None:
        entry["low_confidence"] = flag
    return entry


def _no_constants(name: str) -> Any:
    raise ValueError(f"unexpected constant {name}")


def _noun(kind: ItemKind, count: int) -> str:
    return kind.value if count == 1 else f"{kind.value}s"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(journal: Path, task: str, instance: str) -> bytes:
    try:
        fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return b""
    try:
        if os.fstat(fd).st_size > _MAX_JOURNAL_BYTES:
            raise LedgerJournalError(
                f"Expected a journal of at most {_MAX_JOURNAL_BYTES} bytes for "
                f"{task!r}/{instance!r}, got more"
            )
        return _read_fd(fd)
    finally:
        os.close(fd)


def _read_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while chunk := os.pread(fd, 1 << 16, offset):
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


@contextlib.contextmanager
def _reading(directory: Path) -> Iterator[None]:
    """Hold the shared lock, so an append cannot be seen half done."""
    lock = directory / _LOCK_FILENAME
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _record(entry: dict[str, Any], at: str) -> ItemRecord:
    return ItemRecord(
        at=at,
        item=entry["item"],
        kind=ItemKind(entry["kind"]),
        low_confidence=entry.get("low_confidence"),
        model_version=entry["model_version"],
        sha256=entry["sha256"],
        state=ItemState(entry["state"]),
    )


def _report_text(report: ReportRecord) -> str:
    """How the report reads in the summary line."""
    name = f"report {report.report_id}" if report.report_id else "a report"
    text = f"{name} saved as a draft" if report.draft_saved else f"{name} not yet saved"
    return f"{text}, total confirmed" if report.total_confirmed else text


def _require_open(folded: _Folded, action: str) -> None:
    if folded.phase is not Phase.OPEN:
        raise LedgerClosedError(
            f"Expected an open instance to {action}, got a {folded.phase.value} one"
        )


def _status(journal: Path, task: str, instance: str) -> LedgerStatus:
    folded = _fold(_read(journal, task, instance), task, instance)
    if folded is None:
        raise LedgerNotFoundError(f"Expected an instance {instance!r} of task {task!r}, got none")
    return LedgerStatus(
        decisions=tuple(folded.decisions.values()),
        expected=dict(folded.expected),
        instance=instance,
        items=tuple(sorted(folded.items.values(), key=lambda i: (i.kind.value, i.item))),
        phase=folded.phase,
        report=folded.report,
        session=folded.session,
        task=task,
    )


@contextlib.contextmanager
def _writing(directory: Path) -> Iterator[Path]:
    """Hold the exclusive lock and yield the journal path."""
    fd = os.open(directory / _LOCK_FILENAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory / _JOURNAL_FILENAME
    finally:
        os.close(fd)


@dataclass(slots=True)
class _Folded:
    expected: dict[ItemKind, int]
    items: dict[tuple[ItemKind, str], ItemRecord]
    phase: Phase
    decisions: dict[str, DecisionRecord] = field(default_factory=dict)
    report: ReportRecord | None = None
    session: SessionRecord | None = None


def _apply(folded: _Folded | None, entry: dict[str, Any]) -> _Folded:
    """Apply one journal entry to the state so far, checking it the way a writer would."""
    event = entry["event"]
    at = entry["at"]
    if not isinstance(at, str):
        raise ValueError("bad time")
    if event == "begin":
        if folded is not None:
            raise ValueError("begin twice")
        expected = {ItemKind(k): v for k, v in dict(entry["expected"]).items()}
        return _Folded(expected=_check_expected(expected), items={}, phase=Phase.OPEN)
    if folded is None:
        raise ValueError("entry before begin")
    if folded.phase is not Phase.OPEN:
        raise ValueError("entry after the instance was closed")
    if event == "item":
        folded.session = None  # new work: the session that was left pending has resumed
        record = _record(entry, at)
        if (
            not _ITEM.fullmatch(record.item)
            or (record.sha256 is not None and not _SHA256.fullmatch(record.sha256))
            or (record.low_confidence is not None and not isinstance(record.low_confidence, bool))
        ):
            raise ValueError("bad item")
        previous = folded.items.get((record.kind, record.item))
        _item_entry(
            record.kind,
            record.item,
            record.state,
            previous,
            record.model_version,
            record.sha256,
            record.low_confidence,
        )
        # The supporting files were attached by their own event and stay with the item.
        folded.items[(record.kind, record.item)] = replace(
            record, also_sha256=previous.also_sha256 if previous else ()
        )
    elif event == "attach":
        folded.session = None
        key = (ItemKind(entry["kind"]), entry["item"])
        held = folded.items.get(key)
        files = entry["also_sha256"]
        if (
            held is None
            or held.kind is not ItemKind.RECEIPT
            or held.state is not ItemState.STAGED
            or held.also_sha256
            or not isinstance(files, list)
            or not files
            or not all(isinstance(f, str) and _SHA256.fullmatch(f) for f in files)
            or len({*files, held.sha256}) != len(files) + 1
        ):
            raise ValueError("bad attach")
        folded.items[key] = replace(held, also_sha256=tuple(files))
    elif event == "report":
        folded.session = None
        report_id = entry["report_id"]
        draft_saved, total_confirmed = entry["draft_saved"], entry["total_confirmed"]
        if (
            not isinstance(draft_saved, bool)
            or not isinstance(total_confirmed, bool)
            or (
                report_id is not None
                and not (isinstance(report_id, str) and _REPORT_ID.fullmatch(report_id))
            )
        ):
            raise ValueError("bad report")
        folded.report = ReportRecord(
            at=at,
            draft_saved=draft_saved,
            report_id=None if report_id is None else str(report_id),
            total_confirmed=total_confirmed,
        )
    elif event in ("resume", "resume_unsure"):
        folded.session = None
        key = (ItemKind(entry["kind"]), entry["item"])
        held = folded.items.get(key)
        _check_resume(entry["flow"], entry["step"])
        if held is None or held.state is not ItemState.STAGED:
            raise ValueError("resume for an item that is not staged")
        folded.items[key] = replace(
            held,
            resume_flow=entry["flow"],
            resume_step=entry["step"],
            resume_unsure=event == "resume_unsure",
        )
    elif event == "decision":
        # A note is not work: it keeps the pending-session hint (the handoff writes it).
        number = len(folded.decisions) + 1
        text = entry["text"]
        if (
            entry["id"] != f"d{number}"
            or number > _MAX_DECISIONS
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > _MAX_NOTE
            or not text.isprintable()
        ):
            raise ValueError("bad decision")
        folded.decisions[entry["id"]] = DecisionRecord(at=at, id=entry["id"], text=text)
    elif event == "decided":
        answer = entry["answer"]
        held = folded.decisions.get(entry["id"])
        if (
            held is None
            or held.answer is not None
            or not isinstance(answer, str)
            or not answer.strip()
            or len(answer) > _MAX_NOTE
            or not answer.isprintable()
        ):
            raise ValueError("bad answer")
        folded.decisions[entry["id"]] = replace(held, answer=answer, at=at)
    elif event == "exclude":
        folded.session = None
        key = (ItemKind(entry["kind"]), entry["item"])
        held = folded.items.get(key)
        if (
            held is None
            or held.state in (ItemState.EXCLUDED, ItemState.VERIFIED)
            or entry["reason"] not in EXCLUDE_REASONS
        ):
            raise ValueError("bad exclude")
        folded.items[key] = replace(
            held,
            at=at,
            excluded_reason=entry["reason"],
            resume_flow=None,
            resume_step=None,
            resume_unsure=False,
            state=ItemState.EXCLUDED,
        )
    elif event == "include":
        folded.session = None
        key = (ItemKind(entry["kind"]), entry["item"])
        held = folded.items.get(key)
        if held is None or held.state is not ItemState.EXCLUDED:
            raise ValueError("include for an item that is not excluded")
        folded.items[key] = replace(held, at=at, excluded_reason=None, state=ItemState.STAGED)
    elif event == "expect":
        changed = _check_expected({ItemKind(k): v for k, v in dict(entry["expected"]).items()})
        folded.expected = {**folded.expected, **changed}
    elif event == "session":
        folded.session = SessionRecord(at=at, outcome=SessionOutcome(entry["outcome"]))
    elif event == "submitted":
        folded.phase = Phase.SUBMITTED
    elif event == "discarded":
        folded.phase = Phase.DISCARDED
    else:
        raise ValueError("unknown event")
    return folded


_FLOW_NAME = re.compile(r"[a-z][a-z0-9_.\[\]-]{0,63}")
_ITEM = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_INSTANCE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?")
_JOURNAL_FILENAME = "journal.jsonl"
_LOCK_FILENAME = ".lock"
#: The common ways of writing an amount: a currency sign, digits with exactly two decimals that
#: are not part of a longer dotted or slashed run (`2026-11-09`, `09.11.2026` and `2026.11.09`
#: are dates, `12.50` and `12.50.` at the end of a sentence are amounts), or a number next to a
#: currency code or word (`45 EUR`, `CHF 30`, `12 dollars`). A heuristic: it cannot recognise
#: every spelling, and a time such as `14.30` reads as money (write `14:30`).
_CURRENCY = (
    r"(?:USD|EUR|GBP|CHF|JPY|CAD|AUD|INR|CNY|BRL|MXN|SEK|NOK|DKK|NZD|SGD|HKD"
    r"|dollars?|euros?|pounds?|cents?|bucks)"
)
_AMOUNT = re.compile(
    r"[$€£¥₹₩₽₺₪฿₫₱]"
    r"|(?<![\d.,:/-])\d[\d,]*[.,]\d{2}(?!\d|[.,]\d)"
    rf"|\d\s*{_CURRENCY}\b"
    rf"|\b{_CURRENCY}\s*\d",
    re.IGNORECASE,
)
_DECISION_ID = re.compile(r"d[1-9][0-9]{0,2}")
_MAX_DECISIONS = 500
_MAX_OPEN_DECISIONS = 50
_MAX_EXPECTED = 1000
_MAX_NOTE = 300
_MAX_STEP = 201
_MAX_JOURNAL_BYTES = 8 * 1024 * 1024
_NEXT: dict[ItemState, tuple[ItemState, ...]] = {
    ItemState.EXCLUDED: (),
    ItemState.STAGED: (ItemState.FILLED, ItemState.FAILED),
    ItemState.FILLED: (ItemState.VERIFIED, ItemState.FAILED),
    ItemState.VERIFIED: (),
    ItemState.FAILED: (ItemState.STAGED,),
}
_PHASE_TEXT = {
    Phase.OPEN: "not submitted",
    Phase.SUBMITTED: "submitted",
    Phase.DISCARDED: "discarded",
}
_REPORT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_STORE_DIRNAME = "browser-tasks"
