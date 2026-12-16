"""Shell completion of the skill id for `blumkin skills describe`."""

from __future__ import annotations

from click.testing import CliRunner

from blumkin.cli import main
from blumkin.skills import SKILLS


def _values(words: str) -> list[str]:
    result = CliRunner().invoke(
        main,
        [],
        env={
            "_BLUMKIN_COMPLETE": "bash_complete",
            "COMP_WORDS": words,
            "COMP_CWORD": str(len(words.split()) - (0 if words.endswith(" ") else 1)),
        },
        prog_name="blumkin",
    )
    assert result.exit_code == 0, result.output
    return [line.split(",", 1)[-1] for line in result.output.splitlines() if line]


def test_skills_describe_completes_a_skill_id_by_prefix() -> None:
    values = _values("blumkin skills describe calendar.c")
    assert "calendar.create" in values
    assert all(value.startswith("calendar.c") for value in values)


def test_skills_describe_offers_every_skill_id_with_no_prefix() -> None:
    assert set(_values("blumkin skills describe ")) == {skill.id for skill in SKILLS}


def test_a_prefix_no_skill_has_completes_nothing() -> None:
    assert _values("blumkin skills describe zzz") == []


def test_skills_domain_option_completes_a_domain() -> None:
    for command in ("skills list --domain ", "skills search --domain "):
        values = _values(f"blumkin {command}")
        assert {"mail", "calendar"} <= set(values)
    assert _values("blumkin skills list --domain ma") == ["mail"]


def test_receipt_currency_completes_iso_codes() -> None:
    assert _values("blumkin receipts rehome --currency U") == ["USD"]
    assert "EUR" in _values("blumkin receipts rehome --currency ")


def test_voice_and_flow_and_vault_completers_never_break_without_config(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    for words in (
        "blumkin browser record stop demo --voice ",
        "blumkin browser model flows demo ",
        "blumkin browser ledger apply demo trip receipt r1 --flow ",
        "blumkin secret list --vault ",
    ):
        assert isinstance(_values(words), list)


def test_vault_completer_offers_the_profiles_vaults(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        "blumkin.completion_values.load_config",
        lambda profile=None: SimpleNamespace(onepassword_vaults=("Engineering", "Ops")),
    )
    assert _values("blumkin secret list --vault E") == ["Engineering"]
    assert set(_values("blumkin secret list --vault ")) == {"Engineering", "Ops"}


def test_voice_completer_follows_the_engine_choice(monkeypatch) -> None:
    from blumkin.browser import narration

    monkeypatch.setattr(narration.SayEngine, "voice_names", lambda self: ["Samantha", "Daniel"])
    values = _values("blumkin browser record stop demo --engine say --voice S")
    assert values == ["Samantha"]


def test_flow_completer_offers_the_saved_models_flows(monkeypatch) -> None:
    from types import SimpleNamespace

    model = SimpleNamespace(flows=[SimpleNamespace(name="add-line"), SimpleNamespace(name="save")])
    monkeypatch.setattr("blumkin.browser.model.load_model", lambda store, task: model)
    monkeypatch.setattr("blumkin.browser.model.resolve_store", lambda setup: None)
    monkeypatch.setattr("blumkin.config.load_browser_setup", lambda: None)
    assert _values("blumkin browser model flows demo a") == ["add-line"]


def test_say_voice_names_keep_qualified_names_and_short_aliases() -> None:
    from blumkin.browser.narration import say_voice_names

    listing = (
        "Ava (Premium)       en_US    # Hello, my name is Ava.\n"
        "Eddy (English (US)) en_US    # Hello, my name is Eddy.\n"
        "Eddy (German (Germany)) de_DE    # Hallo, ich heisse Eddy.\n"
        "Samantha            en_US    # Hello.\n"
        "garbage line without a marker\n"
    )
    names = say_voice_names(listing)
    assert "Ava (Premium)" in names and "Ava" in names
    assert "Eddy (English (US))" in names and "Eddy (German (Germany))" in names
    assert names.count("Eddy") == 1  # the short alias once
    assert names == sorted(names)
    assert say_voice_names("") == []
