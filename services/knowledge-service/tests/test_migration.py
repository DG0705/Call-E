"""Tests for the safe, scoped knowledge re-embedding migration runner."""

import asyncio
import hashlib

import pytest

from knowledge_service.database import (
    InMemoryKnowledgeCollections,
    KnowledgeDatabase,
)
from knowledge_service.embeddings import (
    EmbeddingError,
    EmbeddingResult,
    MockEmbeddingProvider,
)
from knowledge_service.migration import KnowledgeMigrationRunner, MigrationAction


NOMIC = "nomic-embed-text"
NOMIC_DIMS = 768


def run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


class FakeEmbedder:
    """Deterministic text-keyed embedder standing in for a real provider."""

    provider_name = "openai_compatible"

    def __init__(self, model: str, dims: int, *, fail_batches: bool = False) -> None:
        self._model = model
        self._dims = dims
        self._fail_batches = fail_batches

    def _vector(self, text: str) -> list[float]:
        digest = hashlib.sha256((text or "x").encode("utf-8")).digest()
        return [(digest[i % len(digest)] / 255.0) - 0.5 for i in range(self._dims)]

    async def embed_text(self, text: str) -> EmbeddingResult:
        return EmbeddingResult(
            vector=self._vector(text),
            dimensions=self._dims,
            usage={"model": self._model},
        )

    async def embed_texts(self, texts: list[str]) -> list[EmbeddingResult]:
        if self._fail_batches:
            raise EmbeddingError("provider down mid-migration")
        return [await self.embed_text(text) for text in texts]

    async def close(self) -> None:
        return None


def _nomic_database(collections: InMemoryKnowledgeCollections, **kwargs: object) -> KnowledgeDatabase:
    return KnowledgeDatabase(
        collections=collections,
        embedder=FakeEmbedder(NOMIC, NOMIC_DIMS, **kwargs),  # type: ignore[arg-type]
    )


async def _seed_document(
    database: KnowledgeDatabase,
    *,
    tenant_id: str,
    title: str,
    raw_content: str,
    file_name: str | None = None,
    mime_type: str | None = None,
    table_rows: list[str] | None = None,
) -> str:
    source = await database.source_service.create_source(
        tenant_id=tenant_id, name=f"{title}-source"
    )
    document = await database.document_service.create_document(
        tenant_id=tenant_id,
        source_id=source.id,
        title=title,
        source_type="text",
        raw_content=raw_content,
    )
    if file_name is not None or mime_type is not None or table_rows is not None:
        document.file_name = file_name
        document.mime_type = mime_type
        document.table_rows = table_rows
        await database.document_service.save_document(document)
    await database.ingestion_service.ingest_document(
        tenant_id=tenant_id, document_id=document.id
    )
    return document.id


def _fresh_pair(**embedder_kwargs: object) -> tuple[InMemoryKnowledgeCollections, KnowledgeDatabase, KnowledgeDatabase]:
    """A mock-seeded database and a nomic migration database over one store."""
    collections = InMemoryKnowledgeCollections()
    seed = KnowledgeDatabase(collections=collections, embedder=MockEmbeddingProvider())
    migration = _nomic_database(collections, **embedder_kwargs)
    return collections, seed, migration


async def _fingerprints(database: KnowledgeDatabase, tenant_id: str, document_id: str) -> dict[str, int]:
    from knowledge_service.migration import _fingerprints as fp

    descriptors = await database.chunk_repository.describe_document_chunks(
        tenant_id=tenant_id, document_id=document_id
    )
    return fp(descriptors)


def test_empty_document_ids_rejected() -> None:
    _, _, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        with pytest.raises(ValueError):
            await runner.migrate(tenant_id="kaari-planters", document_ids=[])

    run(main())


def test_dry_run_mutates_nothing() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed, tenant_id="kaari-planters", title="Policy", raw_content="Refund within 30 days."
        )
        before = await _fingerprints(migration, "kaari-planters", document_id)
        assert before == {"mock-knowledge-embeddings-v1/16": 1}

        runner = KnowledgeMigrationRunner(migration, dry_run=True)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        assert report.dry_run is True
        assert report.planned == 1
        assert report.migrated == 0
        result = report.results[0]
        assert result.action == MigrationAction.REINGEST
        assert result.mutated is False
        # Chunks are untouched by a dry run.
        assert await _fingerprints(migration, "kaari-planters", document_id) == before

    run(main())


def test_live_migration_reembeds_and_verifies() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed,
            tenant_id="kaari-planters",
            title="Policy",
            raw_content="Refund within 30 days on all planters.",
        )

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        assert report.aborted is False
        assert report.migrated == 1
        result = report.results[0]
        assert result.ok is True and result.mutated is True
        assert result.before == {"mock-knowledge-embeddings-v1/16": 1}
        assert result.after == {f"{NOMIC}/{NOMIC_DIMS}": 1}
        assert result.verified_chunks == 1
        assert await _fingerprints(migration, "kaari-planters", document_id) == {
            f"{NOMIC}/{NOMIC_DIMS}": 1
        }

    run(main())


