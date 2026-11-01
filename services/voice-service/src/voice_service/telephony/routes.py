"""Development API for the telephony call lifecycle."""

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from call_e_shared.auth_middleware import get_effective_tenant_id

from voice_service.telephony.dev_routing import DevInboundRouter
from voice_service.telephony.models import TelephonyCall


router = APIRouter(tags=["telephony"])


class CreateCallRequest(BaseModel):
    """Input for originating an outbound call."""

    tenant_id: str | None = None
    agent_id: str = Field(min_length=1)
    destination_number: str = Field(min_length=1)
    caller_number: str | None = None
    conversation_id: str | None = None


class HangupCallRequest(BaseModel):
    """Input for hanging up an existing call."""

    tenant_id: str | None = None


class DevInboundRequest(BaseModel):
    """Input for the development Kaari inbound route."""

    caller_number: str = Field(min_length=1)
    destination_number: str = Field(min_length=1)
    tenant_id: str | None = None
    agent_id: str | None = None
    conversation_id: str | None = None


@router.post(
    "/api/v1/telephony/calls",
    response_model=TelephonyCall,
    response_model_by_alias=False,
)
async def create_call(request: Request, payload: CreateCallRequest) -> TelephonyCall:
    """Originate one outbound call through the configured provider."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=payload.tenant_id)
    return await request.app.state.telephony_service.create_outbound_call(
        tenant_id=effective_tenant,
        agent_id=payload.agent_id,
        destination_number=payload.destination_number,
        caller_number=payload.caller_number,
        conversation_id=payload.conversation_id,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get(
    "/api/v1/telephony/calls",
    response_model=list[TelephonyCall],
    response_model_by_alias=False,
)
async def list_calls(
    request: Request,
    tenant_id: str = Query(default=None, min_length=1),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[TelephonyCall]:
    """List a tenant's call records, newest first (read-only history)."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    return await request.app.state.telephony_service.list_calls(
        tenant_id=effective_tenant, limit=limit
    )


@router.get(
    "/api/v1/telephony/calls/{call_id}",
    response_model=TelephonyCall,
    response_model_by_alias=False,
)
async def get_call(
    request: Request, call_id: str, tenant_id: str = Query(default=None, min_length=1)
) -> TelephonyCall:
    """Return the current lifecycle state of one telephony call."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=tenant_id)
    return await request.app.state.telephony_service.get_call(
        tenant_id=effective_tenant, call_id=call_id
    )


@router.post(
    "/api/v1/telephony/calls/{call_id}/hangup",
    response_model=TelephonyCall,
    response_model_by_alias=False,
)
async def hangup_call(
    request: Request, call_id: str, payload: HangupCallRequest
) -> TelephonyCall:
    """Hang up an active call and persist its ended state."""
    effective_tenant = get_effective_tenant_id(request, fallback_tenant_id=payload.tenant_id)
    return await request.app.state.telephony_service.hangup(
        tenant_id=effective_tenant,
        call_id=call_id,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/api/v1/telephony/dev/inbound",
    response_model=TelephonyCall,
    response_model_by_alias=False,
)
async def dev_inbound_call(request: Request, payload: DevInboundRequest) -> TelephonyCall:
    """Register an inbound call for the Kaari MVP, resolving extension to agent."""
    router_instance: KaariDevRouter = getattr(
        request.app.state, "dev_inbound_router", None
    ) or KaariDevRouter.from_environment()
    route = router_instance.resolve(
        destination_number=payload.destination_number,
        tenant_id=payload.tenant_id,
        agent_id=payload.agent_id,
    )
    return await request.app.state.telephony_service.create_inbound_call(
        tenant_id=route.tenant_id,
        agent_id=route.agent_id,
        caller_number=payload.caller_number,
        destination_number=route.destination_number,
        conversation_id=payload.conversation_id,
        request_id=getattr(request.state, "request_id", None),
    )
