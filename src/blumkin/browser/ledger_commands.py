"""Payloads behind the `blumkin browser ledger` commands (issue #488).

The ledger records what has been filed for one instance of a browser task (a pay period's
time sheet, a trip's expense report). These functions turn its calls into the dictionaries
the CLI prints. Closing an instance (`submitted`, `discard`) needs `yes`: it is the user's
statement about the real form, so a command line cannot make it by accident.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from blumkin.browser.commands import close_task_browser, require_profile
from blumkin.browser.handoff import HandoffResult
from blumkin.browser.launcher import BrowserCloseError
from blumkin.browser.ledger import (
    ItemKind,
    ItemState,
    LedgerError,
    LedgerStatus,
    Phase,
    SessionOutcome,
    begin_instance,
    discard_instance,
    exclude_item,
    expect_items,
    include_item,
    instance_status,
    list_instances,
    mark_submitted,
    record_item,
    record_report,
    record_session,
    resolve_decision,
)
from blumkin.browser.ledger_ops import (
    BatchEntry,
    apply_batch,
    apply_item,
    handoff_from_ledger,
    reconcile,
    stage_item,
    verify_item,
)
from blumkin.browser.model import resolve_store
from blumkin.browser.receipt_rehome import RehomeError, restore_rehomed
from blumkin.config import BrowserSetup


def ledger_apply(
    config: BrowserSetup,
    task: str,
    instance: str,
    kind: str,
    item: str,
    *,
    flow: str,
    value: Sequence[str] = (),
    sha256: str | None = None,
    also_sha256: Sequence[str] = (),
    from_step: int | None = None,
    restart: bool = False,
) -> dict[str, Any]:
    """Run a recorded flow for one item and mark it filled (no-op if already verified).

    A `handoff` step stops the run and says what the human is to do; `from_step` starts the run
    again from the step after it, without repeating the earlier ones.
    """
    result = apply_item(
        config.config_dir,
        task,
        instance,
        ItemKind(kind),
        item,
        flow_name=flow,
        values=_value_map(value),
        sha256=sha256,
        also_sha256=also_sha256,
        models_store=resolve_store(config),
        start_at=from_step,
        restart=restart,
    )
    return result.as_dict() | {"ok": True}


def ledger_apply_batch(
    config: BrowserSetup,
    task: str,
    instance: str,
    kind: str,
    batch_file: Path,
    *,
    flow: str,
) -> dict[str, Any]:
    """Run one recorded flow for every item of a batch file; stop at the first handoff or error.

    The file is a JSON list of objects: `item` (required), `values` (an object of KEY to text),
    `sha256`, `also_sha256` (a list), `from_step` and `restart`. Anything else in an entry is
    refused, so a typo cannot be taken for a value.
    """
    payload = apply_batch(
        config.config_dir,
        task,
        instance,
        ItemKind(kind),
        _read_batch(batch_file),
        flow_name=flow,
        models_store=resolve_store(config),
    ).as_dict()
    # A pause for the person's step is an answer, like `ledger apply`; an error is a failure.
    return payload | {"ok": payload["stopped"] != "error"}


_BATCH_KEYS = {"also_sha256", "from_step", "item", "restart", "sha256", "values"}


def _read_batch(path: Path) -> list[BatchEntry]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LedgerError(
            f"Expected a readable JSON batch file, got {type(exc).__name__}"
        ) from None
    if not isinstance(raw, list):
        raise LedgerError("Expected the batch file to hold a JSON list of items, got another type")
    entries: list[BatchEntry] = []
    for number, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise LedgerError(f"Expected item {number} of the batch to be an object, got another")
        unknown = sorted(set(entry) - _BATCH_KEYS)
        if unknown:
            raise LedgerError(
                f"Expected only {', '.join(sorted(_BATCH_KEYS))} in item {number} of the batch, "
                f"got {len(unknown)} other key(s)"
            )
        name = entry.get("item")
        if not isinstance(name, str) or not name:
            raise LedgerError(f"Expected item {number} of the batch to name its item, got none")
        values = entry.get("values", {})
        if not isinstance(values, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in values.items()
        ):
            raise LedgerError(f"Expected the values of item {number} to be text for each key")
        also = entry.get("also_sha256", [])
        if not isinstance(also, list) or not all(isinstance(h, str) for h in also):
            raise LedgerError(f"Expected also_sha256 of item {number} to be a list of text")
        sha = entry.get("sha256")
        if sha is not None and not isinstance(sha, str):
            raise LedgerError(f"Expected sha256 of item {number} to be text")
        step = entry.get("from_step")
        if step is not None and (not isinstance(step, int) or isinstance(step, bool) or step < 1):
            raise LedgerError(f"Expected from_step of item {number} to be a number from 1")
        restart = entry.get("restart", False)
        if not isinstance(restart, bool):
            raise LedgerError(f"Expected restart of item {number} to be true or false")
        entries.append(
            BatchEntry(
                item=name,
                values=values,
                sha256=sha,
                also_sha256=tuple(also),
                from_step=step,
                restart=restart,
            )
        )
    return entries


def ledger_begin(
    config: BrowserSetup, task: str, instance: str, *, expect: Sequence[str]
) -> dict[str, Any]:
    """Start an instance; `expect` is `KIND=COUNT` strings such as `day=10`."""
    return _payload(begin_instance(config.config_dir, task, instance, expected=_expected(expect)))


def ledger_exclude(
    config: BrowserSetup,
    task: str,
    instance: str,
    kind: str,
    item: str,
    reason: str,
    *,
    yes: bool,
) -> dict[str, Any]:
    """Record that the person left an item out of the report, so no session files it again."""
    _require_yes(
        yes, task, instance, "exclude an item", "say yes only if the person chose to leave it out"
    )
    return _payload(exclude_item(config.config_dir, task, instance, ItemKind(kind), item, reason))


def ledger_expect(
    config: BrowserSetup, task: str, instance: str, *, expect: Sequence[str]
) -> dict[str, Any]:
    """Change the expected counts of an open instance; `expect` is `KIND=COUNT` strings."""
    return _payload(expect_items(config.config_dir, task, instance, _expected(expect)))


def ledger_close(
    config: BrowserSetup,
    task: str,
    instance: str,
    *,
    close_browser: bool = False,
    outcome: str,
    yes: bool,
) -> dict[str, Any]:
    """Record how the session ended (done or pending), then optionally close the browser.

    The user's answer is the `outcome`; the browser is closed only after it is recorded, and its
    profile (the saved sign-in) is kept. `--yes` says the user gave that answer.
    """
    _require_yes(
        yes,
        task,
        instance,
        "close the session",
        "say yes only after the user chose done or pending",
    )
    try:
        chosen = SessionOutcome(outcome)
    except ValueError:
        raise LedgerError(f"Expected an outcome of done or pending, got {outcome!r}") from None
    if close_browser:
        require_profile(config.config_dir, task)  # before the answer is recorded, not after
    status = record_session(config.config_dir, task, instance, chosen)
    payload = _payload(status)
    local = len(status.local_only())
    if chosen is SessionOutcome.DONE and local:
        payload["warnings"] = [
            f"{local} item(s) are only local or not read back from the page yet: "
            "done does not verify them"
        ]
    if close_browser:
        try:
            closed = close_task_browser(config.config_dir, task)
        except BrowserCloseError as exc:
            raise BrowserCloseError(
                f"{exc}; the answer ({chosen.value}) is already recorded in the ledger"
            ) from exc
        payload["browser_closed"] = closed["was_running"] and not closed.get("kept_running", False)
    return payload


def ledger_decide(
    config: BrowserSetup, task: str, instance: str, decision_id: str, answer: str
) -> dict[str, Any]:
    """Answer an open decision the handoff left for the person."""
    return _payload(resolve_decision(config.config_dir, task, instance, decision_id, answer))


def ledger_discard(config: BrowserSetup, task: str, instance: str, *, yes: bool) -> dict[str, Any]:
    """Close the instance as discarded (the journal is kept; rehomed receipts are restored)."""
    _require_yes(yes, task, instance, "discard", "the journal is kept")
    status = instance_status(config.config_dir, task, instance)
    if status.phase is not Phase.OPEN:
        raise LedgerError(f"Expected an open instance to discard, got a {status.phase.value} one")
    try:
        restored = restore_rehomed(config.config_dir, task, instance, yes=True)
    except RehomeError as exc:
        raise LedgerError(str(exc)) from exc
    payload = _payload(discard_instance(config.config_dir, task, instance))
    payload["receipts_restored"] = [row.as_dict() for row in restored]
    return payload


def ledger_handoff(
    config: BrowserSetup,
    task: str,
    instance: str,
    *,
    step: Sequence[str],
    decision: Sequence[str] = (),
) -> dict[str, Any]:
    """Build the filled-in / NOT-submitted handoff from the ledger."""
    result: HandoffResult = handoff_from_ledger(
        config.config_dir, task, instance, steps=step, decisions=decision
    )
    return result.to_payload() | {"instance": instance, "ok": True}


def ledger_include(
    config: BrowserSetup, task: str, instance: str, kind: str, item: str, *, yes: bool
) -> dict[str, Any]:
    """Take an excluded item back: it is staged again."""
    _require_yes(yes, task, instance, "include an item", "say yes only if the person asks for it")
    return _payload(include_item(config.config_dir, task, instance, ItemKind(kind), item))


def ledger_list(config: BrowserSetup, task: str) -> dict[str, Any]:
    """The task's instances and whether each is still open."""
    return {
        "instances": [
            {"instance": name, "phase": phase.value}
            for name, phase in list_instances(config.config_dir, task)
        ],
        "ok": True,
        "task": task,
    }


