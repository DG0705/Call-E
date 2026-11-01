"""Knowledge domain persistence models."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


KNOWLEDGE_SOURCES_COLLECTION = "knowledge_sources"
KNOWLEDGE_DOCUMENTS_COLLECTION = "knowledge_documents"
KNOWLEDGE_CHUNKS_COLLECTION = "knowledge_chunks"

SourceType = Literal["text", "markdown", "html", "pdf"]

DOCUMENT_STATUS_UPLOADED = "uploaded"
DOCUMENT_STATUS_PROCESSING = "processing"
DOCUMENT_STATUS_READY = "ready"
DOCUMENT_STATUS_FAILED = "failed"


class KnowledgeSource(BaseModel):
    """A tenant-scoped grouping of knowledge documents."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(alias="_id")
    tenant_id: str
    name: str
    description: str = ""
    source_type: SourceType = "text"
    status: str = "active"
    created_at: datetime
    updated_at: datetime


class KnowledgeDocument(BaseModel):
    """One tenant-scoped document belonging to a knowledge source."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(alias="_id")
    tenant_id: str
    source_id: str
    title: str
    source_type: SourceType = "text"
    raw_content: str
    status: str = "uploaded"
    error: str | None = None
    chunks: int = 0
    file_name: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    source_url: str | None = None
    # Tabular sources (XLSX/CSV) persist their row blocks so re-ingestion
    # reproduces the same row-granular chunking instead of collapsing the
    # whole sheet into one diluted chunk via the generic text chunker.
    table_rows: list[str] | None = None
    # Internal upload bookkeeping, never exposed by the API: the server-local
    # key of the stored raw bytes (removed with the document) and the content
    # hash that makes re-uploading identical bytes idempotent per tenant.
    storage_key: str | None = None
    content_sha256: str | None = None
    created_at: datetime
    updated_at: datetime


DOCUMENT_INTERNAL_FIELDS = {"raw_content", "table_rows", "storage_key", "content_sha256"}


class KnowledgeChunk(BaseModel):
    """A normalized, indexable slice of a knowledge document."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(alias="_id")
    tenant_id: str
    document_id: str
    source_id: str
    index: int
    content: str
    created_at: datetime
