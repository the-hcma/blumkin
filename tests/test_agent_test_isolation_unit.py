"""The hermetic suite never reaches the developer's real agent (issue #902)."""

from __future__ import annotations

import os
import socket
import threading
from pathlib import Path

import pytest

from blumkin import secret_store
from blumkin.agent import client as agent_client
from blumkin.agent import paths as agent_paths
from blumkin.agent import protocol as agent_protocol
from blumkin.config import load_config


def _real_socket_path(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where a process with no override would find the agent, without creating anything."""
    with monkeypatch.context() as ctx:
        ctx.delenv("BLUMKIN_AGENT_RUNTIME_DIR", raising=False)
        return agent_paths.runtime_base_dir() / f"blumkin-agent-{os.getuid()}" / "agent.sock"


def _serve_one_request(path: Path, requests: list[dict[str, object]]) -> threading.Thread:
    """A fake agent: accept one connection, record its request, answer ok."""
    path.parent.mkdir(parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                requests.append(agent_protocol.recv_message(conn, timeout=5))
                agent_protocol.send_message(conn, {"ok": True})
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread


def test_a_tests_agent_socket_is_not_the_real_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the conftest fixture is removed: the path would then be the real default."""
    sandbox = agent_paths.socket_path()
    assert sandbox != _real_socket_path(monkeypatch)
    runtime = Path(os.environ["BLUMKIN_AGENT_RUNTIME_DIR"])
    assert runtime.name.startswith("blk-agent-")
    assert sandbox.is_relative_to(runtime)
    assert not sandbox.exists()


def test_a_lock_from_a_test_finds_no_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    # The client refuses before connecting on a platform with no agent (Linux CI); this test is
    # about the socket lookup, so treat the platform as supported.
    monkeypatch.setattr(agent_client, "is_supported_platform", lambda: True)
    with pytest.raises(agent_client.AgentUnavailableError):
        agent_client.call("lock", spawn=False)


def test_cache_invalidation_still_sends_its_lock_but_only_to_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The path under test really locks; with an agent in the sandbox, that agent gets it."""
    monkeypatch.setattr(agent_client, "is_supported_platform", lambda: True)
    requests: list[dict[str, object]] = []
    thread = _serve_one_request(agent_paths.socket_path(), requests)

    secret_store.invalidate_agent_cache(load_config())

    thread.join(timeout=5)
    assert [request.get("cmd") for request in requests] == ["lock"]


def test_cache_invalidation_with_no_agent_is_a_quiet_no_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing listening it returns normally: the lock went nowhere and nothing failed."""
    monkeypatch.setattr(agent_client, "is_supported_platform", lambda: True)
    assert not agent_paths.socket_path().exists()
    secret_store.invalidate_agent_cache(load_config())
    assert not agent_paths.socket_path().exists()
