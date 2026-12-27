"""Tests for auth-service routes with tenant authentication."""

from fastapi.testclient import TestClient

from auth_service.app import create_auth_app
from auth_service.test_support import ADMIN_TOKEN, FakeAuthDatabase
from call_e_shared.testing import FakeApiKeyStore, auth_header, make_test_key, service_header


# ---------------------------------------------------------------------------
# Health (public – no auth required)
# ---------------------------------------------------------------------------


def test_auth_health_uses_the_shared_response_contract() -> None:
    store, _key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.get("/health", headers={"X-Request-ID": "health-request"})

    assert response.status_code == 200
    assert response.json() == {
        "service_name": "auth-service",
        "status": "healthy",
        "version": "v1",
        "request_id": "health-request",
    }
    assert response.headers["X-Request-ID"] == "health-request"


# ---------------------------------------------------------------------------
# Status endpoint (requires auth)
# ---------------------------------------------------------------------------


def test_auth_foundation_status_propagates_request_id() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.get(
        "/api/v1/auth/status",
        headers={**auth_header(key), "X-Request-ID": "auth-status-request"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "service_name": "auth-service",
        "status": "healthy",
        "version": "v1",
        "request_id": "auth-status-request",
        "description": "Call-E authentication foundation",
    }
    assert response.headers["X-Request-ID"] == "auth-status-request"


def test_auth_status_without_credentials_returns_401() -> None:
    store = FakeApiKeyStore()
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.get("/api/v1/auth/status")

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Create API key – tenant self-service
# ---------------------------------------------------------------------------


def test_tenant_can_create_own_api_key() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.post(
        "/api/v1/tenants/tenant-1/api-keys",
        json={"tenant_id": "tenant-1", "name": "my-key"},
        headers=auth_header(key),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] == "tenant-1"
    assert body["name"] == "my-key"
    assert "api_key" in body
    assert "key_id" in body


# ---------------------------------------------------------------------------
# Create API key – cross-tenant rejection
# ---------------------------------------------------------------------------


def test_tenant_cannot_create_key_for_other_tenant() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.post(
        "/api/v1/tenants/tenant-2/api-keys",
        json={"tenant_id": "tenant-2", "name": "sneaky-key"},
        headers=auth_header(key),
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Create API key – admin bootstrap (service token)
# ---------------------------------------------------------------------------


def test_admin_can_create_key_for_any_tenant() -> None:
    store = FakeApiKeyStore()
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.post(
        "/api/v1/tenants/tenant-new/api-keys",
        json={"tenant_id": "tenant-new", "name": "bootstrap-key"},
        headers=service_header(ADMIN_TOKEN),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] == "tenant-new"
    assert body["name"] == "bootstrap-key"


# ---------------------------------------------------------------------------
# List API keys – tenant self-service
# ---------------------------------------------------------------------------


def test_tenant_can_list_own_keys() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    # Create a key first
    client.post(
        "/api/v1/tenants/tenant-1/api-keys",
        json={"tenant_id": "tenant-1", "name": "list-test"},
        headers=auth_header(key),
    )

    response = client.get(
        "/api/v1/tenants/tenant-1/api-keys",
        headers=auth_header(key),
    )

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert len(body) >= 1
    assert body[0]["tenant_id"] == "tenant-1"


# ---------------------------------------------------------------------------
# List API keys – cross-tenant rejection
# ---------------------------------------------------------------------------


def test_tenant_cannot_list_other_tenant_keys() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.get(
        "/api/v1/tenants/tenant-2/api-keys",
        headers=auth_header(key),
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Revoke API key – tenant self-service
# ---------------------------------------------------------------------------


def test_tenant_can_revoke_own_key() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    # Create a key to revoke
    create_resp = client.post(
        "/api/v1/tenants/tenant-1/api-keys",
        json={"tenant_id": "tenant-1", "name": "to-revoke"},
        headers=auth_header(key),
    )
    key_id = create_resp.json()["key_id"]

    response = client.delete(
        f"/api/v1/tenants/tenant-1/api-keys/{key_id}",
        headers=auth_header(key),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["key_id"] == key_id
    assert body["revoked"] is True


# ---------------------------------------------------------------------------
# Revoke API key – cross-tenant rejection
# ---------------------------------------------------------------------------


def test_tenant_cannot_revoke_other_tenant_key() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.delete(
        "/api/v1/tenants/tenant-2/api-keys/some-key-id",
        headers=auth_header(key),
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Path/body mismatch validation
# ---------------------------------------------------------------------------


def test_create_key_rejects_path_body_tenant_mismatch() -> None:
    store, key = make_test_key("tenant-1")
    database = FakeAuthDatabase(api_key_repository=store)
    client = TestClient(
        create_auth_app(database=database, auth_store=store, admin_token=ADMIN_TOKEN)
    )

    response = client.post(
        "/api/v1/tenants/tenant-1/api-keys",
        json={"tenant_id": "tenant-2", "name": "mismatch"},
        headers=auth_header(key),
    )

    assert response.status_code == 400
