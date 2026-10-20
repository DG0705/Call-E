"""Application services for knowledge ingestion and retrieval."""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import BaseModel

from call_e_shared.exceptions import PlatformError
from knowledge_service.chunking import ChunkingConfig, chunk_text, normalize_text
from knowledge_service.embeddings import EmbeddingProvider, EmbeddingResult
from knowledge_service.extraction import (
    ExtractedText,
    ExtractionError,
    extract_text,
    is_supported,
)
from knowledge_service.files import FileStorage
from knowledge_service.website import FetchError, HttpxWebsiteFetcher
from knowledge_service.models import (
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_PROCESSING,
    DOCUMENT_STATUS_READY,
    KnowledgeDocument,
    KnowledgeSource,
    SourceType,
)
from knowledge_service.repositories import (
    KnowledgeDocumentRepository,
    KnowledgeSourceRepository,
)
from knowledge_service.retrieval import (
    KnowledgeRetriever,
    RetrievedChunk,
)
from knowledge_service.storage import StoredChunk, VectorRepository


logger = logging.getLogger("knowledge_service.ingestion")

# Upper bound on texts sent to a real embedding provider in one request.
# Bounding keeps a large document from producing one oversized request while
# still avoiding a separate network call per chunk.
DEFAULT_EMBEDDING_BATCH_SIZE = 64

# A document stuck in "processing" longer than this is treated as abandoned
# (e.g. the service restarted mid-ingest) so a re-upload can recover it.
STALE_PROCESSING_AFTER = timedelta(minutes=15)


def _recently_updated(document: KnowledgeDocument) -> bool:
    updated_at = document.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return datetime.now(UTC) - updated_at < STALE_PROCESSING_AFTER


def _ingestion_error_detail(exc: Exception) -> str:
    """Return a short, secret-free cause for a failed document.

    PlatformError carries a user-safe message; anything else is reduced to its
    type and message so the UI and logs show why ingestion failed instead of a
    blank 'unexpected' string. Provider errors never embed credentials.
    """
    if isinstance(exc, PlatformError):
        return exc.message
    detail = str(exc).strip()
    text = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return text[:300]


class IngestionResult(BaseModel):
    """Outcome of ingesting one knowledge document."""

    document_id: str
    tenant_id: str
    chunks: int


class KnowledgeSourceService:
    """Application boundary for tenant knowledge sources."""

    def __init__(
        self,
        repository: KnowledgeSourceRepository,
        documents: KnowledgeDocumentRepository | None = None,
        chunks: VectorRepository | None = None,
        files: FileStorage | None = None,
    ) -> None:
        self._repository = repository
        self._documents = documents
        self._chunks = chunks
        self._files = files

    async def create_source(
        self,
        *,
        tenant_id: str,
        name: str,
        description: str = "",
        source_type: SourceType = "text",
    ) -> KnowledgeSource:
        now = datetime.now(UTC)
        source = KnowledgeSource(
            id=uuid4().hex,
            tenant_id=tenant_id,
            name=name,
            description=description,
            source_type=source_type,
            created_at=now,
            updated_at=now,
        )
        await self._repository.create(source)
        return source

    async def get_source(self, *, tenant_id: str, source_id: str) -> KnowledgeSource:
        source = await self._repository.get_by_tenant_and_id(
            tenant_id=tenant_id, source_id=source_id
        )
        if source is None:
            raise PlatformError(
                code="knowledge_source_not_found",
                message="Knowledge source was not found.",
                status_code=404,
            )
        return source

    async def list_sources(self, *, tenant_id: str) -> list[KnowledgeSource]:
        return await self._repository.list_by_tenant(tenant_id=tenant_id)

    async def delete_source(self, *, tenant_id: str, source_id: str) -> None:
        """Delete one source with its documents and embedded chunks.

        Tenant-scoped: a missing or cross-tenant source resolves to None and
        raises 404, so one tenant can never delete another tenant's data.
        Attached agents keep their configuration; the dangling source id is
        simply skipped at retrieval time.
        """
        await self.get_source(tenant_id=tenant_id, source_id=source_id)
        storage_keys: list[str] = []
        if self._documents is not None:
            storage_keys = [
                document.storage_key
                for document in await self._documents.list_by_tenant_and_sources(
                    tenant_id=tenant_id, source_ids=[source_id]
                )
                if document.storage_key
            ]
        if self._chunks is not None:
            await self._chunks.delete_source(tenant_id=tenant_id, source_id=source_id)
        if self._documents is not None:
            await self._documents.delete_by_source(
                tenant_id=tenant_id, source_id=source_id
            )
        await self._repository.delete(tenant_id=tenant_id, source_id=source_id)
        for key in storage_keys:
            await _delete_stored_file(self._files, key)


