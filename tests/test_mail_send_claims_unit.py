"""Mail send-draft claims its draft, so overlapping sends cannot both deliver (issue #877)."""

from __future__ import annotations

import asyncio
import multiprocessing
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httplib2
import httpx
import pytest
from googleapiclient.errors import HttpError
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from blumkin.compose_state import (
    DraftClaimedError,
    claim_draft,
    claim_for_emit,
    record_composed,
    release_claim,
)
from blumkin.config import BlumkinConfig
from blumkin.providers.google import mail_writes as google_mail
from blumkin.skills.mail import mail_send_draft

_DRAFT = "AAMk-draft-1"


def _cfg(tmp_path: Path) -> BlumkinConfig:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(exist_ok=True)
    return cast(
        BlumkinConfig,
        SimpleNamespace(
            client_id="x",
            compose_state_path=tmp_path / "compose_state.json",
            config_dir=config_dir,
            preferences=SimpleNamespace(confirm_cooldown_seconds=0),
        ),
    )


def _graph(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    draft = client.me.messages.by_message_id.return_value
    draft.send.post = AsyncMock(return_value=None)
    draft.patch = AsyncMock(return_value=None)
    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", lambda _cfg: client)
    return client


def _post(client: MagicMock) -> AsyncMock:
    return cast(AsyncMock, client.me.messages.by_message_id.return_value.send.post)


def _refused(status: int) -> ODataError:
    return ODataError(response_status_code=status, error=MainError(message="no"))


def _send(cfg: BlumkinConfig) -> dict[str, Any]:
    return asyncio.run(mail_send_draft(draft_id=_DRAFT, config=cfg))


def test_a_second_send_while_one_is_in_flight_is_refused_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    client = _graph(monkeypatch)
    assert claim_draft(cfg, _DRAFT, ttl_seconds=600) is True  # the first send is in flight
    with pytest.raises(DraftClaimedError, match="already being sent"):
        _send(cfg)
    _post(client).assert_not_awaited()


def test_two_overlapping_sends_deliver_exactly_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    client = _graph(monkeypatch)
    release = asyncio.Event()

    async def slow_send(**_kwargs: Any) -> None:
        await release.wait()

    _post(client).side_effect = slow_send

    async def race() -> list[object]:
        first = asyncio.ensure_future(mail_send_draft(draft_id=_DRAFT, config=cfg))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        second = await asyncio.gather(
            mail_send_draft(draft_id=_DRAFT, config=cfg), return_exceptions=True
        )
        release.set()
        return [await first, second[0]]

    first, second = asyncio.run(race())
    assert isinstance(first, dict) and first["sent"] == _DRAFT
    assert isinstance(second, DraftClaimedError)
    assert _post(client).await_count == 1


def test_a_send_is_one_attempt_without_graph_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kiota_http.middleware.options import RetryHandlerOption

    cfg = _cfg(tmp_path)
    client = _graph(monkeypatch)
    _send(cfg)
    options = cast(Any, _post(client).await_args).kwargs["request_configuration"].options
    retry = next(o for o in options if isinstance(o, RetryHandlerOption))
    assert retry.max_retry == 0 and retry.should_retry is False


def test_a_draft_with_no_record_here_is_still_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A draft made elsewhere cannot be claimed: that fails open, as the cooldown does."""
    cfg = _cfg(tmp_path)
    client = _graph(monkeypatch)
    assert _send(cfg)["sent"] == _DRAFT
    _post(client).assert_awaited_once()


@pytest.mark.parametrize("status", [400, 403, 404, 429])
def test_a_send_graph_refused_releases_the_claim_so_a_retry_can_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    client = _graph(monkeypatch)
    _post(client).side_effect = _refused(status)
    with pytest.raises(ODataError):
        _send(cfg)
    _post(client).side_effect = None
    assert _send(cfg)["sent"] == _DRAFT


@pytest.mark.parametrize(
    "error", [_refused(503), _refused(504), TimeoutError("no answer"), httpx.ReadTimeout("slow")]
)
def test_a_send_with_an_unknown_outcome_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: BaseException
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    client = _graph(monkeypatch)
    _post(client).side_effect = error
    with pytest.raises(type(error)):
        _send(cfg)
    with pytest.raises(DraftClaimedError, match="unknown result"):
        _send(cfg)
    assert _post(client).await_count == 1  # the retry never reached Graph


def test_a_sign_in_failure_before_the_send_leaves_nothing_claimed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)

    def failing(_cfg: object) -> None:
        raise RuntimeError("sign-in failed")

    monkeypatch.setattr("blumkin.skills.mail.create_graph_client", failing)
    with pytest.raises(RuntimeError):
        _send(cfg)
    assert claim_draft(cfg, _DRAFT, ttl_seconds=600) is True


def test_claim_for_emit_says_won_unknown_or_held(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert claim_for_emit(cfg, "nobody", ttl_seconds=600) is False  # no record: fails open
    record_composed(cfg, "d1")
    assert claim_for_emit(cfg, "d1", ttl_seconds=600) is True
    with pytest.raises(DraftClaimedError):
        claim_for_emit(cfg, "d1", ttl_seconds=600)
    release_claim(cfg, "d1")
    assert claim_for_emit(cfg, "d1", ttl_seconds=600) is True


def _race_worker(path: str, config_dir: str, queue: Any) -> None:
    cfg = SimpleNamespace(
        compose_state_path=Path(path),
        config_dir=Path(config_dir),
        preferences=SimpleNamespace(confirm_cooldown_seconds=0),
    )
    try:
        queue.put(claim_for_emit(cast(Any, cfg), "d-race", ttl_seconds=600))
    except DraftClaimedError:
        queue.put("held")


def test_separate_processes_racing_on_one_mail_draft_claim_it_exactly_once(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, "d-race")
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    workers = [
        ctx.Process(
            target=_race_worker, args=(str(cfg.compose_state_path), str(cfg.config_dir), queue)
        )
        for _ in range(6)
    ]
    for worker in workers:
        worker.start()
    results = [queue.get(timeout=60) for _ in workers]
    for worker in workers:
        worker.join(timeout=60)
    assert results.count(True) == 1 and results.count("held") == 5


def _gmail(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> list[int]:
    sent: list[int] = []
    monkeypatch.setattr(google_mail, "_gmail_service", lambda _cfg: MagicMock())
    monkeypatch.setattr(google_mail, "_resolve_draft", lambda _service, mid: (mid, None))

    def fake_execute(_request: Any, **_kwargs: Any) -> Any:
        sent.append(1)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(google_mail, "execute", fake_execute)
    return sent


def _http(status: int) -> HttpError:
    return HttpError(cast(Any, SimpleNamespace(status=status, reason="x")), b"{}")


def _gmail_send(cfg: BlumkinConfig) -> dict[str, Any]:
    return asyncio.run(google_mail.mail_send_draft(draft_id=_DRAFT, config=cfg))


def test_gmail_refuses_a_second_send_while_one_is_in_flight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    sent = _gmail(monkeypatch, {"id": "m", "threadId": "t"})
    assert claim_draft(cfg, _DRAFT, ttl_seconds=600) is True
    with pytest.raises(DraftClaimedError):
        _gmail_send(cfg)
    assert sent == []


def test_gmail_a_4xx_releases_the_claim_and_a_5xx_keeps_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    sent = _gmail(monkeypatch, _http(403))
    with pytest.raises(HttpError):
        _gmail_send(cfg)
    sent = _gmail(monkeypatch, _http(503))
    with pytest.raises(HttpError):
        _gmail_send(cfg)  # claimable again after the 403
    with pytest.raises(DraftClaimedError):
        _gmail_send(cfg)  # but a 5xx may have delivered: kept
    assert sent == [1]


def test_gmail_a_draft_with_no_record_is_still_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent = _gmail(monkeypatch, {"id": "m", "threadId": "t"})
    assert _gmail_send(_cfg(tmp_path))["sent"] == _DRAFT
    assert sent == [1]


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("refused"),
        socket.gaierror("no host"),
        httplib2.ServerNotFoundError("x"),
    ],
)
def test_gmail_a_transport_error_keeps_the_claim_because_the_send_may_have_gone_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: BaseException
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    _gmail(monkeypatch, error)
    with pytest.raises(type(error)):
        _gmail_send(cfg)
    with pytest.raises(DraftClaimedError):
        _gmail_send(cfg)  # the client may have reconnected after the request was processed


def test_gmail_a_timeout_may_have_sent_so_it_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    _gmail(monkeypatch, TimeoutError("slow"))
    with pytest.raises(TimeoutError):
        _gmail_send(cfg)
    with pytest.raises(DraftClaimedError):
        _gmail_send(cfg)


def test_a_failure_preparing_the_send_releases_the_claim_because_nothing_was_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, _DRAFT)
    client = _graph(monkeypatch)

    async def broken(*_args: Any, **_kwargs: Any) -> str | None:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr("blumkin.skills.mail._defer_delivery", broken)
    with pytest.raises(httpx.ReadTimeout):
        _send(cfg)
    _post(client).assert_not_awaited()
    assert claim_draft(cfg, _DRAFT, ttl_seconds=600) is True


def test_gmail_a_send_by_message_id_is_held_by_a_claim_on_the_draft_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    record_composed(cfg, "draft-D")
    sent = _gmail(monkeypatch, {"id": "m", "threadId": "t"})
    monkeypatch.setattr(google_mail, "_resolve_draft", lambda _service, _mid: ("draft-D", None))
    assert claim_draft(cfg, "draft-D", ttl_seconds=600) is True  # a send by draft id is in flight
    with pytest.raises(DraftClaimedError):
        asyncio.run(google_mail.mail_send_draft(draft_id="message-M", config=cfg))
    assert sent == []