def test_already_current_is_skipped() -> None:
    collections = InMemoryKnowledgeCollections()
    migration = _nomic_database(collections)

    async def main() -> None:
        await migration.initialize()
        # Seed with the SAME nomic provider so the document is already current.
        document_id = await _seed_document(
            migration,
            tenant_id="kaari-planters",
            title="Policy",
            raw_content="Already embedded with nomic.",
        )

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        assert report.skipped == 1
        assert report.migrated == 0
        assert report.results[0].action == MigrationAction.ALREADY_CURRENT
        assert report.results[0].mutated is False

    run(main())


def test_tabular_without_rows_needs_reupload_and_is_preserved() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed,
            tenant_id="kaari-planters",
            title="kaari-prices.xlsx",
            raw_content="DEW | 28 | 7300 | FRP",
            file_name="kaari-prices.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            table_rows=None,
        )
        before = await _fingerprints(migration, "kaari-planters", document_id)

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        entry = report.entries[0]
        assert entry.action == MigrationAction.NEEDS_REUPLOAD
        assert entry.recoverable is False
        result = report.results[0]
        assert result.mutated is False
        # The existing chunks are preserved, never collapsed by a re-ingest.
        assert await _fingerprints(migration, "kaari-planters", document_id) == before

    run(main())


def test_tabular_with_rows_reingest_preserves_row_chunks() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        rows = [
            "Sheet1 | product | price\nDEW | 28 | 7300",
            "Sheet1 | product | price\nDEW | 30 | 8000",
            "Sheet1 | product | price\nDEW | 32 | 8700",
        ]
        document_id = await _seed_document(
            seed,
            tenant_id="kaari-planters",
            title="kaari-prices.xlsx",
            raw_content="flattened blob that is not used for tabular docs",
            file_name="kaari-prices.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            table_rows=rows,
        )
        assert await _fingerprints(migration, "kaari-planters", document_id) == {
            "mock-knowledge-embeddings-v1/16": 3
        }

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        result = report.results[0]
        assert result.action == MigrationAction.REINGEST
        assert result.ok is True and result.mutated is True
        assert result.verified_chunks == 3
        assert result.after == {f"{NOMIC}/{NOMIC_DIMS}": 3}

    run(main())


def test_wrong_tenant_document_is_not_found() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed, tenant_id="other-tenant", title="Theirs", raw_content="Not yours."
        )

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        assert report.entries[0].action == MigrationAction.NOT_FOUND
        assert report.results[0].mutated is False
        assert report.migrated == 0
        # The other tenant's chunks are untouched.
        assert await _fingerprints(migration, "other-tenant", document_id) == {
            "mock-knowledge-embeddings-v1/16": 1
        }

    run(main())


def test_expected_model_guard_aborts() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed, tenant_id="kaari-planters", title="Policy", raw_content="Refund policy."
        )

        runner = KnowledgeMigrationRunner(
            migration, dry_run=False, expected_model="some-other-model"
        )
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        assert report.aborted is True
        assert "some-other-model" in (report.abort_reason or "")
        assert report.migrated == 0
        assert await _fingerprints(migration, "kaari-planters", document_id) == {
            "mock-knowledge-embeddings-v1/16": 1
        }

    run(main())


def test_expected_dims_guard_aborts() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed, tenant_id="kaari-planters", title="Policy", raw_content="Refund policy."
        )

        runner = KnowledgeMigrationRunner(
            migration, dry_run=False, expected_dims=1536
        )
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        assert report.aborted is True
        assert report.migrated == 0

    run(main())


def test_embed_failure_preserves_existing_chunks() -> None:
    _, seed, migration = _fresh_pair(fail_batches=True)

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed, tenant_id="kaari-planters", title="Policy", raw_content="Refund policy text."
        )
        before = await _fingerprints(migration, "kaari-planters", document_id)

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        report = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )

        result = report.results[0]
        assert result.ok is False
        assert result.mutated is False
        assert report.failed == 1
        assert report.aborted is True  # stop_on_error default
        # Atomicity fix: the still-valid mock chunks survive the failed embed.
        assert await _fingerprints(migration, "kaari-planters", document_id) == before
        stored = await migration.document_service.get_document(
            tenant_id="kaari-planters", document_id=document_id
        )
        assert stored.status == "failed"

    run(main())


def test_rerun_is_idempotent_no_duplicate_chunks() -> None:
    _, seed, migration = _fresh_pair()

    async def main() -> None:
        await migration.initialize()
        document_id = await _seed_document(
            seed, tenant_id="kaari-planters", title="Policy", raw_content="Refund within 30 days."
        )

        runner = KnowledgeMigrationRunner(migration, dry_run=False)
        first = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )
        assert first.migrated == 1
        first_count = first.results[0].verified_chunks

        second = await runner.migrate(
            tenant_id="kaari-planters", document_ids=[document_id]
        )
        assert second.results[0].action == MigrationAction.ALREADY_CURRENT
        assert second.migrated == 0
        descriptors = await migration.chunk_repository.describe_document_chunks(
            tenant_id="kaari-planters", document_id=document_id
        )
        assert len(descriptors) == first_count  # no duplicates created

    run(main())
