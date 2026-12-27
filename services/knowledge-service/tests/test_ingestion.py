"""Tests for upload/website ingestion, status, embeddings, and retrieval."""

import asyncio
import io
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

from knowledge_service.app import create_knowledge_app
from knowledge_service.database import create_in_memory_database
from knowledge_service.embeddings import (
    EmbeddingError,
    MockEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
    create_embedding_provider,
)
from knowledge_service.models import DOCUMENT_STATUS_READY
from knowledge_service.retrieval import (
    HttpAgentKnowledgeResolver,
    MappingAgentKnowledgeResolver,
)
from knowledge_service.services import UploadedFile
from knowledge_service.website import FetchError, HttpxWebsiteFetcher, validate_website_url
from call_e_shared.testing import auth_header, make_test_key


def run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


def build_client(**kwargs: object) -> tuple[TestClient, str]:
    """Build a test client with authentication.

    Returns (client, tenant_id) where tenant_id is the authenticated tenant.
    """
    tenant_id = kwargs.pop("tenant_id", "tenant-1")
    store, plaintext = make_test_key(tenant_id)
    client = TestClient(
        create_knowledge_app(database=create_in_memory_database(**kwargs), auth_store=store)
    )
    return client, tenant_id, plaintext


def test_upload_ingests_pdf_and_reports_status() -> None:
    from knowledge_service.test_support import make_pdf_bytes

    client, tenant_id, key = build_client()
    pdf = make_pdf_bytes(["DEW 28 price 7300"])

    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": tenant_id},
        files={"files": ("catalog.pdf", pdf, "application/pdf")},
        headers=auth_header(key),
    )

    assert response.status_code == 200
    files = response.json()["files"]
    assert len(files) == 1
    assert files[0]["file_name"] == "catalog.pdf"
    assert files[0]["status"] == DOCUMENT_STATUS_READY
    assert files[0]["chunks"] == 1
    assert files[0]["error"] is None
    assert files[0]["source_id"]
    assert files[0]["document_id"]

    document = client.get(
        f"/api/v1/knowledge/documents/{files[0]['document_id']}",
        params={"tenant_id": tenant_id},
        headers=auth_header(key),
    )
    assert document.status_code == 200
    assert document.json()["status"] == DOCUMENT_STATUS_READY
    assert document.json()["file_name"] == "catalog.pdf"
    assert "raw_content" not in document.json()


def test_upload_rejects_unsupported_type_without_records() -> None:
    client, tenant_id, key = build_client()

    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": tenant_id},
        files={"files": ("archive.zip", b"\x00\x01", "application/zip")},
        headers=auth_header(key),
    )

    assert response.status_code == 200
    file_result = response.json()["files"][0]
    assert file_result["status"] == "failed"
    assert "Unsupported file type" in file_result["error"]
    assert file_result["document_id"] is None


def test_upload_enforces_size_limit() -> None:
    from knowledge_service.database import KnowledgeDatabase
    from knowledge_service.files import LocalFileStorage
    from call_e_shared.testing import make_test_key

    database = create_in_memory_database()
    database.upload_service._max_file_bytes = 10
    store, key = make_test_key("tenant-1")
    client = TestClient(create_knowledge_app(database=database, auth_store=store))

    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={"files": ("big.txt", b"x" * 11, "text/plain")},
        headers=auth_header(key),
    )

    assert response.status_code == 200
    assert "exceeds" in response.json()["files"][0]["error"]


# --- 50 MiB upload limit: configuration, gate, and bounded reads ---


class _ChunkedUpload:
    """Fake ``UploadFile`` streaming a buffer in small fixed-size slices.

    Mimics Starlette's chunked read so ``_read_bounded`` can be exercised
    without a large in-memory payload or a real socket.
    """

    def __init__(self, data: bytes, slice_size: int) -> None:
        self._stream = io.BytesIO(data)
        self._slice = slice_size
        self.consumed = 0

    async def read(self, size: int = -1) -> bytes:
        cap = self._slice if size < 0 else min(size, self._slice)
        chunk = self._stream.read(cap)
        self.consumed += len(chunk)
        return chunk


def test_default_upload_limit_is_50_mib() -> None:
    from knowledge_service.database import DEFAULT_MAX_FILE_BYTES

    # 50 MiB = 50 * 1024 * 1024 = 52,428,800 bytes (binary MiB, shown as "50 MB").
    assert DEFAULT_MAX_FILE_BYTES == 50 * 1024 * 1024 == 52_428_800
    database = create_in_memory_database()
    assert database.upload_service.max_file_bytes == DEFAULT_MAX_FILE_BYTES


def test_upload_limit_configurable_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_MAX_FILE_BYTES", "1234")

    assert create_in_memory_database().upload_service.max_file_bytes == 1234


def test_upload_limit_invalid_env_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from knowledge_service.database import DEFAULT_MAX_FILE_BYTES

    monkeypatch.setenv("KNOWLEDGE_MAX_FILE_BYTES", "not-a-number")

    assert (
        create_in_memory_database().upload_service.max_file_bytes
        == DEFAULT_MAX_FILE_BYTES
    )


def test_size_gate_accepts_at_limit_and_rejects_one_byte_over() -> None:
    """The gate keys on the received byte count, so a file exactly at the limit
    is accepted and one byte over is rejected. ``size_bytes`` is the streamed
    count the route derives from the body (never ``Content-Length``); content is
    kept small here so the test stays cheap while exercising the threshold.
    """
    service = create_in_memory_database(max_file_bytes=64).upload_service

    accepted = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="note.txt",
                    content_type="text/plain",
                    size_bytes=64,
                    content=b"policy text",
                )
            ],
        )
    )[0]  # type: ignore[index]
    assert accepted.status == DOCUMENT_STATUS_READY  # type: ignore[attr-defined]

    rejected = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="note.txt",
                    content_type="text/plain",
                    size_bytes=65,
                    content=b"policy text",
                )
            ],
        )
    )[0]  # type: ignore[index]
    assert rejected.status == "failed"  # type: ignore[attr-defined]
    assert "exceeds the" in (rejected.error or "")  # type: ignore[attr-defined]


