"""Flow parameters (#622): declared, typed, checked before anything is staged or touched."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from blumkin.browser.flow_params import validate_params
from blumkin.browser.ledger import ItemKind, ItemState, LedgerError, begin_instance, instance_status
from blumkin.browser.ledger_ops import apply_item
from blumkin.browser.model import Flow, FlowParam, FlowStep, ParamKind, SiteModel

_PARAMS = (
    FlowParam(name="date", kind=ParamKind.DATE),
    FlowParam(name="type", kind=ParamKind.CHOICE, choices=("Meals", "Taxi")),
    FlowParam(name="file", kind=ParamKind.FILE),
    FlowParam(name="merchant", kind=ParamKind.TEXT),
)


def _flow() -> Flow:
    steps = (
        FlowStep(action="fill", control="Date", expect=None, page=None, bind="date"),
        FlowStep(action="fill", control="Merchant", expect=None, page=None, bind="merchant"),
        FlowStep(action="upload", control="File Name", expect=None, page=None, bind="file"),
    )
    return Flow(name="add-receipt", params=_PARAMS, steps=steps)


def _values(tmp_path: Path, **overrides: str) -> dict[str, str]:
    receipt = tmp_path / "receipt.pdf"
    receipt.write_bytes(b"%PDF")
    values = {"date": "2026-10-30", "type": "Meals", "file": str(receipt), "merchant": "Cafe"}
    return values | overrides


def test_complete_valid_values_pass(tmp_path: Path) -> None:
    values = _values(tmp_path)
    assert validate_params(_flow(), values | {"item": "r1"}) == values | {"item": "r1"}


def test_a_flow_without_parameters_keeps_the_older_unchecked_bindings() -> None:
    flow = Flow(name="old", steps=())
    assert validate_params(flow, {"anything": "goes"}) == {"anything": "goes"}


def test_every_problem_is_listed_at_once_and_no_value_is_shown(tmp_path: Path) -> None:
    secret = "Cafe-Zebra-4417"
    values = _values(tmp_path, date="30/10/2026", type="Spa", merchant="") | {"extra": secret}
    del values["file"]

    with pytest.raises(LedgerError) as caught:
        validate_params(_flow(), values)

    message = str(caught.value)
    for part in (
        "missing file",
        "not parameters of this flow: 'extra'",
        "date:",
        "type:",
        "merchant:",
    ):
        assert part in message
    assert "'Meals', 'Taxi'" in message
    assert (
        secret not in message
        and "30/10/2026" not in message
        and "Spa'" not in message.replace("'Meals', 'Taxi'", "")
    )


@pytest.mark.parametrize(
    "date", ["2026-13-01", "2026-02-30", "2026-1-5", "20261030", " 2026-10-30"]
)
def test_a_date_must_be_a_real_iso_date(tmp_path: Path, date: str) -> None:
    with pytest.raises(LedgerError, match="date:"):
        validate_params(_flow(), _values(tmp_path, date=date))


def test_a_choice_must_be_exactly_one_of_the_recorded_options(tmp_path: Path) -> None:
    with pytest.raises(LedgerError, match="type:"):
        validate_params(_flow(), _values(tmp_path, type="meals"))


def test_a_file_must_be_an_existing_regular_file_not_a_link(tmp_path: Path) -> None:
    real = tmp_path / "receipt.pdf"
    real.write_bytes(b"%PDF")
    link = tmp_path / "link.pdf"
    link.symlink_to(real)
    for bad in (str(tmp_path / "missing.pdf"), str(tmp_path), str(link), ""):
        with pytest.raises(LedgerError, match="file:"):
            validate_params(_flow(), _values(tmp_path, file=bad))


@pytest.mark.parametrize("merchant", ["", "   ", "line\nbreak", "x" * 501, "tab\tchar"])
def test_text_must_be_printable_and_not_empty_or_long(tmp_path: Path, merchant: str) -> None:
    with pytest.raises(LedgerError, match="merchant:"):
        validate_params(_flow(), _values(tmp_path, merchant=merchant))


def _model(flow: Flow) -> SiteModel:
    return SiteModel(
        blumkin_version="0.0.0",
        flows=(flow,),
        hosts=("erp.example.com",),
        pages=(),
        recorded_at="2026-10-26T00:00:00Z",
        task="expense-report",
        version=1,
    )


def test_apply_refuses_bad_parameters_before_staging_or_running_anything(tmp_path: Path) -> None:
    begin_instance(tmp_path, "expense-report", "trip-1")
    ran: list[str] = []

    with pytest.raises(LedgerError, match="missing"):
        apply_item(
            tmp_path,
            "expense-report",
            "trip-1",
            ItemKind.RECEIPT,
            "r1",
            flow_name="add-receipt",
            values={"date": "2026-10-30"},
            model=_model(_flow()),
            run_step=lambda step, values: ran.append(step.action),
        )

    assert ran == []
    assert instance_status(tmp_path, "expense-report", "trip-1").items == ()


def test_apply_runs_the_steps_with_validated_values_and_marks_the_item_filled(
    tmp_path: Path,
) -> None:
    begin_instance(tmp_path, "expense-report", "trip-1")
    seen: list[tuple[str, str | None, str]] = []

    def run(step: FlowStep, values: Any) -> None:
        seen.append((step.action, step.bind, values[step.bind]))

    values = _values(tmp_path)
    result = apply_item(
        tmp_path,
        "expense-report",
        "trip-1",
        ItemKind.DAY,
        "2026-10-30",
        flow_name="add-receipt",
        values=values,
        model=_model(_flow()),
        run_step=run,
    )

    assert result.item.state is ItemState.FILLED
    assert seen == [
        ("fill", "date", "2026-10-30"),
        ("fill", "merchant", "Cafe"),
        ("upload", "file", values["file"]),
    ]


def test_the_default_runner_fills_and_uploads_the_bound_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions, ledger_ops
    from blumkin.config import BrowserSetup

    calls: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(
        actions,
        "fill_task",
        lambda config, task, label, value, settle=True, nth=None: calls.append(
            ("fill", (label, value))
        ),
    )
    monkeypatch.setattr(
        actions,
        "upload_task",
        lambda config, task, label, path, settle=True, nth=None, private=False: calls.append(
            ("upload", (label, path))
        ),
    )
    monkeypatch.setattr(
        "blumkin.config.load_browser_setup", lambda: BrowserSetup.__new__(BrowserSetup)
    )
    run = ledger_ops._default_run_step("expense-report")  # type: ignore[attr-defined]
    values = _values(tmp_path)

    for step in _flow().steps:
        run(step, values)

    assert calls == [
        ("fill", ("Date", "2026-10-30")),
        ("fill", ("Merchant", "Cafe")),
        ("upload", ("File Name", Path(values["file"]))),
    ]


def test_a_verified_item_is_a_noop_the_second_time_even_without_parameters(
    tmp_path: Path,
) -> None:
    begin_instance(tmp_path, "expense-report", "trip-1")
    kwargs: dict[str, Any] = {
        "flow_name": "add-receipt",
        "model": _model(_flow()),
        "run_step": lambda step, values: None,
    }
    apply_item(
        tmp_path,
        "expense-report",
        "trip-1",
        ItemKind.DAY,
        "2026-10-30",
        values=_values(tmp_path),
        **kwargs,
    )
    from blumkin.browser.ledger import record_item

    record_item(
        tmp_path, "expense-report", "trip-1", ItemKind.DAY, "2026-10-30", ItemState.VERIFIED
    )

    again = apply_item(tmp_path, "expense-report", "trip-1", ItemKind.DAY, "2026-10-30", **kwargs)

    assert again.noop is True


def test_an_undeclared_key_is_shown_quoted_so_control_characters_cannot_reach_the_terminal(
    tmp_path: Path,
) -> None:
    values = _values(tmp_path) | {"bad\x1b[2Jkey": "x"}

    with pytest.raises(LedgerError) as caught:
        validate_params(_flow(), values)

    assert "\x1b" not in str(caught.value)
    assert "\\x1b" in str(caught.value)


def test_a_missing_model_leaves_the_ledger_empty(tmp_path: Path) -> None:
    begin_instance(tmp_path, "expense-report", "trip-1")

    with pytest.raises(LedgerError, match="saved site model"):
        apply_item(
            tmp_path,
            "expense-report",
            "trip-1",
            ItemKind.DAY,
            "2026-10-30",
            flow_name="add-receipt",
            models_store=tmp_path / "no-models",
        )

    assert instance_status(tmp_path, "expense-report", "trip-1").items == ()


def test_a_run_cannot_override_the_ledger_item_through_an_item_value(tmp_path: Path) -> None:
    begin_instance(tmp_path, "expense-report", "trip-1")
    seen: list[str] = []

    apply_item(
        tmp_path,
        "expense-report",
        "trip-1",
        ItemKind.DAY,
        "2026-10-30",
        flow_name="add-receipt",
        values=_values(tmp_path) | {"item": "someone-else"},
        model=_model(_flow()),
        run_step=lambda step, values: seen.append(values["item"]),
    )

    assert set(seen) == {"2026-10-30"}


def test_a_bound_file_is_uploaded_as_the_same_absolute_path_that_was_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions, ledger_ops
    from blumkin.config import BrowserSetup

    literal = tmp_path / "~"
    literal.mkdir()
    (literal / "receipt.pdf").write_bytes(b"%PDF")
    monkeypatch.chdir(tmp_path)
    uploaded: list[Path] = []
    monkeypatch.setattr(
        actions,
        "upload_task",
        lambda config, task, label, path, settle=True, nth=None, private=False: uploaded.append(
            path
        ),
    )
    monkeypatch.setattr(
        "blumkin.config.load_browser_setup", lambda: BrowserSetup.__new__(BrowserSetup)
    )
    values = _values(tmp_path, file="~/receipt.pdf")
    validate_params(_flow(), values)  # a literal "~" folder in the working directory is a file

    run = ledger_ops._default_run_step("expense-report")  # type: ignore[attr-defined]
    upload = next(step for step in _flow().steps if step.action == "upload")
    run(upload, values)

    assert uploaded == [tmp_path / "~" / "receipt.pdf"]
    assert uploaded[0].is_absolute()


def test_a_bound_file_through_a_folder_link_and_dotdot_is_the_one_that_was_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blumkin.browser import actions, ledger_ops
    from blumkin.config import BrowserSetup

    nested = tmp_path / "actual" / "nested"
    nested.mkdir(parents=True)
    (tmp_path / "actual" / "receipt.pdf").write_bytes(b"%PDF actual")
    (tmp_path / "receipt.pdf").write_bytes(b"%PDF other")
    (tmp_path / "alias").symlink_to(nested)
    monkeypatch.chdir(tmp_path)
    uploaded: list[Path] = []
    monkeypatch.setattr(
        actions,
        "upload_task",
        lambda config, task, label, path, settle=True, nth=None, private=False: uploaded.append(
            path
        ),
    )
    monkeypatch.setattr(
        "blumkin.config.load_browser_setup", lambda: BrowserSetup.__new__(BrowserSetup)
    )
    values = _values(tmp_path, file="alias/../receipt.pdf")
    validate_params(_flow(), values)  # the operating system reads actual/receipt.pdf

    run = ledger_ops._default_run_step("expense-report")  # type: ignore[attr-defined]
    run(next(step for step in _flow().steps if step.action == "upload"), values)

    assert uploaded[0].is_absolute()
    assert uploaded[0].resolve() == (tmp_path / "actual" / "receipt.pdf").resolve()


def _flow_of(*steps: Any, name: str = "f") -> Any:
    from blumkin.browser.model import Flow

    return Flow(name=name, steps=tuple(steps))


def _step(action: str, **kw: Any) -> Any:
    from blumkin.browser.model import FlowStep

    return FlowStep(action=action, control=kw.pop("control", "C"), expect=None, page="p", **kw)


def test_a_missing_binding_for_a_step_that_will_run_is_named_before_anything_runs() -> None:
    from blumkin.browser.flow_params import validate_bindings

    flow = _flow_of(_step("click"), _step("fill", control="Amount"))

    with pytest.raises(LedgerError, match=r"Amount \(step 2\)"):
        validate_bindings(flow, {})


@pytest.mark.parametrize(
    "step",
    [
        _step("fill", control="Amount", value="8"),  # a literal needs no value
        _step("fill", control="Amount", bind="amt"),
        _step("select", bind="opt", control="Type"),
        _step("select", value="Meals", control="Type"),
        _step("pick", value="Row 1"),
        _step("cell", row="1", column="2", value="8"),
        _step("cell", row="$r", column="$c", bind="h"),
        _step("upload", bind="f"),
        _step("click"),
    ],
)
def test_a_step_with_what_it_needs_passes(step: Any) -> None:
    from blumkin.browser.flow_params import validate_bindings

    supplied = {"amt": "8", "opt": "Meals", "r": "1", "c": "2", "h": "8", "f": "x", "path": "x"}

    validate_bindings(_flow_of(step), supplied)


@pytest.mark.parametrize(
    ("step", "name"),
    [
        (_step("fill", control="Amount", bind="amt"), "amt"),
        (_step("select", bind="opt", control="Type"), "opt"),
        (_step("pick", bind="row"), "row"),
        (_step("cell", row="$r", column="2", value="8"), "r"),
        (_step("cell", row="1", column="$c", value="8"), "c"),
        (_step("cell", row="1", column="2", bind="h"), "h"),
        (_step("upload", bind="f"), "f"),
        (_step("upload"), "path"),
    ],
)
def test_each_action_names_the_binding_it_reads(step: Any, name: str) -> None:
    from blumkin.browser.flow_params import validate_bindings

    with pytest.raises(LedgerError, match=rf"{name} \(step 1\)"):
        validate_bindings(_flow_of(step), {})


def test_the_item_binding_and_an_escaped_cell_reference_need_no_value() -> None:
    from blumkin.browser.flow_params import validate_bindings

    flow = _flow_of(
        _step("fill", control="item"),  # the run supplies `item` itself
        _step("cell", row="$$header", column="1", value="8"),  # `$$x` is the literal `$x`
    )

    validate_bindings(flow, {})


def test_steps_before_the_resume_step_are_not_held_to_their_bindings() -> None:
    from blumkin.browser.flow_params import validate_bindings

    flow = _flow_of(_step("fill", control="Amount"), _step("click"))

    validate_bindings(flow, {}, start_at=2)
    with pytest.raises(LedgerError, match=r"Amount \(step 1\)"):
        validate_bindings(flow, {}, start_at=1)


def test_the_error_names_bindings_and_never_shows_a_value() -> None:
    from blumkin.browser.flow_params import validate_bindings

    flow = _flow_of(_step("fill", control="Amount"), _step("fill", control="Merchant"))

    with pytest.raises(LedgerError) as excinfo:
        validate_bindings(flow, {"Other": "SECRET-VALUE"})

    assert "SECRET-VALUE" not in str(excinfo.value)
    assert "Amount (step 1)" in str(excinfo.value) and "Merchant (step 2)" in str(excinfo.value)


def test_verify_and_goto_name_the_bindings_they_read() -> None:
    from blumkin.browser.flow_params import validate_bindings

    with pytest.raises(LedgerError, match=r"Amount \(step 1\)"):
        validate_bindings(_flow_of(_step("verify", control="Amount")), {})
    with pytest.raises(LedgerError, match=r"amt \(step 1\)"):
        validate_bindings(_flow_of(_step("verify", control="Amount", bind="amt")), {})
    with pytest.raises(LedgerError, match=r"url \(step 1\)"):
        validate_bindings(_flow_of(_step("goto")), {})

    validate_bindings(_flow_of(_step("verify", control="Amount")), {"Amount": "8"})
    validate_bindings(_flow_of(_step("goto")), {"page_url": "https://x.example"})
    validate_bindings(_flow_of(_step("goto")), {"url": "https://x.example"})


@pytest.mark.parametrize(
    ("step", "values", "name"),
    [
        (_step("select", bind="opt", control="Type"), {"opt": ""}, "opt"),
        (_step("pick", bind="row"), {"row": ""}, "row"),
        (_step("goto"), {"url": ""}, "url"),
        (_step("goto"), {"url": "", "page_url": ""}, "url"),
        (_step("upload", bind="f"), {"f": ""}, "f"),
        (_step("upload"), {"path": ""}, "path"),
        (_step("upload"), {"path": "", "file": ""}, "path"),
    ],
)
def test_an_empty_value_is_missing_for_the_actions_that_refuse_one(
    step: Any, values: dict[str, str], name: str
) -> None:
    from blumkin.browser.flow_params import validate_bindings

    with pytest.raises(LedgerError, match=rf"{name} \(step 1\)"):
        validate_bindings(_flow_of(step), values)


def test_an_empty_value_is_fine_where_the_step_clears_the_field_and_one_alternative_is_enough() -> (
    None
):
    from blumkin.browser.flow_params import validate_bindings

    validate_bindings(_flow_of(_step("fill", control="Amount")), {"Amount": ""})
    validate_bindings(_flow_of(_step("cell", row="1", column="2", bind="h")), {"h": ""})
    validate_bindings(_flow_of(_step("goto")), {"url": "", "page_url": "https://x.example"})
    validate_bindings(_flow_of(_step("upload")), {"path": "", "file": "x"})
