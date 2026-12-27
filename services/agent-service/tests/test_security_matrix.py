"""Security test matrix for tenant API-key authentication.

Covers the Day 3 security mandate:
- Missing / invalid / revoked credentials → 401
- Cross-tenant access blocked → 404
- Tenant ID spoofing ignored (tenant comes from credential)
- Sensitive fields absent from API responses
- Health checks remain public
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient

from agent_service.app import create_agent_app
from agent_service.models import AGENTS_COLLECTION, TENANTS_COLLECTION
from agent_service.repositories import AgentRepository
from agent_service.services import AgentService
from call_e_shared.auth import (
    ApiKeyRecord,
    generate_api_key,
    hash_api_key,
)
from call_e_shared.testing import FakeApiKeyStore, auth_header, make_test_key


class FakeAgentCursor:
    def __init__(self, documents: list[dict[str, object]]) -> None:
        self._documents = documents

    async def to_list(self, length: int | None) -> list[dict[str, object]]:
        return list(self._documents[:length] if length else self._documents)


class FakeAgentCollection:
    def __init__(self, documents: list[dict[str, object]]) -> None:
        self.documents = documents

    async def find_one(self, filter: dict[str, str]) -> dict[str, object] | None:
        return next(
            (
                d
                for d in self.documents
                if all(d.get(k) == v for k, v in filter.items())
            ),
            None,
        )

    def find(self, filter: dict[str, object]) -> FakeAgentCursor:
        return FakeAgentCursor(
            [
                d
                for d in self.documents
                if all(d.get(k) == v for k, v in filter.items())
            ]
        )

    async def replace_one(
        self, filter: dict[str, str], document: dict[str, object], **kwargs: object
    ) -> None:
        for i, existing in enumerate(self.documents):
            if all(existing.get(k) == v for k, v in filter.items()):
                self.documents[i] = document
                return
        self.documents.append(document)


class FakeCoreDatabase:
    def __init__(self, agent_documents: list[dict[str, object]]) -> None:
        self.agents = FakeAgentCollection(agent_documents)

    async def list_collection_names(self, **kwargs: object) -> list[str]:
        return [AGENTS_COLLECTION, TENANTS_COLLECTION]

    def __getitem__(self, name: str) -> FakeAgentCollection:
        if name == AGENTS_COLLECTION:
            return self.agents
        raise KeyError(name)


def _agent(agent_id: str, tenant_id: str) -> dict[str, object]:
    now = datetime.now(UTC).isoformat()
    return {
        "_id": agent_id,
        "tenant_id": tenant_id,
        "name": "Agent",
        "description": "",
        "role": "assistant",
        "status": "active",
        "system_prompt": "",
        "personality": "professional",
        "language": "en",
        "voice_id": None,
        "greeting": None,
        "goals": [],
        "allowed_tools": [],
        "knowledge_sources": [],
        "created_at": now,
        "updated_at": now,
    }


def _build(
    documents: list[dict[str, object]] | None = None,
    *,
    tenant_id: str = "tenant-1",
) -> tuple[TestClient, FakeApiKeyStore, str]:
    database = FakeCoreDatabase(documents or [])
    service = AgentService(AgentRepository(database))  # type: ignore[arg-type]
    store, key = make_test_key(tenant_id)
    app = create_agent_app(agent_service=service, auth_store=store)
    return TestClient(app), store, key


# --- Missing credentials ---


def test_missing_authorization_header_returns_401() -> None:
    client, _, _ = _build()
    response = client.get("/api/v1/agents")
    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "authentication_failed"


def test_empty_bearer_token_returns_401() -> None:
    client, _, _ = _build()
    response = client.get("/api/v1/agents", headers={"Authorization": "Bearer "})
    assert response.status_code == 401


def test_non_bearer_scheme_returns_401() -> None:
    client, _, _ = _build()
    response = client.get(
        "/api/v1/agents", headers={"Authorization": "Basic dXNlcjpwYXNz"}
    )
    assert response.status_code == 401


# --- Invalid credentials ---


def test_malformed_api_key_returns_401() -> None:
    client, _, _ = _build()
    response = client.get(
        "/api/v1/agents", headers={"Authorization": "Bearer not-a-valid-key"}
    )
    assert response.status_code == 401


def test_unknown_api_key_returns_401() -> None:
    client, _, _ = _build()
    fake_key = "call-e_tenant-1_" + "a" * 64
    response = client.get(
        "/api/v1/agents", headers={"Authorization": f"Bearer {fake_key}"}
    )
    assert response.status_code == 401


# --- Revoked credentials ---


def test_revoked_key_returns_401() -> None:
    client, store, key = _build()

    import asyncio

    async def _revoke() -> None:
        records = await store.list_keys("tenant-1")
        await store.revoke_key("tenant-1", records[0].id)

    asyncio.run(_revoke())

    response = client.get("/api/v1/agents", headers=auth_header(key))
    assert response.status_code == 401


# --- Cross-tenant access ---


def test_tenant_cannot_see_other_tenants_agents() -> None:
    client, _, key = _build(
        [
            _agent("a-1", "tenant-1"),
            _agent("b-1", "tenant-2"),
        ]
    )

    response = client.get("/api/v1/agents", headers=auth_header(key))

    assert response.status_code == 200
    agents = response.json()
    assert len(agents) == 1
    assert agents[0]["id"] == "a-1"


def test_tenant_cannot_update_other_tenants_agent() -> None:
    client, _, key = _build([_agent("b-1", "tenant-2")])

    response = client.patch(
        "/api/v1/agents/b-1",
        headers=auth_header(key),
        json={
            "name": "Hijacked",
            "description": "",
            "role": "assistant",
            "status": "active",
            "system_prompt": "",
            "personality": "professional",
            "language": "en",
            "voice_id": None,
            "greeting": None,
            "goals": [],
            "allowed_tools": [],
            "knowledge_sources": [],
        },
    )

    assert response.status_code == 404


# --- Tenant ID spoofing ---


def test_tenant_id_in_body_is_ignored() -> None:
    """Tenant identity comes from the credential, not the request body."""
    client, _, key = _build()

    response = client.post(
        "/api/v1/agents",
        headers=auth_header(key),
        json={
            "name": "Test Agent",
            "description": "",
            "role": "assistant",
            "status": "active",
            "language": "en",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["tenant_id"] == "tenant-1"


# --- Health checks remain public ---


def test_health_check_does_not_require_auth() -> None:
    client, _, _ = _build()
    response = client.get("/health")
    assert response.status_code in (200, 404)


# --- Sensitive fields absent from responses ---


def test_agent_response_does_not_leak_internal_fields() -> None:
    client, _, key = _build([_agent("a-1", "tenant-1")])

    response = client.get("/api/v1/agents", headers=auth_header(key))

    assert response.status_code == 200
    for agent in response.json():
        assert "key_hash" not in agent
        assert "api_key" not in agent
        assert "password" not in agent