def test_default_limit_accepts_between_10mb_and_50mib_and_rejects_over() -> None:
    """Under the 50 MiB default: a >10 MB (decimal) file and a file exactly at
    50 MiB pass the gate, while one byte over is rejected with the MiB-aware
    message. Declared ``size_bytes`` avoids committing a huge fixture.
    """
    from knowledge_service.database import DEFAULT_MAX_FILE_BYTES

    service = create_in_memory_database().upload_service

    mid = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="mid.txt",
                    content_type="text/plain",
                    size_bytes=11_000_000,
                    content=b"catalog text",
                )
            ],
        )
    )[0]  # type: ignore[index]
    assert mid.status == DOCUMENT_STATUS_READY  # type: ignore[attr-defined]

    edge = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="edge.txt",
                    content_type="text/plain",
                    size_bytes=DEFAULT_MAX_FILE_BYTES,
                    content=b"edge text",
                )
            ],
        )
    )[0]  # type: ignore[index]
    assert edge.status == DOCUMENT_STATUS_READY  # type: ignore[attr-defined]

    over = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="over.txt",
                    content_type="text/plain",
                    size_bytes=DEFAULT_MAX_FILE_BYTES + 1,
                    content=b"over text",
                )
            ],
        )
    )[0]  # type: ignore[index]
    assert over.status == "failed"  # type: ignore[attr-defined]
    assert "exceeds the 50 MB upload limit" in (over.error or "")  # type: ignore[attr-defined]


def test_read_bounded_stops_early_and_counts_streamed_bytes() -> None:
    """An oversized stream is counted from the bytes actually read, and reading
    stops once the limit is passed, so the full body is never buffered. The
    count never comes from a header, so a missing/inaccurate ``Content-Length``
    cannot bypass the limit.
    """
    from knowledge_service.routes.knowledge import _read_bounded

    upload = _ChunkedUpload(b"x" * 1000, slice_size=4)
    content, total = run(_read_bounded(upload, limit=10))  # type: ignore[arg-type]

    assert total > 10
    assert content == b""  # oversized: payload dropped, not held in memory
    assert upload.consumed == total  # type: ignore[arg-type]
    assert upload.consumed <= 10 + 4  # stopped early; never read all 1000 bytes


def test_read_bounded_reads_small_file_fully() -> None:
    from knowledge_service.routes.knowledge import _read_bounded

    upload = _ChunkedUpload(b"hello", slice_size=2)
    content, total = run(_read_bounded(upload, limit=10))  # type: ignore[arg-type]

    assert total == 5
    assert content == b"hello"
    assert upload.consumed == 5  # type: ignore[arg-type]


def test_failed_upload_leaves_no_stored_file(tmp_path: object) -> None:
    """Rejected (oversize/unsupported) and failed (malformed) uploads must not
    leave a partial file on disk. Only a successful extraction is persisted, so
    a validation or extraction failure writes nothing and orphans no bytes.
    """
    from knowledge_service.database import (
        InMemoryKnowledgeCollections,
        KnowledgeDatabase,
    )
    from knowledge_service.files import LocalFileStorage
    from pathlib import Path

    storage = LocalFileStorage(str(tmp_path))
    database = KnowledgeDatabase(
        collections=InMemoryKnowledgeCollections(),
        file_storage=storage,
        max_file_bytes=64,
    )
    service = database.upload_service

    oversize = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="big.txt",
                    content_type="text/plain",
                    size_bytes=99,
                    content=b"x" * 99,
                )
            ],
        )
    )[0]  # type: ignore[index]
    unsupported = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="archive.zip",
                    content_type="application/zip",
                    size_bytes=4,
                    content=b"\x00\x01\x02\x03",
                )
            ],
        )
    )[0]  # type: ignore[index]
    malformed = run(
        service.upload_files(
            tenant_id="tenant-1",
            files=[
                UploadedFile(
                    filename="bad.pdf",
                    content_type="application/pdf",
                    size_bytes=17,
                    content=b"%PDF-1.4 not real",
                )
            ],
        )
    )[0]  # type: ignore[index]

    assert oversize.document_id is None  # type: ignore[attr-defined]
    assert unsupported.document_id is None  # type: ignore[attr-defined]
    assert malformed.status == "failed"  # type: ignore[attr-defined]
    assert malformed.document_id is not None  # type: ignore[attr-defined]
    written = [path for path in Path(str(tmp_path)).rglob("*") if path.is_file()]
    assert written == []


def _client_with_storage(tmp_path: object, tenant_id: str = "tenant-1", **kwargs: object) -> tuple[TestClient, str]:
    from knowledge_service.database import InMemoryKnowledgeCollections, KnowledgeDatabase
    from knowledge_service.files import LocalFileStorage

    database = KnowledgeDatabase(
        collections=InMemoryKnowledgeCollections(),
        file_storage=LocalFileStorage(str(tmp_path)),
        **kwargs,  # type: ignore[arg-type]
    )
    store, key = make_test_key(tenant_id)
    return TestClient(create_knowledge_app(database=database, auth_store=store)), key


def _stored_files(tmp_path: object) -> list[object]:
    from pathlib import Path

    return [path for path in Path(str(tmp_path)).rglob("*") if path.is_file()]


def _upload(client: TestClient, key: str, name: str, content: bytes, tenant: str = "tenant-1") -> dict:
    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": tenant},
        files={"files": (name, content, "text/plain")},
        headers=auth_header(key),
    )
    assert response.status_code == 200
    return response.json()["files"][0]


def _counts(client: TestClient, key: str, tenant: str = "tenant-1") -> tuple[int, int]:
    sources = client.get("/api/v1/knowledge/sources", params={"tenant_id": tenant}, headers=auth_header(key)).json()
    documents = client.get("/api/v1/knowledge/documents", params={"tenant_id": tenant}, headers=auth_header(key)).json()
    return len(sources), len(documents)


def test_retrying_identical_upload_returns_same_document(tmp_path: object) -> None:
    """A retried upload (e.g. after a proxy timeout) must not duplicate records."""
    client, key = _client_with_storage(tmp_path)

    first = _upload(client, key, "faq.txt", b"Dew planter size 28 costs 7300.")
    retry = _upload(client, key, "faq.txt", b"Dew planter size 28 costs 7300.")

    assert first["status"] == DOCUMENT_STATUS_READY
    assert retry["document_id"] == first["document_id"]
    assert retry["source_id"] == first["source_id"]
    assert retry["status"] == DOCUMENT_STATUS_READY
    assert retry["chunks"] == first["chunks"]
    assert _counts(client, key) == (1, 1)
    assert len(_stored_files(tmp_path)) == 1


