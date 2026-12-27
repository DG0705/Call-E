"""Boundary for the agent runtime consumed by the voice service."""

import json
import os
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

DEFAULT_AGENT_SERVICE_URL = "http://agent-service:8000"
AGENT_SERVICE_URL_ENV_VAR = "AGENT_SERVICE_URL"
SERVICE_AUTH_TOKEN_ENV_VAR = "SERVICE_AUTH_TOKEN"
SERVICE_TOKEN_HEADER = "X-Service-Token"

TURN_TIMEOUT_ENV_VAR = "VOICE_TURN_TIMEOUT_SECONDS"
RUNTIME_TIMEOUT_ENV_VAR = "VOICE_RUNTIME_TIMEOUT_SECONDS"

_CONNECT_TIMEOUT_SECONDS = 3.0
_WRITE_TIMEOUT_SECONDS = 10.0
#: Margin added on top of the longest turn deadline so the watchdog always
#: fires first and the caller gets the controlled recovery.
_READ_GRACE_SECONDS = 5.0


def _positive_float(name: str, default: float) -> float:
    """Read one seconds-valued env var, ignoring blank or malformed values."""
    raw = os.getenv(name, "")
    if not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0.0 else default


def _default_read_timeout() -> float:
    """Idle-read budget for the runtime stream, derived from the turn deadlines.

    The stream hop used to hardcode 30s, which is exactly the inactivity turn
    deadline, so the two raced and a slow model produced a bare transport
    ``ReadTimeout`` instead of the watchdog's ``voice_turn_timeout`` recovery.
    ``runtime_timeout`` is enforced by ``wait_for`` only on the buffered path
    (session.py), never on the streamed one, so deriving from both keeps the
    streamed path honest to the configured budget. Ordering the budgets here
    guarantees the watchdog wins.
    """
    return (
        max(
            _positive_float(RUNTIME_TIMEOUT_ENV_VAR, 20.0),
            _positive_float(TURN_TIMEOUT_ENV_VAR, 30.0),
        )
        + _READ_GRACE_SECONDS
    )


class AgentConfiguration(BaseModel):
    """Minimal agent fields resolved by the voice service at session creation."""

    id: str
    tenant_id: str
    language: str = "en"
    voice_id: str | None = None
    greeting: str | None = None


class RuntimeResult(BaseModel):
    """Normalized agent runtime response consumed by the voice turn flow."""

    text: str
    provider_name: str
    model_name: str
    usage: dict[str, Any] = Field(default_factory=dict)
    conversation_id: str | None = None
    agent_id: str | None = None
    tool_iterations: int = 0


