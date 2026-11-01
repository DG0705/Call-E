"""Knowledge database wiring for Mongo and in-memory persistence."""

import os
from typing import Any

from pymongo import AsyncMongoClient

from call_e_shared.auth import ApiKeyRepository
from knowledge_service.embeddings import EmbeddingProvider, create_embedding_provider
from knowledge_service.files import FileStorage, LocalFileStorage
from knowledge_service.models import (
    KNOWLEDGE_CHUNKS_COLLECTION,
    KNOWLEDGE_DOCUMENTS_COLLECTION,
    KNOWLEDGE_SOURCES_COLLECTION,
)
from knowledge_service.repositories import (
    KnowledgeCollectionDatabase,
    KnowledgeCollectionSurface,
    KnowledgeDocumentRepository,
    KnowledgeSourceRepository,
)
from knowledge_service.retrieval import (
    AgentKnowledgeResolver,
    HttpAgentKnowledgeResolver,
    KnowledgeRetrieverService,
    MappingAgentKnowledgeResolver,
)
from knowledge_service.services import (
    DEFAULT_EMBEDDING_BATCH_SIZE,
    KnowledgeDocumentService,
    KnowledgeIngestionService,
    KnowledgeSearchService,
    KnowledgeSourceService,
    KnowledgeUploadService,
)
from knowledge_service.storage import CollectionVectorRepository


DEFAULT_KNOWLEDGE_DATABASE = "call_e_knowledge"
MONGODB_URL_ENV_VAR = "MONGODB_URL"
KNOWLEDGE_DATABASE_ENV_VAR = "KNOWLEDGE_DATABASE_NAME"
#: Tenant API keys are issued by auth-service and live in the core database,
#: not in the knowledge slice. Verifying against any other database would
#: reject every legitimate key.
DEFAULT_CORE_DATABASE = "call_e_core"
CORE_DATABASE_ENV_VAR = "CORE_DATABASE_NAME"
KNOWLEDGE_STORAGE_DIR_ENV_VAR = "KNOWLEDGE_STORAGE_DIR"
AGENT_SERVICE_URL_ENV_VAR = "AGENT_SERVICE_URL"
DEFAULT_AGENT_SERVICE_URL = "http://agent-service:8000"
KNOWLEDGE_MAX_FILE_BYTES_ENV_VAR = "KNOWLEDGE_MAX_FILE_BYTES"
EMBEDDING_BATCH_SIZE_ENV_VAR = "EMBEDDING_BATCH_SIZE"
DEFAULT_STORAGE_DIR = "/data/knowledge_uploads"
# 50 MiB = 50 * 1024 * 1024 = 52,428,800 bytes. Defined in binary MiB and
# surfaced to users as "50 MB"; override with KNOWLEDGE_MAX_FILE_BYTES (bytes).
DEFAULT_MAX_FILE_BYTES = 50 * 1024 * 1024

SOURCE_TENANT_INDEX = "source_tenant"
DOCUMENT_TENANT_SOURCE_INDEX = "document_tenant_source"
DOCUMENT_TENANT_CONTENT_HASH_INDEX = "document_tenant_content_hash"
CHUNK_TENANT_DOCUMENT_INDEX = "chunk_tenant_document"


class InMemoryKnowledgeCollection:
    """In-process collection implementing the knowledge collection surface."""

    def __init__(self) -> None:
        self._documents: dict[str, dict[str, Any]] = {}

    async def find_one(self, filter: dict[str, Any]) -> dict[str, Any] | None:
        return next(
            (document for document in self._documents.values() if _matches(document, filter)),
            None,
        )

    async def find(self, filter: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            document
            for document in self._documents.values()
            if _matches(document, filter)
        ]

    async def insert_one(self, document: dict[str, Any]) -> None:
        document_id = document["_id"]
        if document_id in self._documents:
            raise ValueError(f"Document with _id '{document_id}' already exists.")
        self._documents[document_id] = dict(document)

    async def update_one(
        self, filter: dict[str, Any], update: dict[str, Any], *, upsert: bool = False
    ) -> None:
        document = await self.find_one(filter)
        if document is None:
            if upsert:
                created = _upsert_document(filter, update)
                self._documents[created["_id"]] = created
            return
        document.update(update.get("$set", {}))

    async def delete_many(self, filter: dict[str, Any]) -> int:
        remaining = {
            document_id: document
            for document_id, document in self._documents.items()
            if not _matches(document, filter)
        }
        deleted = len(self._documents) - len(remaining)
        self._documents = remaining
        return deleted

    async def create_index(self, keys: list[tuple[str, int]], **kwargs: Any) -> str:
        return str(kwargs.get("name", ""))