def test_different_bytes_and_other_tenants_are_not_deduplicated(tmp_path: object) -> None:
    client1, key1 = _client_with_storage(tmp_path, tenant_id="tenant-1")
    client2, key2 = _client_with_storage(tmp_path, tenant_id="tenant-2")

    first = _upload(client1, key1, "faq.txt", b"Version one of the price list.")
    changed = _upload(client1, key1, "faq.txt", b"Version two of the price list.")
    other_tenant = _upload(client2, key2, "faq.txt", b"Version one of the price list.", "tenant-2")

    assert changed["document_id"] != first["document_id"]
    assert other_tenant["document_id"] != first["document_id"]
    assert _counts(client1, key1) == (2, 2)
    assert _counts(client2, key2, "tenant-2") == (1, 1)


def test_retry_after_failed_embedding_reingests_in_place(tmp_path: object) -> None:
    """A retry after a provider outage recovers the same document, not a copy."""

    class FlakyEmbedder(MockEmbeddingProvider):
        def __init__(self) -> None:
            super().__init__()
            self.fail = True

        async def embed_texts(self, texts: list[str]) -> list[object]:  # type: ignore[override]
            if self.fail:
                raise EmbeddingError("Embedding request failed.")
            return await super().embed_texts(texts)

    embedder = FlakyEmbedder()
    client, key = _client_with_storage(tmp_path, embedder=embedder)

    failed = _upload(client, key, "faq.txt", b"Kaari ships within five days.")
    assert failed["status"] == "failed"

    embedder.fail = False
    recovered = _upload(client, key, "faq.txt", b"Kaari ships within five days.")

    assert recovered["document_id"] == failed["document_id"]
    assert recovered["status"] == DOCUMENT_STATUS_READY
    assert recovered["chunks"] >= 1
    assert _counts(client, key) == (1, 1)


def test_retry_after_extraction_failure_replaces_failed_record(tmp_path: object) -> None:
    client, key = _client_with_storage(tmp_path)

    first = _upload(client, key, "bad.pdf", b"%PDF-1.4 not real")
    retry = _upload(client, key, "bad.pdf", b"%PDF-1.4 not real")

    assert first["status"] == retry["status"] == "failed"
    assert retry["error"]
    assert _counts(client, key) == (1, 1)


def test_document_delete_removes_stored_file(tmp_path: object) -> None:
    client, key = _client_with_storage(tmp_path)
    uploaded = _upload(client, key, "faq.txt", b"Stored bytes for deletion.")
    assert len(_stored_files(tmp_path)) == 1

    response = client.delete(
        f"/api/v1/knowledge/documents/{uploaded['document_id']}",
        headers=auth_header(key),
    )

    assert response.status_code == 204
    assert _stored_files(tmp_path) == []


def test_source_delete_removes_stored_files(tmp_path: object) -> None:
    client, key = _client_with_storage(tmp_path)
    uploaded = _upload(client, key, "faq.txt", b"Source-owned stored bytes.")
    assert len(_stored_files(tmp_path)) == 1

    response = client.delete(
        f"/api/v1/knowledge/sources/{uploaded['source_id']}",
        headers=auth_header(key),
    )

    assert response.status_code == 204
    assert _stored_files(tmp_path) == []
    assert _counts(client, key) == (0, 0)


def test_cross_tenant_delete_keeps_stored_file(tmp_path: object) -> None:
    client1, key1 = _client_with_storage(tmp_path, tenant_id="tenant-1")
    client2, key2 = _client_with_storage(tmp_path, tenant_id="tenant-2")
    uploaded = _upload(client1, key1, "faq.txt", b"Tenant one private bytes.")

    response = client2.delete(
        f"/api/v1/knowledge/documents/{uploaded['document_id']}",
        headers=auth_header(key2),
    )

    assert response.status_code == 404
    assert len(_stored_files(tmp_path)) == 1


def test_upload_infrastructure_fault_rolls_back_records_and_file(tmp_path: object) -> None:
    client, key = _client_with_storage(tmp_path)
    database = client.app.state.database  # type: ignore[attr-defined]

    async def broken_ingest(**kwargs: object) -> object:
        raise RuntimeError("database unavailable")

    database.upload_service._ingestion.ingest_extracted_text = broken_ingest
    with pytest.raises(RuntimeError):
        run(
            database.upload_service.upload_files(
                tenant_id="tenant-1",
                files=[
                    UploadedFile(
                        filename="faq.txt",
                        content_type="text/plain",
                        size_bytes=5,
                        content=b"hello",
                    )
                ],
            )
        )

    assert _stored_files(tmp_path) == []
    assert _counts(client, key) == (0, 0)


def test_internal_upload_fields_excluded_from_document_responses(tmp_path: object) -> None:
    client, key = _client_with_storage(tmp_path)
    uploaded = _upload(client, key, "faq.txt", b"Internal bookkeeping must not leak.")

    single = client.get(
        f"/api/v1/knowledge/documents/{uploaded['document_id']}",
        headers=auth_header(key),
    ).json()
    listed = client.get(
        "/api/v1/knowledge/documents", headers=auth_header(key)
    ).json()

    for body in (single, listed[0]):
        assert "storage_key" not in body
        assert "content_sha256" not in body
        assert "table_rows" not in body


