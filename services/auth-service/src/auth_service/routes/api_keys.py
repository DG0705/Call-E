"""API key management routes."""

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from call_e_shared.auth import (
    ApiKeyRecord,
    generate_api_key,
    hash_api_key,
)
from call_e_shared.auth_middleware import get_authenticated_principal, is_service_call


router = APIRouter(prefix="/api/v1", tags=["api-keys"])


class CreateApiKeyRequest(BaseModel):
    """Input for creating a new API key."""

    tenant_id: str = Field(min_length=1)
    name: str = Field(default="", max_length=200)


class CreateApiKeyResponse(BaseModel):
    """Response after creating an API key (plaintext shown once)."""

    key_id: str
    tenant_id: str
    api_key: str  # Plaintext shown only once
    name: str
    created_at: datetime


class ApiKeySummary(BaseModel):
    """Summary of an API key (no plaintext)."""

    key_id: str = Field(alias="id")
    tenant_id: str
    name: str
    created_at: datetime
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None

    model_config = {"populate_by_name": True}


class RevokeApiKeyResponse(BaseModel):
    """Response after revoking an API key."""

    key_id: str
    revoked: bool


@router.post("/tenants/{tenant_id}/api-keys", response_model=CreateApiKeyResponse)
async def create_api_key(
    request: Request, tenant_id: str, payload: CreateApiKeyRequest
) -> CreateApiKeyResponse:
    """Create a new API key for a tenant. The plaintext is returned once.
    
    Authorization: Tenants can only create keys for themselves.
    Service calls (with admin token) can create keys for any tenant (bootstrap).
    """
    if tenant_id != payload.tenant_id:
        raise HTTPException(
            status_code=400,
            detail="Tenant ID in path does not match request body.",
        )

    # Verify authorization: tenant can only create own keys
    principal = get_authenticated_principal(request)
    if not is_service_call(request) and principal.tenant_id != tenant_id:
        raise HTTPException(
            status_code=403,
            detail="Cannot create API keys for other tenants.",
        )

    plaintext, key_id = generate_api_key(tenant_id)
    key_hash = hash_api_key(plaintext)
    now = datetime.now(timezone.utc)

    record = ApiKeyRecord(
        id=key_id,
        tenant_id=tenant_id,
        key_hash=key_hash,
        name=payload.name,
        created_at=now,
    )

    await request.app.state.database.api_key_repository.create_key(record)

    return CreateApiKeyResponse(
        key_id=key_id,
        tenant_id=tenant_id,
        api_key=plaintext,
        name=payload.name,
        created_at=now,
    )


@router.get("/tenants/{tenant_id}/api-keys", response_model=list[ApiKeySummary])
async def list_api_keys(
    request: Request, tenant_id: str
) -> list[ApiKeySummary]:
    """List all API keys for a tenant (no plaintext).
    
    Authorization: Tenants can only list their own keys.
    Service calls (with admin token) can list keys for any tenant.
    """
    # Verify authorization: tenant can only list own keys
    principal = get_authenticated_principal(request)
    if not is_service_call(request) and principal.tenant_id != tenant_id:
        raise HTTPException(
            status_code=403,
            detail="Cannot list API keys for other tenants.",
        )

    records = await request.app.state.database.api_key_repository.list_keys(
        tenant_id
    )
    return [
        ApiKeySummary(
            id=record.id,
            tenant_id=record.tenant_id,
            name=record.name,
            created_at=record.created_at,
            revoked_at=record.revoked_at,
            last_used_at=record.last_used_at,
        )
        for record in records
    ]


@router.delete(
    "/tenants/{tenant_id}/api-keys/{key_id}",
    response_model=RevokeApiKeyResponse,
)
async def revoke_api_key(
    request: Request, tenant_id: str, key_id: str
) -> RevokeApiKeyResponse:
    """Revoke an API key. Returns whether the key was found and revoked.
    
    Authorization: Tenants can only revoke their own keys.
    Service calls (with admin token) can revoke keys for any tenant.
    """
    # Verify authorization: tenant can only revoke own keys
    principal = get_authenticated_principal(request)
    if not is_service_call(request) and principal.tenant_id != tenant_id:
        raise HTTPException(
            status_code=403,
            detail="Cannot revoke API keys for other tenants.",
        )

    revoked = await request.app.state.database.api_key_repository.revoke_key(
        tenant_id, key_id
    )
    return RevokeApiKeyResponse(key_id=key_id, revoked=revoked)