class AgentRuntimeClient(Protocol):
    """Provider boundary implemented by the real runtime and an HTTP client."""

    async def get_agent(self, *, tenant_id: str, agent_id: str) -> AgentConfiguration: ...

    async def respond(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> RuntimeResult: ...


class RuntimeTextChunk(BaseModel):
    """One streamed piece of a runtime turn for sentence handoff."""

    text_delta: str = ""
    done: bool = False
    result: RuntimeResult | None = None


def _safe_json(raw: str) -> dict[str, Any]:
    """Parse one SSE data line, tolerating malformed frames."""
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _describe_stream_error(payload: dict[str, Any], raw: str) -> str:
    """Build a diagnostic message from a runtime ``error`` event.

    Prefers the structured fields agent-service now emits
    (``error``/``message``/``status``/``retryable``) so the real cause survives
    the hop. Falls back to the raw frame text when the payload is not JSON, so
    a bare or malformed error is never collapsed into an empty ``{}`` — which
    is exactly what made the live failure undiagnosable.
    """
    if payload:
        error = payload.get("error") or "RuntimeStreamError"
        parts = [f"Runtime stream error: {error}"]
        message = payload.get("message")
        if message:
            parts.append(f"message={message}")
        status = payload.get("status")
        if status is not None:
            parts.append(f"status={status}")
        retryable = payload.get("retryable")
        if retryable is not None:
            parts.append(f"retryable={retryable}")
        return " ".join(parts)
    raw_text = raw.strip()
    if raw_text:
        return f"Runtime stream error: {raw_text}"
    return "Runtime stream error: unknown (empty error event)"


class RuntimeStreamTimeout(RuntimeError):
    """The runtime stream went idle past its read budget.

    Raised instead of letting a bare ``httpx.ReadTimeout`` escape the boundary.
    The turn handler logs the exception type, so a transport-level name leaking
    out of here makes a live failure read as an HTTP accident rather than as the
    product deadline it actually is.
    """

    def __init__(self, *, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"Runtime stream idle exceeded {timeout_seconds:.1f}s without an event."
        )


class AgentRuntimeHttpClient:
    """Call the agent-service runtime API over synchronous HTTP."""

    def __init__(
        self,
        *,
        base_url: str,
        client: httpx.AsyncClient | None = None,
        service_token: str | None = None,
        read_timeout_seconds: float | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._read_timeout_seconds = read_timeout_seconds or _default_read_timeout()
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                # The stream must not abort before the turn watchdog does. The
                # watchdog reschedules on every spoken frame and produces the
                # controlled recovery (filler, concise fallback, cleanup); a
                # transport ReadTimeout produces none of that and reads as an
                # opaque failure. So: connect fails fast, and the idle-read
                # budget sits above the turn deadline by a grace margin.
                self._read_timeout_seconds,
                connect=_CONNECT_TIMEOUT_SECONDS,
                read=self._read_timeout_seconds,
                write=_WRITE_TIMEOUT_SECONDS,
                pool=_CONNECT_TIMEOUT_SECONDS,
            )
        )
        self._owns_client = client is None
        self._service_token = service_token

    def _auth_headers(self) -> dict[str, str]:
        """Service-to-service identity for calls into agent-service.

        agent-service enforces TenantAuthMiddleware, so an internal hop with no
        credential is rejected. The token is the shared ``SERVICE_AUTH_TOKEN``;
        when it is unset the header is omitted so a misconfigured deployment
        fails loudly at the edge rather than silently sending an empty token.
        """
        if self._service_token:
            return {SERVICE_TOKEN_HEADER: self._service_token}
        return {}

    async def get_agent(self, *, tenant_id: str, agent_id: str) -> AgentConfiguration:
        response = await self._client.get(
            f"{self._base_url}/api/v1/agents/{agent_id}",
            params={"tenant_id": tenant_id},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        payload = response.json()
        return AgentConfiguration(
            id=payload["id"],
            tenant_id=payload["tenant_id"],
            language=payload.get("language", "en"),
            voice_id=payload.get("voice_id"),
            greeting=payload.get("greeting"),
        )

    async def respond(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> RuntimeResult:
        response = await self._client.post(
            f"{self._base_url}/api/v1/agents/{agent_id}/runtime/test",
            params={"tenant_id": tenant_id},
            json={"conversation_id": conversation_id, "message": message},
            headers=self._auth_headers(),
        )
        response.raise_for_status()
        payload = response.json()
        return RuntimeResult(
            text=payload["response"],
            provider_name=payload["provider"],
            model_name=payload["model"],
            conversation_id=payload["conversation_id"],
            agent_id=payload["agent_id"],
            tool_iterations=int(payload.get("tool_iterations", 0) or 0),
        )

    async def _iter_lines(self, response: httpx.Response) -> AsyncIterator[str]:
        """Yield SSE lines, translating an idle socket into the turn deadline.

        A bare ``httpx.ReadTimeout`` escaping here is logged upstream as a
        transport accident; :class:`RuntimeStreamTimeout` names the budget that
        actually expired so the live failure is diagnosable from the event log.
        """
        try:
            async for line in response.aiter_lines():
                yield line
        except httpx.TimeoutException as exc:
            raise RuntimeStreamTimeout(
                timeout_seconds=self._read_timeout_seconds
            ) from exc

    async def respond_stream(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> AsyncIterator[RuntimeTextChunk]:
        """Stream one runtime turn as text deltas plus a terminal result.

        Consumes the agent-service SSE stream. Tool progress events are
        skipped (the agent service logs them); only speakable text and the
        final result surface here. Yields nothing but raises on transport
        failure so callers fall back to :meth:`respond`.
        """
        async with self._client.stream(
            "POST",
            f"{self._base_url}/api/v1/agents/{agent_id}/runtime/stream",
            params={"tenant_id": tenant_id},
            json={"conversation_id": conversation_id, "message": message},
            headers=self._auth_headers(),
        ) as response:
            response.raise_for_status()
            event_name = ""
            async for line in self._iter_lines(response):
                if line.startswith("event:"):
                    event_name = line[len("event:") :].strip()
                elif line.startswith("data:"):
                    raw_data = line[len("data:") :]
                    payload = _safe_json(raw_data)
                    if event_name == "text":
                        delta = payload.get("delta", "")
                        if delta:
                            yield RuntimeTextChunk(text_delta=str(delta))
                    elif event_name == "done":
                        result = payload.get("result") or {}
                        history = result.get("tool_execution_history") or []
                        yield RuntimeTextChunk(
                            text_delta="",
                            done=True,
                            result=RuntimeResult(
                                text=str(result.get("text", "")),
                                provider_name=str(result.get("provider_name", "")),
                                model_name=str(result.get("model_name", "")),
                                usage=dict(result.get("usage") or {}),
                                conversation_id=result.get("conversation_id") or conversation_id,
                                agent_id=result.get("agent_id") or agent_id,
                                tool_iterations=len(history),
                            ),
                        )
                    elif event_name == "error":
                        raise RuntimeError(_describe_stream_error(payload, raw_data))
                elif not line.strip():
                    event_name = ""

    async def close(self) -> None:
        """Release the HTTP client when this boundary owns it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()


def create_agent_runtime_http_client(
    *,
    base_url: str | None = None,
    client: httpx.AsyncClient | None = None,
    service_token: str | None = None,
    read_timeout_seconds: float | None = None,
) -> AgentRuntimeHttpClient:
    """Build the HTTP agent runtime boundary from the service environment."""
    token = service_token
    if token is None:
        token = os.getenv(SERVICE_AUTH_TOKEN_ENV_VAR) or None
    return AgentRuntimeHttpClient(
        base_url=base_url or os.getenv(
            AGENT_SERVICE_URL_ENV_VAR, DEFAULT_AGENT_SERVICE_URL
        ),
        client=client,
        service_token=token,
        read_timeout_seconds=read_timeout_seconds,
    )
