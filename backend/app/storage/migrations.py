"""Deterministic, idempotent migration of JSON application records to SQLite."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.schemas.audit import AuditEvent
from app.schemas.documents import DocumentRecord
from app.schemas.invoice import CanonicalInvoice
from app.services.audit_service import (
    AUDIT_DB_FILENAME,
    AuditIntegrityError,
    compute_event_hash,
    ensure_audit_schema,
    verify_audit_connection,
)
from app.storage.invoice_records import (
    SCHEMA_VERSION,
    parse_invoice_payload,
)
from app.storage.json_store import read_json, write_json_atomic
from app.storage.records_store import (
    RECORDS_DB_FILENAME,
    ensure_records_schema,
    resolve_data_dir,
    resolve_safe_storage_path,
    resolve_storage_root,
    utc_now_iso,
)

MARKER_FILENAME = "storage_schema.json"
BACKUP_SUFFIX = ".pre-ownership.bak"
SQLITE_BACKUP_SUFFIX = ".pre-sqlite.bak"
INVOICES_FILENAME = "invoices.json"
DOCUMENTS_FILENAME = "documents.json"
AUDIT_FILENAME = "audit_events.json"


class MigrationConflictError(RuntimeError):
    """Raised when an existing SQLite record conflicts with a JSON source record."""


@dataclass(frozen=True)
class MigrationReport:
    data_dir: Path
    applied: bool
    migrated_files: tuple[str, ...]


def storage_data_dir() -> Path:
    """Directory holding application records for the configured storage."""
    return resolve_data_dir()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _copy_atomic(src: Path, dst: Path) -> None:
    data = src.read_bytes()
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst.parent,
            prefix=f".{dst.name}-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            temp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            if hasattr(os, "fsync"):
                os.fsync(tmp.fileno())
        os.replace(temp_path, dst)
        temp_path = None
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass


def _load_json_rejecting_duplicate_keys(path: Path) -> Any:
    def no_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"Duplicate JSON key {key!r} in {path.name}")
            obj[key] = value
        return obj

    with path.open("r", encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=no_duplicate_pairs)


def _ensure_verified_backup(
    source_path: Path,
    *,
    source_sha256: str,
) -> tuple[Path, str]:
    """Create or verify a backup of `source_path`, never reusing a stale backup."""
    default_backup = source_path.with_name(source_path.name + SQLITE_BACKUP_SUFFIX)
    if not default_backup.exists():
        _copy_atomic(source_path, default_backup)
        return default_backup, source_sha256

    existing_sha = _sha256_bytes(default_backup.read_bytes())
    if existing_sha == source_sha256:
        return default_backup, existing_sha

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    fresh_backup = source_path.with_name(f"{source_path.name}.pre-sqlite.{stamp}.bak")
    _copy_atomic(source_path, fresh_backup)
    return fresh_backup, source_sha256


def migrate_persistent_storage(data_dir: Path) -> MigrationReport:
    """Bring JSON records in `data_dir` to the SQLite-backed layout."""
    data_dir = Path(data_dir)
    if not data_dir.exists():
        return MigrationReport(data_dir=data_dir, applied=False, migrated_files=())

    migrated: list[str] = []

    invoices_path = data_dir / INVOICES_FILENAME
    documents_path = data_dir / DOCUMENTS_FILENAME

    if invoices_path.exists():
        payload = read_json(invoices_path, {})
        if _invoices_need_migration(payload):
            _backup(invoices_path)

    if documents_path.exists():
        payload = read_json(documents_path, {})
        if _records_need_ownership(payload, container="record"):
            _backup(documents_path)

    if invoices_path.exists() or documents_path.exists():
        migrated.extend(migrate_records_json_to_sqlite(data_dir))

    audit_path = data_dir / AUDIT_FILENAME
    if audit_path.exists():
        payload = read_json(audit_path, [])
        if _records_need_ownership(payload):
            _backup(audit_path)
        if migrate_audit_json_to_sqlite(audit_path, data_dir / AUDIT_DB_FILENAME):
            migrated.append(AUDIT_FILENAME)

    marker_path = data_dir / MARKER_FILENAME
    if migrated or (
        not marker_path.exists()
        and (
            (data_dir / RECORDS_DB_FILENAME).exists()
            or (data_dir / AUDIT_DB_FILENAME).exists()
        )
    ):
        write_json_atomic(
            marker_path,
            {
                "schema_version": SCHEMA_VERSION,
                "migrated_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                "migrated_files": migrated,
            },
        )

    return MigrationReport(
        data_dir=data_dir,
        applied=bool(migrated),
        migrated_files=tuple(migrated),
    )


def migrate_records_json_to_sqlite(
    data_dir: Path,
    *,
    storage_root: Path | None = None,
) -> list[str]:
    """Idempotently migrate `invoices.json` and `documents.json` to `records.sqlite3`."""
    data_dir = Path(data_dir)
    invoices_path = data_dir / INVOICES_FILENAME
    documents_path = data_dir / DOCUMENTS_FILENAME
    if not invoices_path.exists() and not documents_path.exists():
        return []

    effective_storage_root = (
        resolve_storage_root(storage_root)
        if storage_root is not None
        else (data_dir / "private-documents").resolve()
    )
    db_path = data_dir / RECORDS_DB_FILENAME

    parsed_invoices: dict[str, tuple[str | None, CanonicalInvoice]] = {}
    parsed_documents: dict[str, tuple[DocumentRecord, Path]] = {}
    backups_to_record: list[tuple[str, str, int, Path, str]] = []
    migrated_files: list[str] = []

    if invoices_path.exists():
        raw_bytes = invoices_path.read_bytes()
        source_sha = _sha256_bytes(raw_bytes)
        raw_payload = _load_json_rejecting_duplicate_keys(invoices_path)
        normalized_invoices = parse_invoice_payload(raw_payload)
        for invoice_id, entry in normalized_invoices.items():
            validated_inv = CanonicalInvoice.model_validate(entry["invoice"])
            parsed_invoices[invoice_id] = (entry["business_id"], validated_inv)
        backup_path, backup_sha = _ensure_verified_backup(
            invoices_path, source_sha256=source_sha
        )
        backups_to_record.append(
            (INVOICES_FILENAME, source_sha, len(parsed_invoices), backup_path, backup_sha)
        )
        migrated_files.append(INVOICES_FILENAME)

    if documents_path.exists():
        raw_bytes = documents_path.read_bytes()
        source_sha = _sha256_bytes(raw_bytes)
        raw_payload = _load_json_rejecting_duplicate_keys(documents_path)
        if not isinstance(raw_payload, dict):
            raise ValueError("Document persistence must contain an object")
        for document_id, entry in raw_payload.items():
            if not isinstance(entry, dict) or "record" not in entry or "storage_path" not in entry:
                raise ValueError(f"Malformed document record for {document_id!r}")
            record_dict = dict(entry["record"])
            record_dict.setdefault("business_id", None)
            validated_doc = DocumentRecord.model_validate(record_dict)
            if validated_doc.document_id != document_id:
                raise ValueError(
                    f"Document key {document_id!r} mismatches record.document_id {validated_doc.document_id!r}"
                )
            safe_path = resolve_safe_storage_path(effective_storage_root, entry["storage_path"])
            parsed_documents[document_id] = (validated_doc, safe_path)
        backup_path, backup_sha = _ensure_verified_backup(
            documents_path, source_sha256=source_sha
        )
        backups_to_record.append(
            (DOCUMENTS_FILENAME, source_sha, len(parsed_documents), backup_path, backup_sha)
        )
        migrated_files.append(DOCUMENTS_FILENAME)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        db_path,
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")

    run_id = str(uuid4())
    started_at = utc_now_iso()

    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("BEGIN IMMEDIATE")
        ensure_records_schema(conn)
        conn.execute(
            """
            INSERT INTO migration_runs (run_id, started_at, status)
            VALUES (?, ?, 'started')
            """,
            (run_id, started_at),
        )
        for source_name, source_sha, count, backup_path, backup_sha in backups_to_record:
            conn.execute(
                """
                INSERT INTO migration_backups (
                    backup_id, source_name, source_sha256, record_count,
                    backup_path, backup_sha256, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (str(uuid4()), source_name, source_sha, count, str(backup_path), backup_sha, utc_now_iso()),
            )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()
        raise

    try:
        conn.execute("BEGIN IMMEDIATE")

        # Preflight: validate all document.invoice_id references against
        # source invoices + existing SQLite invoices before mutating anything.
        existing_invoices = {
            row["invoice_id"]: row["business_id"]
            for row in conn.execute("SELECT invoice_id, business_id FROM invoices").fetchall()
        }
        known_invoices = dict(existing_invoices)
        for inv_id, (biz_id, _) in parsed_invoices.items():
            known_invoices[inv_id] = biz_id

        for doc_id, (doc_record, _) in parsed_documents.items():
            if doc_record.invoice_id is not None:
                if doc_record.invoice_id not in known_invoices:
                    raise MigrationConflictError(
                        f"Document {doc_id!r} references missing invoice {doc_record.invoice_id!r}"
                    )
                inv_biz = known_invoices[doc_record.invoice_id]
                if doc_record.business_id is not None and inv_biz != doc_record.business_id:
                    raise MigrationConflictError(
                        f"Document {doc_id!r} (business {doc_record.business_id!r}) references cross-business invoice {doc_record.invoice_id!r} (business {inv_biz!r})"
                    )

        invoices_inserted = 0
        for invoice_id, (business_id, invoice) in sorted(parsed_invoices.items()):
            existing = conn.execute(
                "SELECT business_id, payload_json FROM invoices WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchone()
            new_payload_dump = invoice.model_dump(mode="json")
            if existing is not None:
                existing_payload = json.loads(existing["payload_json"])
                if existing["business_id"] != business_id or existing_payload != new_payload_dump:
                    raise MigrationConflictError(
                        f"Conflicting existing invoice record for {invoice_id!r}"
                    )
                continue
            now = utc_now_iso()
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
                    json.dumps(new_payload_dump, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            invoices_inserted += 1

        documents_inserted = 0
        for document_id, (doc, safe_path) in sorted(parsed_documents.items()):
            stored_rel = safe_path.name if safe_path.parent == effective_storage_root else str(safe_path)
            existing = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            if existing is not None:
                existing_safe = resolve_safe_storage_path(effective_storage_root, existing["storage_path"])
                same = (
                    existing["business_id"] == doc.business_id
                    and existing["sha256"] == doc.sha256
                    and existing["status"] == doc.status
                    and existing["invoice_id"] == doc.invoice_id
                    and existing["created_at"] == doc.created_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
                    and existing_safe == safe_path
                )
                if not same:
                    raise MigrationConflictError(
                        f"Conflicting existing document record for {document_id!r}"
                    )
                continue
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
                    doc.document_id,
                    doc.business_id,
                    doc.filename,
                    doc.media_type,
                    doc.extension,
                    doc.size_bytes,
                    doc.sha256,
                    doc.status,
                    doc.created_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                    doc.invoice_id,
                    json.dumps(doc.security_notes, ensure_ascii=False),
                    stored_rel,
                ),
            )
            documents_inserted += 1

        conn.execute("COMMIT")

        # Verification stage before removing source JSON files.
        conn.execute("BEGIN")
        integrity = conn.execute("PRAGMA integrity_check(1)").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {integrity}")
        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise RuntimeError("SQLite foreign_key_check detected violations after migration")

        for inv_id, (biz_id, _) in parsed_invoices.items():
            row = conn.execute(
                "SELECT business_id FROM invoices WHERE invoice_id = ?",
                (inv_id,),
            ).fetchone()
            if row is None or row["business_id"] != biz_id:
                raise RuntimeError(f"Verification failed for migrated invoice {inv_id!r}")

        for doc_id, (doc, _) in parsed_documents.items():
            row = conn.execute(
                "SELECT business_id, invoice_id FROM documents WHERE document_id = ?",
                (doc_id,),
            ).fetchone()
            if row is None or row["business_id"] != doc.business_id or row["invoice_id"] != doc.invoice_id:
                raise RuntimeError(f"Verification failed for migrated document {doc_id!r}")

        conn.execute("COMMIT")

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE migration_runs
            SET completed_at = ?, status = 'completed',
                invoices_migrated = ?, documents_migrated = ?
            WHERE run_id = ?
            """,
            (utc_now_iso(), invoices_inserted, documents_inserted, run_id),
        )
        conn.execute("COMMIT")
    except Exception as error:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE migration_runs
                SET completed_at = ?, status = 'failed', error_detail = ?
                WHERE run_id = ?
                """,
                (utc_now_iso(), f"{type(error).__name__}: {error}", run_id),
            )
            conn.execute("COMMIT")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    if invoices_path.exists():
        invoices_path.unlink()
    if documents_path.exists():
        documents_path.unlink()

    return migrated_files


