"""Auth service application assembly."""

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from auth_service.database import create_auth_database
from auth_service.routes.api_keys import router as api_keys_router
from auth_service.routes.status import router as status_router
from call_e_shared import create_app
from call_e_shared.auth import ApiKeyStore
from call_e_shared.auth_middleware import TenantAuthMiddleware


AUTH_SERVICE_NAME = "auth-service"


def create_auth_app(
    *,
    database: Any | None = None,
    auth_store: ApiKeyStore | None = None,
    admin_token: str | None = None,
) -> FastAPI:
    """Create the auth service application.

    Parameters
    ----------
    database:
        Optional pre-built database object (used in tests to avoid MongoDB).
    auth_store:
        Optional ApiKeyStore for the middleware (used in tests with FakeApiKeyStore).
    admin_token:
        Optional admin token override (used in tests).
    """
    # Build (or accept) the database synchronously. AsyncMongoClient
    # construction is lazy and needs no running event loop; only
    # initialize()/close() do, and those run in the lifespan below. Creating
    # the database here lets us attach the auth middleware at app-creation
    # time, before Starlette builds its middleware stack at startup.
    owns_database = database is None
    if owns_database:
        database = create_auth_database()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await database.initialize()
        try:
            yield
        finally:
            await database.close()

    # Only own the lifecycle for a database we created; a database injected by
    # tests is managed by the caller.
    app = create_app(
        AUTH_SERVICE_NAME, lifespan=lifespan if owns_database else None
    )
    app.state.database = database
    app.include_router(status_router)

    # Auth service requires authentication for key management.
    # Bootstrap: Use AUTH_ADMIN_TOKEN environment variable for initial setup.
    # This token allows creating the first API key for a tenant.
    # After bootstrap, tenants use their API keys to manage their own keys.
    effective_admin_token = admin_token or os.getenv("AUTH_ADMIN_TOKEN")

    # In tests, auth_store is provided directly. Otherwise it comes from the
    # database's API key repository.
    store = auth_store
    if store is None:
        store = getattr(database, "api_key_repository", None)

    # The middleware must be added before the app starts serving requests.
    # Starlette builds its middleware stack at startup, so adding it from a
    # startup event is a silent no-op that would leave protected routes
    # unguarded.
    if store is not None:
        app.add_middleware(
            TenantAuthMiddleware,
            store=store,
            service_token=effective_admin_token,
        )

    app.include_router(api_keys_router)

    return app


app = create_auth_app()
