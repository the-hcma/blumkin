"""Unit tests for skill catalog."""

from __future__ import annotations

from blumkin.skills import describe_skill, skills_catalog


def test_skills_catalog_has_calendar_today() -> None:
    catalog = skills_catalog()
    ids = [s["id"] for s in catalog["skills"]]
    assert catalog["version"] == 1
    assert "calendar.today" in ids
    assert ids == sorted(ids)


def test_skills_catalog_reports_the_build_distinct_from_schema_version() -> None:
    catalog = skills_catalog()
    assert catalog["version"] == 1  # schema contract, unchanged
    assert set(catalog["build"]) == {"commit", "version"}
    assert catalog["build"]["version"] and catalog["build"]["commit"]


def test_describe_calendar_today() -> None:
    skill = describe_skill("calendar.today")
    assert skill is not None
    assert skill.cli == ["blumkin", "calendar", "today"]
    assert skill.mutates is False
    assert skill.scopes == ["Calendars.ReadWrite"]


def test_every_catalog_entry_carries_its_domain() -> None:
    from blumkin.skills import skill_domain

    for skill in skills_catalog()["skills"]:
        assert skill["domain"] == skill["id"].split(".")[0] == skill_domain(skill["id"])


def test_skill_domains_counts_every_skill_once() -> None:
    from blumkin.skills import skill_domains

    domains = skill_domains()
    assert [d["domain"] for d in domains] == sorted(d["domain"] for d in domains)
    assert sum(d["count"] for d in domains) == len(skills_catalog()["skills"])
    mail = next(d for d in domains if d["domain"] == "mail")
    assert mail["count"] > 1 and mail["summary"]


def test_search_skills_matches_id_and_summary_and_filters_by_domain() -> None:
    from blumkin.skills import search_skills

    hits = search_skills("draft")
    assert hits and all("draft" in h["id"].lower() or "draft" in h["summary"].lower() for h in hits)
    only_mail = search_skills("draft", domain="mail")
    assert only_mail and all(h["domain"] == "mail" for h in only_mail)
    assert search_skills("zzz-no-such-thing") == []
    assert search_skills("DRAFT") == hits  # case-insensitive
