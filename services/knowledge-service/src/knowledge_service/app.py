"""Knowledge service application assembly."""

import asyncio
import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from call_e_shared import create_app
from call_e_shared.auth import ApiKeyStore
from call_e_shared.auth_middleware import TenantAuthMiddleware
from knowledge_service.database import KnowledgeDatabase, create_in_memory_database
from knowledge_service.routes.knowledge import router as knowledge_router


KNOWLEDGE_SERVICE_NAME = "knowledge-service"

logger = logging.getLogger("knowledge_service.readiness")

# Readiness must reflect that the embedding endpoint can actually produce a
# vector, not merely that a TCP port is open, so /ready embeds a fixed
# non-sensitive marker on every call. The per-probe bound tolerates a COLD model
# load: when Ollama has just started (or evicted an idle model) the first embed
# blocks while the runner loads nomic-embed-text, observed at ~15-20s. A timeout
# shorter than that made /ready flap to 503 during every cold start even though
# Ollama was healthy. OLLAMA_KEEP_ALIVE=-1 on the host keeps the model resident
# so this cold path is hit at most once per Ollama start.
_READY_PROBE_TIMEOUT_SECONDS = 25.0
# Startup performs a SINGLE bounded warm attempt: it loads the model once and
# logs the initial state, then the app serves immediately. Ongoing gating and
# bounded retries are the Docker healthcheck's job (it re-probes /ready every
# interval within start_period), so a down Ollama never wedges app startup in a
# long loop — /health stays up and /ready reports 503 until an embed succeeds.
_READY_PROBE_ATTEMPTS = 1
_READY_PROBE_DELAY_SECONDS = 0.0


async def _probe_embedding_readiness(app: FastAPI) -> None:
    """Embed a marker with bounded retries and record the readiness outcome."""
    database = app.state.database
    provider = database.embedder_name
    status: dict[str, object] = {
        "ready": False,
        "provider": provider,
        "model": None,
        "dimensions": None,
        "error": None,
    }
    app.state.embedding_status = status
    for attempt in range(1, _READY_PROBE_ATTEMPTS + 1):
        try:
            model, dimensions = await asyncio.wait_for(
                database.probe_embedding_identity(),
                timeout=_READY_PROBE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # report the class only, never secrets/bodies
            status["error"] = type(exc).__name__
            logger.warning(
                "EMBEDDING_NOT_READY attempt=%d/%d cause=%s",
                attempt,
                _READY_PROBE_ATTEMPTS,
                type(exc).__name__,
            )
        else:
            status.update(
                ready=True, model=model, dimensions=dimensions, error=None
            )
            logger.info(
                "EMBEDDING_READY provider=%s model=%s dimensions=%s",
                provider,
                model,
                dimensions,
            )
            return
        if attempt < _READY_PROBE_ATTEMPTS:
            await asyncio.sleep(_READY_PROBE_DELAY_SECONDS)
    logger.error(
        "EMBEDDING_READINESS_FAILED provider=%s — RAG retrieval is unavailable; "
        "/ready reports 503 until an embedding request succeeds.",
        provider,
    )


def create_knowledge_app(
    *, database: KnowledgeDatabase | None = None, auth_store: ApiKeyStore | None = None
) -> FastAPI:
    """Create the service hosting knowledge ingestion and retrieval."""
    app = create_app(KNOWLEDGE_SERVICE_NAME)
    app.state.database = database or create_in_memory_database()
    app.state.source_service = app.state.database.source_service
    app.state.document_service = app.state.database.document_service
    app.state.ingestion_service = app.state.database.ingestion_service
    app.state.search_service = app.state.database.search_service
    app.state.upload_service = app.state.database.upload_service
    app.state.embedding_status = {
        "ready": False,
        "provider": app.state.database.embedder_name,
        "model": None,
        "dimensions": None,
        "error": None,
    }
    app.include_router(knowledge_router)

    # Production deployments build a Mongo-backed database that carries a
    # core-database ApiKeyRepository; attach the auth middleware from it so
    # every protected route is enforced even when the caller does not inject
    # an explicit store. Tests keep injecting fakes via ``auth_store``.
    effective_auth_store = auth_store or getattr(
        app.state.database, "api_key_repository", None
    )
    if effective_auth_store is not None:
        app.add_middleware(TenantAuthMiddleware, store=effective_auth_store)

    @app.get("/ready", tags=["platform"])
    async def ready() -> JSONResponse:
        """Liveness-independent readiness: 200 only when embeddings work now.

        Performs a live, time-bounded embedding probe on every call so the
        container healthcheck reflects real RAG capability rather than a cached
        flag or an open TCP port. The error field carries only the exception
        class name — never credentials or provider response bodies. ``/ready``
        is exempt from tenant auth (see TenantAuthMiddleware) so the healthcheck
        can reach it unauthenticated.
        """
        database = app.state.database
        provider = database.embedder_name
        try:
            model, dimensions = await asyncio.wait_for(
                database.probe_embedding_identity(),
                timeout=_READY_PROBE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # report the class only, never secrets/bodies
            app.state.embedding_status = {
                "ready": False,
                "provider": provider,
                "model": None,
                "dimensions": None,
                "error": type(exc).__name__,
            }
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "provider": provider,
                    "error": type(exc).__name__,
                },
            )
        app.state.embedding_status = {
            "ready": True,
            "provider": provider,
            "model": model,
            "dimensions": dimensions,
            "error": None,
        }
        return JSONResponse(
            status_code=200,
            content={
                "status": "ready",
                "provider": provider,
                "embedding": {"model": model, "dimensions": dimensions},
            },
        )

    @app.on_event("startup")
    async def initialize_knowledge_database() -> None:
        await app.state.database.initialize()
        await _probe_embedding_readiness(app)

    @app.on_event("shutdown")
    async def close_knowledge_database() -> None:
        await app.state.database.close()

    return app