def _matches(document: dict[str, Any], filter: dict[str, Any]) -> bool:
    for key, expected in filter.items():
        value = document.get(key)
        if isinstance(expected, dict) and "$in" in expected:
            if value not in expected["$in"]:
                return False
        elif value != expected:
            return False
    return True


def _upsert_document(
    filter: dict[str, Any], update: dict[str, Any]
) -> dict[str, Any]:
    document: dict[str, Any] = {
        key: value
        for key, value in filter.items()
        if not isinstance(value, dict)
    }
    document.update(update.get("$setOnInsert", {}))
    document.update(update.get("$set", {}))
    if "_id" not in document:
        raise ValueError("Upsert requires an _id in the filter.")
    return document


class MongoKnowledgeCollection:
    """Adapt a real MongoDB collection to the minimal knowledge surface."""

    def __init__(self, collection: Any) -> None:
        self._collection = collection

    async def find_one(self, filter: dict[str, Any]) -> dict[str, Any] | None:
        return await self._collection.find_one(filter)

    async def find(self, filter: dict[str, Any]) -> list[dict[str, Any]]:
        documents: list[dict[str, Any]] = []
        async for document in self._collection.find(filter):
            documents.append(document)
        return documents

    async def insert_one(self, document: dict[str, Any]) -> None:
        await self._collection.insert_one(document)

    async def update_one(
        self, filter: dict[str, Any], update: dict[str, Any], *, upsert: bool = False
    ) -> None:
        await self._collection.update_one(filter, update, upsert=upsert)

    async def delete_many(self, filter: dict[str, Any]) -> int:
        result = await self._collection.delete_many(filter)
        return result.deleted_count

    async def create_index(self, keys: list[tuple[str, int]], **kwargs: Any) -> str:
        return await self._collection.create_index(keys, **kwargs)


class InMemoryKnowledgeCollections:
    """Development collection surface with no external dependencies."""

    def __init__(self) -> None:
        self._collections: dict[str, InMemoryKnowledgeCollection] = {
            KNOWLEDGE_SOURCES_COLLECTION: InMemoryKnowledgeCollection(),
            KNOWLEDGE_DOCUMENTS_COLLECTION: InMemoryKnowledgeCollection(),
            KNOWLEDGE_CHUNKS_COLLECTION: InMemoryKnowledgeCollection(),
        }

    def __getitem__(self, name: str) -> InMemoryKnowledgeCollection:
        return self._collections[name]

    async def close(self) -> None:
        return None


class MongoKnowledgeCollections:
    """MongoDB-backed collection surface for knowledge domain data."""

    def __init__(
        self,
        *,
        mongodb_url: str,
        database_name: str,
        auth_database_name: str = DEFAULT_CORE_DATABASE,
    ) -> None:
        self._client = AsyncMongoClient(mongodb_url, serverSelectionTimeoutMS=1_000)
        self._database = self._client[database_name]
        self.api_key_repository = ApiKeyRepository(
            self._client[auth_database_name]
        )

    def __getitem__(self, name: str) -> MongoKnowledgeCollection:
        return MongoKnowledgeCollection(self._database[name])

    async def close(self) -> None:
        await self._client.close()


