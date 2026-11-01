"""FastAPI middleware for tenant API-key authentication.

Extracts and verifies Bearer tokens from the Authorization header, injects
the authenticated principal into request.state, and enforces tenant isolation.
Supports both tenant API keys and service-to-service tokens.
"""

import hmac
import os

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from call_e_shared.auth import (
    ApiKeyStore,
    AuthenticationError,
    AuthenticatedPrincipal,
    authenticate_request,
)


AUTH_HEADER = "Authorization"
SERVICE_TOKEN_HEADER = "X-Service-Token"
PRINCIPAL_STATE_KEY = "authenticated_principal"
TENANT_STATE_KEY = "tenant_id"
SERVICE_IDENTITY_PREFIX = "service:"


class TenantAuthMiddleware(BaseHTTPMiddleware):
    """Require a valid tenant API key or service token on every request except health checks."""

    def __init__(
        self,
        app: ASGIApp,
        store: ApiKeyStore,
        service_token: str | None = None,
    ) -> None:
        super().__init__(app)
        self._store = store
        self._service_token = service_token or os.getenv("SERVICE_AUTH_TOKEN")

    async def dispatch(self, request: Request, call_next) -> Response:
        # Health checks remain public
        if request.url.path in ("/health", "/healthz", "/ready"):
            return await call_next(request)

        # Check for service-to-service token first
        service_token = request.headers.get(SERVICE_TOKEN_HEADER)
        if (
            service_token
            and self._service_token
            and hmac.compare_digest(
                service_token.encode("utf-8"), self._service_token.encode("utf-8")
            )
        ):
            # Service identity: tenant_id must be provided in the request
            # For now, we allow the request and let the route handler extract tenant_id
            # from the request body/query params (service-to-service calls still provide it)
            request.state.authenticated_principal = AuthenticatedPrincipal(
                tenant_id="service:internal",
                key_id="service-token",
                key_name="internal-service",
            )
            request.state.is_service_call = True
            return await call_next(request)

        # Fall back to tenant API key authentication
        authorization = request.headers.get(AUTH_HEADER)
        try:
            principal = await authenticate_request(authorization, self._store)
        except AuthenticationError as exc:
            return Response(
                content=f'{{"error":{{"code":"authentication_failed","message":"{exc.message}"}}}}',
                status_code=exc.status_code,
                media_type="application/json",
            )

        request.state.authenticated_principal = principal
        request.state.tenant_id = principal.tenant_id
        request.state.is_service_call = False
        return await call_next(request)


def get_authenticated_principal(request: Request) -> AuthenticatedPrincipal:
    """Extract the authenticated principal from request.state.

    Raises RuntimeError if the middleware did not run (programming error).
    """
    principal = getattr(request.state, PRINCIPAL_STATE_KEY, None)
    if principal is None:
        raise RuntimeError("TenantAuthMiddleware did not run for this request.")
    return principal


def is_service_call(request: Request) -> bool:
    """Check if the request is a service-to-service call."""
    return getattr(request.state, "is_service_call", False)


def get_tenant_id(request: Request) -> str:
    """Extract the authenticated tenant_id from request.state."""
    return get_authenticated_principal(request).tenant_id


def get_effective_tenant_id(request: Request, fallback_tenant_id: str | None = None) -> str:
    """Get the effective tenant_id for the request.

    For service-to-service calls, the tenant_id must be provided in the request
    (query param or body). For tenant API key calls, the tenant_id comes from
    the authenticated principal.
    """
    if is_service_call(request):
        if fallback_tenant_id is None:
            raise AuthenticationError(
                "Service-to-service calls must provide tenant_id in the request."
            )
        return fallback_tenant_id
    return get_tenant_id(request)