def test_upload_malformed_spreadsheet_is_controlled_failure() -> None:
    client, _, key = build_client()

    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={
            "files": (
                "bad.xlsx",
                b"not a workbook",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=auth_header(key),
    )

    assert response.status_code == 200
    result = response.json()["files"][0]
    assert result["status"] == "failed"
    assert result["error"]
    assert result["chunks"] == 0


def test_upload_rejects_empty_request() -> None:
    client, _, key = build_client()

    response = client.post(
        "/api/v1/knowledge/uploads", data={"tenant_id": "tenant-1"}, headers=auth_header(key)
    )

    assert response.status_code == 422


def test_spreadsheet_rows_retrieve_individually() -> None:
    from knowledge_service.test_support import make_xlsx_bytes

    resolver = MappingAgentKnowledgeResolver()
    client, _, key = build_client(agent_sources=resolver)
    uploaded = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={"files": ("prices.xlsx", make_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=auth_header(key),
    ).json()["files"][0]
    resolver.register_agent(agent_id="agent-1", source_ids=[uploaded["source_id"]])

    assert uploaded["status"] == DOCUMENT_STATUS_READY
    assert uploaded["chunks"] > 1

    results = client.post(
        "/api/v1/knowledge/search",
        json={
            "agent_id": "agent-1",
            "query": "What is the price of DEW 28?",
            "top_k": 3,
            "source_ids": [uploaded["source_id"]],
        },
        headers=auth_header(key),
    ).json()["results"]

    assert results
    assert "7300" in results[0]["content"]
    assert "DEW" in results[0]["content"] and "28" in results[0]["content"]


def test_reingestion_preserves_row_granular_chunks_for_spreadsheet() -> None:
    """Re-ingesting a tabular document must not collapse it into one blob.

    The generic ``ingest_document`` path is what the re-ingest endpoint and the
    UI "Retry" button call. Without row-awareness a spreadsheet that indexed as
    N row chunks would silently degrade to a single diluted chunk.
    """
    from knowledge_service.test_support import make_xlsx_bytes

    resolver = MappingAgentKnowledgeResolver()
    client, _, key = build_client(agent_sources=resolver)
    uploaded = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={"files": ("prices.xlsx", make_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=auth_header(key),
    ).json()["files"][0]
    resolver.register_agent(agent_id="agent-1", source_ids=[uploaded["source_id"]])

    assert uploaded["status"] == DOCUMENT_STATUS_READY
    assert uploaded["chunks"] > 1
    original_chunks = uploaded["chunks"]
    document = uploaded["document_id"]

    reingested = client.post(
        f"/api/v1/knowledge/documents/{document}/ingest",
        json={},
        headers=auth_header(key),
    ).json()

    assert reingested["chunks"] == original_chunks

    results = client.post(
        "/api/v1/knowledge/search",
        json={
            "agent_id": "agent-1",
            "query": "What is the price of DEW 28?",
            "top_k": 3,
            "source_ids": [uploaded["source_id"]],
        },
        headers=auth_header(key),
    ).json()["results"]
    assert results
    assert "7300" in results[0]["content"]


def test_upload_supports_multiple_files_with_per_file_results() -> None:
    client, _, key = build_client()

    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files=[
            ("files", ("a.txt", b"First policy note.", "text/plain")),
            ("files", ("b.txt", b"Second policy note.", "text/plain")),
        ],
        headers=auth_header(key),
    )

    assert response.status_code == 200
    files = response.json()["files"]
    assert [item["file_name"] for item in files] == ["a.txt", "b.txt"]
    assert all(item["status"] == DOCUMENT_STATUS_READY for item in files)


def test_table_rows_persisted_but_excluded_from_document_response() -> None:
    """Row blocks are stored for re-ingestion but never leak into the API.

    ``table_rows`` is internal state; the document response contract must stay
    unchanged so existing clients (and the frontend type) are unaffected.
    """
    from knowledge_service.test_support import make_xlsx_bytes

    client, _, key = build_client()
    uploaded = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={"files": ("prices.xlsx", make_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=auth_header(key),
    ).json()["files"][0]
    document_id = uploaded["document_id"]

    body = client.get(
        f"/api/v1/knowledge/documents/{document_id}",
        headers=auth_header(key),
    ).json()
    assert "table_rows" not in body

    database = client.app.state.database  # type: ignore[attr-defined]
    stored = run(
        database.document_service.get_document(
            tenant_id="tenant-1", document_id=document_id
        )
    )
    assert stored.table_rows


def test_failed_ingestion_preserves_failed_state() -> None:
    client, _, key = build_client()

    response = client.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={"files": ("empty.pdf", b"%PDF-1.4 not a real pdf", "application/pdf")},
        headers=auth_header(key),
    )

    assert response.status_code == 200
    file_result = response.json()["files"][0]
    assert file_result["status"] == "failed"
    assert file_result["error"]
    assert file_result["document_id"] is not None

    document = client.get(
        f"/api/v1/knowledge/documents/{file_result['document_id']}",
        headers=auth_header(key),
    )
    assert document.json()["status"] == "failed"
    assert document.json()["chunks"] == 0


def test_reingestion_replaces_stale_chunks() -> None:
    resolver = MappingAgentKnowledgeResolver()
    client, _, key = build_client(agent_sources=resolver)
    source = client.post(
        "/api/v1/knowledge/sources",
        json={"name": "policy"},
        headers=auth_header(key),
    ).json()["id"]
    resolver.register_agent(agent_id="agent-1", source_ids=[source])
    document = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": source,
            "title": "Policy",
            "raw_content": "Old refund wording that must disappear entirely.",
        },
        headers=auth_header(key),
    ).json()["id"]

    assert (
        client.post(
            f"/api/v1/knowledge/documents/{document}/ingest",
            json={},
            headers=auth_header(key),
        ).json()["chunks"]
        == 1
    )
    before = client.post(
        "/api/v1/knowledge/search",
        json={
            "agent_id": "agent-1",
            "query": "refund wording",
            "top_k": 5,
            "source_ids": [source],
        },
        headers=auth_header(key),
    ).json()["results"]
    assert any("Old refund wording" in result["content"] for result in before)

    database = client.app.state.database  # type: ignore[attr-defined]
    stored = run(
        database.document_service.get_document(
            tenant_id="tenant-1", document_id=document
        )
    )
    stored.raw_content = "Completely new shipping wording with no overlap."
    run(database.document_service.save_document(stored))
    assert (
        client.post(
            f"/api/v1/knowledge/documents/{document}/ingest",
            json={},
            headers=auth_header(key),
        ).json()["chunks"]
        == 1
    )

    after = client.post(
        "/api/v1/knowledge/search",
        json={
            "agent_id": "agent-1",
            "query": "refund wording",
            "top_k": 5,
            "source_ids": [source],
        },
        headers=auth_header(key),
    ).json()["results"]
    assert all("Old refund wording" not in result["content"] for result in after)


def _two_scoped_sources(client: TestClient, key: str) -> tuple[str, str]:
    ids = []
    for name, text in (
        ("one", "Alpha unique marker phrase for scoping."),
        ("two", "Beta unique marker phrase for scoping."),
    ):
        source_id = client.post(
            "/api/v1/knowledge/sources",
            json={"name": name},
            headers=auth_header(key),
        ).json()["id"]
        document = client.post(
            "/api/v1/knowledge/documents",
            json={
                "source_id": source_id,
                "title": "Doc",
                "raw_content": text,
            },
            headers=auth_header(key),
        ).json()["id"]
        client.post(
            f"/api/v1/knowledge/documents/{document}/ingest",
            json={},
            headers=auth_header(key),
        )
        ids.append(source_id)
    return ids[0], ids[1]