async def _delete_stored_file(files: FileStorage | None, key: str | None) -> None:
    """Remove an upload's bytes after its records are gone; never fails the delete."""
    if files is None or not key:
        return
    try:
        await files.delete(key)
    except (OSError, ValueError) as exc:
        logger.warning("STORED_FILE_DELETE_FAILED cause=%r", exc)


class KnowledgeDocumentService:
    """Application boundary for tenant knowledge documents."""

    def __init__(
        self,
        repository: KnowledgeDocumentRepository,
        sources: KnowledgeSourceService,
        chunks: VectorRepository | None = None,
        files: FileStorage | None = None,
    ) -> None:
        self._repository = repository
        self._sources = sources
        self._chunks = chunks
        self._files = files

    async def create_document(
        self,
        *,
        tenant_id: str,
        source_id: str,
        title: str,
        source_type: SourceType = "text",
        raw_content: str,
    ) -> KnowledgeDocument:
        await self._sources.get_source(tenant_id=tenant_id, source_id=source_id)
        now = datetime.now(UTC)
        document = KnowledgeDocument(
            id=uuid4().hex,
            tenant_id=tenant_id,
            source_id=source_id,
            title=title,
            source_type=source_type,
            raw_content=raw_content,
            created_at=now,
            updated_at=now,
        )
        await self._repository.create(document)
        return document

    async def get_document(
        self, *, tenant_id: str, document_id: str
    ) -> KnowledgeDocument:
        document = await self._repository.get_by_tenant_and_id(
            tenant_id=tenant_id, document_id=document_id
        )
        if document is None:
            raise PlatformError(
                code="knowledge_document_not_found",
                message="Knowledge document was not found.",
                status_code=404,
            )
        return document

    async def save_document(self, document: KnowledgeDocument) -> None:
        """Persist document state (status, chunks, error) in place."""
        document.updated_at = datetime.now(UTC)
        await self._repository.save(document)

    async def store_document(self, document: KnowledgeDocument) -> None:
        """Persist a pre-built document (used by upload/website flows)."""
        await self._repository.create(document)

    async def list_documents(self, *, tenant_id: str) -> list[KnowledgeDocument]:
        return await self._repository.list_by_tenant(tenant_id=tenant_id)

    async def list_by_tenant_and_sources(
        self, *, tenant_id: str, source_ids: list[str]
    ) -> list[KnowledgeDocument]:
        return await self._repository.list_by_tenant_and_sources(
            tenant_id=tenant_id, source_ids=source_ids
        )

    async def list_by_content_hash(
        self, *, tenant_id: str, content_sha256: str
    ) -> list[KnowledgeDocument]:
        return await self._repository.list_by_content_hash(
            tenant_id=tenant_id, content_sha256=content_sha256
        )

    async def delete_document(self, *, tenant_id: str, document_id: str) -> None:
        """Delete one document, its embedded chunks, and its stored upload."""
        document = await self.get_document(
            tenant_id=tenant_id, document_id=document_id
        )
        if self._chunks is not None:
            await self._chunks.delete_document(
                tenant_id=tenant_id, document_id=document_id
            )
        await self._repository.delete(tenant_id=tenant_id, document_id=document_id)
        await _delete_stored_file(self._files, document.storage_key)


