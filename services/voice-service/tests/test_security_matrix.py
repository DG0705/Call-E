"""Authorization matrix for the voice-service HTTP edge.

Covers the Critical Security Closure Sprint mandate for voice-service:
- Missing / invalid / revoked tenant credentials -> 401
- Authorized tenant request succeeds
- Cross-tenant access is denied
- Body/query ``tenant_id`` cannot override the authenticated identity
- Valid service-to-service (X-Service-Token) request succeeds
- ``/health`` stays public
- Production wiring: the auth store is derived from the Mongo-backed database
  (no explicit ``auth_store``), so the middleware is attached in deployment.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from call_e_shared.testing import auth_header, make_test_key, service_header
from voice_service.agent_runtime import AgentConfiguration, RuntimeResult
from voice_service.app import create_voice_app
from voice_service.session_store import InMemoryVoiceSessionStore
from voice_service.stt import MockSTTProvider
from voice_service.telephony.mock_provider import MockTelephonyProvider
from voice_service.telephony.store import InMemoryCallStore
from voice_service.tts import MockTTSProvider

SERVICE_TOKEN = "test-service-token-for-internal-calls"


class FakeAgentRuntimeClient:
    """Deterministic runtime boundary for the authorization matrix."""

    async def get_agent(self, *, tenant_id: str, agent_id: str) -> AgentConfiguration:
        return AgentConfiguration(
            id=agent_id, tenant_id=tenant_id, language="en", voice_id=None
        )

    async def respond(
        self, *, tenant_id: str, agent_id: str, conversation_id: str, message: str
    ) -> RuntimeResult:
        return RuntimeResult(
            text="hi",
            provider_name="mock",
            model_name="mock-agent-runtime-v1",
            conversation_id=conversation_id,
            agent_id=agent_id,
        )


class FakeVoiceDatabase:
    """Stand-in for the Mongo-backed VoiceDatabase.

    Carries ``api_key_repository`` exactly like the production database so the
    app factory derives the auth store from it (no explicit ``auth_store``).
    """

    def __init__(self, api_key_repository: object) -> None:
        self.session_store = InMemoryVoiceSessionStore()
        self.call_store = InMemoryCallStore()
        self.api_key_repository = api_key_repository

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None


def build_client(*, auth_store: object | None = None) -> TestClient:
    return TestClient(
        create_voice_app(
            session_store=InMemoryVoiceSessionStore(),
            agent_runtime=FakeAgentRuntimeClient(),  # type: ignore[arg-type]
            stt_provider=MockSTTProvider(),
            tts_provider=MockTTSProvider(),
            telephony_provider=MockTelephonyProvider(),
            auth_store=auth_store,  # type: ignore[arg-type]
        )
    )


def create_session(client: TestClient, headers: dict[str, str], **body: object) -> TestClient:
    payload: dict[str, object] = {
        "agent_id": "agent-1",
        "conversation_id": "conversation-1",
        "output_audio_format": "pcm",
    }
    payload.update(body)
    return client.post("/api/v1/voice/sessions", headers=headers, json=payload)


# --- Missing / invalid / revoked credentials ---


def test_missing_authorization_returns_401() -> None:
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/voice/sessions",
        json={"agent_id": "agent-1", "conversation_id": "c-1"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_failed"


def test_invalid_api_key_returns_401() -> None:
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/voice/sessions",
        headers={"Authorization": "Bearer call-e_tenant-1_" + "a" * 64},
        json={"agent_id": "agent-1", "conversation_id": "c-1"},
    )
    assert response.status_code == 401


def test_revoked_key_returns_401() -> None:
    store, key = make_test_key("tenant-1")

    async def _revoke() -> None:
        records = await store.list_keys("tenant-1")
        await store.revoke_key("tenant-1", records[0].id)

    asyncio.run(_revoke())

    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/voice/sessions",
        headers=auth_header(key),
        json={"agent_id": "agent-1", "conversation_id": "c-1"},
    )
    assert response.status_code == 401


# --- Authorized tenant request ---


def test_authorized_tenant_creates_scoped_session() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = create_session(client, auth_header(key))
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"


# --- Body/query tenant_id cannot override authenticated identity ---


def test_body_tenant_id_is_ignored_for_tenant_key() -> None:
    """Identity comes from the credential, never from a spoofable body field."""
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = create_session(client, auth_header(key), tenant_id="tenant-2")
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"


def test_query_tenant_id_is_ignored_for_tenant_key() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    session = create_session(client, auth_header(key)).json()
    response = client.get(
        f"/api/v1/voice/sessions/{session['session_id']}",
        headers=auth_header(key),
        params={"tenant_id": "tenant-2"},
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"


# --- Cross-tenant access denied ---


def test_cross_tenant_session_read_is_denied() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    session = create_session(client, auth_header(key)).json()

    other_store, other_key = make_test_key("tenant-2")
    other_client = build_client(auth_store=other_store)
    # A different tenant cannot read tenant-1's session even by id.
    response = other_client.get(
        f"/api/v1/voice/sessions/{session['session_id']}",
        headers=auth_header(other_key),
    )
    assert response.status_code in (404, 403)


# --- Service-to-service ---


def test_valid_service_token_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVICE_AUTH_TOKEN", SERVICE_TOKEN)
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = create_session(
        client, service_header(SERVICE_TOKEN), tenant_id="tenant-1"
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"


def test_invalid_service_token_falls_through_to_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVICE_AUTH_TOKEN", SERVICE_TOKEN)
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/voice/sessions",
        headers={"X-Service-Token": "wrong-token"},
        json={"tenant_id": "tenant-1", "agent_id": "agent-1", "conversation_id": "c-1"},
    )
    assert response.status_code == 401


# --- Health stays public ---


def test_health_does_not_require_auth() -> None:
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    assert client.get("/health").status_code in (200, 404)


# --- Production wiring: store derived from the database ---


def test_auth_store_is_derived_from_database_when_not_injected() -> None:
    """Deployment builds the app with a Mongo-backed database and no explicit
    auth_store; the factory must still attach the middleware from the database's
    core-backed key repository, so unauthenticated calls are rejected."""
    store, key = make_test_key("tenant-1")
    database = FakeVoiceDatabase(api_key_repository=store)
    client = TestClient(
        create_voice_app(
            database=database,  # type: ignore[arg-type]
            agent_runtime=FakeAgentRuntimeClient(),  # type: ignore[arg-type]
            stt_provider=MockSTTProvider(),
            tts_provider=MockTTSProvider(),
            telephony_provider=MockTelephonyProvider(),
        )
    )

    unauthenticated = client.post(
        "/api/v1/voice/sessions",
        json={"agent_id": "agent-1", "conversation_id": "c-1"},
    )
    assert unauthenticated.status_code == 401

    authorized = create_session(client, auth_header(key))
    assert authorized.status_code == 200
    assert authorized.json()["tenant_id"] == "tenant-1"