def _search(
    client: TestClient,
    key: str,
    agent_id: str,
    source_ids: list[str] | None,
) -> list[dict[str, object]]:
    body: dict[str, object] = {
        "agent_id": agent_id,
        "query": "unique marker phrase",
        "top_k": 5,
    }
    if source_ids is not None:
        body["source_ids"] = source_ids
    response = client.post("/api/v1/knowledge/search", json=body, headers=auth_header(key))
    assert response.status_code == 200
    return response.json()["results"]


def test_caller_source_ids_cannot_grant_an_unattached_agent_access() -> None:
    client, _, key = build_client()
    first, second = _two_scoped_sources(client, key)

    assert _search(client, key, "unmapped-agent", [first, second]) == []


def test_caller_source_ids_only_narrow_the_attached_sources() -> None:
    resolver = MappingAgentKnowledgeResolver()
    client, _, key = build_client(agent_sources=resolver)
    first, second = _two_scoped_sources(client, key)
    resolver.register_agent(agent_id="agent-1", source_ids=[first])

    default = _search(client, key, "agent-1", None)
    assert default and all("Alpha" in r["content"] for r in default)
    assert _search(client, key, "agent-1", [second]) == []
    widened = _search(client, key, "agent-1", [first, second])
    assert widened and all("Alpha" in r["content"] for r in widened)


def test_other_tenant_cannot_search_source_ids_it_does_not_own() -> None:
    resolver1 = MappingAgentKnowledgeResolver()
    client1, _, key1 = build_client(agent_sources=resolver1)
    first, second = _two_scoped_sources(client1, key1)
    # Even an attachment pointing at tenant-1's sources yields nothing for tenant-2.
    resolver2 = MappingAgentKnowledgeResolver()
    client2, _, key2 = build_client(agent_sources=resolver2)
    resolver2.register_agent(agent_id="intruder", source_ids=[first, second])

    assert _search(client2, key2, "intruder", None) == []
    assert _search(client2, key2, "intruder", [first, second]) == []


def _agent_service_client(handler: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def test_http_resolver_returns_the_agents_attached_sources() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"id": "a/b", "tenant_id": "tenant-1", "knowledge_sources": ["s1", "s2"]},
        )

    resolver = HttpAgentKnowledgeResolver(
        base_url="http://agent-service:8000/", client=_agent_service_client(handler)
    )
    sources = run(resolver.resolve_agent_sources(tenant_id="tenant-1", agent_id="a/b"))

    assert sources == ["s1", "s2"]
    assert seen[0].url.raw_path == b"/api/v1/agents/a%2Fb?tenant_id=tenant-1"
    run(resolver.close())


def test_http_resolver_unknown_agent_has_no_sources() -> None:
    resolver = HttpAgentKnowledgeResolver(
        base_url="http://agent-service:8000",
        client=_agent_service_client(lambda request: httpx.Response(404, json={})),
    )

    assert run(resolver.resolve_agent_sources(tenant_id="tenant-1", agent_id="x")) == []


def test_http_resolver_ignores_a_record_from_another_tenant() -> None:
    resolver = HttpAgentKnowledgeResolver(
        base_url="http://agent-service:8000",
        client=_agent_service_client(
            lambda request: httpx.Response(
                200, json={"tenant_id": "tenant-2", "knowledge_sources": ["s1"]}
            )
        ),
    )

    assert run(resolver.resolve_agent_sources(tenant_id="tenant-1", agent_id="x")) == []


def test_http_resolver_sends_service_token_header() -> None:
    """agent-service enforces auth, so this hop must carry X-Service-Token.

    Regression for the security closure sprint: without the token the resolver
    is rejected 401, which surfaces as AgentSourcesUnavailableError and breaks
    RAG grounding.
    """
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("X-Service-Token"))
        return httpx.Response(
            200, json={"tenant_id": "tenant-1", "knowledge_sources": ["s1"]}
        )

    resolver = HttpAgentKnowledgeResolver(
        base_url="http://agent-service:8000",
        client=_agent_service_client(handler),
        service_token="internal-secret-token",
    )
    assert run(resolver.resolve_agent_sources(tenant_id="tenant-1", agent_id="x")) == ["s1"]
    assert seen == ["internal-secret-token"]
    run(resolver.close())


