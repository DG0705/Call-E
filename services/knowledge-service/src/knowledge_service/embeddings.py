"""Provider-neutral embedding interface and deterministic mock."""

import logging
import os
import re
import zlib
from math import isfinite, sqrt
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from call_e_shared.exceptions import PlatformError


logger = logging.getLogger("knowledge_service.embeddings")

_TOKEN_PATTERN = re.compile(r"[a-z0-9']+")


class EmbeddingResult(BaseModel):
    """A normalized embedding vector with usage metadata."""

    vector: list[float]
    dimensions: int
    usage: dict[str, Any] = Field(default_factory=dict)


class EmbeddingProvider(Protocol):
    """Interface implemented by replaceable embedding providers."""

    provider_name: str

    async def embed_text(self, text: str) -> EmbeddingResult: ...

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]: ...


class MockEmbeddingProvider:
    """Deterministic local embedding provider for development and tests."""

    provider_name = "mock"
    model_name = "mock-knowledge-embeddings-v1"

    def __init__(self, *, dimensions: int = 16) -> None:
        if dimensions < 1:
            raise ValueError("dimensions must be at least 1.")
        self._dimensions = dimensions

    async def embed_text(self, text: str) -> EmbeddingResult:
        counts = [0.0] * self._dimensions
        tokens = _TOKEN_PATTERN.findall(text.lower())
        for token in tokens:
            counts[zlib.crc32(token.encode("utf-8")) % self._dimensions] += 1.0
        norm = sqrt(sum(value * value for value in counts))
        vector = [value / norm if norm else 0.0 for value in counts]
        return EmbeddingResult(
            vector=vector,
            dimensions=self._dimensions,
            usage={"tokens": len(tokens), "model": self.model_name},
        )

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
        """Embed a batch locally, preserving input order."""
        return [await self.embed_text(text) for text in texts]


class EmbeddingError(PlatformError):
    """A real embedding provider could not produce usable vectors.

    Surfaces as a 503 on search and as the document's error on ingestion;
    the message never contains credentials or provider response bodies.
    """

    def __init__(self, message: str) -> None:
        super().__init__(
            code="knowledge_embeddings_unavailable",
            message=message,
            status_code=503,
        )


def _batch_order_key(pair: tuple[int, Any]) -> int:
    """Sort key preserving request order for a batch embeddings response.

    Uses each item's ``index`` when the provider supplies one and falls back
    to the item's original position otherwise, so a missing or malformed
    ``index`` never reorders or drops vectors.
    """
    position, item = pair
    if isinstance(item, dict):
        index = item.get("index")
        if isinstance(index, int):
            return index
    return position


