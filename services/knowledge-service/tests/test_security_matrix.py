"""Authorization matrix for the knowledge-service HTTP edge.

Complements ``test_service_to_service_auth.py`` (which covers the
X-Service-Token path) with the tenant-API-key guarantees required by the
Critical Security Closure Sprint:
- Missing / invalid / revoked tenant credentials -> 401
- Authorized tenant request succeeds
- Body/query ``tenant_id`` cannot override the authenticated identity
- Cross-tenant reads are denied (empty for the caller's own tenant scope)
- ``/health`` stays public
- Production wiring: the auth store is derived from the Mongo-backed database
  (no explicit ``auth_store``), so the middleware is attached in deployment.
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from knowledge_service.app import create_knowledge_app
from knowledge_service.database import create_in_memory_database
from call_e_shared.testing import auth_header, make_test_key


def build_client(*, auth_store: object | None = None, database: object | None = None) -> TestClient:
    return TestClient(
        create_knowledge_app(
            database=database or create_in_memory_database(),  # type: ignore[arg-type]
            auth_store=auth_store,  # type: ignore[arg-type]
        )
    )


# --- Missing / invalid / revoked credentials ---


def test_missing_authorization_returns_401() -> None:
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/knowledge/sources", json={"name": "anon-source"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_failed"


def test_invalid_api_key_returns_401() -> None:
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/knowledge/sources",
        headers={"Authorization": "Bearer call-e_tenant-1_" + "a" * 64},
        json={"name": "bad-key-source"},
    )
    assert response.status_code == 401


def test_revoked_key_returns_401() -> None:
    store, key = make_test_key("tenant-1")

    async def _revoke() -> None:
        records = await store.list_keys("tenant-1")
        await store.revoke_key("tenant-1", records[0].id)

    asyncio.run(_revoke())

    client = build_client(auth_store=store)
    response = client.get("/api/v1/knowledge/sources", headers=auth_header(key))
    assert response.status_code == 401


# --- Authorized tenant request ---


def test_authorized_tenant_creates_scoped_source() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/knowledge/sources",
        headers=auth_header(key),
        json={"name": "tenant-source"},
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"


# --- Body/query tenant_id cannot override authenticated identity ---


def test_body_tenant_id_is_ignored_for_tenant_key() -> None:
    """Identity comes from the credential, never from a spoofable body field."""
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    response = client.post(
        "/api/v1/knowledge/sources",
        headers=auth_header(key),
        json={"name": "spoofed", "tenant_id": "tenant-2"},
    )
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"


def test_query_tenant_id_is_ignored_for_tenant_key() -> None:
    store, key = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    client.post(
        "/api/v1/knowledge/sources",
        headers=auth_header(key),
        json={"name": "owned"},
    )
    # Attempt to read tenant-2's scope with tenant-1's key: the query param is
    # ignored, so the caller only ever sees its own tenant's sources.
    response = client.get(
        "/api/v1/knowledge/sources",
        headers=auth_header(key),
        params={"tenant_id": "tenant-2"},
    )
    assert response.status_code == 200
    assert [s["tenant_id"] for s in response.json()] == ["tenant-1"]


# --- Cross-tenant isolation ---


def test_cross_tenant_source_not_visible() -> None:
    store, key = make_test_key("tenant-1")
    database = create_in_memory_database()
    client = build_client(auth_store=store, database=database)
    client.post(
        "/api/v1/knowledge/sources",
        headers=auth_header(key),
        json={"name": "tenant-1-only"},
    )

    other_store, other_key = make_test_key("tenant-2")
    other_client = build_client(auth_store=other_store, database=database)
    response = other_client.get(
        "/api/v1/knowledge/sources", headers=auth_header(other_key)
    )
    assert response.status_code == 200
    assert response.json() == []


# --- Health stays public ---


def test_health_does_not_require_auth() -> None:
    store, _ = make_test_key("tenant-1")
    client = build_client(auth_store=store)
    assert client.get("/health").status_code in (200, 404)


# --- Production wiring: store derived from the database ---


def test_auth_store_is_derived_from_database_when_not_injected() -> None:
    """Deployment builds the app with a Mongo-backed database carrying a
    core-backed ``api_key_repository`` and no explicit ``auth_store``; the
    factory must still attach the middleware, rejecting unauthenticated calls
    and honoring valid tenant keys."""
    store, key = make_test_key("tenant-1")
    database = create_in_memory_database()
    # Simulate the production database, which exposes api_key_repository.
    database.api_key_repository = store  # type: ignore[attr-defined]
    client = TestClient(create_knowledge_app(database=database))

    unauthenticated = client.post(
        "/api/v1/knowledge/sources", json={"name": "anon"}
    )
    assert unauthenticated.status_code == 401

    authorized = client.post(
        "/api/v1/knowledge/sources",
        headers=auth_header(key),
        json={"name": "owned"},
    )
    assert authorized.status_code == 200
    assert authorized.json()["tenant_id"] == "tenant-1"