def ledger_record(
    config: BrowserSetup,
    task: str,
    instance: str,
    kind: str,
    item: str,
    state: str,
    *,
    model_version: int | None,
    sha256: str | None,
    also_sha256: Sequence[str] = (),
) -> dict[str, Any]:
    """Move one item to a new state and say where the instance stands."""
    record = record_item(
        config.config_dir,
        task,
        instance,
        ItemKind(kind),
        item,
        ItemState(state),
        model_version=model_version,
        sha256=sha256,
        also_sha256=also_sha256,
    )
    status = instance_status(config.config_dir, task, instance)
    return {
        "instance": instance,
        "item": record.item,
        "kind": record.kind.value,
        "model_version": record.model_version,
        "ok": True,
        "sha256": record.sha256,
        "also_sha256": list(record.also_sha256),
        "state": record.state.value,
        "summary": status.summary(),
        "task": task,
    }


def ledger_reconcile(
    config: BrowserSetup,
    task: str,
    instance: str,
    *,
    kind: str,
    page_item: Sequence[str],
) -> dict[str, Any]:
    """Compare ledger items of ``kind`` with ids observed on the live page (read-only)."""
    return reconcile(
        config.config_dir,
        task,
        instance,
        kind=ItemKind(kind),
        page_items=page_item,
    ).as_dict()


