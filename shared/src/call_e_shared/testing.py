"""Reusable test-only authentication helpers for service test suites."""

from datetime import datetime, timezone

from call_e_shared.auth import ApiKeyRecord, generate_api_key, hash_api_key


class FakeApiKeyStore:
    def __init__(self) -> None:
        self._keys: dict[str, ApiKeyRecord] = {}

    async def create_key(self, record: ApiKeyRecord) -> None:
        self._keys[record.key_hash] = record

    async def get_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        return self._keys.get(key_hash)

    async def list_keys(self, tenant_id: str) -> list[ApiKeyRecord]:
        return [record for record in self._keys.values() if record.tenant_id == tenant_id]

    async def revoke_key(self, tenant_id: str, key_id: str) -> bool:
        for record in self._keys.values():
            if record.id == key_id and record.tenant_id == tenant_id:
                record.revoked_at = datetime.now(timezone.utc)
                return True
        return False

    async def update_last_used(self, key_id: str) -> None:
        for record in self._keys.values():
            if record.id == key_id:
                record.last_used_at = datetime.now(timezone.utc)
                return


def make_test_key(tenant_id: str, *, name: str = "test-key") -> tuple[FakeApiKeyStore, str]:
    plaintext, key_id = generate_api_key(tenant_id)
    key_hash = hash_api_key(plaintext)
    store = FakeApiKeyStore()
    store._keys[key_hash] = ApiKeyRecord(
        _id=key_id, tenant_id=tenant_id, key_hash=key_hash, name=name,
        created_at=datetime.now(timezone.utc),
    )
    return store, plaintext


def auth_header(plaintext_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plaintext_key}"}


def service_header(service_token: str = "test-service-token") -> dict[str, str]:
    return {"X-Service-Token": service_token}
