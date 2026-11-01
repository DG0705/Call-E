"""Tenant API-key authentication infrastructure.

Provides secure key generation, hashing, storage, and verification for
tenant-scoped API access. Keys are stored as SHA-256 hashes; the plaintext
is only returned once at creation time.
"""

import hashlib
import secrets
from datetime import datetime, timezone
from typing import Any, Protocol

from pydantic import BaseModel, Field


KEY_PREFIX = "call-e"
KEY_BYTES = 32


class ApiKeyRecord(BaseModel):
    """Persisted API key metadata (hash, not plaintext)."""

    id: str = Field(alias="_id")
    tenant_id: str
    key_hash: str
    name: str = ""
    created_at: datetime
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None

    model_config = {"populate_by_name": True}


class ApiKeyStore(Protocol):
    """Persistence boundary for API keys."""

    async def create_key(self, record: ApiKeyRecord) -> None: ...
    async def get_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None: ...
    async def list_keys(self, tenant_id: str) -> list[ApiKeyRecord]: ...
    async def revoke_key(self, tenant_id: str, key_id: str) -> bool: ...
    async def update_last_used(self, key_id: str) -> None: ...


def generate_api_key(tenant_id: str) -> tuple[str, str]:
    """Generate a new API key for a tenant.

    Returns (plaintext_key, key_id). The plaintext is shown once; the caller
    must hash it before storage.
    """
    key_id = secrets.token_hex(16)
    random_part = secrets.token_hex(KEY_BYTES)
    plaintext = f"{KEY_PREFIX}_{tenant_id}_{random_part}"
    return plaintext, key_id


def hash_api_key(plaintext: str) -> str:
    """Hash an API key for storage. Uses SHA-256 for speed and security."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def parse_api_key(plaintext: str) -> tuple[str, str] | None:
    """Parse an API key into (tenant_id, random_part) or None if malformed."""
    parts = plaintext.split("_", 2)
    if len(parts) != 3 or parts[0] != KEY_PREFIX:
        return None
    return parts[1], parts[2]


def verify_api_key_format(plaintext: str) -> bool:
    """Check that a key has the expected format without validating the tenant."""
    return parse_api_key(plaintext) is not None


class AuthenticationError(Exception):
    """Raised when authentication fails."""

    def __init__(self, message: str, status_code: int = 401) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class AuthenticatedPrincipal(BaseModel):
    """Verified identity extracted from a valid API key."""

    tenant_id: str
    key_id: str
    key_name: str = ""


async def authenticate_request(
    authorization: str | None, store: ApiKeyStore
) -> AuthenticatedPrincipal:
    """Verify an Authorization header and return the authenticated principal.

    Raises AuthenticationError for missing, malformed, invalid, or revoked keys.
    """
    if not authorization:
        raise AuthenticationError("Missing Authorization header.")
    if not authorization.startswith("Bearer "):
        raise AuthenticationError("Authorization header must use Bearer scheme.")
    plaintext = authorization[7:].strip()
    if not plaintext:
        raise AuthenticationError("Bearer token is empty.")

    parsed = parse_api_key(plaintext)
    if parsed is None:
        raise AuthenticationError("Malformed API key.")

    key_hash = hash_api_key(plaintext)
    record = await store.get_key_by_hash(key_hash)
    if record is None:
        raise AuthenticationError("Invalid API key.")
    if record.revoked_at is not None:
        raise AuthenticationError("API key has been revoked.")

    await store.update_last_used(record.id)
    return AuthenticatedPrincipal(
        tenant_id=record.tenant_id,
        key_id=record.id,
        key_name=record.name,
    )


class ApiKeyRepository:
    """Persist and query tenant API keys (hashed, not plaintext).

    Generic repository that can be used by any service with MongoDB access.
    """

    def __init__(self, database: Any) -> None:
        self._keys = database["api_keys"]

    async def create_key(self, record: ApiKeyRecord) -> None:
        """Insert a new API key record."""
        document = record.model_dump(by_alias=True)
        await self._keys.insert_one(document)

    async def get_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        """Look up a key by its hash."""
        document = await self._keys.find_one({"key_hash": key_hash})
        return ApiKeyRecord.model_validate(document) if document else None

    async def list_keys(self, tenant_id: str) -> list[ApiKeyRecord]:
        """List all keys for a tenant."""
        cursor = self._keys.find({"tenant_id": tenant_id})
        documents = await cursor.to_list(length=1000)
        return [ApiKeyRecord.model_validate(doc) for doc in documents]

    async def revoke_key(self, tenant_id: str, key_id: str) -> bool:
        """Mark a key as revoked. Returns True if found and updated."""
        result = await self._keys.update_one(
            {"_id": key_id, "tenant_id": tenant_id, "revoked_at": None},
            {"$set": {"revoked_at": datetime.now(timezone.utc)}},
        )
        return getattr(result, "modified_count", 0) > 0

    async def update_last_used(self, key_id: str) -> None:
        """Record when a key was last used."""
        await self._keys.update_one(
            {"_id": key_id},
            {"$set": {"last_used_at": datetime.now(timezone.utc)}},
        )


class AuthContext(BaseModel):
    """Authentication context for a request (legacy compatibility)."""

    subject_id: str | None = None
    session_id: str | None = None

    @property
    def is_authenticated(self) -> bool:
        """Return True if the context represents an authenticated identity."""
        return self.subject_id is not None
