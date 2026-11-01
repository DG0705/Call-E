"""Real diagnostic probes for the live testing health checklist.

Every check performs an ACTUAL probe (an HTTP readiness call, a TCP connect, a
grounded retrieval, or an observed call event) — never 'the container is
running'. Failures are bounded by a per-check timeout, sanitized (no secrets),
and recorded with evidence so the dashboard can distinguish a confirmed root
cause from a possibility. Live-call checks stay NOT_TESTED until a real call
produces the corresponding events, which is what keeps the 'pending human
verification' state honest.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from voice_service.live_health.events import DiagnosticEventBus
from voice_service.live_health.models import (
    CauseKind,
    CheckGroup,
    CheckResult,
    CheckStatus,
    HealthSummary,
    TestRun,
)
from voice_service.telephony.observability import safe_error_message

DEFAULT_KNOWLEDGE_URL = "http://knowledge-service:8000"
_CHECK_TIMEOUT_SECONDS = 6.0
_LIVE_EVENT_WINDOW = timedelta(minutes=30)
_CATALOG_QUERY = "What sizes and prices do the planters come in?"
_CATALOG_GROUNDING_TOKENS = ("collection", "planter", "₹", "matte", "inch", "rosa", "atlas")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class DiagnosticsConfig:
    """Endpoints/credentials the checker probes, read from the environment."""

    agent_service_url: str = field(
        default_factory=lambda: os.getenv(
            "AGENT_SERVICE_URL", "http://agent-service:8000"
        )
    )
    knowledge_service_url: str = field(
        default_factory=lambda: os.getenv("KNOWLEDGE_SERVICE_URL", DEFAULT_KNOWLEDGE_URL)
    )
    service_auth_token: str | None = field(
        default_factory=lambda: os.getenv("SERVICE_AUTH_TOKEN") or None
    )
    asterisk_url: str | None = field(
        default_factory=lambda: os.getenv("ASTERISK_URL") or None
    )
    asterisk_username: str | None = field(
        default_factory=lambda: os.getenv("ASTERISK_USERNAME") or None
    )
    asterisk_password: str | None = field(
        default_factory=lambda: os.getenv("ASTERISK_PASSWORD") or None
    )
    mongodb_url: str | None = field(
        default_factory=lambda: os.getenv("MONGODB_URL") or None
    )
    rabbitmq_url: str | None = field(
        default_factory=lambda: os.getenv("RABBITMQ_URL") or None
    )
    catalog_agent_id: str = field(
        default_factory=lambda: os.getenv("DEV_INBOUND_AGENT_ID", "kaari-sales-agent")
    )


def _host_port(url: str | None, default_port: int) -> tuple[str, int] | None:
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return None
    return host, parsed.port or default_port


class HealthChecker:
    """Runs the grouped checklist and preserves bounded test-run history."""

    def __init__(
        self,
        *,
        bus: DiagnosticEventBus,
        config: DiagnosticsConfig | None = None,
        live_runner_active: Callable[[], bool] | None = None,
        run_history_limit: int = 20,
    ) -> None:
        self._bus = bus
        self._config = config or DiagnosticsConfig()
        self._live_runner_active = live_runner_active or (lambda: False)
        self._runs: list[TestRun] = []
        self._run_history_limit = run_history_limit
        self._latest_by_check: dict[str, CheckResult] = {}
        self._run_counter = 0

    # -- public API ------------------------------------------------------

    async def run_checks(self, *, tenant_id: str, trigger: str = "manual") -> TestRun:
        started = _utcnow()
        self._run_counter += 1
        run_id = f"run-{started.strftime('%Y%m%d%H%M%S')}-{self._run_counter}"
        results = await asyncio.gather(
            self._check_live_runner(),
            self._check_mongodb(),
            self._check_rabbitmq(),
            self._check_asterisk_ari(),
            self._check_knowledge_ready(),
            self._check_catalog_retrieval(tenant_id),
            self._check_agent_health(),
            self._check_agent_tenant(tenant_id),
            self._check_recent_call(tenant_id),
            self._check_caller_audio(tenant_id),
            self._check_turn_success(tenant_id),
            self._check_barge_in(tenant_id),
            self._check_dev_phone_registered(),
        )
        checks = list(results)
        finished = _utcnow()
        run = TestRun(
            id=run_id,
            tenant_id=tenant_id,
            trigger=trigger,
            started_at=started,
            finished_at=finished,
            checks=checks,
            summary=_summarize(checks, finished),
        )
        self._runs.append(run)
        if len(self._runs) > self._run_history_limit:
            self._runs = self._runs[-self._run_history_limit :]
        for check in checks:
            self._latest_by_check[check.id] = check
        return run

    async def run_single_check(
        self, *, tenant_id: str, check_id: str
    ) -> CheckResult | None:
        if check_id == "catalog_retrieval":
            result = await self._check_catalog_retrieval(tenant_id)
            self._latest_by_check[result.id] = result
            return result
        return None

    def current_health(self, *, stale_after_seconds: int) -> list[CheckResult]:
        """Latest known status per check, flagged stale when never re-run."""
        cutoff = _utcnow() - timedelta(seconds=stale_after_seconds)
        out: list[CheckResult] = []
        for check in self._latest_by_check.values():
            stale = check.last_checked is None or check.last_checked < cutoff
            out.append(check.model_copy(update={"stale": stale}))
        return out

    def latest_run(self) -> TestRun | None:
        return self._runs[-1] if self._runs else None

    def runs(self, *, limit: int = 10) -> list[TestRun]:
        return self._runs[-limit:]

    # -- infrastructure checks -------------------------------------------

    async def _check_live_runner(self) -> CheckResult:
        active = self._live_runner_active()
        return CheckResult(
            id="live_call_runner",
            group=CheckGroup.INFRASTRUCTURE,
            label="Live-call runner (ARI) started",
            component="voice-service",
            status=CheckStatus.PASS if active else CheckStatus.DEGRADED,
            last_checked=_utcnow(),
            detail=(
                "The Asterisk ARI live-call runner is started and consuming events."
                if active
                else "Live-call runner is not active; inbound SIP calls will not be handled."
            ),
            impact="No live call can be answered" if not active else "",
            suggested_action=""
            if active
            else "Set TELEPHONY_PROVIDER=asterisk and ASTERISK_LIVE_CALLS, then restart voice-service.",
            evidence=f"runner_active={active}",
        )

    async def _check_mongodb(self) -> CheckResult:
        return await self._tcp_check(
            check_id="mongodb",
            label="MongoDB reachable",
            component="mongodb",
            group=CheckGroup.INFRASTRUCTURE,
            target=_host_port(self._config.mongodb_url, 27017),
            impact="Sessions, calls and knowledge cannot be persisted",
            suggested_action="Check the mongodb container and MONGODB_URL.",
        )

    async def _check_rabbitmq(self) -> CheckResult:
        return await self._tcp_check(
            check_id="rabbitmq",
            label="RabbitMQ reachable",
            component="rabbitmq",
            group=CheckGroup.INFRASTRUCTURE,
            target=_host_port(self._config.rabbitmq_url, 5672),
            impact="Event bus unavailable (calls still work; analytics degraded)",
            suggested_action="Check the rabbitmq container and RABBITMQ_URL.",
        )

    async def _tcp_check(
        self,
        *,
        check_id: str,
        label: str,
        component: str,
        group: CheckGroup,
        target: tuple[str, int] | None,
        impact: str,
        suggested_action: str,
    ) -> CheckResult:
        start = time.monotonic()
        if target is None:
            return CheckResult(
                id=check_id,
                group=group,
                label=label,
                component=component,
                status=CheckStatus.NOT_TESTED,
                last_checked=_utcnow(),
                detail="No connection URL configured for this dependency.",
                suggested_action=suggested_action,
                evidence="url=unset",
            )
        host, port = target
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=_CHECK_TIMEOUT_SECONDS
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            status = CheckStatus.PASS
            error = None
            detail = f"TCP connect to {host}:{port} succeeded."
        except Exception as exc:
            status = CheckStatus.FAIL
            error = safe_error_message(exc)
            detail = f"TCP connect to {host}:{port} failed."
        return CheckResult(
            id=check_id,
            group=group,
            label=label,
            component=component,
            status=status,
            last_checked=_utcnow(),
            duration_ms=int((time.monotonic() - start) * 1000),
            detail=detail,
            impact=impact if status is CheckStatus.FAIL else "",
            suggested_action=suggested_action if status is CheckStatus.FAIL else "",
            error=error,
            cause_kind=CauseKind.CONFIRMED if status is CheckStatus.FAIL else None,
            evidence=f"target={host}:{port}",
        )

    async def _check_asterisk_ari(self) -> CheckResult:
        start = time.monotonic()
        base = self._config.asterisk_url
        if not base:
            return CheckResult(
                id="asterisk_ari",
                group=CheckGroup.INFRASTRUCTURE,
                label="Asterisk ARI reachable",
                component="asterisk",
                status=CheckStatus.NOT_TESTED,
                last_checked=_utcnow(),
                detail="ASTERISK_URL not configured.",
                evidence="url=unset",
            )
        auth = None
        if self._config.asterisk_username:
            auth = (
                self._config.asterisk_username,
                self._config.asterisk_password or "",
            )
        try:
            async with httpx.AsyncClient(timeout=_CHECK_TIMEOUT_SECONDS, auth=auth) as client:
                response = await client.get(f"{base.rstrip('/')}/ari/asterisk/info")
            if response.status_code == 200:
                return CheckResult(
                    id="asterisk_ari",
                    group=CheckGroup.INFRASTRUCTURE,
                    label="Asterisk ARI reachable",
                    component="asterisk",
                    status=CheckStatus.PASS,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail="ARI /ari/asterisk/info returned 200.",
                    evidence="http=200 path=/ari/asterisk/info",
                )
            return CheckResult(
                id="asterisk_ari",
                group=CheckGroup.INFRASTRUCTURE,
                label="Asterisk ARI reachable",
                component="asterisk",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail=f"ARI /ari/asterisk/info returned HTTP {response.status_code}.",
                impact="Live calls cannot be controlled through ARI",
                suggested_action="Verify ASTERISK_USERNAME/PASSWORD and that ARI is enabled.",
                error_code=str(response.status_code),
                cause_kind=CauseKind.CONFIRMED,
                evidence=f"http={response.status_code}",
            )
        except Exception as exc:
            return CheckResult(
                id="asterisk_ari",
                group=CheckGroup.INFRASTRUCTURE,
                label="Asterisk ARI reachable",
                component="asterisk",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail="Could not reach Asterisk ARI.",
                impact="Live calls cannot be controlled through ARI",
                suggested_action="Confirm the asterisk container is healthy and reachable.",
                error=safe_error_message(exc),
                cause_kind=CauseKind.CONFIRMED,
                evidence="exception=connect",
            )

    # -- knowledge & AI checks -------------------------------------------

    async def _check_knowledge_ready(self) -> CheckResult:
        start = time.monotonic()
        url = f"{self._config.knowledge_service_url.rstrip('/')}/ready"
        try:
            async with httpx.AsyncClient(timeout=_CHECK_TIMEOUT_SECONDS) as client:
                response = await client.get(url)
            body: dict[str, Any] = {}
            try:
                body = response.json()
            except Exception:
                body = {}
            if response.status_code == 200:
                embedding = body.get("embedding", {}) if isinstance(body, dict) else {}
                model = embedding.get("model") if isinstance(embedding, dict) else None
                dims = embedding.get("dimensions") if isinstance(embedding, dict) else None
                return CheckResult(
                    id="knowledge_ready",
                    group=CheckGroup.KNOWLEDGE_AI,
                    label="Knowledge service ready (embedding probe)",
                    component="knowledge-service",
                    status=CheckStatus.PASS,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail=f"Embedding provider live: model={model} dimensions={dims}.",
                    evidence=f"http=200 model={model} dims={dims}",
                )
            return CheckResult(
                id="knowledge_ready",
                group=CheckGroup.KNOWLEDGE_AI,
                label="Knowledge service ready (embedding probe)",
                component="knowledge-service",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail=(
                    "Readiness probe failed — the embedding provider (host Ollama) "
                    "is unreachable, so retrieval is unavailable."
                ),
                impact="RAG retrieval fails; the agent must not invent catalog facts",
                suggested_action=(
                    "Confirm host Ollama is listening on 11434 "
                    "(curl http://localhost:11434/api/tags) and nomic-embed-text is loaded."
                ),
                error=str(body.get("error")) if isinstance(body, dict) else None,
                error_code=str(response.status_code),
                cause_kind=CauseKind.CONFIRMED,
                evidence=f"http={response.status_code}",
            )
        except Exception as exc:
            return CheckResult(
                id="knowledge_ready",
                group=CheckGroup.KNOWLEDGE_AI,
                label="Knowledge service ready (embedding probe)",
                component="knowledge-service",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail="Could not reach the knowledge service readiness endpoint.",
                impact="RAG retrieval status unknown",
                suggested_action="Check the knowledge-service container health.",
                error=safe_error_message(exc),
                cause_kind=CauseKind.CONFIRMED,
                evidence="exception=connect",
            )

    async def _check_catalog_retrieval(self, tenant_id: str) -> CheckResult:
        """Functional grounded-retrieval test for the tenant's catalog.

        PASS requires non-empty results whose content looks grounded. A 200
        with zero results is DEGRADED (never success); an HTTP error is FAIL.
        """
        start = time.monotonic()
        url = f"{self._config.knowledge_service_url.rstrip('/')}/api/v1/knowledge/search"
        headers = {"Content-Type": "application/json"}
        if self._config.service_auth_token:
            headers["X-Service-Token"] = self._config.service_auth_token
        payload = {
            "tenant_id": tenant_id,
            "agent_id": self._config.catalog_agent_id,
            "query": _CATALOG_QUERY,
            "top_k": 3,
        }
        try:
            async with httpx.AsyncClient(timeout=_CHECK_TIMEOUT_SECONDS) as client:
                response = await client.post(url, json=payload, headers=headers)
            if response.status_code != 200:
                return CheckResult(
                    id="catalog_retrieval",
                    group=CheckGroup.KNOWLEDGE_AI,
                    label=f"Catalog retrieval test ({tenant_id})",
                    component="knowledge-service",
                    status=CheckStatus.FAIL,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail=f"Knowledge search returned HTTP {response.status_code}.",
                    impact="The agent cannot ground answers in the approved catalog",
                    suggested_action="Check knowledge-service logs and the embedding provider.",
                    error_code=str(response.status_code),
                    cause_kind=CauseKind.CONFIRMED,
                    evidence=f"http={response.status_code}",
                )
            results = response.json().get("results", [])
            grounded = any(
                any(token in str(item.get("content", "")).lower() for token in _CATALOG_GROUNDING_TOKENS)
                for item in results
            )
            if results and grounded:
                return CheckResult(
                    id="catalog_retrieval",
                    group=CheckGroup.KNOWLEDGE_AI,
                    label=f"Catalog retrieval test ({tenant_id})",
                    component="knowledge-service",
                    status=CheckStatus.PASS,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail=f"Retrieved {len(results)} grounded catalog chunk(s).",
                    evidence=f"http=200 results={len(results)} grounded=true",
                )
            if results:
                return CheckResult(
                    id="catalog_retrieval",
                    group=CheckGroup.KNOWLEDGE_AI,
                    label=f"Catalog retrieval test ({tenant_id})",
                    component="knowledge-service",
                    status=CheckStatus.DEGRADED,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail="Retrieved chunks but none matched expected catalog grounding tokens.",
                    impact="Answers may be weakly grounded",
                    suggested_action="Verify the approved catalog is ingested and bound to the agent.",
                    cause_kind=CauseKind.POSSIBLE,
                    evidence=f"http=200 results={len(results)} grounded=false",
                )
            return CheckResult(
                id="catalog_retrieval",
                group=CheckGroup.KNOWLEDGE_AI,
                label=f"Catalog retrieval test ({tenant_id})",
                component="knowledge-service",
                status=CheckStatus.DEGRADED,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail=(
                    "Search succeeded (HTTP 200) but returned zero results — not treated "
                    "as success. The agent would have no catalog context."
                ),
                impact="Agent answers are ungrounded for this tenant",
                suggested_action=(
                    "Confirm the catalog source is ingested AND bound to "
                    f"agent '{self._config.catalog_agent_id}' for tenant '{tenant_id}'."
                ),
                cause_kind=CauseKind.POSSIBLE,
                evidence="http=200 results=0",
            )
        except Exception as exc:
            return CheckResult(
                id="catalog_retrieval",
                group=CheckGroup.KNOWLEDGE_AI,
                label=f"Catalog retrieval test ({tenant_id})",
                component="knowledge-service",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail="Could not reach the knowledge search endpoint.",
                impact="Catalog grounding unavailable",
                suggested_action="Check knowledge-service reachability and SERVICE_AUTH_TOKEN.",
                error=safe_error_message(exc),
                cause_kind=CauseKind.CONFIRMED,
                evidence="exception=connect",
            )

    async def _check_agent_health(self) -> CheckResult:
        start = time.monotonic()
        url = f"{self._config.agent_service_url.rstrip('/')}/health"
        try:
            async with httpx.AsyncClient(timeout=_CHECK_TIMEOUT_SECONDS) as client:
                response = await client.get(url)
            ok = response.status_code == 200
            return CheckResult(
                id="agent_health",
                group=CheckGroup.KNOWLEDGE_AI,
                label="Agent service live",
                component="agent-service",
                status=CheckStatus.PASS if ok else CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail=f"Agent /health returned HTTP {response.status_code}.",
                impact="" if ok else "No agent responses during a call",
                suggested_action="" if ok else "Check the agent-service container.",
                error_code=None if ok else str(response.status_code),
                cause_kind=None if ok else CauseKind.CONFIRMED,
                evidence=f"http={response.status_code}",
            )
        except Exception as exc:
            return CheckResult(
                id="agent_health",
                group=CheckGroup.KNOWLEDGE_AI,
                label="Agent service live",
                component="agent-service",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail="Could not reach the agent service.",
                impact="No agent responses during a call",
                suggested_action="Check the agent-service container and AGENT_SERVICE_URL.",
                error=safe_error_message(exc),
                cause_kind=CauseKind.CONFIRMED,
                evidence="exception=connect",
            )

    async def _check_agent_tenant(self, tenant_id: str) -> CheckResult:
        """Resolve the inbound agent through the same hop a live call uses.

        ``GET /api/v1/agents/{agent_id}?tenant_id=`` is what the voice-service
        runtime calls on a real turn. Service-token callers name the target
        tenant and ``get_effective_tenant_id`` scopes the lookup, so a 200
        proves the agent exists AND belongs to this tenant. The tenant list
        endpoint cannot be used here: it binds to the caller's own principal
        (``service:internal``) and would wrongly report zero agents.
        """
        start = time.monotonic()
        agent_id = self._config.catalog_agent_id
        url = f"{self._config.agent_service_url.rstrip('/')}/api/v1/agents/{agent_id}"
        headers = {}
        if self._config.service_auth_token:
            headers["X-Service-Token"] = self._config.service_auth_token
        try:
            async with httpx.AsyncClient(timeout=_CHECK_TIMEOUT_SECONDS) as client:
                response = await client.get(
                    url, params={"tenant_id": tenant_id}, headers=headers
                )
            if response.status_code == 200:
                agent = response.json()
                resolved_tenant = None
                status_value = None
                if isinstance(agent, dict):
                    resolved_tenant = agent.get("tenant_id")
                    status_value = agent.get("status")
                if isinstance(resolved_tenant, str) and resolved_tenant != tenant_id:
                    return CheckResult(
                        id="agent_tenant_resolution",
                        group=CheckGroup.KNOWLEDGE_AI,
                        label=f"Agent service resolves tenant {tenant_id}",
                        component="agent-service",
                        status=CheckStatus.FAIL,
                        last_checked=_utcnow(),
                        duration_ms=int((time.monotonic() - start) * 1000),
                        detail=f"Agent '{agent_id}' resolved to the wrong tenant.",
                        impact="Tenant isolation is broken for this inbound agent",
                        suggested_action="Verify the agent's tenant binding in agent-service.",
                        error_code="tenant_mismatch",
                        cause_kind=CauseKind.CONFIRMED,
                        evidence=f"http=200 agent={agent_id} mismatch=true",
                    )
                active = status_value == "active"
                return CheckResult(
                    id="agent_tenant_resolution",
                    group=CheckGroup.KNOWLEDGE_AI,
                    label=f"Agent service resolves tenant {tenant_id}",
                    component="agent-service",
                    status=CheckStatus.PASS if active else CheckStatus.DEGRADED,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail=(
                        f"Inbound agent '{agent_id}' resolves for this tenant (status={status_value})."
                        if active
                        else f"Agent '{agent_id}' resolves but status is '{status_value}'. Inbound calls may not pick it up."
                    ),
                    impact="" if active else "Inbound calls may fail to resolve an active agent",
                    suggested_action=""
                    if active
                    else f"Set agent '{agent_id}' to active for tenant '{tenant_id}'.",
                    cause_kind=None if active else CauseKind.POSSIBLE,
                    evidence=f"http=200 agent={agent_id} status={status_value}",
                )
            if response.status_code == 404:
                return CheckResult(
                    id="agent_tenant_resolution",
                    group=CheckGroup.KNOWLEDGE_AI,
                    label=f"Agent service resolves tenant {tenant_id}",
                    component="agent-service",
                    status=CheckStatus.FAIL,
                    last_checked=_utcnow(),
                    duration_ms=int((time.monotonic() - start) * 1000),
                    detail=f"Inbound agent '{agent_id}' not found for tenant '{tenant_id}'.",
                    impact="Inbound calls cannot resolve the tenant agent, so the AI will not answer",
                    suggested_action=(
                        f"Create/seed agent '{agent_id}' (DEV_INBOUND_AGENT_ID) for tenant "
                        f"'{tenant_id}', or point DEV_INBOUND_AGENT_ID at an existing agent."
                    ),
                    error_code="404",
                    cause_kind=CauseKind.CONFIRMED,
                    evidence=f"http=404 agent={agent_id}",
                )
            return CheckResult(
                id="agent_tenant_resolution",
                group=CheckGroup.KNOWLEDGE_AI,
                label=f"Agent service resolves tenant {tenant_id}",
                component="agent-service",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail=f"Agent resolution returned HTTP {response.status_code}.",
                impact="Tenant agents cannot be resolved",
                suggested_action="Check SERVICE_AUTH_TOKEN and agent-service auth.",
                error_code=str(response.status_code),
                cause_kind=CauseKind.CONFIRMED,
                evidence=f"http={response.status_code}",
            )
        except Exception as exc:
            return CheckResult(
                id="agent_tenant_resolution",
                group=CheckGroup.KNOWLEDGE_AI,
                label=f"Agent service resolves tenant {tenant_id}",
                component="agent-service",
                status=CheckStatus.FAIL,
                last_checked=_utcnow(),
                duration_ms=int((time.monotonic() - start) * 1000),
                detail="Could not reach the agent service agent-resolution endpoint.",
                impact="Tenant agents cannot be resolved",
                suggested_action="Check agent-service reachability.",
                error=safe_error_message(exc),
                cause_kind=CauseKind.CONFIRMED,
                evidence="exception=connect",
            )

    # -- live-call checks (event-observed) ---------------------------------

    def _observed_check(
        self,
        *,
        check_id: str,
        label: str,
        tenant_id: str,
        success_events: tuple[str, ...],
        failure_events: tuple[str, ...] = (),
        pass_detail: str = "",
        not_tested_detail: str = "",
        impact: str = "",
        suggested_action: str = "",
    ) -> CheckResult:
        since = _utcnow() - _LIVE_EVENT_WINDOW
        successes = self._bus.count_observed(
            tenant_id=tenant_id, event_names=success_events, since=since
        )
        failures = (
            self._bus.count_observed(
                tenant_id=tenant_id, event_names=failure_events, since=since
            )
            if failure_events
            else 0
        )
        if successes and failures:
            status = CheckStatus.DEGRADED
            detail = f"Observed {successes} success and {failures} failure event(s) in the last 30 min."
            cause = CauseKind.CONFIRMED
        elif successes:
            status = CheckStatus.PASS
            detail = pass_detail or f"Observed {successes} confirming event(s) in the last 30 min."
            cause = None
        elif failures:
            status = CheckStatus.FAIL
            detail = f"Observed {failures} failure event(s) and no success in the last 30 min."
            cause = CauseKind.CONFIRMED
        else:
            status = CheckStatus.NOT_TESTED
            detail = not_tested_detail or "No live-call events observed yet — pending a real test call."
            cause = None
        return CheckResult(
            id=check_id,
            group=CheckGroup.LIVE_CALL,
            label=label,
            component="voice-service",
            status=status,
            last_checked=_utcnow(),
            detail=detail,
            impact=impact if status in (CheckStatus.FAIL, CheckStatus.DEGRADED) else "",
            suggested_action=suggested_action
            if status in (CheckStatus.FAIL, CheckStatus.NOT_TESTED)
            else "",
            cause_kind=cause,
            evidence=f"successes={successes} failures={failures} window=30m",
        )

    async def _check_recent_call(self, tenant_id: str) -> CheckResult:
        """Classify the most recent live-call outcome for this tenant.

        Deliberately distinguishes five states so the dashboard never
        contradicts the events it observed (it will not say "no live call
        exercised" when failure events exist, and will not read a connected
        call with failed turns as a clean success):

          * NOT_TESTED  — no call activity in the window.
          * FAIL        — attempted but did not connect (setup/call failure, no answer).
          * FAIL        — connected but every turn failed.
          * DEGRADED    — connected with mixed completed/failed turns.
          * DEGRADED    — connected, outcome undeterminable (no completed turn, no failure).
          * PASS        — connected and at least one turn completed with no failures.
        """
        since = _utcnow() - _LIVE_EVENT_WINDOW

        def count(*names: str) -> int:
            return self._bus.count_observed(
                tenant_id=tenant_id, event_names=names, since=since
            )

        answered = count("call_answered", "media_path_ready", "bridge_created", "external_media_created")
        created = count("call_created")
        setup_failed = count(
            "inbound_setup_failed", "inbound_unroutable", "setup_failed",
            "create_failed", "missing_destination",
        )
        call_failed = count("call_failed")
        turn_failed = count("turn_failed", "live_turn_failed", "stt_stream_failed", "stt_stream_stalled")
        turn_ok = count("turn_completed", "greeting_delivered")
        activity = answered + created + setup_failed + call_failed + turn_failed + turn_ok

        def result(
            status: CheckStatus,
            detail: str,
            *,
            impact: str = "",
            action: str = "",
            cause: CauseKind | None = None,
        ) -> CheckResult:
            return CheckResult(
                id="recent_call",
                group=CheckGroup.LIVE_CALL,
                label="A real call was handled",
                component="voice-service",
                status=status,
                last_checked=_utcnow(),
                detail=detail,
                impact=impact,
                suggested_action=action,
                cause_kind=cause,
                evidence=(
                    f"answered={answered} created={created} setup_failed={setup_failed} "
                    f"call_failed={call_failed} turn_failed={turn_failed} turn_ok={turn_ok} window=30m"
                ),
            )

        if activity == 0:
            return result(
                CheckStatus.NOT_TESTED,
                "No call activity recorded in the last 30 min — pending a real test call.",
                action="Place a real SIP call to the inbound number, then re-run.",
            )
        if (setup_failed or call_failed) and answered == 0:
            return result(
                CheckStatus.FAIL,
                (
                    f"Call was attempted ({setup_failed + call_failed} setup/connect failure(s)) "
                    "but never reached the agent — no answer event observed."
                ),
                impact="Inbound calls fail before the agent answers",
                action=(
                    "Check the Asterisk inbound route, externalMedia channel creation and the "
                    "ARI event stream; inspect the setup_failed / call_failed events in the timeline."
                ),
                cause=CauseKind.CONFIRMED,
            )
        if answered and turn_failed and not turn_ok:
            return result(
                CheckStatus.FAIL,
                f"Call connected but every turn failed ({turn_failed} turn/provider failure(s), no completed turn).",
                impact="The caller reached the agent but got no successful response",
                action="Inspect turn_failed events for stage/error_code (STT, runtime, or TTS).",
                cause=CauseKind.CONFIRMED,
            )
        if answered and turn_ok and turn_failed:
            return result(
                CheckStatus.DEGRADED,
                f"Call connected: {turn_ok} turn(s) completed but {turn_failed} turn(s) also failed in the window.",
                impact="Some turns failed even though others completed",
                action="Review the timeline for the failed turns' stage/error_code alongside completed ones.",
                cause=CauseKind.CONFIRMED,
            )
        if answered and turn_ok:
            return result(
                CheckStatus.PASS,
                f"Call connected and {turn_ok} turn(s) completed with no failures recorded.",
            )
        return result(
            CheckStatus.DEGRADED,
            (
                f"Call activity observed ({answered} answer, {created} create) but no completed "
                "turn and no failure was recorded — outcome cannot be determined from events."
            ),
            impact="Call outcome is undeterminable from observed events",
            action="Re-run a call and confirm turn_completed appears; check the timeline for gaps.",
            cause=CauseKind.POSSIBLE,
        )

    async def _check_caller_audio(self, tenant_id: str) -> CheckResult:
        return self._observed_check(
            check_id="caller_audio_ingress",
            label="Caller audio reached STT",
            tenant_id=tenant_id,
            success_events=("stt_first_interim", "stt_final", "audio_packet_received"),
            pass_detail="Caller audio produced RTP/transcript events.",
            not_tested_detail=(
                "No caller-audio events observed. If a call ran but this is empty, "
                "the Windows microphone may be off (DAY12 root cause)."
            ),
            impact="Caller speech is not being transcribed",
            suggested_action=(
                "Check System → Sound → Input level and Privacy → Microphone access, "
                "then place another call."
            ),
        )

    async def _check_turn_success(self, tenant_id: str) -> CheckResult:
        return self._observed_check(
            check_id="turn_success",
            label="Conversation turns complete",
            tenant_id=tenant_id,
            success_events=("turn_completed",),
            failure_events=("turn_failed", "live_turn_failed"),
            pass_detail="At least one turn completed successfully.",
            impact="Turns are failing or stalling",
            suggested_action="Inspect the turn_failed events in the timeline for the stage/error_code.",
        )

    async def _check_barge_in(self, tenant_id: str) -> CheckResult:
        return self._observed_check(
            check_id="barge_in",
            label="Barge-in (caller interruption) works",
            tenant_id=tenant_id,
            success_events=("barge_in_detected",),
            pass_detail="A genuine caller interruption was detected and handled.",
            not_tested_detail="No barge-in observed yet — interrupt the agent during a real call to test.",
            impact="",
            suggested_action="During a call, speak while the agent is talking to verify interruption.",
        )

    async def _check_dev_phone_registered(self) -> CheckResult:
        # PJSIP registration state is only available via the Asterisk CLI
        # (`pjsip show contacts`), not over ARI HTTP. Rather than fabricate a
        # result, this stays NOT_TESTED with the exact human command.
        return CheckResult(
            id="dev_phone_registered",
            group=CheckGroup.LIVE_CALL,
            label="dev-phone SIP registration",
            component="asterisk",
            status=CheckStatus.NOT_TESTED,
            last_checked=_utcnow(),
            detail=(
                "Registration state is not observable over ARI HTTP. Verify manually "
                "before a call."
            ),
            impact="An unregistered softphone cannot place an inbound call",
            suggested_action=(
                'Run: docker compose -f docker-compose.yml '
                "-f docker-compose.asterisk.yml exec asterisk "
                'asterisk -rx "pjsip show contacts" '
                "and re-register the dev-phone softphone if empty."
            ),
            evidence="probe=manual-cli",
        )


def _summarize(checks: list[CheckResult], generated_at: datetime) -> HealthSummary:
    summary = HealthSummary(generated_at=generated_at)
    first_failure: CheckResult | None = None
    for check in checks:
        if check.status is CheckStatus.PASS:
            summary.passed += 1
        elif check.status is CheckStatus.FAIL:
            summary.failed += 1
            if first_failure is None:
                first_failure = check
        elif check.status is CheckStatus.DEGRADED:
            summary.degraded += 1
            if first_failure is None:
                first_failure = check
        elif check.status is CheckStatus.CHECKING:
            summary.checking += 1
        else:
            summary.not_tested += 1
    summary.first_failure = first_failure
    return summary
