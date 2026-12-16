"""`blumkin skills domains`, `skills list --domain` and `skills search`."""

from __future__ import annotations

import json

from click.testing import CliRunner

from blumkin.cli import main
from blumkin.skills import SKILLS, skill_domain


def _json(*args: str) -> dict:
    result = CliRunner().invoke(main, ["skills", *args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_domains_lists_every_domain_with_its_count() -> None:
    body = _json("domains")
    assert body["ok"] is True
    total = sum(d["count"] for d in body["domains"])
    assert total == len(SKILLS)
    assert {d["domain"] for d in body["domains"]} == {skill_domain(s.id) for s in SKILLS}


def test_list_domain_keeps_the_envelope_and_filters() -> None:
    body = _json("list", "--domain", "mail")
    assert body["version"] == 1
    assert body["skills"] and all(s["domain"] == "mail" for s in body["skills"])


def test_list_unknown_domain_is_not_found() -> None:
    result = CliRunner().invoke(main, ["skills", "list", "--domain", "zzz", "--json"])
    assert result.exit_code == 5


def test_search_matches_and_may_be_empty() -> None:
    body = _json("search", "draft")
    assert any(s["id"] == "mail.draft" for s in body["skills"])
    assert _json("search", "zzz-nothing")["skills"] == []
    narrowed = _json("search", "draft", "--domain", "chat")
    assert all(s["domain"] == "chat" for s in narrowed["skills"])


def test_plain_text_output() -> None:
    out = CliRunner().invoke(main, ["skills", "search", "draft"])
    assert out.exit_code == 0 and "mail.draft:" in out.output
    out = CliRunner().invoke(main, ["skills", "domains"])
    assert out.exit_code == 0 and "mail" in out.output


def test_describe_and_list_return_the_same_skill_fields() -> None:
    described = _json("describe", "calendar.today")
    listed = next(s for s in _json("list")["skills"] if s["id"] == "calendar.today")
    assert {k: v for k, v in described.items() if k != "ok"} == listed
    assert described["domain"] == "calendar"
