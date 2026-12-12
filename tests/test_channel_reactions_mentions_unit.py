"""A post's reactions and mentions are reported by the message reads (#961)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from blumkin.skills.channel import format_channel_last_human, format_channel_thread_human
from blumkin.skills.chat import _message_to_dict


def _who(name: str, ident: str) -> Any:
    return SimpleNamespace(id=ident, display_name=name)


def _reaction(kind: str, name: str, ident: str) -> Any:
    return SimpleNamespace(reaction_type=kind, user=SimpleNamespace(user=_who(name, ident)))


def _message(**extra: Any) -> Any:
    base = {
        "id": "m1",
        "body": SimpleNamespace(content="hello", content_type=SimpleNamespace(value="text")),
        "from_": SimpleNamespace(user=_who("Ana", "u-ana")),
        "created_date_time": None,
        "reactions": None,
        "mentions": None,
    }
    return SimpleNamespace(**{**base, **extra})


def test_reactions_are_grouped_by_name_with_who_set_them() -> None:
    item = _message_to_dict(
        _message(
            reactions=[
                _reaction("✅", "Ana", "u-ana"),
                _reaction("✅", "Bo", "u-bo"),
                _reaction("👀", "Ana", "u-ana"),
            ]
        )
    )

    by_name = {r["reaction"]: r for r in item["reactions"]}
    assert by_name["done"]["count"] == 2 and by_name["done"]["emoji"] == "✅"
    assert [u["name"] for u in by_name["done"]["users"]] == ["Ana", "Bo"]
    assert by_name["eyes"]["count"] == 1


def test_a_reaction_type_blumkin_has_no_name_for_is_kept_as_graph_sent_it() -> None:
    item = _message_to_dict(_message(reactions=[_reaction("🦄", "Ana", "u-ana")]))

    assert item["reactions"][0]["reaction"] == "🦄" and item["reactions"][0]["emoji"] == "🦄"


def test_legacy_graph_reaction_names_are_reported_by_their_blumkin_name() -> None:
    item = _message_to_dict(_message(reactions=[_reaction("like", "Ana", "u-ana")]))

    assert item["reactions"][0]["reaction"] == "like"


def test_a_message_with_none_is_an_empty_list_not_missing() -> None:
    item = _message_to_dict(_message())

    assert item["reactions"] == [] and item["mentions"] == []


def test_mentions_name_the_person_and_the_text_shown() -> None:
    mention = SimpleNamespace(
        id=0,
        mention_text="Henrique Andrade",
        mentioned=SimpleNamespace(user=_who("Henrique Andrade", "u-h"), conversation=None),
    )

    item = _message_to_dict(_message(mentions=[mention]))

    assert item["mentions"] == [
        {"id": 0, "text": "Henrique Andrade", "name": "Henrique Andrade", "user_id": "u-h"}
    ]


def test_a_channel_or_team_mention_has_no_user() -> None:
    mention = SimpleNamespace(
        id=1,
        mention_text="General",
        mentioned=SimpleNamespace(user=None, conversation=SimpleNamespace(display_name="General")),
    )

    item = _message_to_dict(_message(mentions=[mention]))

    assert item["mentions"][0]["user_id"] is None and item["mentions"][0]["name"] == "General"


def test_the_human_views_show_reactions_and_mentions_under_the_post() -> None:
    post = _message_to_dict(
        _message(
            reactions=[_reaction("✅", "Ana", "u-ana"), _reaction("🎉", "Bo", "u-bo")],
            mentions=[
                SimpleNamespace(
                    id=0,
                    mention_text="Ana",
                    mentioned=SimpleNamespace(user=_who("Ana", "u-ana"), conversation=None),
                )
            ],
        )
    )
    payload = {"team": {"name": "T"}, "channel": {"name": "C"}, "items": [post]}

    last = "\n".join(format_channel_last_human(payload))
    thread = "\n".join(
        format_channel_thread_human(
            {"team": {"name": "T"}, "channel": {"name": "C"}, "message": post, "replies": []}
        )
    )

    for text in (last, thread):
        assert "reactions: done x1 (Ana), party x1 (Bo)" in text
        assert "mentions: Ana" in text


def test_a_post_with_neither_adds_no_lines() -> None:
    payload = {
        "team": {"name": "T"},
        "channel": {"name": "C"},
        "items": [_message_to_dict(_message())],
    }

    assert "reactions:" not in "\n".join(format_channel_last_human(payload))


def test_variants_of_an_emoji_still_get_blumkins_name() -> None:
    """A heart without its variation selector, and the check-mark aliases (review finding)."""
    for raw, name in (
        ("❤", "heart"),
        ("❤️", "heart"),
        ("✔", "done"),
        ("☑️", "done"),
        ("\U0001f641", "sad"),
        ("heart", "heart"),
    ):
        item = _message_to_dict(_message(reactions=[_reaction(raw, "Ana", "u-ana")]))

        assert item["reactions"][0]["reaction"] == name, raw
        assert item["reactions"][0]["emoji"]


def test_two_spellings_of_one_reaction_are_counted_together() -> None:
    item = _message_to_dict(
        _message(
            reactions=[
                _reaction("❤", "Ana", "u-ana"),
                _reaction("❤️", "Bo", "u-bo"),
            ]
        )
    )

    assert len(item["reactions"]) == 1 and item["reactions"][0]["count"] == 2