def _backup(path: Path) -> None:
    backup_path = path.with_name(path.name + BACKUP_SUFFIX)
    if not backup_path.exists():
        shutil.copy2(path, backup_path)


def _invoices_need_migration(payload: Any) -> bool:
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return True
    records = payload.get("records")
    if not isinstance(records, dict):
        return True
    return any(
        not isinstance(entry, dict) or "business_id" not in entry
        for entry in records.values()
    )


def _records_need_ownership(
    payload: Any, *, container: str | None = None
) -> bool:
    if container is not None:
        if not isinstance(payload, dict):
            raise ValueError("Document persistence must contain an object")
        entries = [entry.get(container) for entry in payload.values()]
    else:
        if not isinstance(payload, list):
            raise ValueError("Audit persistence must contain a list")
        entries = payload
    return any(
        not isinstance(entry, dict) or "business_id" not in entry for entry in entries
    )


def migrate_audit_json_to_sqlite(audit_json_path: Path, audit_db_path: Path) -> bool:
    """Idempotently migrate `audit_events.json` into hash-chained SQLite storage."""
    audit_json_path = Path(audit_json_path)
    audit_db_path = Path(audit_db_path)
    if not audit_json_path.exists():
        return False

    payload = read_json(audit_json_path, [])
    if not isinstance(payload, list):
        raise ValueError("Audit persistence must contain a list")

    backup_path = audit_json_path.with_name(audit_json_path.name + SQLITE_BACKUP_SUFFIX)
    if not backup_path.exists():
        shutil.copy2(audit_json_path, backup_path)

    normalized: list[tuple[AuditEvent, str]] = []
    for raw in payload:
        if not isinstance(raw, dict):
            raise ValueError("Each audit entry must be a JSON object")
        candidate = dict(raw)
        candidate.setdefault("business_id", None)
        if not candidate.get("event_id"):
            candidate["event_id"] = str(uuid4())
        raw_created_at = candidate.get("created_at")
        if isinstance(raw_created_at, str) and raw_created_at.strip():
            datetime.fromisoformat(raw_created_at)
            created_at_str = raw_created_at
        else:
            created_at_str = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            candidate["created_at"] = created_at_str
        candidate.setdefault("metadata", {})
        validated = AuditEvent.model_validate(candidate)
        normalized.append((validated, created_at_str))

    audit_db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        audit_db_path,
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 30000")
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("BEGIN IMMEDIATE")
        ensure_audit_schema(connection)

        existing_ids = {
            row["event_id"]
            for row in connection.execute("SELECT event_id FROM audit_events").fetchall()
        }
        last_row = connection.execute(
            "SELECT seq, event_hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        last_seq = 0 if last_row is None else int(last_row["seq"])
        last_hash = "" if last_row is None else str(last_row["event_hash"])

        for event, created_at_str in normalized:
            if event.event_id in existing_ids:
                continue
            last_seq += 1
            metadata_json = json.dumps(
                event.metadata,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            event_hash = compute_event_hash(
                seq=last_seq,
                event_id=event.event_id,
                document_id=event.document_id,
                invoice_id=event.invoice_id,
                event_type=event.event_type,
                status=event.status,
                message=event.message,
                created_at=created_at_str,
                business_id=event.business_id,
                metadata=event.metadata,
                previous_hash=last_hash,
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
                    last_seq,
                    event.event_id,
                    event.document_id,
                    event.invoice_id,
                    event.event_type,
                    event.status,
                    event.message,
                    created_at_str,
                    event.business_id,
                    metadata_json,
                    last_hash,
                    event_hash,
                ),
            )
            last_hash = event_hash
            existing_ids.add(event.event_id)

        connection.execute("COMMIT")

        connection.execute("BEGIN")
        status = verify_audit_connection(connection)
        if not status.valid:
            connection.execute("ROLLBACK")
            raise AuditIntegrityError(status.reason or "Migrated audit chain verification failed")

        migrated_ids = [
            row["event_id"]
            for row in connection.execute("SELECT event_id FROM audit_events ORDER BY seq ASC").fetchall()
        ]
        expected_ids = [event.event_id for event, _ in normalized]
        it = iter(migrated_ids)
        if not all(eid in it for eid in expected_ids):
            connection.execute("ROLLBACK")
            raise AuditIntegrityError("Migrated audit events failed order/completeness check")
        connection.execute("COMMIT")
    except Exception:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        connection.close()

    audit_json_path.unlink()
    return True