def ledger_report(
    config: BrowserSetup,
    task: str,
    instance: str,
    *,
    draft_saved: bool | None,
    report_id: str | None,
    total_confirmed: bool | None,
) -> dict[str, Any]:
    """Record the report itself: its server-side id, that a draft is saved, a confirmed total."""
    return _payload(
        record_report(
            config.config_dir,
            task,
            instance,
            draft_saved=draft_saved,
            report_id=report_id,
            total_confirmed=total_confirmed,
        )
    )


def ledger_stage(
    config: BrowserSetup,
    task: str,
    instance: str,
    kind: str,
    item: str,
    *,
    sha256: str | None = None,
    also_sha256: Sequence[str] = (),
    model_version: int | None = None,
) -> dict[str, Any]:
    """Stage one item unless it is already verified (then a no-op)."""
    result = stage_item(
        config.config_dir,
        task,
        instance,
        ItemKind(kind),
        item,
        sha256=sha256,
        also_sha256=also_sha256,
        model_version=model_version,
    )
    return result.as_dict() | {"ok": True}


def ledger_status(config: BrowserSetup, task: str, instance: str) -> dict[str, Any]:
    """Where the instance stands: counts, per-item state and whether it was submitted."""
    return _payload(instance_status(config.config_dir, task, instance))


