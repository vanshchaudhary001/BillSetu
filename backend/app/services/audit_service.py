from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from app.core.config import settings
from app.schemas.audit import AuditEvent, AuditEventStatus, AuditEventType

AUDIT_DB_FILENAME = "audit_events.sqlite3"
LEGACY_AUDIT_JSON_FILENAME = "audit_events.json"


class AuditIntegrityError(RuntimeError):
    """Raised when the tamper-evident audit hash chain fails verification."""


@dataclass(frozen=True)
class AuditChainStatus:
    valid: bool
    event_count: int
    head_hash: str
    broken_seq: int | None = None
    reason: str | None = None


def compute_event_hash(
    *,
    seq: int,
    event_id: str,
    document_id: str,
    invoice_id: str | None,
    event_type: str,
    status: str,
    message: str,
    created_at: str,
    business_id: str | None,
    metadata: dict[str, str | int | float | bool | None],
    previous_hash: str,
) -> str:
    """Compute a deterministic SHA-256 digest over all fields of an audit event."""
    payload = {
        "seq": seq,
        "event_id": event_id,
        "document_id": document_id,
        "invoice_id": invoice_id,
        "event_type": event_type,
        "status": status,
        "message": message,
        "created_at": created_at,
        "business_id": business_id,
        "metadata": metadata,
        "previous_hash": previous_hash,
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def ensure_audit_schema(connection: sqlite3.Connection) -> None:
    """Create the append-only audit table, indexes, and immutability triggers."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            seq INTEGER PRIMARY KEY,
            event_id TEXT NOT NULL UNIQUE,
            document_id TEXT NOT NULL,
            invoice_id TEXT,
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            business_id TEXT,
            metadata_json TEXT NOT NULL,
            previous_hash TEXT NOT NULL,
            event_hash TEXT NOT NULL UNIQUE
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_document ON audit_events(document_id, business_id, seq)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_invoice ON audit_events(invoice_id, business_id, seq)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_business ON audit_events(business_id, seq)"
    )
    connection.execute(
        """
        CREATE TRIGGER IF NOT EXISTS audit_events_no_update
        BEFORE UPDATE ON audit_events
        BEGIN
            SELECT RAISE(ABORT, 'Audit events are append-only and cannot be updated');
        END
        """
    )
    connection.execute(
        """
        CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
        BEFORE DELETE ON audit_events
        BEGIN
            SELECT RAISE(ABORT, 'Audit events are append-only and cannot be deleted');
        END
        """
    )


def verify_audit_connection(connection: sqlite3.Connection) -> AuditChainStatus:
    """Verify sequential ordering, hash linkage, and per-row SHA-256 digests."""
    rows = connection.execute(
        """
        SELECT seq, event_id, document_id, invoice_id, event_type, status,
               message, created_at, business_id, metadata_json, previous_hash, event_hash
        FROM audit_events
        ORDER BY seq ASC
        """
    ).fetchall()

    expected_seq = 1
    expected_previous_hash = ""
    head_hash = ""

    for row in rows:
        seq = row["seq"]
        if seq != expected_seq:
            return AuditChainStatus(
                valid=False,
                event_count=len(rows),
                head_hash=head_hash,
                broken_seq=seq,
                reason=f"Sequence gap or reordering at seq {seq} (expected {expected_seq})",
            )
        if row["previous_hash"] != expected_previous_hash:
            return AuditChainStatus(
                valid=False,
                event_count=len(rows),
                head_hash=head_hash,
                broken_seq=seq,
                reason=f"Previous hash mismatch at seq {seq}",
            )
        try:
            metadata = json.loads(row["metadata_json"])
            if not isinstance(metadata, dict):
                raise ValueError("metadata_json must decode to an object")
            AuditEvent.model_validate(
                {
                    "event_id": row["event_id"],
                    "document_id": row["document_id"],
                    "invoice_id": row["invoice_id"],
                    "event_type": row["event_type"],
                    "status": row["status"],
                    "message": row["message"],
                    "created_at": row["created_at"],
                    "business_id": row["business_id"],
                    "metadata": metadata,
                }
            )
        except Exception as error:
            return AuditChainStatus(
                valid=False,
                event_count=len(rows),
                head_hash=head_hash,
                broken_seq=seq,
                reason=f"Invalid audit payload at seq {seq}: {error}",
            )

        recomputed = compute_event_hash(
            seq=seq,
            event_id=row["event_id"],
            document_id=row["document_id"],
            invoice_id=row["invoice_id"],
            event_type=row["event_type"],
            status=row["status"],
            message=row["message"],
            created_at=row["created_at"],
            business_id=row["business_id"],
            metadata=metadata,
            previous_hash=row["previous_hash"],
        )
        if row["event_hash"] != recomputed:
            return AuditChainStatus(
                valid=False,
                event_count=len(rows),
                head_hash=head_hash,
                broken_seq=seq,
                reason=f"Digest mismatch at seq {seq}",
            )

        expected_seq += 1
        expected_previous_hash = row["event_hash"]
        head_hash = row["event_hash"]

    return AuditChainStatus(valid=True, event_count=len(rows), head_hash=head_hash)


class AuditService:
    """SQLite-backed append-only, hash-chained audit trail.

    Audit writes are best-effort for callers using `record_safely` so a logging
    failure cannot change or mask a business outcome. Every event carries the
    owning `business_id` when known; legacy unowned events keep `business_id = None`
    and are never retroactively assigned.
    """

    def __init__(self, database_path: str | Path | None = None) -> None:
        data_dir = Path(settings.storage_root).parent
        self._db_path = Path(database_path) if database_path is not None else data_dir / AUDIT_DB_FILENAME
        self._legacy_json_path = self._db_path.parent / LEGACY_AUDIT_JSON_FILENAME
        self._write_lock = threading.RLock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        if self._legacy_json_path.exists():
            from app.storage.migrations import migrate_audit_json_to_sqlite

            migrate_audit_json_to_sqlite(self._legacy_json_path, self._db_path)

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self._db_path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._write_lock:
            connection = sqlite3.connect(
                self._db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            try:
                connection.execute("PRAGMA busy_timeout = 30000")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("BEGIN IMMEDIATE")
                ensure_audit_schema(connection)
                connection.execute("COMMIT")
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                connection.close()

    def record(
        self,
        *,
        event_type: AuditEventType,
        status: AuditEventStatus,
        message: str,
        document_id: str,
        invoice_id: str | None = None,
        business_id: str | None = None,
        metadata: dict[str, str | int | float | bool | None] | None = None,
        event_id: str | None = None,
    ) -> AuditEvent:
        normalized_metadata = dict(metadata or {})
        with self._write_lock:
            with self._connection(write=True) as connection:
                if event_id is not None:
                    existing = connection.execute(
                        """
                        SELECT seq, event_id, document_id, invoice_id, event_type, status,
                               message, created_at, business_id, metadata_json, event_hash
                        FROM audit_events
                        WHERE event_id = ?
                        LIMIT 1
                        """,
                        (event_id,),
                    ).fetchone()
                    if existing is not None:
                        return self._row_to_event(existing)

                last_row = connection.execute(
                    """
                    SELECT seq, event_id, document_id, invoice_id, event_type, status,
                           message, created_at, business_id, metadata_json, event_hash
                    FROM audit_events
                    ORDER BY seq DESC
                    LIMIT 1
                    """
                ).fetchone()

                if (
                    event_id is None
                    and last_row is not None
                    and self._row_matches_repeat(
                        last_row,
                        event_type=event_type,
                        status=status,
                        document_id=document_id,
                        invoice_id=invoice_id,
                        business_id=business_id,
                    )
                ):
                    return self._row_to_event(last_row)

                next_seq = 1 if last_row is None else int(last_row["seq"]) + 1
                previous_hash = "" if last_row is None else str(last_row["event_hash"])
                resolved_event_id = event_id or str(uuid4())
                created_at_dt = datetime.now(timezone.utc)
                created_at_str = created_at_dt.isoformat(timespec="microseconds")
                metadata_json = json.dumps(
                    normalized_metadata,
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                event_hash = compute_event_hash(
                    seq=next_seq,
                    event_id=resolved_event_id,
                    document_id=document_id,
                    invoice_id=invoice_id,
                    event_type=event_type,
                    status=status,
                    message=message,
                    created_at=created_at_str,
                    business_id=business_id,
                    metadata=normalized_metadata,
                    previous_hash=previous_hash,
                )

                connection.execute(
                    """
                    INSERT INTO audit_events (
                        seq, event_id, document_id, invoice_id, event_type, status,
                        message, created_at, business_id, metadata_json, previous_hash, event_hash
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_seq,
                        resolved_event_id,
                        document_id,
                        invoice_id,
                        event_type,
                        status,
                        message,
                        created_at_str,
                        business_id,
                        metadata_json,
                        previous_hash,
                        event_hash,
                    ),
                )

                return AuditEvent(
                    event_id=resolved_event_id,
                    document_id=document_id,
                    invoice_id=invoice_id,
                    event_type=event_type,
                    status=status,
                    message=message,
                    created_at=created_at_dt,
                    business_id=business_id,
                    metadata=normalized_metadata,
                )

    def verify_chain(self) -> AuditChainStatus:
        """Verify the entire stored audit hash chain without modifying records."""
        with self._connection(write=False) as connection:
            return verify_audit_connection(connection)

    def assert_chain_valid(self) -> AuditChainStatus:
        """Verify the audit chain and raise `AuditIntegrityError` on tampering."""
        status = self.verify_chain()
        if not status.valid:
            raise AuditIntegrityError(status.reason or "Audit hash chain verification failed")
        return status

    def list_for_document(
        self, document_id: str, business_id: str | None
    ) -> list[AuditEvent]:
        """List a document's audit events in an explicit ownership scope.

        ``None`` remains an intentional way for legacy/internal callers to
        inspect unowned events. It is deliberately not a default: callers of
        business-owned reads must make their scope explicit.
        """
        with self._connection(write=False) as connection:
            self._assert_valid_connection(connection)
            rows = connection.execute(
                """
                SELECT event_id, document_id, invoice_id, event_type, status,
                       message, created_at, business_id, metadata_json
                FROM audit_events
                WHERE document_id = ? AND business_id IS ?
                ORDER BY seq ASC
                """,
                (document_id, business_id),
            ).fetchall()
        return self._ordered(self._row_to_event(row) for row in rows)

    def list_for_invoice(
        self, invoice_id: str, business_id: str | None
    ) -> list[AuditEvent]:
        """List an invoice's audit events in an explicit ownership scope."""
        with self._connection(write=False) as connection:
            self._assert_valid_connection(connection)
            rows = connection.execute(
                """
                SELECT event_id, document_id, invoice_id, event_type, status,
                       message, created_at, business_id, metadata_json
                FROM audit_events
                WHERE invoice_id = ? AND business_id IS ?
                ORDER BY seq ASC
                """,
                (invoice_id, business_id),
            ).fetchall()
        return self._ordered(self._row_to_event(row) for row in rows)

    def list_for_business(self, business_id: str) -> list[AuditEvent]:
        """Owned events only; legacy events (business_id None) are excluded."""
        if not business_id:
            return []
        with self._connection(write=False) as connection:
            self._assert_valid_connection(connection)
            rows = connection.execute(
                """
                SELECT event_id, document_id, invoice_id, event_type, status,
                       message, created_at, business_id, metadata_json
                FROM audit_events
                WHERE business_id = ?
                ORDER BY seq ASC
                """,
                (business_id,),
            ).fetchall()
        return self._ordered(self._row_to_event(row) for row in rows)

    @staticmethod
    def _assert_valid_connection(connection: sqlite3.Connection) -> None:
        status = verify_audit_connection(connection)
        if not status.valid:
            raise AuditIntegrityError(status.reason or "Audit hash chain verification failed")

    @staticmethod
    def _ordered(events) -> list[AuditEvent]:
        return sorted(events, key=lambda event: event.created_at)

    @staticmethod
    def _row_matches_repeat(
        row: sqlite3.Row,
        *,
        event_type: AuditEventType,
        status: AuditEventStatus,
        document_id: str,
        invoice_id: str | None,
        business_id: str | None,
    ) -> bool:
        return (
            row["event_type"] == event_type
            and row["status"] == status
            and row["document_id"] == document_id
            and row["invoice_id"] == invoice_id
            and row["business_id"] == business_id
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> AuditEvent:
        return AuditEvent(
            event_id=row["event_id"],
            document_id=row["document_id"],
            invoice_id=row["invoice_id"],
            event_type=row["event_type"],
            status=row["status"],
            message=row["message"],
            created_at=datetime.fromisoformat(row["created_at"]),
            business_id=row["business_id"],
            metadata=json.loads(row["metadata_json"]),
        )


def record_safely(
    audit: AuditService | None,
    *,
    event_type: AuditEventType,
    status: AuditEventStatus,
    message: str,
    document_id: str,
    invoice_id: str | None = None,
    business_id: str | None = None,
    metadata: dict[str, str | int | float | bool | None] | None = None,
) -> AuditEvent | None:
    """Record an event without letting audit failure affect the workflow."""
    if audit is None:
        return None
    try:
        return audit.record(
            event_type=event_type,
            status=status,
            message=message,
            document_id=document_id,
            invoice_id=invoice_id,
            business_id=business_id,
            metadata=metadata,
        )
    except Exception as error:
        print(f"AUDIT ERROR: {type(error).__name__}: {error}", flush=True)
        return None