class KnowledgeDatabase:
    """Compose knowledge persistence boundaries and application services."""

    def __init__(
        self,
        *,
        collections: KnowledgeCollectionDatabase,
        embedder: EmbeddingProvider | None = None,
        agent_sources: AgentKnowledgeResolver | None = None,
        file_storage: FileStorage | None = None,
        max_file_bytes: int | None = None,
        auth_store: Any | None = None,
    ) -> None:
        self._collections = collections
        self._embedder = embedder or create_embedding_provider()
        self._agent_sources = agent_sources or MappingAgentKnowledgeResolver()
        self.api_key_repository = auth_store or getattr(
            collections, "api_key_repository", None
        )

        source_repository = KnowledgeSourceRepository(collections)
        document_repository = KnowledgeDocumentRepository(collections)
        chunks = CollectionVectorRepository(collections[KNOWLEDGE_CHUNKS_COLLECTION])
        storage = file_storage or LocalFileStorage(
            os.getenv(KNOWLEDGE_STORAGE_DIR_ENV_VAR, DEFAULT_STORAGE_DIR)
        )
        self.chunk_repository = chunks
        self.source_service = KnowledgeSourceService(
            source_repository, document_repository, chunks, files=storage
        )
        self.document_service = KnowledgeDocumentService(
            document_repository, self.source_service, chunks, files=storage
        )
        try:
            batch_size = int(
                os.getenv(
                    EMBEDDING_BATCH_SIZE_ENV_VAR, str(DEFAULT_EMBEDDING_BATCH_SIZE)
                )
            )
        except ValueError:
            batch_size = DEFAULT_EMBEDDING_BATCH_SIZE
        if batch_size < 1:
            batch_size = DEFAULT_EMBEDDING_BATCH_SIZE
        self.ingestion_service = KnowledgeIngestionService(
            documents=self.document_service,
            embedder=self._embedder,
            repository=chunks,
            batch_size=batch_size,
        )
        self.retriever = KnowledgeRetrieverService(
            sources=self._agent_sources,
            documents=self.document_service,
            embedder=self._embedder,
            repository=chunks,
        )
        self.search_service = KnowledgeSearchService(self.retriever)
        if max_file_bytes is None:
            try:
                max_bytes = int(
                    os.getenv(
                        KNOWLEDGE_MAX_FILE_BYTES_ENV_VAR, str(DEFAULT_MAX_FILE_BYTES)
                    )
                )
            except ValueError:
                max_bytes = DEFAULT_MAX_FILE_BYTES
        else:
            max_bytes = max_file_bytes
        self.upload_service = KnowledgeUploadService(
            sources=self.source_service,
            documents=self.document_service,
            ingestion=self.ingestion_service,
            storage=storage,
            max_file_bytes=max_bytes if max_bytes > 0 else DEFAULT_MAX_FILE_BYTES,
        )

    @property
    def embedder_name(self) -> str:
        """Identify the active embedding provider (mock vs real)."""
        return str(getattr(self._embedder, "provider_name", "unknown"))

    async def probe_embedding_identity(self) -> tuple[str, int]:
        """Return the (model, dimensions) the active provider produces now.

        The migration runner uses this to refuse to run when the configured
        provider is not the intended one (for example a mock embedder), and to
        verify every migrated chunk afterwards. The probe text is a fixed
        non-sensitive marker, never customer content.
        """
        result = await self._embedder.embed_text("call-e-migration-probe")
        return str(result.usage.get("model", "")), int(len(result.vector))

    async def initialize(self) -> None:
        """Create the tenant-scoped indexes for knowledge collections."""
        await self._collections[KNOWLEDGE_SOURCES_COLLECTION].create_index(
            [("tenant_id", 1)], name=SOURCE_TENANT_INDEX
        )
        await self._collections[KNOWLEDGE_DOCUMENTS_COLLECTION].create_index(
            [("tenant_id", 1), ("source_id", 1)], name=DOCUMENT_TENANT_SOURCE_INDEX
        )
        await self._collections[KNOWLEDGE_DOCUMENTS_COLLECTION].create_index(
            [("tenant_id", 1), ("content_sha256", 1)],
            name=DOCUMENT_TENANT_CONTENT_HASH_INDEX,
        )
        await self._collections[KNOWLEDGE_CHUNKS_COLLECTION].create_index(
            [("tenant_id", 1), ("document_id", 1)], name=CHUNK_TENANT_DOCUMENT_INDEX
        )

    async def close(self) -> None:
        """Release persistence and the embedding provider's HTTP client."""
        await self._collections.close()
        close_embedder = getattr(self._embedder, "close", None)
        if close_embedder is not None:
            await close_embedder()
        close_sources = getattr(self._agent_sources, "close", None)
        if close_sources is not None:
            await close_sources()


def create_in_memory_database(
    *,
    embedder: EmbeddingProvider | None = None,
    agent_sources: AgentKnowledgeResolver | None = None,
    max_file_bytes: int | None = None,
) -> KnowledgeDatabase:
    """Build the development knowledge stack with no external dependencies."""
    return KnowledgeDatabase(
        collections=InMemoryKnowledgeCollections(),
        embedder=embedder,
        agent_sources=agent_sources,
        max_file_bytes=max_file_bytes,
    )


def create_knowledge_database(
    *,
    embedder: EmbeddingProvider | None = None,
    agent_sources: AgentKnowledgeResolver | None = None,
) -> KnowledgeDatabase:
    """Build the production knowledge stack from the service configuration."""
    collections = MongoKnowledgeCollections(
        mongodb_url=os.getenv(MONGODB_URL_ENV_VAR, "mongodb://localhost:27017"),
        database_name=os.getenv(
            KNOWLEDGE_DATABASE_ENV_VAR, DEFAULT_KNOWLEDGE_DATABASE
        ),
        auth_database_name=os.getenv(CORE_DATABASE_ENV_VAR, DEFAULT_CORE_DATABASE),
    )
    return KnowledgeDatabase(
        collections=collections,
        embedder=embedder,
        agent_sources=agent_sources
        or HttpAgentKnowledgeResolver(
            base_url=os.getenv(AGENT_SERVICE_URL_ENV_VAR, DEFAULT_AGENT_SERVICE_URL)
        ),
        auth_store=collections.api_key_repository,
    )
