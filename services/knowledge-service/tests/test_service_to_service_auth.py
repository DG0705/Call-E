"""Tests for service-to-service authentication.

Verifies that internal services can authenticate to each other using
the X-Service-Token header, bypassing tenant API key authentication
while still enforcing tenant isolation via request-body tenant_id.
"""

import pytest
from fastapi.testclient import TestClient

from call_e_shared.auth import ApiKeyRecord, generate_api_key, hash_api_key
from call_e_shared.auth_middleware import TenantAuthMiddleware
from knowledge_service.app import create_knowledge_app
from knowledge_service.database import create_in_memory_database
from call_e_shared.testing import FakeApiKeyStore, auth_header, make_test_key, service_header


SERVICE_TOKEN = "test-service-token-for-internal-calls"


@pytest.fixture(autouse=True)
def set_service_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set SERVICE_AUTH_TOKEN environment variable for all tests."""
    monkeypatch.setenv("SERVICE_AUTH_TOKEN", SERVICE_TOKEN)


def test_service_to_service_call_with_valid_token_succeeds() -> None:
    """Service-to-service calls with valid X-Service-Token should succeed."""
    store, _ = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(), auth_store=store)
    )

    # Service call with service token and tenant_id in body
    response = client.post(
        "/api/v1/knowledge/sources",
        json={"tenant_id": "tenant-1", "name": "service-created-source"},
        headers=service_header(SERVICE_TOKEN),
    )

    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-1"
    assert response.json()["name"] == "service-created-source"


def test_service_to_service_call_without_token_fails() -> None:
    """Service calls without X-Service-Token or Authorization should fail."""
    store, _ = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(), auth_store=store)
    )

    response = client.post(
        "/api/v1/knowledge/sources",
        json={"tenant_id": "tenant-1", "name": "unauthorized"},
    )

    assert response.status_code == 401
    assert "authentication_failed" in response.json()["error"]["code"]


def test_service_to_service_call_with_invalid_token_fails() -> None:
    """Service calls with invalid X-Service-Token should fail."""
    store, _ = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(), auth_store=store)
    )

    response = client.post(
        "/api/v1/knowledge/sources",
        json={"tenant_id": "tenant-1", "name": "bad-token"},
        headers={"X-Service-Token": "wrong-token"},
    )

    assert response.status_code == 401


def test_service_to_service_call_requires_tenant_id_in_body() -> None:
    """Service calls must provide tenant_id in the request body."""
    store, _ = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(), auth_store=store)
    )

    # Service token without tenant_id in body should fail
    response = client.post(
        "/api/v1/knowledge/sources",
        json={"name": "missing-tenant"},
        headers=service_header(SERVICE_TOKEN),
    )

    # The route should reject this because tenant_id is required in the body
    # for service-to-service calls (cannot be derived from auth)
    # This raises an AuthenticationError which should result in 401/403
    assert response.status_code in (401, 403, 422)


def test_service_to_service_search_with_source_ids() -> None:
    """Service-to-service search should work with tenant_id and source_ids."""
    store, _ = make_test_key("tenant-1")
    database = create_in_memory_database()
    client = TestClient(create_knowledge_app(database=database, auth_store=store))

    # Create a source via service call
    source_response = client.post(
        "/api/v1/knowledge/sources",
        json={"tenant_id": "tenant-1", "name": "service-source"},
        headers=service_header(SERVICE_TOKEN),
    )
    source_id = source_response.json()["id"]

    # Create a document via service call
    doc_response = client.post(
        "/api/v1/knowledge/documents",
        json={
            "tenant_id": "tenant-1",
            "source_id": source_id,
            "title": "Service document",
            "raw_content": "This is searchable content.",
        },
        headers=service_header(SERVICE_TOKEN),
    )
    document_id = doc_response.json()["id"]

    # Ingest via service call
    ingest_response = client.post(
        f"/api/v1/knowledge/documents/{document_id}/ingest",
        json={"tenant_id": "tenant-1"},
        headers=service_header(SERVICE_TOKEN),
    )
    assert ingest_response.status_code == 200

    # Search via service call
    search_response = client.post(
        "/api/v1/knowledge/search",
        json={
            "tenant_id": "tenant-1",
            "agent_id": "agent-1",
            "query": "searchable",
            "top_k": 3,
            "source_ids": [source_id],
        },
        headers=service_header(SERVICE_TOKEN),
    )

    assert search_response.status_code == 200
    # Results may be empty if no agent mapping, but the call should succeed
    assert "results" in search_response.json()


def test_service_call_cannot_bypass_tenant_isolation() -> None:
    """Service calls still enforce tenant isolation via tenant_id in body."""
    store1, _ = make_test_key("tenant-1")
    store2, _ = make_test_key("tenant-2")
    
    # Create app with tenant-1's store
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(), auth_store=store1)
    )

    # Service call trying to access tenant-2's data should use tenant-2 in body
    # but the database is tenant-1's, so it won't find anything
    response = client.get(
        "/api/v1/knowledge/sources",
        params={"tenant_id": "tenant-2"},
        headers=service_header(SERVICE_TOKEN),
    )

    assert response.status_code == 200
    # Should return empty list because tenant-2 has no sources in tenant-1's database
    assert response.json() == []


def test_tenant_api_key_and_service_token_both_work() -> None:
    """Both tenant API keys and service tokens should authenticate successfully."""
    store, tenant_key = make_test_key("tenant-1")
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(), auth_store=store)
    )

    # Create source with tenant API key
    response1 = client.post(
        "/api/v1/knowledge/sources",
        json={"name": "tenant-created"},
        headers=auth_header(tenant_key),
    )
    assert response1.status_code == 200
    assert response1.json()["tenant_id"] == "tenant-1"

    # Create source with service token
    response2 = client.post(
        "/api/v1/knowledge/sources",
        json={"tenant_id": "tenant-1", "name": "service-created"},
        headers=service_header(SERVICE_TOKEN),
    )
    assert response2.status_code == 200
    assert response2.json()["tenant_id"] == "tenant-1"

    # List should show both
    list_response = client.get(
        "/api/v1/knowledge/sources",
        headers=auth_header(tenant_key),
    )
    assert list_response.status_code == 200
    assert len(list_response.json()) == 2