def test_http_resolver_omits_header_when_no_token_configured() -> None:
    """An unconfigured deployment sends no empty token; the edge rejects it."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("X-Service-Token"))
        return httpx.Response(200, json={"tenant_id": "tenant-1", "knowledge_sources": []})

    resolver = HttpAgentKnowledgeResolver(
        base_url="http://agent-service:8000",
        client=_agent_service_client(handler),
        service_token=None,
    )
    # Force the env-derived token to be empty for this assertion.
    resolver._service_token = None
    run(resolver.resolve_agent_sources(tenant_id="tenant-1", agent_id="x"))
    assert seen == [None]
    run(resolver.close())


@pytest.mark.parametrize("failure", ["connect", "timeout", "server_error"])
def test_search_fails_closed_when_agent_service_is_unavailable(failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "connect":
            raise httpx.ConnectError("refused", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(500, text="boom")

    resolver = HttpAgentKnowledgeResolver(
        base_url="http://agent-service:8000", client=_agent_service_client(handler)
    )
    client, _, key = build_client(agent_sources=resolver)
    first, _ = _two_scoped_sources(client, key)

    response = client.post(
        "/api/v1/knowledge/search",
        json={
            "agent_id": "agent-1",
            "query": "unique marker phrase",
            "source_ids": [first],
        },
        headers=auth_header(key),
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "knowledge_agent_sources_unavailable"
    assert "Alpha" not in response.text


def test_search_without_sources_returns_nothing() -> None:
    client, _, key = build_client()

    results = client.post(
        "/api/v1/knowledge/search",
        json={
            "agent_id": "unmapped-agent",
            "query": "anything",
            "top_k": 3,
        },
        headers=auth_header(key),
    ).json()["results"]

    assert results == []


def test_uploads_are_tenant_isolated() -> None:
    client1, _, key1 = build_client(tenant_id="tenant-1")
    client1.post(
        "/api/v1/knowledge/uploads",
        data={"tenant_id": "tenant-1"},
        files={"files": ("a.txt", b"Tenant one secret note.", "text/plain")},
        headers=auth_header(key1),
    )

    client2, _, key2 = build_client(tenant_id="tenant-2")
    other = client2.get(
        "/api/v1/knowledge/documents", headers=auth_header(key2)
    ).json()
    assert other == []

    missing = client2.get(
        "/api/v1/knowledge/documents/some-id", headers=auth_header(key2)
    )
    assert missing.status_code == 404


# --- Website ingestion ---


class FakeDNS:
    """Control socket.getaddrinfo results for SSRF tests."""

    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self._mapping = mapping
        self._original = socket.getaddrinfo

    def __enter__(self) -> "FakeDNS":
        original = self._original
        mapping = self._mapping

        def fake(host: str, *args: object, **kwargs: object) -> list[object]:
            if host not in mapping:
                raise socket.gaierror("no such host")
            return [(2, 1, 6, "", (address, 0)) for address in mapping[host]]  # type: ignore[misc]

        socket.getaddrinfo = fake  # type: ignore[assignment]
        return self

    def __exit__(self, *args: object) -> None:
        socket.getaddrinfo = self._original  # type: ignore[assignment]


def test_website_url_validation_rejects_dangerous_targets() -> None:
    with FakeDNS({}):
        with pytest.raises(Exception):
            validate_website_url("ftp://example.com/file")
        with pytest.raises(Exception):
            validate_website_url("http://localhost:8000/x")
        with pytest.raises(Exception):
            validate_website_url("http://127.0.0.1/x")
        with pytest.raises(Exception):
            validate_website_url("http://169.254.169.254/latest/meta-data/")
        with pytest.raises(Exception):
            validate_website_url("http://10.0.0.5/internal")
        with pytest.raises(Exception):
            validate_website_url("http://192.168.1.20/internal")
        with pytest.raises(Exception):
            validate_website_url("http://[::1]/x")


def test_website_url_validation_accepts_public_hosts() -> None:
    with FakeDNS({"example.com": ["93.184.216.34"]}):
        assert (
            validate_website_url("https://example.com/page")
            == "https://example.com/page"
        )


def test_website_ingest_fetches_extracts_and_indexes() -> None:
    from knowledge_service.website import HttpxWebsiteFetcher

    html = (
        "<html><head><title>Kaari Planters</title></head><body>"
        "<nav>Menu</nav><h1>DEW 28</h1><p>Price 7300 INR, made to order.</p>"
        "</body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=html.encode("utf-8"),
            request=request,
        )

    client, _, _key = build_client()
    fetcher = HttpxWebsiteFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    database = client.app.state.database  # type: ignore[attr-defined]

    async def main() -> object:
        return await database.upload_service.ingest_website(
            tenant_id="tenant-1", url="https://example.com/", name=None, fetcher=fetcher
        )

    with FakeDNS({"example.com": ["93.184.216.34"]}):
        document = run(main())

    assert document.status == DOCUMENT_STATUS_READY
    assert document.source_url == "https://example.com/"
    assert document.title == "Kaari Planters"
    assert "Menu" not in document.raw_content
    assert "DEW 28" in document.raw_content


def test_website_ingest_refuses_redirect_to_private_host() -> None:
    from knowledge_service.website import HttpxWebsiteFetcher

    def handler(request: httpx.Request) -> httpx.Response:
        if "example.com" in str(request.url):
            return httpx.Response(
                307,
                headers={"location": "http://127.0.0.1:8000/admin"},
                request=request,
            )
        return httpx.Response(200, content=b"hello", request=request)

    fetcher = HttpxWebsiteFetcher(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )

    async def main() -> None:
        await fetcher.fetch_page("https://example.com/")

    with FakeDNS({"example.com": ["93.184.216.34"], "127.0.0.1": ["127.0.0.1"]}):
        with pytest.raises(Exception):
            run(main())


def test_website_ingest_enforces_size_limit() -> None:
    from knowledge_service.website import HttpxWebsiteFetcher

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<p>" + b"x" * 100 + b"</p>",
            request=request,
        )

    fetcher = HttpxWebsiteFetcher(
        max_bytes=10,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    async def main() -> None:
        await fetcher.fetch_page("https://example.com/")

    with FakeDNS({"example.com": ["93.184.216.34"]}):
        with pytest.raises(Exception):
            run(main())


def test_website_route_rejects_unsafe_url_without_records() -> None:
    client, _, key = build_client()

    response = client.post(
        "/api/v1/knowledge/websites",
        json={"url": "http://169.254.169.254/"},
        headers=auth_header(key),
    )

    assert response.status_code == 422
    assert (
        client.get(
            "/api/v1/knowledge/documents", headers=auth_header(key)
        ).json()
        == []
    )


# --- Embeddings ---


def test_embedding_factory_defaults_to_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_PROVIDER", raising=False)

    provider = create_embedding_provider()

    assert provider.provider_name == "mock"


def test_embedding_factory_selects_real_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", "secret")
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")

    provider = create_embedding_provider()

    assert provider.provider_name == "openai_compatible"


def test_embedding_factory_refuses_real_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")

    with pytest.raises(ValueError):
        create_embedding_provider()


def test_real_embedding_provider_posts_and_returns_vector() -> None:
    from knowledge_service.embeddings import OpenAICompatibleEmbeddingProvider

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json as json_module

        seen["body"] = json_module.loads(request.content.decode("utf-8"))
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={"data": [{"embedding": [0.1, 0.2, 0.3]}]},
            request=request,
        )

    provider = OpenAICompatibleEmbeddingProvider(
        api_key="secret",
        base_url="https://example.invalid/v1",
        model="text-embedding-3-small",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    result = run(provider.embed_text("DEW 28 price"))

    assert result.vector == [0.1, 0.2, 0.3]
    assert result.dimensions == 3
    assert seen["body"] == {"input": "DEW 28 price", "model": "text-embedding-3-small"}
    assert seen["auth"] == "Bearer secret"


def test_real_embedding_provider_maps_http_failure() -> None:
    from knowledge_service.embeddings import OpenAICompatibleEmbeddingProvider

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"}, request=request)

    provider = OpenAICompatibleEmbeddingProvider(
        api_key="secret",
        base_url="https://example.invalid/v1",
        model="text-embedding-3-small",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(EmbeddingError):
        run(provider.embed_text("hello"))


def test_database_reports_active_embedder() -> None:
    from knowledge_service.database import create_in_memory_database as build

    assert build().embedder_name == "mock"
    assert build(embedder=MockEmbeddingProvider()).embedder_name == "mock"


def test_embedding_factory_rejects_unknown_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EMBEDDING_PROVIDER", "totally-made-up")

    with pytest.raises(ValueError):
        create_embedding_provider()


def test_embedding_factory_treats_empty_provider_as_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The shipped .env sets EMBEDDING_PROVIDER= (empty); that must stay mock so
    # the service still starts without credentials rather than failing loudly.
    monkeypatch.setenv("EMBEDDING_PROVIDER", "")

    assert create_embedding_provider().provider_name == "mock"


def _real_provider(handler: object) -> OpenAICompatibleEmbeddingProvider:
    return OpenAICompatibleEmbeddingProvider(
        api_key="secret",
        base_url="https://example.invalid/v1",
        model="text-embedding-3-small",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),  # type: ignore[arg-type]
    )


def test_real_embedding_provider_batches_and_preserves_order() -> None:
    import json as json_module

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json_module.loads(request.content.decode("utf-8"))
        # Deliberately out of order; each item carries its request index.
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [1.0, 1.0]},
                    {"index": 0, "embedding": [0.5, 0.5]},
                    {"index": 2, "embedding": [2.0, 2.0]},
                ]
            },
            request=request,
        )

    results = run(_real_provider(handler).embed_texts(["a", "b", "c"]))

    assert seen["body"] == {
        "input": ["a", "b", "c"],
        "model": "text-embedding-3-small",
    }
    assert [result.vector for result in results] == [  # type: ignore[attr-defined]
        [0.5, 0.5],
        [1.0, 1.0],
        [2.0, 2.0],
    ]
    assert all(result.dimensions == 2 for result in results)  # type: ignore[attr-defined]


def test_real_embedding_provider_batch_count_mismatch_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1]}]},
            request=request,
        )

    with pytest.raises(EmbeddingError):
        run(_real_provider(handler).embed_texts(["a", "b"]))


def test_real_embedding_provider_malformed_response_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True}, request=request)

    with pytest.raises(EmbeddingError):
        run(_real_provider(handler).embed_text("hello"))


def test_real_embedding_provider_inconsistent_dimensions_raise() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 0, "embedding": [0.1, 0.2]},
                    {"index": 1, "embedding": [0.3, 0.4, 0.5]},
                ]
            },
            request=request,
        )

    with pytest.raises(EmbeddingError):
        run(_real_provider(handler).embed_texts(["a", "b"]))


def test_real_embedding_provider_empty_batch_skips_network() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("embed_texts([]) must not perform a network call")

    assert run(_real_provider(handler).embed_texts([])) == []


def test_ingestion_embeds_in_bounded_batches() -> None:
    from knowledge_service.embeddings import EmbeddingResult
    from knowledge_service.models import KnowledgeDocument
    from knowledge_service.services import KnowledgeIngestionService
    from knowledge_service.storage import StoredChunk

    batch_sizes: list[int] = []

    class _CountingEmbedder:
        provider_name = "counting"

        async def embed_text(self, text: str) -> EmbeddingResult:
            return EmbeddingResult(
                vector=[1.0, 0.0], dimensions=2, usage={"model": "counting-model"}
            )

        async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
            batch_sizes.append(len(texts))
            return [await self.embed_text(text) for text in texts]

    class _RecordingRepository:
        def __init__(self) -> None:
            self.saved: list[StoredChunk] = []

        async def delete_document(self, *, tenant_id: str, document_id: str) -> int:
            return 0

        async def save_chunk(self, chunk: StoredChunk) -> None:
            self.saved.append(chunk)

    class _StubDocuments:
        async def get_document(
            self, *, tenant_id: str, document_id: str
        ) -> KnowledgeDocument:
            return KnowledgeDocument(
                id=document_id,
                tenant_id=tenant_id,
                source_id="source-1",
                title="Long",
                source_type="text",
                raw_content="word " * 900,
                created_at="2026-08-03T12:00:00Z",
                updated_at="2026-08-03T12:00:00Z",
            )

        async def save_document(self, document: KnowledgeDocument) -> None:
            return None

    repository = _RecordingRepository()
    service = KnowledgeIngestionService(
        documents=_StubDocuments(),
        embedder=_CountingEmbedder(),
        repository=repository,
        batch_size=2,
    )

    result = run(service.ingest_document(tenant_id="tenant-1", document_id="document-1"))

    assert result.chunks >= 3  # type: ignore[attr-defined]
    assert batch_sizes and all(size <= 2 for size in batch_sizes)
    assert len(batch_sizes) >= 2
    assert sum(batch_sizes) == result.chunks  # type: ignore[attr-defined]
    assert len(repository.saved) == result.chunks  # type: ignore[attr-defined]
    assert all(chunk.embedding_model == "counting-model" for chunk in repository.saved)
    assert [chunk.index for chunk in repository.saved] == list(range(result.chunks))  # type: ignore[attr-defined]


def test_failed_embedding_preserves_existing_chunks() -> None:
    """A provider failure must not delete the document's existing chunks.

    Re-ingestion embeds before removing stale chunks, so an embedding outage
    leaves the still-valid chunks intact and marks the document failed rather
    than destroying knowledge without a replacement to fall back on.
    """
    from knowledge_service.embeddings import EmbeddingResult
    from knowledge_service.models import DOCUMENT_STATUS_FAILED, KnowledgeDocument
    from knowledge_service.services import KnowledgeIngestionService
    from knowledge_service.storage import StoredChunk

    class _FailingEmbedder:
        provider_name = "failing"

        async def embed_text(self, text: str) -> EmbeddingResult:
            raise EmbeddingError("provider down")

        async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
            raise EmbeddingError("provider down")

    class _RecordingRepository:
        def __init__(self) -> None:
            self.deleted = 0
            self.saved: list[StoredChunk] = []

        async def delete_document(self, *, tenant_id: str, document_id: str) -> int:
            self.deleted += 1
            return 0

        async def save_chunk(self, chunk: StoredChunk) -> None:
            self.saved.append(chunk)

    class _StubDocuments:
        def __init__(self) -> None:
            self.last: KnowledgeDocument | None = None

        async def get_document(
            self, *, tenant_id: str, document_id: str
        ) -> KnowledgeDocument:
            return KnowledgeDocument(
                id=document_id,
                tenant_id=tenant_id,
                source_id="source-1",
                title="Existing",
                source_type="text",
                raw_content="knowledge that is already indexed and must survive",
                created_at="2026-08-03T12:00:00Z",
                updated_at="2026-08-03T12:00:00Z",
            )

        async def save_document(self, document: KnowledgeDocument) -> None:
            self.last = document

    repository = _RecordingRepository()
    documents = _StubDocuments()
    service = KnowledgeIngestionService(
        documents=documents,
        embedder=_FailingEmbedder(),
        repository=repository,
        batch_size=8,
    )

    with pytest.raises(EmbeddingError):
        run(service.ingest_document(tenant_id="tenant-1", document_id="document-1"))

    assert repository.deleted == 0
    assert repository.saved == []
    assert documents.last is not None
    assert documents.last.status == DOCUMENT_STATUS_FAILED
    assert documents.last.error


class _SwitchableEmbeddingServer:
    """OpenAI-compatible embeddings endpoint whose behaviour tests can flip."""

    def __init__(self) -> None:
        self.mode = "ok"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json as json_module

        inputs = json_module.loads(request.content)["input"]
        texts = inputs if isinstance(inputs, list) else [inputs]
        if self.mode == "connect":
            raise httpx.ConnectError("refused", request=request)
        if self.mode == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if self.mode == "http_500":
            return httpx.Response(500, text="model crashed", request=request)
        if self.mode == "not_json":
            return httpx.Response(200, text="<html>proxy</html>", request=request)
        if self.mode == "malformed":
            return httpx.Response(200, json={"data": [{"vector": [1]}]}, request=request)
        vector = {
            "ok": [1.0, 0.5, 0.25, 0.125],
            "wrong_dimensions": [1.0, 0.5, 0.25],
            "nan": [1.0, float("nan"), 0.25, 0.125],
            "zero": [0.0, 0.0, 0.0, 0.0],
        }[self.mode]
        body = {
            "data": [
                {"index": index, "embedding": vector} for index in range(len(texts))
            ]
        }
        content = json_module.dumps(body)
        return httpx.Response(
            200, content=content, headers={"content-type": "application/json"}, request=request
        )


def _resilience_client() -> tuple[TestClient, _SwitchableEmbeddingServer, str, str, str]:
    from knowledge_service.embeddings import OpenAICompatibleEmbeddingProvider

    server = _SwitchableEmbeddingServer()
    embedder = OpenAICompatibleEmbeddingProvider(
        api_key="super-secret-key",
        base_url="http://ollama:11434/v1",
        model="nomic-embed-text",
        expected_dimensions=4,
        client=httpx.AsyncClient(transport=httpx.MockTransport(server)),
    )
    resolver = MappingAgentKnowledgeResolver()
    client, _, key = build_client(embedder=embedder, agent_sources=resolver)
    source = client.post(
        "/api/v1/knowledge/sources", json={"name": "kb"}, headers=auth_header(key)
    ).json()["id"]
    resolver.register_agent(agent_id="agent-1", source_ids=[source])
    healthy = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": source,
            "title": "Healthy",
            "raw_content": "Healthy indexed knowledge about planters.",
        },
        headers=auth_header(key),
    ).json()["id"]
    response = client.post(
        f"/api/v1/knowledge/documents/{healthy}/ingest", json={}, headers=auth_header(key)
    )
    assert response.status_code == 200
    return client, server, source, healthy, key


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("connect", "Embedding provider is unreachable."),
        ("timeout", "Embedding provider timed out."),
        ("http_500", "Embedding provider returned HTTP 500."),
        ("not_json", "Embedding response was not valid JSON."),
        ("malformed", "Embedding response was malformed."),
        ("wrong_dimensions", "Embedding model returned 3 dimensions; EMBEDDING_DIMENSIONS expects 4."),
        ("nan", "Embedding response contained non-finite values."),
        ("zero", "Embedding response contained an all-zero vector."),
    ],
)
def test_embedding_failures_fail_clearly_and_store_nothing(mode: str, expected: str) -> None:
    client, server, source, healthy, key = _resilience_client()
    broken = client.post(
        "/api/v1/knowledge/documents",
        json={
            "source_id": source,
            "title": "Broken",
            "raw_content": "Fresh knowledge that must not be indexed badly.",
        },
        headers=auth_header(key),
    ).json()["id"]

    server.mode = mode
    response = client.post(
        f"/api/v1/knowledge/documents/{broken}/ingest", json={}, headers=auth_header(key)
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "knowledge_embeddings_unavailable"
    assert response.json()["error"]["message"] == expected
    assert "super-secret-key" not in response.text
    document = client.get(
        f"/api/v1/knowledge/documents/{broken}", headers=auth_header(key)
    ).json()
    assert document["status"] == "failed"
    assert document["error"] == expected

    search_body = {
        "agent_id": "agent-1",
        "query": "knowledge",
        "top_k": 10,
    }
    down = client.post("/api/v1/knowledge/search", json=search_body, headers=auth_header(key))
    assert down.status_code == 503
    assert down.json()["error"]["code"] == "knowledge_embeddings_unavailable"

    server.mode = "ok"
    results = client.post("/api/v1/knowledge/search", json=search_body, headers=auth_header(key)).json()["results"]
    assert {result["document_id"] for result in results} == {healthy}


def test_embedding_dimensions_env_is_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    from knowledge_service.embeddings import create_embedding_provider

    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai_compatible")
    monkeypatch.setenv("EMBEDDING_API_KEY", "k")
    monkeypatch.setenv("EMBEDDING_MODEL", "nomic-embed-text")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "seven-sixty-eight")
    with pytest.raises(ValueError, match="EMBEDDING_DIMENSIONS"):
        create_embedding_provider()
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "0")
    with pytest.raises(ValueError, match="EMBEDDING_DIMENSIONS"):
        create_embedding_provider()
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "768")
    assert create_embedding_provider()._expected_dimensions == 768  # type: ignore[attr-defined]
