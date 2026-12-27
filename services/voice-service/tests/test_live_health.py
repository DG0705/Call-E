"""Tests for the live testing health checklist (Task E).

Covers the acceptance-critical behaviours: a running container is never enough
to PASS, a 200-with-zero-results retrieval is DEGRADED (never success), an HTTP
error is FAIL, recovery is reflected in current health while a preserved run
keeps the earlier failure, live-call checks stay NOT_TESTED until real events
arrive, errors are sanitized, and every diagnostic surface is tenant-isolated.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from voice_service.app import create_voice_app
from voice_service.live_health import checks as checks_module
from voice_service.live_health.checks import (
    DiagnosticsConfig,
    HealthChecker,
    _summarize,
)
from voice_service.live_health.events import (
    TELEPHONY_EVENT_LOGGER,
    DiagnosticEventBus,
    EventCaptureHandler,
    attach_event_capture,
    detach_event_capture,
)
from voice_service.live_health.models import (
    CauseKind,
    CheckGroup,
    CheckResult,
    CheckStatus,
    DiagnosticEvent,
)
from voice_service.session_store import InMemoryVoiceSessionStore
from voice_service.stt import MockSTTProvider
from voice_service.telephony.mock_provider import MockTelephonyProvider
from voice_service.telephony.store import InMemoryCallStore
from voice_service.tts import MockTTSProvider

from call_e_shared.testing import auth_header, make_test_key, service_header

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _event(
    name: str,
    *,
    tenant_id: str = "kaari-planters",
    call_id: str | None = None,
    ts: datetime | None = None,
) -> DiagnosticEvent:
    return DiagnosticEvent(
        ts=ts or datetime.now(timezone.utc),
        tenant_id=tenant_id,
        event=name,
        component="voice-session",
        call_id=call_id,
    )


# -- summary ----------------------------------------------------------------


def test_summarize_counts_are_calculated_and_first_failure_is_prominent() -> None:
    checks = [
        CheckResult(id="a", group=CheckGroup.INFRASTRUCTURE, label="a", component="c", status=CheckStatus.PASS),
        CheckResult(id="b", group=CheckGroup.KNOWLEDGE_AI, label="b", component="c", status=CheckStatus.FAIL, detail="boom"),
        CheckResult(id="c", group=CheckGroup.KNOWLEDGE_AI, label="c", component="c", status=CheckStatus.DEGRADED),
        CheckResult(id="d", group=CheckGroup.LIVE_CALL, label="d", component="c", status=CheckStatus.NOT_TESTED),
    ]
    summary = _summarize(checks, datetime.now(timezone.utc))
    assert (summary.passed, summary.failed, summary.degraded, summary.not_tested) == (1, 1, 1, 1)
    assert summary.first_failure is not None
    assert summary.first_failure.id == "b"


# -- event bus --------------------------------------------------------------


def test_bus_history_is_tenant_scoped_and_bounded() -> None:
    bus = DiagnosticEventBus(history_limit=3)
    for i in range(5):
        bus.publish(_event("turn_completed", tenant_id="a"))
    bus.publish(_event("turn_completed", tenant_id="b"))
    a_events = bus.history(tenant_id="a")
    b_events = bus.history(tenant_id="b")
    assert all(e.tenant_id == "a" for e in a_events)
    assert len(b_events) == 1
    # history_limit keeps the deque bounded
    assert len(bus.history()) <= 3


def test_bus_count_observed_respects_since_window() -> None:
    bus = DiagnosticEventBus()
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    bus.publish(_event("turn_completed", ts=old))
    bus.publish(_event("turn_completed"))
    since = datetime.now(timezone.utc) - timedelta(minutes=30)
    assert bus.count_observed(tenant_id="kaari-planters", event_names=("turn_completed",), since=since) == 1


def test_bus_fanout_only_delivers_to_matching_subscriber() -> None:
    bus = DiagnosticEventBus()
    qa = bus.subscribe(tenant_id="a")
    qb = bus.subscribe(tenant_id="b")
    bus.publish(_event("call_answered", tenant_id="a"))
    assert qa.qsize() == 1
    assert qb.qsize() == 0
    bus.unsubscribe(qa)
    bus.unsubscribe(qb)
    assert bus._subscribers == []


# -- capture handler / sanitization ----------------------------------------


def test_capture_handler_sanitizes_secrets_and_maps_status() -> None:
    bus = DiagnosticEventBus()
    handler = EventCaptureHandler(bus)
    record = logging.LogRecord(
        name=TELEPHONY_EVENT_LOGGER,
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="turn failed",
        args=(),
        exc_info=None,
    )
    record.telephony_event = {  # type: ignore[attr-defined]
        "event": "turn_failed",
        "tenant_id": "kaari-planters",
        "call_id": "call-1",
        "password": "hunter2",
        "authorization": "Bearer secret",
        "api_key": "sk-live-nope",
        "detail": "STT timeout",
    }
    handler.emit(record)
    captured = bus.history()[0]
    assert captured.event == "turn_failed"
    assert captured.status is CheckStatus.FAIL
    assert captured.call_id == "call-1"
    # secrets never leak into details
    joined = " ".join(f"{k}={v}" for k, v in captured.details.items()).lower()
    assert "hunter2" not in joined
    assert "sk-live-nope" not in joined
    assert "bearer secret" not in joined
    assert captured.details.get("detail") == "STT timeout"


def test_attach_detach_event_capture_roundtrip() -> None:
    bus = DiagnosticEventBus()
    logger = logging.getLogger(TELEPHONY_EVENT_LOGGER)
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    handler = attach_event_capture(bus)
    try:
        logger.info(
            "call answered",
            extra={"telephony_event": {"event": "call_answered", "tenant_id": "t1"}},
        )
        assert any(e.event == "call_answered" for e in bus.history())
    finally:
        detach_event_capture(handler)
        logger.setLevel(previous_level)
    logger.info(
        "after detach",
        extra={"telephony_event": {"event": "call_ended", "tenant_id": "t1"}},
    )
    assert not any(e.event == "call_ended" for e in bus.history())


# -- observed (live-call) checks -------------------------------------------


def test_live_call_checks_not_tested_until_real_events() -> None:
    checker = HealthChecker(bus=DiagnosticEventBus(), config=DiagnosticsConfig())
    result = asyncio.run(checker._check_turn_success("kaari-planters"))
    assert result.status is CheckStatus.NOT_TESTED
    assert result.group is CheckGroup.LIVE_CALL


def test_live_call_check_passes_on_observed_success() -> None:
    bus = DiagnosticEventBus()
    bus.publish(_event("turn_completed"))
    checker = HealthChecker(bus=bus, config=DiagnosticsConfig())
    result = asyncio.run(checker._check_turn_success("kaari-planters"))
    assert result.status is CheckStatus.PASS


def test_live_call_check_degraded_when_success_and_failure() -> None:
    bus = DiagnosticEventBus()
    bus.publish(_event("turn_completed"))
    bus.publish(_event("turn_failed"))
    checker = HealthChecker(bus=bus, config=DiagnosticsConfig())
    result = asyncio.run(checker._check_turn_success("kaari-planters"))
    assert result.status is CheckStatus.DEGRADED
    assert result.cause_kind is CauseKind.CONFIRMED


def test_live_call_check_ignores_other_tenant_events() -> None:
    bus = DiagnosticEventBus()
    bus.publish(_event("turn_completed", tenant_id="other-tenant"))
    checker = HealthChecker(bus=bus, config=DiagnosticsConfig())
    result = asyncio.run(checker._check_turn_success("kaari-planters"))
    assert result.status is CheckStatus.NOT_TESTED


# -- recent_call five-state classifier --------------------------------------


def _recent_checker(*events: DiagnosticEvent) -> HealthChecker:
    bus = DiagnosticEventBus()
    for event in events:
        bus.publish(event)
    return HealthChecker(bus=bus, config=DiagnosticsConfig())


def test_recent_call_no_activity_is_not_tested() -> None:
    checker = _recent_checker()
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.NOT_TESTED
    assert "No call activity" in result.detail


def test_recent_call_setup_failure_never_says_not_exercised() -> None:
    # Phase-4 requirement: never report "no live call exercised" when a call
    # was in fact attempted and failed before connecting.
    checker = _recent_checker(_event("inbound_setup_failed"))
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.cause_kind is CauseKind.CONFIRMED
    assert "never reached the agent" in result.detail
    assert "no live call" not in result.detail.lower()


def test_recent_call_call_failed_before_answer_is_fail() -> None:
    checker = _recent_checker(_event("call_created"), _event("call_failed"))
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.impact == "Inbound calls fail before the agent answers"


def test_recent_call_connected_all_turns_failed_is_fail() -> None:
    checker = _recent_checker(
        _event("call_answered"), _event("turn_failed"), _event("turn_failed")
    )
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert "every turn failed" in result.detail


def test_recent_call_connected_mixed_turns_is_degraded() -> None:
    checker = _recent_checker(
        _event("call_answered"), _event("turn_completed"), _event("turn_failed")
    )
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.DEGRADED
    assert result.cause_kind is CauseKind.CONFIRMED


def test_recent_call_connected_clean_success_is_pass() -> None:
    checker = _recent_checker(
        _event("call_answered"), _event("turn_completed"), _event("greeting_delivered")
    )
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.PASS
    assert "completed with no failures" in result.detail


def test_recent_call_answered_without_turn_outcome_is_undeterminable() -> None:
    # Connected but neither a completed turn nor a failure recorded: never a
    # false PASS from container health or a lone answer event.
    checker = _recent_checker(_event("call_answered"), _event("media_path_ready"))
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.DEGRADED
    assert result.cause_kind is CauseKind.POSSIBLE
    assert "cannot be determined" in result.detail


def test_recent_call_ignores_other_tenant_activity() -> None:
    checker = _recent_checker(_event("call_answered", tenant_id="other-tenant"))
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert result.status is CheckStatus.NOT_TESTED


def test_recent_call_evidence_reports_all_counts() -> None:
    checker = _recent_checker(
        _event("call_answered"), _event("turn_completed"), _event("turn_failed")
    )
    result = asyncio.run(checker._check_recent_call("kaari-planters"))
    assert "answered=1" in result.evidence
    assert "turn_ok=1" in result.evidence
    assert "turn_failed=1" in result.evidence
    assert "window=30m" in result.evidence


# -- catalog retrieval (mocked transport) ----------------------------------


def _patch_async_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(checks_module.httpx, "AsyncClient", factory)


def _checker_with_token() -> HealthChecker:
    config = DiagnosticsConfig(
        knowledge_service_url="http://knowledge.test",
        service_auth_token="svc-token",
        catalog_agent_id="kaari-sales-agent",
    )
    return HealthChecker(bus=DiagnosticEventBus(), config=config)


def test_catalog_retrieval_pass_requires_grounded_results(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Service-Token") == "svc-token"
        return httpx.Response(200, json={"results": [{"content": "The Rosa collection planter is 12 inch matte."}]})

    _patch_async_client(monkeypatch, handler)
    result = asyncio.run(_checker_with_token()._check_catalog_retrieval("kaari-planters"))
    assert result.status is CheckStatus.PASS


def test_catalog_retrieval_empty_200_is_degraded_not_success(monkeypatch) -> None:
    _patch_async_client(monkeypatch, lambda request: httpx.Response(200, json={"results": []}))
    result = asyncio.run(_checker_with_token()._check_catalog_retrieval("kaari-planters"))
    assert result.status is CheckStatus.DEGRADED
    assert "not treated as success" in result.detail


def test_catalog_retrieval_http_error_is_fail(monkeypatch) -> None:
    _patch_async_client(monkeypatch, lambda request: httpx.Response(503, json={"error": "embedding provider down"}))
    result = asyncio.run(_checker_with_token()._check_catalog_retrieval("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.error_code == "503"
    assert result.cause_kind is CauseKind.CONFIRMED


def test_catalog_retrieval_connect_error_is_sanitized_fail(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused token=abc123")

    _patch_async_client(monkeypatch, handler)
    result = asyncio.run(_checker_with_token()._check_catalog_retrieval("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.error is not None
    assert "token=***" in result.error  # secret-shaped fragment redacted


def test_catalog_recovery_updates_current_health(monkeypatch) -> None:
    checker = _checker_with_token()
    _patch_async_client(monkeypatch, lambda request: httpx.Response(503, json={"error": "down"}))
    failed = asyncio.run(
        checker.run_single_check(tenant_id="kaari-planters", check_id="catalog_retrieval")
    )
    assert failed is not None and failed.status is CheckStatus.FAIL

    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{"content": "atlas planter 8 inch"}]})

    _patch_async_client(monkeypatch, ok)
    recovered = asyncio.run(
        checker.run_single_check(tenant_id="kaari-planters", check_id="catalog_retrieval")
    )
    assert recovered is not None and recovered.status is CheckStatus.PASS
    current = {c.id: c for c in checker.current_health(stale_after_seconds=120)}
    assert current["catalog_retrieval"].status is CheckStatus.PASS


# -- agent tenant resolution (mocked transport) ----------------------------


def _agent_payload(status: str = "active", tenant_id: str = "kaari-planters") -> dict:
    return {
        "id": "kaari-sales-agent",
        "tenant_id": tenant_id,
        "name": "Kaari AI Sales Agent",
        "status": status,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def test_agent_resolution_hits_tenant_scoped_hop_with_service_token(monkeypatch) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["tenant"] = request.url.params.get("tenant_id", "")
        seen["token"] = request.headers.get("X-Service-Token", "")
        return httpx.Response(200, json=_agent_payload())

    _patch_async_client(monkeypatch, handler)
    result = asyncio.run(_checker_with_token()._check_agent_tenant("kaari-planters"))
    # Must use the caller-scoped resolution endpoint, never the tenant list.
    assert seen["path"] == "/api/v1/agents/kaari-sales-agent"
    assert seen["tenant"] == "kaari-planters"
    assert seen["token"] == "svc-token"
    assert result.status is CheckStatus.PASS


def test_agent_resolution_active_agent_is_pass(monkeypatch) -> None:
    _patch_async_client(
        monkeypatch, lambda request: httpx.Response(200, json=_agent_payload("active"))
    )
    result = asyncio.run(_checker_with_token()._check_agent_tenant("kaari-planters"))
    assert result.status is CheckStatus.PASS


def test_agent_resolution_non_active_agent_is_not_pass(monkeypatch) -> None:
    # Resolvable but paused: never a green tick just because the object exists.
    _patch_async_client(
        monkeypatch, lambda request: httpx.Response(200, json=_agent_payload("paused"))
    )
    result = asyncio.run(_checker_with_token()._check_agent_tenant("kaari-planters"))
    assert result.status is CheckStatus.DEGRADED
    assert result.cause_kind is CauseKind.POSSIBLE


def test_agent_resolution_missing_agent_is_fail(monkeypatch) -> None:
    _patch_async_client(monkeypatch, lambda request: httpx.Response(404, json={"error": "not found"}))
    result = asyncio.run(_checker_with_token()._check_agent_tenant("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.error_code == "404"
    assert result.cause_kind is CauseKind.CONFIRMED


def test_agent_resolution_wrong_tenant_is_fail(monkeypatch) -> None:
    # A response bound to another tenant breaks isolation -> never PASS.
    _patch_async_client(
        monkeypatch,
        lambda request: httpx.Response(200, json=_agent_payload(tenant_id="other-tenant")),
    )
    result = asyncio.run(_checker_with_token()._check_agent_tenant("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.error_code == "tenant_mismatch"


def test_agent_resolution_connect_error_is_fail(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("cannot connect secret=xyz789")

    _patch_async_client(monkeypatch, handler)
    result = asyncio.run(_checker_with_token()._check_agent_tenant("kaari-planters"))
    assert result.status is CheckStatus.FAIL
    assert result.error is not None
    assert "xyz789" not in result.error


# -- staleness --------------------------------------------------------------


def test_current_health_flags_stale_when_never_rerun() -> None:
    checker = HealthChecker(bus=DiagnosticEventBus(), config=DiagnosticsConfig())
    old = datetime.now(timezone.utc) - timedelta(seconds=600)
    checker._latest_by_check["knowledge_ready"] = CheckResult(
        id="knowledge_ready",
        group=CheckGroup.KNOWLEDGE_AI,
        label="k",
        component="knowledge-service",
        status=CheckStatus.PASS,
        last_checked=old,
    )
    current = {c.id: c for c in checker.current_health(stale_after_seconds=120)}
    assert current["knowledge_ready"].stale is True


# -- routes / tenant isolation ---------------------------------------------


def _build_client(*, auth_store) -> TestClient:
    return TestClient(
        create_voice_app(
            session_store=InMemoryVoiceSessionStore(),
            call_store=InMemoryCallStore(),
            telephony_provider=MockTelephonyProvider(),
            stt_provider=MockSTTProvider(),
            tts_provider=MockTTSProvider(),
            auth_store=auth_store,
        )
    )


def test_diagnostics_events_require_auth() -> None:
    store, _ = make_test_key("kaari-planters")
    client = _build_client(auth_store=store)
    resp = client.get("/api/v1/diagnostics/events")
    assert resp.status_code == 401


def test_diagnostics_events_are_tenant_isolated() -> None:
    store, key_a = make_test_key("tenant-a")
    client = _build_client(auth_store=store)
    bus = client.app.state.diagnostics_bus
    bus.publish(_event("turn_completed", tenant_id="tenant-a", call_id="c-a"))
    bus.publish(_event("turn_completed", tenant_id="tenant-b", call_id="c-b"))

    resp = client.get("/api/v1/diagnostics/events", headers=auth_header(key_a))
    assert resp.status_code == 200
    events = resp.json()
    assert len(events) == 1
    assert events[0]["tenant_id"] == "tenant-a"
    assert events[0]["call_id"] == "c-a"


def test_service_caller_must_supply_tenant_and_is_scoped(monkeypatch) -> None:
    monkeypatch.setenv("SERVICE_AUTH_TOKEN", "test-service-token")
    store, _ = make_test_key("tenant-a")
    client = _build_client(auth_store=store)
    bus = client.app.state.diagnostics_bus
    bus.publish(_event("call_answered", tenant_id="tenant-a"))
    bus.publish(_event("call_answered", tenant_id="tenant-b"))

    resp = client.get(
        "/api/v1/diagnostics/events",
        headers=service_header(),
        params={"tenant_id": "tenant-b"},
    )
    assert resp.status_code == 200
    events = resp.json()
    assert all(e["tenant_id"] == "tenant-b" for e in events)
    assert len(events) == 1


def test_latest_run_is_none_before_any_run() -> None:
    store, key = make_test_key("kaari-planters")
    client = _build_client(auth_store=store)
    resp = client.get("/api/v1/diagnostics/runs/latest", headers=auth_header(key))
    assert resp.status_code == 200
    assert resp.json() is None


def test_report_is_sanitized_and_scoped() -> None:
    store, key = make_test_key("kaari-planters")
    client = _build_client(auth_store=store)
    bus = client.app.state.diagnostics_bus
    bus.publish(_event("turn_failed", tenant_id="kaari-planters"))
    bus.publish(_event("turn_completed", tenant_id="other"))
    resp = client.get("/api/v1/diagnostics/report", headers=auth_header(key))
    assert resp.status_code == 200
    body = resp.json()
    assert body["tenant_id"] == "kaari-planters"
    assert "redaction_note" in body
    assert all(e["tenant_id"] == "kaari-planters" for e in body["recent_events"])
