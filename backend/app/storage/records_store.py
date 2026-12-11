"""SQLite persistence store for document and invoice metadata."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator
from uuid import uuid4

from app.core.config import settings
from app.schemas.documents import DocumentRecord
from app.schemas.invoice import CanonicalInvoice, ReviewStatus
from app.schemas.validation import ValidationResponse

if TYPE_CHECKING:
    from app.services.audit_service import AuditService

RECORDS_DB_FILENAME = "records.sqlite3"
BACKEND_ROOT = Path(__file__).resolve().parents[2]


def resolve_storage_root(storage_root: str | Path | None = None) -> Path:
    """Resolve `settings.storage_root` independently of the process CWD."""
    raw = Path(settings.storage_root if storage_root is None else storage_root)
    if raw.is_absolute():
        return raw.resolve()
    return (BACKEND_ROOT / raw).resolve()


def resolve_data_dir(storage_root: str | Path | None = None) -> Path:
    """Directory holding application persistence files for the configured storage."""
    return resolve_storage_root(storage_root).parent


def resolve_safe_storage_path(storage_root: str | Path, raw_path: str | Path) -> Path:
    """Resolve a stored document path and verify containment within `storage_root`.

    Relative paths are anchored to `BACKEND_ROOT` (legacy `.data/private-documents/...`)
    or `resolved_root` (bare server filenames) so resolution never depends on
    `Path.cwd()`. Symlinks and `..` traversal escaping `resolved_root` are rejected.
    """
    root = resolve_storage_root(storage_root)
    raw_str = str(raw_path).strip().replace("\\", "/")
    if not raw_str:
        raise ValueError("Document storage path cannot be empty")
    raw_obj = Path(raw_str)
    if raw_obj.is_absolute():
        candidate_base = raw_obj
    elif "/" not in raw_str:
        candidate_base = root / raw_str
    else:
        candidate_base = BACKEND_ROOT / raw_str

    candidate = candidate_base.resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ValueError(f"Storage path escapes configured root: {raw_path!r}")
    return candidate


def ensure_records_schema(connection: sqlite3.Connection) -> None:
    """Create `invoices`, `documents`, `migration_backups`, and `migration_runs` tables."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS invoices (
            invoice_id TEXT NOT NULL PRIMARY KEY,
            business_id TEXT,
            invoice_number TEXT NOT NULL DEFAULT '',
            invoice_date TEXT,
            transaction_direction TEXT NOT NULL
                CHECK (transaction_direction IN ('outward_sale', 'inward_purchase')),
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (invoice_id, business_id)
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_invoices_business_id ON invoices(business_id, invoice_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_invoices_business_number ON invoices(business_id, invoice_number)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            document_id TEXT NOT NULL PRIMARY KEY,
            business_id TEXT,
            filename TEXT NOT NULL,
            media_type TEXT NOT NULL,
            extension TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            sha256 TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK (status IN ('uploaded', 'extracted', 'quarantined', 'failed')),
            created_at TEXT NOT NULL,
            invoice_id TEXT,
            security_notes_json TEXT NOT NULL DEFAULT '[]',
            storage_path TEXT NOT NULL,
            FOREIGN KEY (invoice_id)
                REFERENCES invoices(invoice_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (invoice_id, business_id)
                REFERENCES invoices(invoice_id, business_id)
                ON DELETE RESTRICT
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_business_created ON documents(business_id, created_at, document_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_invoice ON documents(invoice_id, business_id)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_backups (
            backup_id TEXT NOT NULL PRIMARY KEY,
            source_name TEXT NOT NULL
                CHECK (source_name IN ('documents.json', 'invoices.json')),
            source_sha256 TEXT NOT NULL,
            record_count INTEGER NOT NULL CHECK (record_count >= 0),
            backup_path TEXT NOT NULL,
            backup_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_runs (
            run_id TEXT NOT NULL PRIMARY KEY,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            status TEXT NOT NULL CHECK (status IN ('started', 'completed', 'failed')),
            invoices_migrated INTEGER NOT NULL DEFAULT 0 CHECK (invoices_migrated >= 0),
            documents_migrated INTEGER NOT NULL DEFAULT 0 CHECK (documents_migrated >= 0),
            error_detail TEXT
        )
        """
    )
    _ensure_invoice_review_columns(connection)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_outbox (
            outbox_id TEXT NOT NULL PRIMARY KEY,
            event_id TEXT NOT NULL UNIQUE,
            document_id TEXT NOT NULL,
            invoice_id TEXT,
            business_id TEXT,
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            message TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            delivered_at TEXT,
            delivery_attempts INTEGER NOT NULL DEFAULT 0 CHECK (delivery_attempts >= 0),
            last_error TEXT
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_outbox_pending ON audit_outbox(delivered_at, created_at, outbox_id)"
    )


def _ensure_invoice_review_columns(connection: sqlite3.Connection) -> None:
    """Idempotently add Milestone 5A review/validation columns to `invoices`."""
    existing_columns = {
        str(row["name"] if isinstance(row, sqlite3.Row) else row[1])
        for row in connection.execute("PRAGMA table_info(invoices)").fetchall()
    }
    additions = (
        (
            "review_status",
            "TEXT NOT NULL DEFAULT 'pending_review' CHECK (review_status IN ('pending_review', 'confirmed'))",
        ),
        ("confirmed_at", "TEXT"),
        ("confirmed_by_user_id", "TEXT"),
        ("validation_json", "TEXT"),
        ("validated_at", "TEXT"),
    )
    for column_name, column_def in additions:
        if column_name not in existing_columns:
            connection.execute(
                f"ALTER TABLE invoices ADD COLUMN {column_name} {column_def}"
            )


@dataclass(frozen=True)
class InvoiceRecordState:
    invoice_id: str
    business_id: str | None
    invoice: CanonicalInvoice
    review_status: ReviewStatus
    confirmed_at: datetime | None
    confirmed_by_user_id: str | None
    validation: ValidationResponse | None
    validated_at: datetime | None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class RecordsStore:
    """Thread-safe SQLite store for document and invoice metadata."""

    def __init__(
        self,
        database_path: str | Path | None = None,
        storage_root: str | Path | None = None,
    ) -> None:
        self._storage_root = resolve_storage_root(storage_root)
        self._db_path = (
            Path(database_path)
            if database_path is not None
            else self._storage_root.parent / RECORDS_DB_FILENAME
        )
        self._write_lock = threading.RLock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def storage_root(self) -> Path:
        return self._storage_root

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self._db_path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._write_lock:
            conn = sqlite3.connect(
                self._db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            try:
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                ensure_records_schema(conn)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Document operations
    # ------------------------------------------------------------------

    def insert_document(self, record: DocumentRecord, storage_path: str | Path) -> None:
        safe_path = resolve_safe_storage_path(self._storage_root, storage_path)
        stored_rel = safe_path.name if safe_path.parent == self._storage_root else str(safe_path)
        with self._write_lock:
            with self.connection(write=True) as conn:
                conn.execute(
                    """
                    INSERT INTO documents (
                        document_id, business_id, filename, media_type, extension,
                        size_bytes, sha256, status, created_at, invoice_id,
                        security_notes_json, storage_path
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.document_id,
                        record.business_id,
                        record.filename,
                        record.media_type,
                        record.extension,
                        record.size_bytes,
                        record.sha256,
                        record.status,
                        record.created_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                        record.invoice_id,
                        json.dumps(record.security_notes, ensure_ascii=False),
                        stored_rel,
                    ),
                )

    def get_document(self, document_id: str) -> tuple[DocumentRecord, Path] | None:
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_document(row), resolve_safe_storage_path(
            self._storage_root, row["storage_path"]
        )

    def get_owned_document(
        self, document_id: str, business_id: str
    ) -> tuple[DocumentRecord, Path] | None:
        if not business_id:
            return None
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ? AND business_id = ?",
                (document_id, business_id),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_document(row), resolve_safe_storage_path(
            self._storage_root, row["storage_path"]
        )

    def list_owned_documents(self, business_id: str) -> list[DocumentRecord]:
        if not business_id:
            return []
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT * FROM documents
                WHERE business_id = ?
                ORDER BY created_at ASC, document_id ASC
                """,
                (business_id,),
            ).fetchall()
        return sorted(
            (self._row_to_document(row) for row in rows),
            key=lambda record: (record.created_at, record.document_id),
        )

    def find_document_by_invoice(
        self, invoice_id: str, business_id: str | None = None
    ) -> str | None:
        with self.connection(write=False) as conn:
            if business_id is not None:
                row = conn.execute(
                    """
                    SELECT document_id FROM documents
                    WHERE invoice_id = ? AND business_id = ?
                    LIMIT 1
                    """,
                    (invoice_id, business_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT document_id FROM documents
                    WHERE invoice_id = ?
                    LIMIT 1
                    """,
                    (invoice_id,),
                ).fetchone()
        return str(row["document_id"]) if row is not None else None

    def update_document(self, document_id: str, **changes: object) -> DocumentRecord:
        with self._write_lock:
            with self.connection(write=True) as conn:
                row = conn.execute(
                    "SELECT * FROM documents WHERE document_id = ?",
                    (document_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(document_id)
                current = self._row_to_document(row)
                updated = current.model_copy(update=changes)
                conn.execute(
                    """
                    UPDATE documents
                    SET business_id = ?, filename = ?, media_type = ?, extension = ?,
                        size_bytes = ?, sha256 = ?, status = ?, invoice_id = ?,
                        security_notes_json = ?
                    WHERE document_id = ?
                    """,
                    (
                        updated.business_id,
                        updated.filename,
                        updated.media_type,
                        updated.extension,
                        updated.size_bytes,
                        updated.sha256,
                        updated.status,
                        updated.invoice_id,
                        json.dumps(updated.security_notes, ensure_ascii=False),
                        document_id,
                    ),
                )
                return updated

    # ------------------------------------------------------------------
    # Invoice & atomic extraction operations
    # ------------------------------------------------------------------

    def insert_invoice(
        self, invoice_id: str, invoice: CanonicalInvoice, business_id: str | None
    ) -> None:
        now = utc_now_iso()
        payload_json = json.dumps(invoice.model_dump(mode="json"), ensure_ascii=False)
        with self._write_lock:
            with self.connection(write=True) as conn:
                conn.execute(
                    """
                    INSERT INTO invoices (
                        invoice_id, business_id, invoice_number, invoice_date,
                        transaction_direction, payload_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id,
                        business_id,
                        invoice.invoice_number,
                        invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                        invoice.transaction_direction,
                        payload_json,
                        now,
                        now,
                    ),
                )

    def save_extracted_invoice_and_mark_document(
        self,
        *,
        invoice_id: str,
        invoice: CanonicalInvoice,
        invoice_business_id: str | None,
        document_id: str,
    ) -> DocumentRecord:
        """Atomically insert the extracted invoice and mark its source document."""
        now = utc_now_iso()
        payload_json = json.dumps(invoice.model_dump(mode="json"), ensure_ascii=False)
        with self._write_lock:
            with self.connection(write=True) as conn:
                doc_row = conn.execute(
                    "SELECT * FROM documents WHERE document_id = ?",
                    (document_id,),
                ).fetchone()
                if doc_row is None:
                    raise KeyError(document_id)
                conn.execute(
                    """
                    INSERT INTO invoices (
                        invoice_id, business_id, invoice_number, invoice_date,
                        transaction_direction, payload_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id,
                        invoice_business_id,
                        invoice.invoice_number,
                        invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                        invoice.transaction_direction,
                        payload_json,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    UPDATE documents
                    SET status = 'extracted', invoice_id = ?
                    WHERE document_id = ?
                    """,
                    (invoice_id, document_id),
                )
                updated_row = conn.execute(
                    "SELECT * FROM documents WHERE document_id = ?",
                    (document_id,),
                ).fetchone()
                return self._row_to_document(updated_row)

    def get_invoice(self, invoice_id: str) -> tuple[CanonicalInvoice, str | None] | None:
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT payload_json, business_id FROM invoices WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchone()
        if row is None:
            return None
        return CanonicalInvoice.model_validate_json(row["payload_json"]), row["business_id"]

    def get_owned_invoice(
        self, invoice_id: str, business_id: str
    ) -> CanonicalInvoice | None:
        if not business_id:
            return None
        with self.connection(write=False) as conn:
            row = conn.execute(
                "SELECT payload_json FROM invoices WHERE invoice_id = ? AND business_id = ?",
                (invoice_id, business_id),
            ).fetchone()
        if row is None:
            return None
        return CanonicalInvoice.model_validate_json(row["payload_json"])

    def list_owned_invoices(self, business_id: str) -> list[tuple[str, CanonicalInvoice]]:
        if not business_id:
            return []
        with self.connection(write=False) as conn:
            rows = conn.execute(
                """
                SELECT invoice_id, payload_json FROM invoices
                WHERE business_id = ?
                ORDER BY invoice_id ASC
                """,
                (business_id,),
            ).fetchall()
        return [
            (str(row["invoice_id"]), CanonicalInvoice.model_validate_json(row["payload_json"]))
            for row in rows
        ]

    def get_owned_invoice_state(
        self, invoice_id: str, business_id: str
    ) -> InvoiceRecordState | None:
        if not business_id:
            return None
        with self.connection(write=False) as conn:
            row = conn.execute(
                """
                SELECT invoice_id, business_id, payload_json, review_status,
                       confirmed_at, confirmed_by_user_id, validation_json, validated_at
                FROM invoices
                WHERE invoice_id = ? AND business_id = ?
                """,
                (invoice_id, business_id),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_invoice_state(row)

    def save_validation_state(
        self,
        *,
        invoice_id: str,
        business_id: str,
        validation: ValidationResponse,
    ) -> None:
        now = utc_now_iso()
        validation_json = json.dumps(validation.model_dump(mode="json"), ensure_ascii=False)
        with self._write_lock:
            with self.connection(write=True) as conn:
                cursor = conn.execute(
                    """
                    UPDATE invoices
                    SET validation_json = ?, validated_at = ?
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (validation_json, now, invoice_id, business_id),
                )
                if cursor.rowcount == 0:
                    raise KeyError(invoice_id)

    def update_invoice_with_outbox(
        self,
        *,
        invoice_id: str,
        business_id: str,
        invoice: CanonicalInvoice,
        validation: ValidationResponse,
        document_id: str | None,
        outbox_metadata: dict[str, str | int | float | bool | None],
    ) -> InvoiceRecordState:
        """Atomically update invoice, reset confirmation, and enqueue audit outbox."""
        now = utc_now_iso()
        payload_json = json.dumps(invoice.model_dump(mode="json"), ensure_ascii=False)
        validation_json = json.dumps(validation.model_dump(mode="json"), ensure_ascii=False)
        with self._write_lock:
            with self.connection(write=True) as conn:
                row = conn.execute(
                    """
                    SELECT invoice_id, business_id, payload_json, review_status,
                           confirmed_at, confirmed_by_user_id, validation_json, validated_at
                    FROM invoices
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (invoice_id, business_id),
                ).fetchone()
                if row is None:
                    raise KeyError(invoice_id)

                conn.execute(
                    """
                    UPDATE invoices
                    SET invoice_number = ?,
                        invoice_date = ?,
                        transaction_direction = ?,
                        payload_json = ?,
                        updated_at = ?,
                        review_status = 'pending_review',
                        confirmed_at = NULL,
                        confirmed_by_user_id = NULL,
                        validation_json = ?,
                        validated_at = ?
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (
                        invoice.invoice_number,
                        invoice.invoice_date.isoformat() if invoice.invoice_date else None,
                        invoice.transaction_direction,
                        payload_json,
                        now,
                        validation_json,
                        now,
                        invoice_id,
                        business_id,
                    ),
                )
                self._enqueue_audit_outbox(
                    conn,
                    document_id=document_id or invoice_id,
                    invoice_id=invoice_id,
                    business_id=business_id,
                    event_type="invoice_updated",
                    status="completed",
                    message="Canonical invoice corrected and revalidated.",
                    metadata=outbox_metadata,
                    created_at=now,
                )
                updated_row = conn.execute(
                    """
                    SELECT invoice_id, business_id, payload_json, review_status,
                           confirmed_at, confirmed_by_user_id, validation_json, validated_at
                    FROM invoices
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (invoice_id, business_id),
                ).fetchone()
                return self._row_to_invoice_state(updated_row)

    def confirm_invoice_with_outbox(
        self,
        *,
        invoice_id: str,
        business_id: str,
        user_id: str,
        validation: ValidationResponse,
        document_id: str | None,
        outbox_metadata: dict[str, str | int | float | bool | None],
    ) -> InvoiceRecordState:
        """Atomically confirm invoice and enqueue audit outbox (idempotent if already confirmed)."""
        now = utc_now_iso()
        validation_json = json.dumps(validation.model_dump(mode="json"), ensure_ascii=False)
        with self._write_lock:
            with self.connection(write=True) as conn:
                row = conn.execute(
                    """
                    SELECT invoice_id, business_id, payload_json, review_status,
                           confirmed_at, confirmed_by_user_id, validation_json, validated_at
                    FROM invoices
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (invoice_id, business_id),
                ).fetchone()
                if row is None:
                    raise KeyError(invoice_id)

                already_confirmed = row["review_status"] == "confirmed"
                confirmed_at = str(row["confirmed_at"]) if already_confirmed and row["confirmed_at"] else now
                confirmed_by = (
                    str(row["confirmed_by_user_id"])
                    if already_confirmed and row["confirmed_by_user_id"]
                    else user_id
                )

                conn.execute(
                    """
                    UPDATE invoices
                    SET review_status = 'confirmed',
                        confirmed_at = ?,
                        confirmed_by_user_id = ?,
                        validation_json = ?,
                        validated_at = ?,
                        updated_at = ?
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (
                        confirmed_at,
                        confirmed_by,
                        validation_json,
                        now,
                        now,
                        invoice_id,
                        business_id,
                    ),
                )
                if not already_confirmed:
                    self._enqueue_audit_outbox(
                        conn,
                        document_id=document_id or invoice_id,
                        invoice_id=invoice_id,
                        business_id=business_id,
                        event_type="invoice_confirmed",
                        status="completed",
                        message="Invoice confirmed after backend validation passed.",
                        metadata=outbox_metadata,
                        created_at=now,
                    )
                updated_row = conn.execute(
                    """
                    SELECT invoice_id, business_id, payload_json, review_status,
                           confirmed_at, confirmed_by_user_id, validation_json, validated_at
                    FROM invoices
                    WHERE invoice_id = ? AND business_id = ?
                    """,
                    (invoice_id, business_id),
                ).fetchone()
                return self._row_to_invoice_state(updated_row)

    @staticmethod
    def _enqueue_audit_outbox(
        conn: sqlite3.Connection,
        *,
        document_id: str,
        invoice_id: str | None,
        business_id: str | None,
        event_type: str,
        status: str,
        message: str,
        metadata: dict[str, str | int | float | bool | None],
        created_at: str,
    ) -> str:
        outbox_id = str(uuid4())
        event_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO audit_outbox (
                outbox_id, event_id, document_id, invoice_id, business_id,
                event_type, status, message, metadata_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outbox_id,
                event_id,
                document_id,
                invoice_id,
                business_id,
                event_type,
                status,
                message,
                json.dumps(metadata, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
                created_at,
            ),
        )
        return outbox_id

    def pending_audit_outbox(self, business_id: str | None = None) -> list[dict[str, object]]:
        with self.connection(write=False) as conn:
            if business_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM audit_outbox
                    WHERE delivered_at IS NULL AND business_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (business_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM audit_outbox
                    WHERE delivered_at IS NULL
                    ORDER BY created_at ASC, rowid ASC
                    """
                ).fetchall()
        return [dict(row) for row in rows]

    def deliver_pending_audit_events(
        self,
        audit: AuditService | None,
        business_id: str | None = None,
    ) -> int:
        """Deliver pending outbox events to `AuditService` in order, stopping on first error."""
        if audit is None:
            return 0
        delivered_count = 0
        for item in self.pending_audit_outbox(business_id=business_id):
            outbox_id = str(item["outbox_id"])
            try:
                metadata = json.loads(str(item["metadata_json"]))
                audit.record(
                    event_id=str(item["event_id"]),
                    event_type=item["event_type"],  # type: ignore[arg-type]
                    status=item["status"],  # type: ignore[arg-type]
                    message=str(item["message"]),
                    document_id=str(item["document_id"]),
                    invoice_id=item["invoice_id"],  # type: ignore[arg-type]
                    business_id=item["business_id"],  # type: ignore[arg-type]
                    metadata=metadata,
                )
            except Exception as error:
                with self._write_lock:
                    with self.connection(write=True) as conn:
                        conn.execute(
                            """
                            UPDATE audit_outbox
                            SET delivery_attempts = delivery_attempts + 1,
                                last_error = ?
                            WHERE outbox_id = ? AND delivered_at IS NULL
                            """,
                            (str(error)[:500], outbox_id),
                        )
                break
            else:
                delivered_at = utc_now_iso()
                with self._write_lock:
                    with self.connection(write=True) as conn:
                        conn.execute(
                            """
                            UPDATE audit_outbox
                            SET delivered_at = ?,
                                delivery_attempts = delivery_attempts + 1,
                                last_error = NULL
                            WHERE outbox_id = ? AND delivered_at IS NULL
                            """,
                            (delivered_at, outbox_id),
                        )
                delivered_count += 1
        return delivered_count

    @staticmethod
    def _row_to_invoice_state(row: sqlite3.Row) -> InvoiceRecordState:
        validation_raw = row["validation_json"]
        validation = (
            ValidationResponse.model_validate_json(validation_raw)
            if validation_raw
            else None
        )
        return InvoiceRecordState(
            invoice_id=str(row["invoice_id"]),
            business_id=row["business_id"],
            invoice=CanonicalInvoice.model_validate_json(row["payload_json"]),
            review_status=str(row["review_status"]),  # type: ignore[arg-type]
            confirmed_at=(
                datetime.fromisoformat(row["confirmed_at"])
                if row["confirmed_at"]
                else None
            ),
            confirmed_by_user_id=row["confirmed_by_user_id"],
            validation=validation,
            validated_at=(
                datetime.fromisoformat(row["validated_at"])
                if row["validated_at"]
                else None
            ),
        )

    @staticmethod
    def _row_to_document(row: sqlite3.Row) -> DocumentRecord:
        return DocumentRecord(
            document_id=row["document_id"],
            filename=row["filename"],
            media_type=row["media_type"],
            extension=row["extension"],
            size_bytes=row["size_bytes"],
            sha256=row["sha256"],
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
            invoice_id=row["invoice_id"],
            business_id=row["business_id"],
            security_notes=json.loads(row["security_notes_json"]),
        )
