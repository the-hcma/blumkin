"""blumkin-agent caching wired into blumkin.secret_store reads/writes (issue #339).

``tests/conftest.py::_disable_agent_secret_cache`` forces ``_agent_enabled``
False for every other test, so nothing here or elsewhere spawns the real
compiled ``blumkin-agent`` binary (that gap once caused a real Touch ID/device
password prompt storm during ordinary hermetic test runs). These tests
re-enable the agent path deliberately and install a small fake in-memory
``agent_client.call`` instead.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from blumkin import secret_store
from blumkin.config import load_config

# Captured at import time - `tests/conftest.py::_disable_agent_secret_cache` is
# autouse and monkeypatches this away for every test (including the ones in
# this file), so a test that wants to exercise the *real* function must
# restore it explicitly via `monkeypatch.setattr` rather than call
# `secret_store._agent_enabled` directly (that would just call the stub).
_REAL_AGENT_ENABLED = secret_store._agent_enabled


class _FakeAgent:
    """Minimal in-memory stand-in for ``blumkin.agent.client.call``, keyed by profile."""

    def __init__(self) -> None:
        self.cached: dict[str, str] = {}
        self.unlock_calls: list[dict[str, Any]] = []
        self.lock_calls: list[dict[str, Any]] = []
        self.replace_calls: list[dict[str, Any]] = []
        self.get_secret_calls = 0

    def call(
        self, cmd: str, *, extra: dict[str, Any] | None = None, spawn: bool = True
    ) -> dict[str, Any]:
        extra = extra or {}
        profile = str(extra.get("profile"))
        if cmd == "get_secret":
            self.get_secret_calls += 1
            if profile not in self.cached:
                return {"ok": False, "error": "not_cached"}
            return {"ok": True, "secret": self.cached[profile]}
        if cmd == "unlock":
            self.unlock_calls.append(extra)
            self.cached[profile] = extra["secret"]
            return {"ok": True}
        if cmd == "replace_secret":
            self.replace_calls.append(extra)
            if self.cached.get(profile) != extra["expected"]:
                return {"ok": False, "error": "not_cached"}  # the agent's compare-and-swap
            self.cached[profile] = extra["secret"]
            return {"ok": True}
        if cmd == "lock":
            self.lock_calls.append(extra)
            self.cached.pop(profile, None)
            return {"ok": True}
        raise AssertionError(f"unexpected command {cmd!r}")


@pytest.fixture
def fake_agent(monkeypatch: pytest.MonkeyPatch) -> _FakeAgent:
    """Enable agent-mode and install a fake in-memory agent client."""
    fake = _FakeAgent()
    monkeypatch.setattr(secret_store, "_agent_enabled", lambda cfg: True)
    monkeypatch.setattr(secret_store.agent_client, "call", fake.call)
    return fake


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('[profiles.default]\nclient_id = "test-client"\n')
    return load_config()


def test_agent_enabled_is_false_when_token_reverify_after_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercises the real `_agent_enabled`, restored past the autouse stub.

    Monkeypatches `sys.platform` (rather than skipping off-macOS) so the
    `token_reverify_after is not None` half of `_agent_enabled` actually gets
    asserted on every CI runner, not just macOS (PR #346 review) - skipping
    would let this half silently break without ever failing CI.
    """
    monkeypatch.setattr(secret_store, "_agent_enabled", _REAL_AGENT_ENABLED)
    monkeypatch.setattr(secret_store.sys, "platform", "darwin")
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "test-client"\ntoken_reverify_after = 0\n'
    )
    cfg = load_config()

    assert secret_store._agent_enabled(cfg) is False


def test_agent_enabled_is_true_on_macos_with_the_default_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secret_store, "_agent_enabled", _REAL_AGENT_ENABLED)
    monkeypatch.setattr(secret_store.sys, "platform", "darwin")
    cfg = _load(tmp_path, monkeypatch)

    assert secret_store._agent_enabled(cfg) is True