class OpenAICompatibleEmbeddingProvider:
    """Real embeddings via any OpenAI-compatible embeddings endpoint.

    Provider-neutral: works with OpenAI, Azure OpenAI, or self-hosted
    OpenAI-compatible servers (Ollama, text-embeddings-inference) purely
    through configuration — no vendor code paths. Requires explicit
    credentials; nothing is inferred or defaulted.
    """

    provider_name = "openai_compatible"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float = 30.0,
        expected_dimensions: int | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if expected_dimensions is not None and expected_dimensions < 1:
            raise ValueError("EMBEDDING_DIMENSIONS must be a positive integer.")
        if not api_key:
            raise ValueError("EMBEDDING_API_KEY is required for real embeddings.")
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("EMBEDDING_BASE_URL must be an http(s) URL.")
        if not model:
            raise ValueError("EMBEDDING_MODEL is required for real embeddings.")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._expected_dimensions = expected_dimensions
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)

    async def embed_text(self, text: str) -> EmbeddingResult:
        payload = await self._post({"input": text, "model": self._model})
        return self._result(self._parse_embeddings(payload, expected=1)[0])

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
        """Embed a batch in one request, preserving input ordering.

        OpenAI-compatible servers return one object per input carrying its
        ``index``; results are sorted on it so vectors align with ``texts``
        even if a provider reorders the array. An empty batch makes no call.
        """
        if not texts:
            return []
        payload = await self._post({"input": list(texts), "model": self._model})
        vectors = self._parse_embeddings(payload, expected=len(texts))
        return [self._result(vector) for vector in vectors]

    async def _post(self, body: dict[str, Any]) -> Any:
        try:
            response = await self._client.post(
                f"{self._base_url}/embeddings",
                json=body,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as exc:
            # The request carries the API key, so only the failure class and
            # status are reported, never the request or response body.
            logger.warning("EMBEDDING_PROVIDER_FAILED cause=%s", type(exc).__name__)
            raise EmbeddingError(_request_failure_message(exc)) from exc
        except ValueError as exc:
            raise EmbeddingError("Embedding response was not valid JSON.") from exc

    def _parse_embeddings(self, payload: Any, *, expected: int) -> list[list[float]]:
        try:
            data = payload["data"]
            ordered = [
                item
                for _, item in sorted(enumerate(data), key=_batch_order_key)
            ]
            vectors = [
                [float(value) for value in item["embedding"]] for item in ordered
            ]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise EmbeddingError("Embedding response was malformed.") from exc
        if len(vectors) != expected:
            raise EmbeddingError(
                "Embedding response count did not match the requested inputs."
            )
        if any(not vector for vector in vectors):
            raise EmbeddingError("Embedding response was empty.")
        if len({len(vector) for vector in vectors}) != 1:
            raise EmbeddingError("Embedding response had inconsistent dimensions.")
        if any(not isfinite(value) for vector in vectors for value in vector):
            raise EmbeddingError("Embedding response contained non-finite values.")
        if any(all(value == 0.0 for value in vector) for vector in vectors):
            raise EmbeddingError("Embedding response contained an all-zero vector.")
        dimensions = len(vectors[0])
        if self._expected_dimensions and dimensions != self._expected_dimensions:
            raise EmbeddingError(
                f"Embedding model returned {dimensions} dimensions; "
                f"EMBEDDING_DIMENSIONS expects {self._expected_dimensions}."
            )
        return vectors

    def _result(self, vector: list[float]) -> EmbeddingResult:
        return EmbeddingResult(
            vector=vector,
            dimensions=len(vector),
            usage={"model": self._model, "provider": self.provider_name},
        )

    async def close(self) -> None:
        """Release the HTTP client when this provider owns it."""
        close_client = getattr(self._client, "aclose", None)
        if close_client is not None:
            await close_client()


def _request_failure_message(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "Embedding provider timed out."
    if isinstance(exc, httpx.ConnectError):
        return "Embedding provider is unreachable."
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Embedding provider returned HTTP {exc.response.status_code}."
    return "Embedding request failed."


def _expected_dimensions_from_env() -> int | None:
    raw = os.getenv("EMBEDDING_DIMENSIONS", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError("EMBEDDING_DIMENSIONS must be a positive integer.") from exc


def create_embedding_provider() -> EmbeddingProvider:
    """Select the embedding provider from environment configuration.

    ``EMBEDDING_PROVIDER=openai_compatible`` (plus base URL, key, model)
    activates real embeddings. Unset, empty, or ``mock`` keeps the
    deterministic mock so tests and credential-less development stay honest
    about which provider is active. An explicitly-set unknown value is a
    misconfiguration and fails loudly instead of silently downgrading to
    lexical-only retrieval.
    """
    provider = os.getenv("EMBEDDING_PROVIDER", "mock").strip().lower()
    if provider == "openai_compatible":
        return OpenAICompatibleEmbeddingProvider(
            api_key=os.getenv("EMBEDDING_API_KEY", ""),
            base_url=os.getenv(
                "EMBEDDING_BASE_URL", "https://api.openai.com/v1"
            ),
            model=os.getenv("EMBEDDING_MODEL", ""),
            timeout_seconds=float(os.getenv("EMBEDDING_TIMEOUT_SECONDS", "30")),
            expected_dimensions=_expected_dimensions_from_env(),
        )
    if provider not in ("", "mock"):
        raise ValueError(
            f"Unknown EMBEDDING_PROVIDER '{provider}'. "
            "Expected 'mock' or 'openai_compatible'."
        )
    logger.warning(
        "EMBEDDINGS_MOCK_ACTIVE provider=mock — retrieval is lexical-only and "
        "will miss semantically-worded questions. For production RAG set "
        "EMBEDDING_PROVIDER=openai_compatible with EMBEDDING_BASE_URL, "
        "EMBEDDING_API_KEY and EMBEDDING_MODEL."
    )
    return MockEmbeddingProvider()