class KnowledgeIngestionService:
    """Normalize, chunk, embed, and store one knowledge document."""

    def __init__(
        self,
        *,
        documents: KnowledgeDocumentService,
        embedder: EmbeddingProvider,
        repository: VectorRepository,
        chunking: ChunkingConfig | None = None,
        batch_size: int = DEFAULT_EMBEDDING_BATCH_SIZE,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1.")
        self._documents = documents
        self._embedder = embedder
        self._repository = repository
        self._chunking = chunking or ChunkingConfig()
        self._batch_size = batch_size

    async def _embed_chunks(self, texts: list[str]) -> list[EmbeddingResult]:
        """Embed chunk texts in bounded batches, preserving input order.

        Each batch is one provider request; results are concatenated in order
        so ``embeddings[i]`` always corresponds to ``texts[i]``.
        """
        results: list[EmbeddingResult] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            results.extend(await self._embedder.embed_texts(batch))
        return results

    async def ingest_document(
        self, *, tenant_id: str, document_id: str
    ) -> IngestionResult:
        document = await self._documents.get_document(
            tenant_id=tenant_id, document_id=document_id
        )
        # Tabular documents keep row-granular chunking on re-ingestion. Without
        # this the generic text chunker would silently collapse a spreadsheet
        # (e.g. 26 row chunks) into one diluted blob, degrading retrieval.
        if document.table_rows:
            return await self.ingest_table_rows(
                document=document, rows=document.table_rows
            )
        document.status = DOCUMENT_STATUS_PROCESSING
        document.error = None
        await self._documents.save_document(document)
        try:
            normalized = normalize_text(
                document.raw_content, source_type=document.source_type
            )
            chunks = chunk_text(normalized, config=self._chunking)
            if not chunks:
                raise PlatformError(
                    code="knowledge_document_empty",
                    message="Document produced no indexable text.",
                    status_code=422,
                )
            # Embed BEFORE removing stale chunks. The embedding call is the
            # only network step and can fail or time out; doing it first means
            # a provider outage leaves the existing (still-valid) chunks intact
            # and simply marks the document failed. The delete+save that
            # follows is local and brief, and re-running is idempotent because
            # chunk ids are deterministic, so one document never mixes old and
            # new text and never loses chunks to a failed embed.
            embeddings = await self._embed_chunks(chunks)
            await self._repository.delete_document(
                tenant_id=tenant_id, document_id=document_id
            )
            for index, (content, embedding) in enumerate(
                zip(chunks, embeddings, strict=True)
            ):
                await self._repository.save_chunk(
                    StoredChunk(
                        document_id=document.id,
                        chunk_id=f"{document.id}:{index}",
                        tenant_id=document.tenant_id,
                        source_id=document.source_id,
                        index=index,
                        content=content,
                        vector=embedding.vector,
                        embedding_model=str(embedding.usage.get("model", "")),
                    )
                )
        except Exception as exc:
            document.status = DOCUMENT_STATUS_FAILED
            document.error = _ingestion_error_detail(exc)
            logger.warning(
                "INGESTION_FAILED document_id=%s tenant_id=%s cause=%r",
                document.id,
                document.tenant_id,
                exc,
            )
            await self._documents.save_document(document)
            raise
        document.status = DOCUMENT_STATUS_READY
        document.error = None
        document.chunks = len(chunks)
        await self._documents.save_document(document)
        return IngestionResult(
            document_id=document.id,
            tenant_id=document.tenant_id,
            chunks=len(chunks),
        )

    async def ingest_extracted_text(
        self,
        *,
        tenant_id: str,
        source_id: str,
        title: str,
        extracted: ExtractedText,
        file_name: str | None = None,
        mime_type: str | None = None,
        size_bytes: int | None = None,
        source_url: str | None = None,
        storage_key: str | None = None,
        content_sha256: str | None = None,
    ) -> KnowledgeDocument:
        """Create a document from extracted text and ingest it synchronously.

        Used by file-upload and website flows: the caller already extracted
        readable text, so this method owns create → ingest → ready/failed
        with the document status persisted at every step.
        """
        now = datetime.now(UTC)
        source_type: SourceType = (
            extracted.source_type
            if extracted.source_type in ("text", "markdown", "html", "pdf")
            else "text"
        )
        document = KnowledgeDocument(
            id=uuid4().hex,
            tenant_id=tenant_id,
            source_id=source_id,
            title=title,
            source_type=source_type,
            raw_content=extracted.text,
            file_name=file_name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            source_url=source_url,
            table_rows=extracted.table_rows or None,
            storage_key=storage_key,
            content_sha256=content_sha256,
            created_at=now,
            updated_at=now,
        )
        await self._documents.store_document(document)
        try:
            if extracted.table_rows:
                await self.ingest_table_rows(
                    document=document, rows=extracted.table_rows
                )
            else:
                await self.ingest_document(
                    tenant_id=tenant_id, document_id=document.id
                )
        except Exception as exc:
            # The document is already persisted with status=failed and the real
            # cause by ingest_document/ingest_table_rows. Log it here so the
            # failure is never silent, then return the failed document so the
            # upload/website flow reports it honestly instead of raising a 500.
            logger.error(
                "INGESTION_ERROR document_id=%s tenant_id=%s title=%r cause=%r",
                document.id,
                tenant_id,
                title,
                exc,
            )
        return await self._documents.get_document(
            tenant_id=tenant_id, document_id=document.id
        )

    async def ingest_table_rows(
        self, *, document: KnowledgeDocument, rows: list[str]
    ) -> IngestionResult:
        """Index one chunk per table row for row-granular recall.

        Tabular facts (prices, sizes) retrieve far better as individual
        row chunks than as one diluted table blob. Chunk identity stays
        ``{document_id}:{index}`` so re-ingestion replaces stale rows
        deterministically, exactly like the generic path.
        """
        document.status = DOCUMENT_STATUS_PROCESSING
        document.error = None
        await self._documents.save_document(document)
        try:
            blocks: list[str] = []
            for row in rows:
                normalized = normalize_text(row, source_type="text")
                if not normalized:
                    continue
                if len(normalized) > self._chunking.chunk_size:
                    blocks.extend(
                        chunk_text(normalized, config=self._chunking)
                    )
                else:
                    blocks.append(normalized)
            if not blocks:
                raise PlatformError(
                    code="knowledge_document_empty",
                    message="Document produced no indexable text.",
                    status_code=422,
                )
            # Embed before deleting stale rows (see ingest_document): a provider
            # failure must never leave the document with zero chunks.
            embeddings = await self._embed_chunks(blocks)
            await self._repository.delete_document(
                tenant_id=document.tenant_id, document_id=document.id
            )
            for index, (content, embedding) in enumerate(
                zip(blocks, embeddings, strict=True)
            ):
                await self._repository.save_chunk(
                    StoredChunk(
                        document_id=document.id,
                        chunk_id=f"{document.id}:{index}",
                        tenant_id=document.tenant_id,
                        source_id=document.source_id,
                        index=index,
                        content=content,
                        vector=embedding.vector,
                        embedding_model=str(embedding.usage.get("model", "")),
                    )
                )
        except Exception as exc:
            document.status = DOCUMENT_STATUS_FAILED
            document.error = _ingestion_error_detail(exc)
            logger.warning(
                "INGESTION_FAILED document_id=%s tenant_id=%s cause=%r",
                document.id,
                document.tenant_id,
                exc,
            )
            await self._documents.save_document(document)
            raise
        document.status = DOCUMENT_STATUS_READY
        document.error = None
        document.chunks = len(blocks)
        await self._documents.save_document(document)
        return IngestionResult(
            document_id=document.id,
            tenant_id=document.tenant_id,
            chunks=len(blocks),
        )


class KnowledgeSearchService:
    """Application boundary for tenant- and agent-scoped knowledge search."""

    def __init__(self, retriever: KnowledgeRetriever) -> None:
        self._retriever = retriever

    async def search(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        query: str,
        top_k: int = 3,
        source_ids: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        return await self._retriever.retrieve(
            tenant_id=tenant_id,
            agent_id=agent_id,
            query=query,
            top_k=top_k,
            source_ids=source_ids,
        )


class UploadFileResult(BaseModel):
    """Per-file outcome of a knowledge upload request."""

    file_name: str
    source_id: str | None = None
    document_id: str | None = None
    status: str = DOCUMENT_STATUS_FAILED
    chunks: int = 0
    error: str | None = None


class UploadedFile(BaseModel):
    """Validated upload bytes decoupled from the HTTP layer."""

    filename: str
    content_type: str | None = None
    size_bytes: int = 0
    content: bytes = b""


def _upload_result(file_name: str, document: KnowledgeDocument) -> UploadFileResult:
    return UploadFileResult(
        file_name=file_name,
        source_id=document.source_id,
        document_id=document.id,
        status=document.status,
        chunks=document.chunks,
        error=document.error,
    )


class KnowledgeUploadService:
    """Tenant-scoped file-upload and website ingestion orchestration."""

    def __init__(
        self,
        *,
        sources: KnowledgeSourceService,
        documents: KnowledgeDocumentService,
        ingestion: KnowledgeIngestionService,
        storage: FileStorage,
        max_file_bytes: int = 50 * 1024 * 1024,
        max_files_per_request: int = 10,
    ) -> None:
        self._sources = sources
        self._documents = documents
        self._ingestion = ingestion
        self._storage = storage
        self._max_file_bytes = max_file_bytes
        self._max_files = max_files_per_request

    @property
    def max_file_bytes(self) -> int:
        """Configured per-file byte ceiling, exposed for bounded HTTP reads."""
        return self._max_file_bytes

    async def upload_files(
        self,
        *,
        tenant_id: str,
        files: list[UploadedFile],
    ) -> list[UploadFileResult]:
        """Validate, store, extract, and ingest each uploaded file."""
        if not files:
            raise PlatformError(
                code="knowledge_upload_empty",
                message="No files were uploaded.",
                status_code=422,
            )
        if len(files) > self._max_files:
            raise PlatformError(
                code="knowledge_upload_too_many",
                message=f"At most {self._max_files} files per request.",
                status_code=422,
            )
        return [
            await self._upload_one(tenant_id=tenant_id, upload=file)
            for file in files
        ]

    async def _upload_one(
        self, *, tenant_id: str, upload: UploadedFile
    ) -> UploadFileResult:
        file_name = (upload.filename or "").strip() or "upload"
        if not is_supported(file_name, upload.content_type):
            return UploadFileResult(
                file_name=file_name,
                error=f"Unsupported file type for '{file_name}'.",
            )
        if upload.size_bytes > self._max_file_bytes:
            limit_mb = round(self._max_file_bytes / (1024 * 1024))
            return UploadFileResult(
                file_name=file_name,
                error=f"'{file_name}' exceeds the {limit_mb} MB upload limit.",
            )
        content_sha256 = hashlib.sha256(upload.content).hexdigest()
        reused = await self._reuse_identical_upload(
            tenant_id=tenant_id, file_name=file_name, content_sha256=content_sha256
        )
        if reused is not None:
            return reused
        try:
            extracted = extract_text(
                upload.content,
                filename=file_name,
                mime_type=upload.content_type,
            )
        except ExtractionError as exc:
            source = await self._sources.create_source(
                tenant_id=tenant_id,
                name=file_name,
                description=f"Uploaded file {file_name}",
                source_type="text",
            )
            document = await self._failed_document(
                tenant_id=tenant_id,
                source_id=source.id,
                title=file_name,
                file_name=file_name,
                mime_type=upload.content_type,
                size_bytes=upload.size_bytes,
                content_sha256=content_sha256,
                error=str(exc),
            )
            return UploadFileResult(
                file_name=file_name,
                source_id=source.id,
                document_id=document.id,
                status=document.status,
                error=document.error,
            )
        storage_key = await self._storage.save(
            tenant_id=tenant_id, filename=file_name, content=upload.content
        )
        source: KnowledgeSource | None = None
        try:
            source = await self._sources.create_source(
                tenant_id=tenant_id,
                name=file_name,
                description=f"Uploaded file {file_name}",
                source_type=extracted.source_type,  # type: ignore[arg-type]
            )
            document = await self._ingestion.ingest_extracted_text(
                tenant_id=tenant_id,
                source_id=source.id,
                title=extracted.title,
                extracted=extracted,
                file_name=file_name,
                mime_type=upload.content_type,
                size_bytes=upload.size_bytes,
                storage_key=storage_key,
                content_sha256=content_sha256,
            )
        except Exception:
            # Ingestion failures are persisted as failed documents and never
            # reach here; this is an infrastructure fault (e.g. Mongo down), so
            # roll back what this request created instead of leaving orphans.
            if source is not None:
                try:
                    await self._sources.delete_source(
                        tenant_id=tenant_id, source_id=source.id
                    )
                except Exception as cleanup_exc:
                    logger.warning("UPLOAD_ROLLBACK_FAILED cause=%r", cleanup_exc)
            await _delete_stored_file(self._storage, storage_key)
            raise
        return _upload_result(file_name, document)

    async def _reuse_identical_upload(
        self, *, tenant_id: str, file_name: str, content_sha256: str
    ) -> UploadFileResult | None:
        """Make retries of the same bytes idempotent within one tenant.

        A ready or in-flight copy is returned as-is; a copy whose ingestion
        failed after extraction is re-ingested in place; a copy that failed
        extraction is replaced. Concurrent identical uploads can still race.
        """
        matches = await self._documents.list_by_content_hash(
            tenant_id=tenant_id, content_sha256=content_sha256
        )
        for status in (DOCUMENT_STATUS_READY, DOCUMENT_STATUS_PROCESSING):
            for document in matches:
                if document.status == status and (
                    status == DOCUMENT_STATUS_READY or _recently_updated(document)
                ):
                    return _upload_result(file_name, document)
        for document in matches:
            if document.storage_key and document.raw_content:
                try:
                    await self._ingestion.ingest_document(
                        tenant_id=tenant_id, document_id=document.id
                    )
                except Exception as exc:
                    logger.warning(
                        "UPLOAD_REINGEST_FAILED document_id=%s cause=%r",
                        document.id,
                        exc,
                    )
                refreshed = await self._documents.get_document(
                    tenant_id=tenant_id, document_id=document.id
                )
                return _upload_result(file_name, refreshed)
        for document in matches:
            await self._sources.delete_source(
                tenant_id=tenant_id, source_id=document.source_id
            )
        return None

    async def _failed_document(
        self,
        *,
        tenant_id: str,
        source_id: str,
        title: str,
        file_name: str | None = None,
        mime_type: str | None = None,
        size_bytes: int | None = None,
        source_url: str | None = None,
        content_sha256: str | None = None,
        error: str,
    ) -> KnowledgeDocument:
        """Persist an honestly-failed document so the UI can show the error."""
        now = datetime.now(UTC)
        document = KnowledgeDocument(
            id=uuid4().hex,
            tenant_id=tenant_id,
            source_id=source_id,
            title=title,
            source_type="text",
            raw_content="",
            status=DOCUMENT_STATUS_FAILED,
            error=error,
            file_name=file_name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            source_url=source_url,
            content_sha256=content_sha256,
            created_at=now,
            updated_at=now,
        )
        await self._documents.store_document(document)
        return document

    async def ingest_website(
        self,
        *,
        tenant_id: str,
        url: str,
        name: str | None,
        fetcher: HttpxWebsiteFetcher | None = None,
    ) -> KnowledgeDocument:
        """Fetch one website page and ingest it as a document."""
        try:
            page = await (fetcher or HttpxWebsiteFetcher()).fetch_page(url)
        except FetchError as exc:
            raise PlatformError(
                code="knowledge_website_fetch_failed",
                message=str(exc),
                status_code=422,
            ) from exc
        source = await self._sources.create_source(
            tenant_id=tenant_id,
            name=name or page.title,
            description=f"Website page {page.url}",
            source_type="text",
        )
        extracted = ExtractedText(
            text=page.text, title=page.title, source_type="text"
        )
        return await self._ingestion.ingest_extracted_text(
            tenant_id=tenant_id,
            source_id=source.id,
            title=page.title,
            extracted=extracted,
            source_url=page.url,
        )