def test_agent_enabled_is_false_on_a_non_macos_platform_even_with_a_live_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `sys.platform == "darwin"` half must also fail CI if it regresses."""
    monkeypatch.setattr(secret_store, "_agent_enabled", _REAL_AGENT_ENABLED)
    monkeypatch.setattr(secret_store.sys, "platform", "linux")
    cfg = _load(tmp_path, monkeypatch)

    assert secret_store._agent_enabled(cfg) is False


def test_read_text_and_backend_unlocks_the_agent_on_a_cache_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)
    # Bypass agent priming on write so this test controls exactly one miss.
    monkeypatch.setattr(secret_store, "_agent_cache_missing", lambda cfg, kind: False)
    secret_store._write_text_direct(cfg, "google_token", "secret-value")

    value, backend = secret_store.read_text_and_backend(cfg, "google_token")

    assert value == "secret-value"
    assert backend == "file"
    assert len(fake_agent.unlock_calls) == 1
    assert fake_agent.unlock_calls[0]["profile"] == secret_store._agent_profile_key(cfg)


def test_read_text_and_backend_reuses_a_cached_value_without_a_second_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(secret_store, "_agent_cache_missing", lambda cfg, kind: False)
    secret_store._write_text_direct(cfg, "google_token", "secret-value")

    first = secret_store.read_text_and_backend(cfg, "google_token")
    second = secret_store.read_text_and_backend(cfg, "google_token")

    assert first == second == ("secret-value", "file")
    assert len(fake_agent.unlock_calls) == 1, "the second read must be served from the cache"


def test_read_text_and_backend_falls_back_to_the_direct_backend_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secret_store, "_agent_enabled", lambda cfg: False)
    cfg = _load(tmp_path, monkeypatch)
    secret_store._write_text_direct(cfg, "google_token", "secret-value")

    value, backend = secret_store.read_text_and_backend(cfg, "google_token")

    assert (value, backend) == ("secret-value", "file")


def test_falls_back_to_the_direct_backend_when_the_agent_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`AgentUnavailableError` (agent enabled but unreachable/unspawnable) must
    degrade to the direct backend rather than raise, for every entry point
    that touches the agent (PR #346 review: this path was previously
    untested)."""

    def _unavailable(*args: Any, **kwargs: Any) -> Any:
        raise secret_store.agent_client.AgentUnavailableError("no agent listening")

    monkeypatch.setattr(secret_store, "_agent_enabled", lambda cfg: True)
    monkeypatch.setattr(secret_store.agent_client, "call", _unavailable)
    cfg = _load(tmp_path, monkeypatch)

    secret_store.write_text(cfg, "google_token", "secret-value")
    value, backend = secret_store.read_text_and_backend(cfg, "google_token")
    secret_store.delete(cfg, "google_token")

    assert (value, backend) == ("secret-value", "file")


def test_write_text_primes_a_missing_agent_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)

    secret_store.write_text(cfg, "google_token", "secret-value")

    assert len(fake_agent.unlock_calls) == 1
    payload = json.loads(fake_agent.unlock_calls[0]["secret"])
    assert payload["values"]["google_token"] == "secret-value"


def test_write_text_does_not_reprime_an_already_live_agent_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)

    secret_store.write_text(cfg, "google_token", "first-value")
    secret_store.write_text(cfg, "google_token", "second-value")

    assert len(fake_agent.unlock_calls) == 1, (
        "an already-cached profile must not force a second Touch ID prompt "
        "just to persist a routine token refresh"
    )


def test_a_disabled_agent_never_calls_agent_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: the hermetic default (agent disabled) must never touch the real agent."""

    def _fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("agent_client.call must not be invoked when the agent is disabled")

    monkeypatch.setattr(secret_store.agent_client, "call", _fail)
    cfg = _load(tmp_path, monkeypatch)

    secret_store.write_text(cfg, "google_token", "secret-value")
    value, backend = secret_store.read_text_and_backend(cfg, "google_token")

    assert (value, backend) == ("secret-value", "file")


def test_agent_profile_key_differs_across_config_dirs_for_the_same_profile_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two config dirs sharing a profile name must not collide on one cache entry."""
    cfg_a = _load(tmp_path / "config-a", monkeypatch)
    cfg_b = _load(tmp_path / "config-b", monkeypatch)

    assert cfg_a.profile == cfg_b.profile == "default"
    assert secret_store._agent_profile_key(cfg_a) != secret_store._agent_profile_key(cfg_b)
    # Stable for the same config dir/profile across separate calls.
    assert secret_store._agent_profile_key(cfg_a) == secret_store._agent_profile_key(cfg_a)


