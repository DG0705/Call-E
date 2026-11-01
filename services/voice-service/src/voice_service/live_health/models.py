"""Pydantic models for the live testing health checklist.

Statuses map to the dashboard glyphs: PASS ✓, FAIL ✗, DEGRADED ⚠,
CHECKING ◷, NOT_TESTED —. A check is only PASS when an actual probe or an
observed event proved it; a running container is never sufficient evidence.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class CheckStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    DEGRADED = "degraded"
    CHECKING = "checking"
    NOT_TESTED = "not_tested"


class CheckGroup(str, Enum):
    INFRASTRUCTURE = "infrastructure"
    KNOWLEDGE_AI = "knowledge_ai"
    LIVE_CALL = "live_call"


class CauseKind(str, Enum):
    """Distinguish an evidenced root cause from a mere possibility."""

    CONFIRMED = "confirmed"
    POSSIBLE = "possible"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class CheckResult(BaseModel):
    """Outcome of one diagnostic check.

    ``evidence`` records what was actually observed (a probe response, an
    event count) so the UI never has to infer success from a container state.
    """

    id: str
    group: CheckGroup
    label: str
    status: CheckStatus
    component: str
    last_checked: datetime | None = None
    duration_ms: int | None = None
    detail: str = ""
    impact: str = ""
    suggested_action: str = ""
    error: str | None = None
    error_code: str | None = None
    log_ref: str | None = None
    cause_kind: CauseKind | None = None
    evidence: str = ""
    stale: bool = False


class DiagnosticEvent(BaseModel):
    """One structured call/turn event captured from the voice-service loggers."""

    ts: datetime
    tenant_id: str | None = None
    event: str
    component: str
    status: CheckStatus = CheckStatus.NOT_TESTED
    call_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    request_id: str | None = None
    duration_ms: int | None = None
    explanation: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class HealthSummary(BaseModel):
    """Counts are always calculated from the checks, never hardcoded."""

    passed: int = 0
    failed: int = 0
    degraded: int = 0
    checking: int = 0
    not_tested: int = 0
    first_failure: CheckResult | None = None
    generated_at: datetime = Field(default_factory=_utcnow)


class TestRun(BaseModel):
    """A preserved snapshot of one diagnostic run.

    The 'Latest Test Run' view keeps these errors even after the system
    recovers, unlike 'Current System Health' which shows only latest status.
    """

    id: str
    tenant_id: str
    trigger: str
    started_at: datetime
    finished_at: datetime | None = None
    checks: list[CheckResult] = Field(default_factory=list)
    summary: HealthSummary = Field(default_factory=HealthSummary)


class HealthResponse(BaseModel):
    """Envelope for the live health checklist endpoint."""

    tenant_id: str
    view: str
    run: TestRun
    stale_after_seconds: int