def ledger_submitted(
    config: BrowserSetup, task: str, instance: str, *, yes: bool
) -> dict[str, Any]:
    """Record that the user submitted the real form (nothing else ever records it)."""
    _require_yes(
        yes, task, instance, "mark submitted", "say yes only if you submitted the form yourself"
    )
    return _payload(mark_submitted(config.config_dir, task, instance))


def ledger_verify(
    config: BrowserSetup,
    task: str,
    instance: str,
    kind: str,
    item: str,
    *,
    present: bool,
    sha256: str | None = None,
    also_sha256: Sequence[str] = (),
    model_version: int | None = None,
) -> dict[str, Any]:
    """Mark an item verified when the page shows it, otherwise failed."""
    result = verify_item(
        config.config_dir,
        task,
        instance,
        ItemKind(kind),
        item,
        present_on_page=present,
        sha256=sha256,
        also_sha256=also_sha256,
        model_version=model_version,
    )
    return result.as_dict() | {"ok": True}


def _expected(values: Sequence[str]) -> dict[ItemKind, int]:
    expected: dict[ItemKind, int] = {}
    for value in values:
        name, sep, count = value.partition("=")
        try:
            kind = ItemKind(name)
            total = int(count) if sep else None
        except ValueError:
            kind, total = None, None
        if kind is None or total is None:
            kinds = ", ".join(k.value for k in ItemKind)
            raise LedgerError(f"Expected KIND=COUNT with KIND one of {kinds}, got {value!r}")
        expected[kind] = total
    return expected


def _payload(status: LedgerStatus) -> dict[str, Any]:
    report = status.report
    session = status.session
    return {
        "counts": {
            kind.value: {state.value: status.count(kind, state) for state in ItemState}
            for kind in ItemKind
        },
        "decisions": [
            {"answer": d.answer, "at": d.at, "id": d.id, "text": d.text} for d in status.decisions
        ],
        "expected": {kind.value: total for kind, total in status.expected.items()},
        "instance": status.instance,
        "items": [
            {
                "at": item.at,
                "item": item.item,
                "kind": item.kind.value,
                "low_confidence": item.low_confidence,
                "model_version": item.model_version,
                "sha256": item.sha256,
                "state": item.state.value,
            }
            | ({"also_sha256": list(item.also_sha256)} if item.also_sha256 else {})
            | ({"excluded_reason": item.excluded_reason} if item.excluded_reason else {})
            | (
                {
                    "resume": {"flow": item.resume_flow, "step": item.resume_step}
                    | ({"unsure": True} if item.resume_unsure else {})
                }
                if item.resume_step is not None
                else {}
            )
            for item in status.items
        ],
        "local_only": [i.item for i in status.local_only()],
        "ok": True,
        "on_server": [i.item for i in status.on_server()],
        "open_decisions": len(status.open_decisions()),
        "phase": status.phase.value,
        "report": None
        if report is None
        else {
            "at": report.at,
            "draft_saved": report.draft_saved,
            "report_id": report.report_id,
            "total_confirmed": report.total_confirmed,
        },
        "resume": status.resume_hint(),
        "session": None
        if session is None
        else {"at": session.at, "outcome": session.outcome.value},
        "submitted": status.phase is Phase.SUBMITTED,
        "summary": status.summary(),
        "task": status.task,
    }


def _require_yes(yes: bool, task: str, instance: str, action: str, note: str) -> None:
    if not yes:
        raise LedgerError(
            f"Expected --yes to {action} {instance!r} of task {task!r}, got none; {note}"
        )


def _value_map(values: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for value in values:
        key, sep, text = value.partition("=")
        if not sep or not key.strip():
            raise LedgerError(f"Expected KEY=VALUE for a flow binding, got {value!r}")
        parsed[key.strip()] = text
    return parsed