def test_write_text_sends_the_configured_ttl_in_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    monkeypatch.setenv("BLUMKIN_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[profiles.default]\nclient_id = "test-client"\ntoken_reverify_after = "30m"\n'
    )
    cfg = load_config()

    secret_store.write_text(cfg, "google_token", "secret-value")

    assert fake_agent.unlock_calls[0]["ttl_seconds"] == 30 * 60


def test_delete_invalidates_the_agent_cache_for_that_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    """Regression test: a logout must not leave a stale credential agent-cached (PR #346 review)."""
    cfg = _load(tmp_path, monkeypatch)
    secret_store.write_text(cfg, "google_token", "secret-value")
    assert secret_store._agent_profile_key(cfg) in fake_agent.cached

    secret_store.delete(cfg, "google_token")

    assert secret_store._agent_profile_key(cfg) not in fake_agent.cached
    value, _ = secret_store.read_text_and_backend(cfg, "google_token")
    assert value is None, "a deleted secret must not still be served from the agent cache"


def test_delete_keyring_entry_invalidates_the_agent_cache_even_for_probe_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    monkeypatch.setattr(secret_store, "_agent_enabled", _REAL_AGENT_ENABLED)
    monkeypatch.setattr(secret_store.sys, "platform", "darwin")
    cfg = _load(tmp_path, monkeypatch)
    probe_cfg = replace(cfg, token_reverify_after=None)
    profile_key = secret_store._agent_profile_key(probe_cfg)
    fake_agent.cached[profile_key] = json.dumps(
        {"backend": "keyring", "slot": "google_token", "values": {"google_token": "secret-value"}}
    )

    secret_store.delete_keyring_entry(probe_cfg, "google_token")

    assert profile_key not in fake_agent.cached


def test_read_ms_bundle_and_backend_unlocks_and_then_reuses_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)
    secret_store._write_text_direct(cfg, "auth_record", "auth-record-value")
    secret_store._write_text_direct(cfg, "token_cache", "token-cache-value")

    first = secret_store.read_ms_bundle_and_backend(cfg)
    second = secret_store.read_ms_bundle_and_backend(cfg)

    expected = {"auth_record": "auth-record-value", "token_cache": "token-cache-value"}
    assert first == second == (expected, "file")
    assert len(fake_agent.unlock_calls) == 1, "the second read must be served from the cache"


def test_read_text_and_backend_treats_a_partial_ms_bundle_as_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    """A partial cached bundle must not shadow the direct backend (PR #346 review)."""
    cfg = _load(tmp_path, monkeypatch)
    # Prime a bundle with only one of the two bundled kinds present, as could
    # happen between `auth.create_credential`'s two sequential writes.
    profile_key = secret_store._agent_profile_key(cfg)
    fake_agent.cached[profile_key] = json.dumps(
        {"backend": "file", "slot": "ms_credentials", "values": {"auth_record": "stale-only"}}
    )
    secret_store._write_text_direct(cfg, "auth_record", "auth-record-value")
    secret_store._write_text_direct(cfg, "token_cache", "token-cache-value")

    value, backend = secret_store.read_text_and_backend(cfg, "token_cache")

    assert (value, backend) == ("token-cache-value", "file")


