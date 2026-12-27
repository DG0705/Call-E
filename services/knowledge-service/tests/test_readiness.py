"""Tests for knowledge-service embedding readiness gating (/ready + startup probe).

Readiness must reflect that the embedding endpoint can actually produce a
vector, not merely that a TCP port is open. These tests cover:
  * /ready returns 200 with model+dimensions when embeddings work.
  * /ready returns 503 (not_ready) when the embedding provider fails, reporting
    only the exception class (no secrets/bodies).
  * /ready is reachable without tenant auth (healthcheck exemption).
  * the bounded startup probe marks readiness and never loops forever when the
    provider is down.

Everything runs against in-memory fakes, so no real Ollama/network is required.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import knowledge_service.app as app_module
from knowledge_service.app import create_knowledge_app
from knowledge_service.database import create_in_memory_database
from knowledge_service.embeddings import EmbeddingError, EmbeddingResult
from call_e_shared.testing import make_test_key


class _FailingEmbedder:
    """Embedding provider whose every call fails (simulates Ollama down)."""

    provider_name = "openai_compatible"

    async def embed_text(self, text: str) -> EmbeddingResult:
        raise EmbeddingError("embedding endpoint unreachable")

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
        raise EmbeddingError("embedding endpoint unreachable")


class _FixedEmbedder:
    """Embedding provider returning a fixed-dimension vector."""

    provider_name = "openai_compatible"

    def __init__(self, *, model: str = "nomic-embed-text", dimensions: int = 768) -> None:
        self._model = model
        self._dimensions = dimensions

    async def embed_text(self, text: str) -> EmbeddingResult:
        return EmbeddingResult(
            vector=[0.0] * (self._dimensions - 1) + [1.0],
            dimensions=self._dimensions,
            usage={"model": self._model, "provider": self.provider_name},
        )

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
        return [await self.embed_text(t) for t in texts]


def test_ready_returns_200_when_embeddings_work() -> None:
    database = create_in_memory_database(embedder=_FixedEmbedder())
    client = TestClient(create_knowledge_app(database=database))

    response = client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["embedding"] == {"model": "nomic-embed-text", "dimensions": 768}


def test_ready_returns_503_when_embeddings_fail() -> None:
    database = create_in_memory_database(embedder=_FailingEmbedder())
    client = TestClient(create_knowledge_app(database=database))

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    # Only the exception class is reported — never credentials or bodies.
    assert body["error"] == "EmbeddingError"


def test_ready_does_not_require_auth() -> None:
    """The container healthcheck must reach /ready without a tenant API key."""
    store, _plaintext = make_test_key("tenant-1")
    database = create_in_memory_database(embedder=_FixedEmbedder())
    client = TestClient(create_knowledge_app(database=database, auth_store=store))

    # No Authorization / X-Service-Token header supplied.
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_startup_probe_marks_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_READY_PROBE_DELAY_SECONDS", 0.0)
    database = create_in_memory_database(embedder=_FixedEmbedder())
    app = create_knowledge_app(database=database)

    # Entering the context manager fires the startup event.
    with TestClient(app):
        status = app.state.embedding_status

    assert status["ready"] is True
    assert status["model"] == "nomic-embed-text"
    assert status["dimensions"] == 768
    assert status["error"] is None


def test_startup_probe_is_bounded_and_reports_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A down provider must not wedge startup; it reports not_ready and serves."""
    monkeypatch.setattr(app_module, "_READY_PROBE_ATTEMPTS", 3)
    monkeypatch.setattr(app_module, "_READY_PROBE_DELAY_SECONDS", 0.0)
    database = create_in_memory_database(embedder=_FailingEmbedder())
    app = create_knowledge_app(database=database)

    with TestClient(app) as client:
        status = app.state.embedding_status
        # Liveness is independent of embedding readiness.
        assert client.get("/health").status_code == 200
        # Readiness stays 503 while the provider is down.
        assert client.get("/ready").status_code == 503

    assert status["ready"] is False
    assert status["error"] == "EmbeddingError"
