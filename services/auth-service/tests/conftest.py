"""Shared test fixtures for auth-service tests.

Provides a FakeApiKeyStore and helpers so every test that exercises HTTP
routes can authenticate without a real MongoDB connection.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from call_e_shared.auth import (
    ApiKeyRecord,
    generate_api_key,
    hash_api_key,
)


class FakeApiKeyStore:
    """In-memory ApiKeyStore for tests (no MongoDB required)."""

    def __init__(self) -> None:
        self._keys: dict[str, ApiKeyRecord] = {}

    async def create_key(self, record: ApiKeyRecord) -> None:
        self._keys[record.key_hash] = record

    async def get_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        return self._keys.get(key_hash)

    async def list_keys(self, tenant_id: str) -> list[ApiKeyRecord]:
        return [r for r in self._keys.values() if r.tenant_id == tenant_id]

    async def revoke_key(self, tenant_id: str, key_id: str) -> bool:
        for record in self._keys.values():
            if record.id == key_id and record.tenant_id == tenant_id:
                record.revoked_at = datetime.now(timezone.utc)
                return True
        return False

    async def update_last_used(self, key_id: str) -> None:
        now = datetime.now(timezone.utc)
        for record in self._keys.values():
            if record.id == key_id:
                record.last_used_at = now
                return


@dataclass
class FakeAuthDatabase:
    """Minimal stand-in for AuthDatabase used in tests."""

    api_key_repository: FakeApiKeyStore


def make_test_key(tenant_id: str, *, name: str = "test-key") -> tuple[FakeApiKeyStore, str]:
    """Create a FakeApiKeyStore pre-populated with one valid key.

    Returns (store, plaintext_key). Use the plaintext as a Bearer token.
    """
    plaintext, key_id = generate_api_key(tenant_id)
    key_hash = hash_api_key(plaintext)
    store = FakeApiKeyStore()
    record = ApiKeyRecord(
        _id=key_id,
        tenant_id=tenant_id,
        key_hash=key_hash,
        name=name,
        created_at=datetime.now(timezone.utc),
    )
    store._keys[key_hash] = record
    return store, plaintext


def auth_header(plaintext_key: str) -> dict[str, str]:
    """Build an Authorization header dict for a plaintext API key."""
    return {"Authorization": f"Bearer {plaintext_key}"}


def service_header(service_token: str = "test-admin-token") -> dict[str, str]:
    """Build an X-Service-Token header dict for admin/service-to-service calls."""
    return {"X-Service-Token": service_token}


ADMIN_TOKEN = "test-admin-token"


@pytest.fixture()
def fake_auth_store() -> FakeApiKeyStore:
    """Provide a fresh empty FakeApiKeyStore."""
    return FakeApiKeyStore()