def test_write_text_refreshes_a_live_ms_bundle_without_a_new_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    """A silent refresh must not leave `auth status` reading the pre-refresh token (#947)."""
    cfg = _load(tmp_path, monkeypatch)
    secret_store.write_text(cfg, "auth_record", "record")
    secret_store.write_text(cfg, "token_cache", "old-token")
    assert secret_store.read_ms_bundle_and_backend(cfg)[0]["token_cache"] == "old-token"
    unlocks = len(fake_agent.unlock_calls)

    secret_store.write_text(cfg, "token_cache", "new-token")

    bundle, _backend = secret_store.read_ms_bundle_and_backend(cfg)
    assert bundle == {"auth_record": "record", "token_cache": "new-token"}
    assert len(fake_agent.unlock_calls) == unlocks, "no unlock, so no presence check"
    assert len(fake_agent.replace_calls) == 1


def test_an_older_agent_without_replace_secret_leaves_the_entry_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)
    secret_store.write_text(cfg, "auth_record", "record")
    secret_store.write_text(cfg, "token_cache", "old-token")
    secret_store.read_ms_bundle_and_backend(cfg)
    real = fake_agent.call

    def old_agent(cmd: str, **kwargs: Any) -> dict[str, Any]:
        if cmd == "replace_secret":
            return {"ok": False, "error": "unknown_command"}
        return real(cmd, **kwargs)

    monkeypatch.setattr(secret_store.agent_client, "call", old_agent)

    secret_store.write_text(cfg, "token_cache", "new-token")  # must not raise

    assert (
        json.loads(next(iter(fake_agent.cached.values())))["values"]["token_cache"] == "old-token"
    )


def test_write_text_never_replaces_into_a_profile_with_no_cached_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)

    secret_store.write_text(cfg, "google_token", "value")
    secret_store.write_text(cfg, "google_token", "value2")

    assert fake_agent.replace_calls == [], "only a bundled Microsoft entry is replaced"


def test_a_swap_that_loses_leaves_the_entry_alone_and_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    """Two writers must not restore each other's old sibling value (#947 review)."""
    cfg = _load(tmp_path, monkeypatch)
    secret_store.write_text(cfg, "auth_record", "A0")
    secret_store.write_text(cfg, "token_cache", "T0")
    secret_store.read_ms_bundle_and_backend(cfg)
    key = secret_store._agent_profile_key(cfg)
    real = fake_agent.call

    def racing(cmd: str, **kwargs: Any) -> dict[str, Any]:
        if cmd == "replace_secret":
            # Another writer changes the sibling between this writer's snapshot and its swap.
            payload = json.loads(fake_agent.cached[key])
            payload["values"]["auth_record"] = "A1"
            fake_agent.cached[key] = json.dumps(payload, separators=(",", ":"))
        return real(cmd, **kwargs)

    monkeypatch.setattr(secret_store.agent_client, "call", racing)
    before = len(fake_agent.replace_calls)

    secret_store.write_text(cfg, "token_cache", "T1")

    assert json.loads(fake_agent.cached[key])["values"] == {
        "auth_record": "A1",
        "token_cache": "T0",
    }
    assert len(fake_agent.replace_calls) == before + 1, "a lost swap is not retried"


def test_a_writer_delayed_past_a_logout_and_new_sign_in_cannot_overwrite_the_new_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_agent: _FakeAgent
) -> None:
    cfg = _load(tmp_path, monkeypatch)
    secret_store.write_text(cfg, "auth_record", "A0")
    secret_store.write_text(cfg, "token_cache", "old-token")
    secret_store.read_ms_bundle_and_backend(cfg)
    key = secret_store._agent_profile_key(cfg)
    real_write = secret_store._write_text_direct

    def slow_write(c: Any, k: Any, t: Any) -> None:
        real_write(c, k, t)
        # While this writer is paused after its write: logout, then a new sign-in primes the cache.
        fake_agent.cached[key] = json.dumps(
            {
                "backend": "file",
                "slot": "ms_credentials",
                "values": {"auth_record": "A-new", "token_cache": "new-signin-token"},
            },
            separators=(",", ":"),
        )

    monkeypatch.setattr(secret_store, "_write_text_direct", slow_write)

    secret_store.write_text(cfg, "token_cache", "delayed-old-token")

    assert json.loads(fake_agent.cached[key])["values"]["token_cache"] == "new-signin-token"
