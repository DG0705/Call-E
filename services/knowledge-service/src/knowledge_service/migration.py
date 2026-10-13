"""Safe, scoped, repeatable re-embedding migration for knowledge documents.

The corpus can contain chunks embedded with different models or dimensions
(for example a deterministic mock embedder used in development alongside the
intended local Ollama ``nomic-embed-text`` provider). Retrieval is scoped to
one model and dimension at a time, so chunks embedded with a different model
are invisible to live search rather than silently mismatched.

This runner re-embeds an *explicit* list of documents with the currently
configured provider. It is deliberately conservative:

* Dry-run by default — nothing mutates unless ``dry_run=False``.
* Never migrates a whole tenant implicitly; document ids must be supplied.
* One document at a time, tenant-scoped, with status validation.
* Classifies each document and refuses to re-ingest tabular documents whose
  row structure was never persisted (re-ingesting their flattened text would
  collapse N row chunks into one). Those must be re-uploaded instead.
* Verifies every resulting chunk carries the active model and dimension before
  reporting success; a document is never left marked ready on a bad embed.
* Idempotent and resumable: already-current documents are skipped and chunk
  ids are deterministic, so an interrupted run can simply be repeated.

It reuses the existing ingestion service rather than adding a parallel path.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum

from call_e_shared.exceptions import PlatformError

from knowledge_service.database import KnowledgeDatabase, create_knowledge_database
from knowledge_service.models import (
    DOCUMENT_STATUS_FAILED,
    DOCUMENT_STATUS_PROCESSING,
    DOCUMENT_STATUS_READY,
    DOCUMENT_STATUS_UPLOADED,
    KnowledgeDocument,
)
from knowledge_service.storage import ChunkDescriptor


logger = logging.getLogger("knowledge_service.migration")

_VALID_STATUSES = frozenset(
    {
        DOCUMENT_STATUS_UPLOADED,
        DOCUMENT_STATUS_PROCESSING,
        DOCUMENT_STATUS_READY,
        DOCUMENT_STATUS_FAILED,
    }
)
_TABULAR_EXTENSIONS = (".xlsx", ".csv")
_TABULAR_MIME_FRAGMENTS = ("spreadsheet", "csv")


class MigrationAction(str, Enum):
    """What the runner will do (or why it will not) for one document."""

    REINGEST = "reingest"
    ALREADY_CURRENT = "already_current"
    NEEDS_REUPLOAD = "needs_reupload"
    NEEDS_REVIEW = "needs_review"
    NOT_FOUND = "not_found"


def _is_tabular(file_name: str | None, mime_type: str | None) -> bool:
    name = (file_name or "").lower()
    if any(name.endswith(extension) for extension in _TABULAR_EXTENSIONS):
        return True
    mime = (mime_type or "").lower()
    return any(fragment in mime for fragment in _TABULAR_MIME_FRAGMENTS)


def _fingerprints(descriptors: list[ChunkDescriptor]) -> dict[str, int]:
    counts = Counter(
        f"{item.embedding_model or '(none)'}/{item.dimensions}" for item in descriptors
    )
    return dict(sorted(counts.items()))


@dataclass
class DocumentInventoryEntry:
    """Read-only classification of one document for migration planning."""

    document_id: str
    tenant_id: str
    source_id: str | None
    title: str
    status: str | None
    stored_chunks: int
    fingerprints: dict[str, int]
    has_table_rows: bool
    is_tabular: bool
    action: MigrationAction
    reason: str
    recoverable: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "document_id": self.document_id,
            "tenant_id": self.tenant_id,
            "source_id": self.source_id,
            "title": self.title,
            "status": self.status,
            "stored_chunks": self.stored_chunks,
            "fingerprints": self.fingerprints,
            "has_table_rows": self.has_table_rows,
            "is_tabular": self.is_tabular,
            "action": self.action.value,
            "reason": self.reason,
            "recoverable": self.recoverable,
        }


@dataclass
class DocumentMigrationResult:
    """Outcome of processing one document."""

    document_id: str
    tenant_id: str
    action: MigrationAction
    ok: bool
    mutated: bool
    before: dict[str, int]
    after: dict[str, int]
    verified_chunks: int
    reason: str
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "document_id": self.document_id,
            "tenant_id": self.tenant_id,
            "action": self.action.value,
            "ok": self.ok,
            "mutated": self.mutated,
            "before": self.before,
            "after": self.after,
            "verified_chunks": self.verified_chunks,
            "reason": self.reason,
            "error": self.error,
        }


@dataclass
class MigrationReport:
    """Aggregate result of a migration run."""

    tenant_id: str
    dry_run: bool
    active_model: str
    active_dims: int
    expected_model: str | None
    expected_dims: int | None
    entries: list[DocumentInventoryEntry] = field(default_factory=list)
    results: list[DocumentMigrationResult] = field(default_factory=list)
    aborted: bool = False
    abort_reason: str | None = None

    @property
    def migrated(self) -> int:
        return sum(1 for r in self.results if r.mutated and r.ok)

    @property
    def planned(self) -> int:
        return sum(
            1
            for r in self.results
            if not r.mutated and r.ok and r.action == MigrationAction.REINGEST
        )

    @property
    def skipped(self) -> int:
        return sum(
            1
            for r in self.results
            if not r.mutated and r.action != MigrationAction.REINGEST
        )

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if not r.ok)

    def to_dict(self) -> dict[str, object]:
        return {
            "tenant_id": self.tenant_id,
            "dry_run": self.dry_run,
            "active_model": self.active_model,
            "active_dims": self.active_dims,
            "expected_model": self.expected_model,
            "expected_dims": self.expected_dims,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
            "summary": {
                "migrated": self.migrated,
                "planned": self.planned,
                "skipped": self.skipped,
                "failed": self.failed,
            },
            "inventory": [entry.to_dict() for entry in self.entries],
            "results": [result.to_dict() for result in self.results],
        }


class KnowledgeMigrationRunner:
    """Re-embed an explicit, tenant-scoped list of documents safely."""

    def __init__(
        self,
        database: KnowledgeDatabase,
        *,
        expected_model: str | None = None,
        expected_dims: int | None = None,
        dry_run: bool = True,
        stop_on_error: bool = True,
        allow_review: bool = False,
    ) -> None:
        self._database = database
        self._expected_model = expected_model
        self._expected_dims = expected_dims
        self._dry_run = dry_run
        self._stop_on_error = stop_on_error
        self._allow_review = allow_review

    async def _inspect(
        self, *, tenant_id: str, document_id: str, active_model: str, active_dims: int
    ) -> tuple[DocumentInventoryEntry, KnowledgeDocument | None]:
        """Load and classify one document without mutating anything."""
        try:
            document = await self._database.document_service.get_document(
                tenant_id=tenant_id, document_id=document_id
            )
        except PlatformError:
            # Tenant-scoped lookup: a document owned by another tenant (or a
            # bad id) is simply not found here and can never be migrated.
            return (
                DocumentInventoryEntry(
                    document_id=document_id,
                    tenant_id=tenant_id,
                    source_id=None,
                    title="",
                    status=None,
                    stored_chunks=0,
                    fingerprints={},
                    has_table_rows=False,
                    is_tabular=False,
                    action=MigrationAction.NOT_FOUND,
                    reason="No such document in this tenant.",
                    recoverable=False,
                ),
                None,
            )
        descriptors = await self._database.chunk_repository.describe_document_chunks(
            tenant_id=tenant_id, document_id=document_id
        )
        action, reason, recoverable = self._classify(
            document, descriptors, active_model, active_dims
        )
        entry = DocumentInventoryEntry(
            document_id=document_id,
            tenant_id=tenant_id,
            source_id=document.source_id,
            title=document.title,
            status=document.status,
            stored_chunks=len(descriptors),
            fingerprints=_fingerprints(descriptors),
            has_table_rows=bool(document.table_rows),
            is_tabular=_is_tabular(document.file_name, document.mime_type),
            action=action,
            reason=reason,
            recoverable=recoverable,
        )
        return entry, document

    def _classify(
        self,
        document: KnowledgeDocument,
        descriptors: list[ChunkDescriptor],
        active_model: str,
        active_dims: int,
    ) -> tuple[MigrationAction, str, bool]:
        current = all(
            item.embedding_model == active_model and item.dimensions == active_dims
            for item in descriptors
        )
        if descriptors and current:
            return (
                MigrationAction.ALREADY_CURRENT,
                f"All {len(descriptors)} chunk(s) already use "
                f"{active_model}/{active_dims}; no action needed.",
                True,
            )
        if _is_tabular(document.file_name, document.mime_type) and not document.table_rows:
            return (
                MigrationAction.NEEDS_REUPLOAD,
                "Tabular source without persisted row structure; re-ingesting the "
                "flattened text would collapse its rows into one chunk. Re-upload "
                "the original file instead.",
                False,
            )
        if document.status not in _VALID_STATUSES:
            return (
                MigrationAction.NEEDS_REVIEW,
                f"Non-standard status '{document.status}'; inspect before migrating.",
                False,
            )
        if not (document.raw_content or "").strip():
            return (
                MigrationAction.NEEDS_REVIEW,
                "No persisted source content to re-embed.",
                False,
            )
        return (
            MigrationAction.REINGEST,
            "Re-embeddable from persisted content with the active provider.",
            True,
        )

    async def migrate(
        self, *, tenant_id: str, document_ids: list[str]
    ) -> MigrationReport:
        """Classify and (unless dry-run) re-embed the given documents."""
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id is required.")
        if not document_ids:
            raise ValueError(
                "document_ids is required; this runner never migrates a whole "
                "tenant implicitly."
            )

        active_model, active_dims = await self._database.probe_embedding_identity()
        report = MigrationReport(
            tenant_id=tenant_id,
            dry_run=self._dry_run,
            active_model=active_model,
            active_dims=active_dims,
            expected_model=self._expected_model,
            expected_dims=self._expected_dims,
        )

        if self._expected_model and active_model != self._expected_model:
            report.aborted = True
            report.abort_reason = (
                f"Active embedding model '{active_model}' != expected "
                f"'{self._expected_model}'. Refusing to migrate with the wrong "
                "provider."
            )
            logger.error("MIGRATION_ABORTRED %s", report.abort_reason)
            return report
        if self._expected_dims and active_dims != self._expected_dims:
            report.aborted = True
            report.abort_reason = (
                f"Active embedding dims {active_dims} != expected "
                f"{self._expected_dims}. Refusing to migrate with the wrong "
                "provider."
            )
            logger.error("MIGRATION_ABORTRED %s", report.abort_reason)
            return report

        for document_id in document_ids:
            entry, document = await self._inspect(
                tenant_id=tenant_id,
                document_id=document_id,
                active_model=active_model,
                active_dims=active_dims,
            )
            report.entries.append(entry)

            if entry.action in (
                MigrationAction.NOT_FOUND,
                MigrationAction.ALREADY_CURRENT,
                MigrationAction.NEEDS_REUPLOAD,
            ):
                report.results.append(
                    DocumentMigrationResult(
                        document_id=document_id,
                        tenant_id=tenant_id,
                        action=entry.action,
                        ok=True,
                        mutated=False,
                        before=entry.fingerprints,
                        after=entry.fingerprints,
                        verified_chunks=0,
                        reason=entry.reason,
                    )
                )
                continue

            if entry.action == MigrationAction.NEEDS_REVIEW and not self._allow_review:
                report.results.append(
                    DocumentMigrationResult(
                        document_id=document_id,
                        tenant_id=tenant_id,
                        action=entry.action,
                        ok=True,
                        mutated=False,
                        before=entry.fingerprints,
                        after=entry.fingerprints,
                        verified_chunks=0,
                        reason=entry.reason + " Pass --allow-review to migrate anyway.",
                    )
                )
                continue

            if self._dry_run:
                report.results.append(
                    DocumentMigrationResult(
                        document_id=document_id,
                        tenant_id=tenant_id,
                        action=MigrationAction.REINGEST,
                        ok=True,
                        mutated=False,
                        before=entry.fingerprints,
                        after={},
                        verified_chunks=0,
                        reason="Dry run: would re-embed and verify.",
                    )
                )
                continue

            result = await self._migrate_one(
                tenant_id=tenant_id,
                document_id=document_id,
                before=entry.fingerprints,
                active_model=active_model,
                active_dims=active_dims,
            )
            report.results.append(result)
            if not result.ok and self._stop_on_error:
                report.aborted = True
                report.abort_reason = (
                    f"Stopped after document {document_id} failed: "
                    f"{result.error or result.reason}"
                )
                logger.error("MIGRATION_STOPPED %s", report.abort_reason)
                break

        return report

    async def _migrate_one(
        self,
        *,
        tenant_id: str,
        document_id: str,
        before: dict[str, int],
        active_model: str,
        active_dims: int,
    ) -> DocumentMigrationResult:
        """Re-embed one document and verify every resulting chunk."""
        try:
            await self._database.ingestion_service.ingest_document(
                tenant_id=tenant_id, document_id=document_id
            )
        except Exception as exc:  # ingestion already marks the document failed
            detail = exc.args[0] if exc.args else repr(exc)
            logger.warning(
                "MIGRATION_DOCUMENT_FAILED document_id=%s tenant_id=%s cause=%r",
                document_id,
                tenant_id,
                exc,
            )
            return DocumentMigrationResult(
                document_id=document_id,
                tenant_id=tenant_id,
                action=MigrationAction.REINGEST,
                ok=False,
                mutated=False,
                before=before,
                after=before,
                verified_chunks=0,
                reason="Ingestion failed; existing chunks preserved.",
                error=str(detail),
            )

        descriptors = await self._database.chunk_repository.describe_document_chunks(
            tenant_id=tenant_id, document_id=document_id
        )
        after = _fingerprints(descriptors)
        bad = [
            item
            for item in descriptors
            if item.embedding_model != active_model or item.dimensions != active_dims
        ]
        if not descriptors or bad:
            logger.error(
                "MIGRATION_VERIFICATION_FAILED document_id=%s tenant_id=%s "
                "chunks=%d mismatched=%d",
                document_id,
                tenant_id,
                len(descriptors),
                len(bad),
            )
            return DocumentMigrationResult(
                document_id=document_id,
                tenant_id=tenant_id,
                action=MigrationAction.REINGEST,
                ok=False,
                mutated=True,
                before=before,
                after=after,
                verified_chunks=0,
                reason=(
                    "Post-ingestion verification failed: expected every chunk to be "
                    f"{active_model}/{active_dims}."
                ),
                error=f"{len(bad)} of {len(descriptors)} chunk(s) mismatched",
            )

        logger.info(
            "MIGRATION_DOCUMENT_OK document_id=%s tenant_id=%s model=%s dims=%d chunks=%d",
            document_id,
            tenant_id,
            active_model,
            active_dims,
            len(descriptors),
        )
        return DocumentMigrationResult(
            document_id=document_id,
            tenant_id=tenant_id,
            action=MigrationAction.REINGEST,
            ok=True,
            mutated=True,
            before=before,
            after=after,
            verified_chunks=len(descriptors),
            reason=f"Re-embedded and verified {len(descriptors)} chunk(s).",
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m knowledge_service.migration",
        description=(
            "Safely re-embed an explicit list of knowledge documents with the "
            "configured provider. Dry-run by default."
        ),
    )
    parser.add_argument("--tenant", required=True, help="Tenant id that owns the documents.")
    parser.add_argument(
        "--document-ids",
        required=True,
        help="Comma-separated document ids to migrate (never a whole tenant).",
    )
    parser.add_argument(
        "--expected-model",
        default=None,
        help="Refuse to run unless the active embedding model equals this.",
    )
    parser.add_argument(
        "--expected-dims",
        type=int,
        default=None,
        help="Refuse to run unless the active embedding dimension equals this.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Actually mutate. Omit for a dry run (the default).",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Explicit confirmation required together with --live.",
    )
    parser.add_argument(
        "--allow-review",
        action="store_true",
        help="Also migrate documents flagged NEEDS_REVIEW.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Keep going after a document fails instead of stopping.",
    )
    parser.add_argument("--json", action="store_true", help="Emit the report as JSON.")
    return parser


async def _run(args: argparse.Namespace) -> int:
    document_ids = [
        item.strip() for item in args.document_ids.split(",") if item.strip()
    ]
    database = create_knowledge_database()
    await database.initialize()
    dry_run = not (args.live and args.yes)
    if args.live and not args.yes:
        print(
            "Refusing to mutate: --live requires --yes. Running a dry run instead.",
            flush=True,
        )
    runner = KnowledgeMigrationRunner(
        database,
        expected_model=args.expected_model,
        expected_dims=args.expected_dims,
        dry_run=dry_run,
        stop_on_error=not args.continue_on_error,
        allow_review=args.allow_review,
    )
    try:
        report = await runner.migrate(tenant_id=args.tenant, document_ids=document_ids)
    finally:
        await database.close()

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        mode = "DRY RUN" if report.dry_run else "LIVE"
        print(f"Migration [{mode}] tenant={report.tenant_id}")
        print(
            f"Active provider: {report.active_model}/{report.active_dims}"
            + (
                f" (expected {report.expected_model}/{report.expected_dims})"
                if report.expected_model or report.expected_dims
                else ""
            )
        )
        if report.aborted:
            print(f"ABORTED: {report.abort_reason}")
        for entry in report.entries:
            print(
                f"  [{entry.action.value:>14}] {entry.document_id} "
                f"chunks={entry.stored_chunks} {entry.fingerprints} :: {entry.reason}"
            )
        summary = report.to_dict()["summary"]
        print(
            f"Summary: migrated={summary['migrated']} planned={summary['planned']} "
            f"skipped={summary['skipped']} failed={summary['failed']}"
        )
    return 1 if (report.aborted or report.failed) else 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
