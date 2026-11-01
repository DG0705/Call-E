"""Read-only diagnostics API for the live testing health checklist.

Every route resolves the tenant with ``get_effective_tenant_id`` so an API-key
caller can only ever see its own tenant's events and checks (a service caller
must pass an explicit ``tenant_id``). Nothing here mutates call state; the only
POST runs a diagnostic check. Errors are returned in the platform envelope and
never expose secrets.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from call_e_shared.auth_middleware import get_effective_tenant_id
from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from voice_service.live_health.checks import HealthChecker, _summarize
from voice_service.live_health.events import DiagnosticEventBus
from voice_service.live_health.models import (
    CheckResult,
    DiagnosticEvent,
    HealthResponse,
    HealthSummary,
    TestRun,
)

router = APIRouter(tags=["diagnostics"])

STALE_AFTER_SECONDS = 120
_SSE_HEARTBEAT_SECONDS = 15.0
_SSE_MAX_EVENTS = 500


def _bus(request: Request) -> DiagnosticEventBus:
    return request.app.state.diagnostics_bus


def _checker(request: Request) -> HealthChecker:
    return request.app.state.diagnostics_checker


class CurrentHealthResponse(BaseModel):
    tenant_id: str
    view: str
    checks: list[CheckResult]
    summary: HealthSummary
    stale_after_seconds: int


class DiagnosticReport(BaseModel):
    tenant_id: str
    generated_at: datetime
    redaction_note: str
    current: CurrentHealthResponse
    latest_run: TestRun | None
    recent_events: list[DiagnosticEvent]


@router.get("/api/v1/diagnostics/health", response_model=HealthResponse)
async def run_health_checks(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
    trigger: str = Query(default="manual", min_length=1, max_length=32),
) -> HealthResponse:
    """Run the full checklist now and preserve it as a new test run."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    run = await _checker(request).run_checks(
        tenant_id=effective_tenant, trigger=trigger
    )
    return HealthResponse(
        tenant_id=effective_tenant,
        view="latest_run",
        run=run,
        stale_after_seconds=STALE_AFTER_SECONDS,
    )


@router.get(
    "/api/v1/diagnostics/health/current", response_model=CurrentHealthResponse
)
async def current_health(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
) -> CurrentHealthResponse:
    """Latest known status per check (no re-run), flagged stale when old."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    checks = _checker(request).current_health(stale_after_seconds=STALE_AFTER_SECONDS)
    return CurrentHealthResponse(
        tenant_id=effective_tenant,
        view="current",
        checks=checks,
        summary=_summarize(checks, datetime.now(timezone.utc)),
        stale_after_seconds=STALE_AFTER_SECONDS,
    )


@router.get("/api/v1/diagnostics/runs/latest", response_model=TestRun | None)
async def latest_run(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
) -> TestRun | None:
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    run = _checker(request).latest_run()
    if run is not None and run.tenant_id != effective_tenant:
        return None
    return run


@router.get("/api/v1/diagnostics/runs", response_model=list[TestRun])
async def list_runs(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
    limit: int = Query(default=10, ge=1, le=50),
) -> list[TestRun]:
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    return [
        run
        for run in _checker(request).runs(limit=limit)
        if run.tenant_id == effective_tenant
    ]


@router.post(
    "/api/v1/diagnostics/checks/{check_id}", response_model=CheckResult | None
)
async def run_single_check(
    request: Request,
    check_id: str,
    tenant_id: str = Query(default=None, min_length=1),
) -> CheckResult | None:
    """Run one diagnostic check on demand (currently: catalog_retrieval)."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    return await _checker(request).run_single_check(
        tenant_id=effective_tenant, check_id=check_id
    )


@router.get("/api/v1/diagnostics/events", response_model=list[DiagnosticEvent])
async def list_events(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
    call_id: str | None = Query(default=None, min_length=1),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[DiagnosticEvent]:
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    return _bus(request).history(
        tenant_id=effective_tenant, call_id=call_id, limit=limit
    )


@router.get("/api/v1/diagnostics/report", response_model=DiagnosticReport)
async def export_report(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
) -> DiagnosticReport:
    """Export a sanitized diagnostic snapshot for sharing/attachment."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    checker = _checker(request)
    checks = checker.current_health(stale_after_seconds=STALE_AFTER_SECONDS)
    latest = checker.latest_run()
    if latest is not None and latest.tenant_id != effective_tenant:
        latest = None
    return DiagnosticReport(
        tenant_id=effective_tenant,
        generated_at=datetime.now(timezone.utc),
        redaction_note=(
            "Secrets, credentials, authorization headers, caller phone numbers "
            "and audio are never included. Supplier rates and internal SKU data "
            "are out of scope."
        ),
        current=CurrentHealthResponse(
            tenant_id=effective_tenant,
            view="current",
            checks=checks,
            summary=_summarize(checks, datetime.now(timezone.utc)),
            stale_after_seconds=STALE_AFTER_SECONDS,
        ),
        latest_run=latest,
        recent_events=_bus(request).history(tenant_id=effective_tenant, limit=200),
    )


@router.get("/api/v1/diagnostics/events/stream")
async def stream_events(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
    call_id: str | None = Query(default=None, min_length=1),
) -> StreamingResponse:
    """Server-sent events for the live per-call timeline (tenant-scoped)."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    bus = _bus(request)

    async def event_source():
        queue = bus.subscribe(tenant_id=effective_tenant, call_id=call_id)
        sent = 0
        try:
            yield f"event: ready\ndata: {json.dumps({'tenant_id': effective_tenant})}\n\n"
            while sent < _SSE_MAX_EVENTS:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=_SSE_HEARTBEAT_SECONDS
                    )
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                payload = event.model_dump(mode="json")
                yield f"event: diagnostic\ndata: {json.dumps(payload)}\n\n"
                sent += 1
        except asyncio.CancelledError:
            raise
        finally:
            bus.unsubscribe(queue)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
