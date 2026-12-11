import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import settings
from app.main import app
from app.schemas.documents import DocumentRecord
from app.schemas.invoice import CanonicalInvoice
from app.services.audit_service import AuditService
from app.services.document_service import DocumentService
from app.services.extraction_service import ExtractionService
from app.services.validation_engine import ValidationEngine
from app.storage.migrations import MigrationConflictError, migrate_records_json_to_sqlite
from app.storage.records_store import (
    BACKEND_ROOT,
    RecordsStore,
    resolve_safe_storage_path,
    resolve_storage_root,
)


def _png_upload() -> UploadFile:
    image = Image.new("RGB", (24, 24), "white")
    stream = BytesIO()
    image.save(stream, format="PNG")
    stream.seek(0)
    return UploadFile(file=stream, filename="bill.png", headers={"content-type": "image/png"})


def _sample_invoice(number: str = "INV-001") -> CanonicalInvoice:
    return CanonicalInvoice(invoice_number=number, invoice_date=date(2026, 10, 14))


def _sample_doc(
    document_id: str = "doc-1",
    business_id: str | None = "biz-a",
    invoice_id: str | None = None,
    status: str = "uploaded",
    storage_path: str = "file.pdf",
) -> tuple[DocumentRecord, str]:
    rec = DocumentRecord(
        document_id=document_id,
        filename="file.pdf",
        media_type="application/pdf",
        extension=".pdf",
        size_bytes=12,
        sha256="a" * 64,
        status=status,
        created_at=datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc),
        invoice_id=invoice_id,
        business_id=business_id,
    )
    return rec, storage_path


class FakeGemini:
    def extract(self, data: bytes, mime_type: str) -> CanonicalInvoice:
        return _sample_invoice("INV-EXTRACTED")


# --------------------------------------------------------------------------
# Database & Dual Foreign-Key Relationships
# --------------------------------------------------------------------------


def test_schema_enforces_foreign_keys_and_wal_mode(tmp_path):
    store = RecordsStore(storage_root=tmp_path / "private-documents")
    with store.connection(write=False) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_dual_foreign_keys_isolate_businesses_and_protect_legacy_references(tmp_path):
    store = RecordsStore(storage_root=tmp_path / "private-documents")
    store.insert_invoice("inv-a", _sample_invoice("A-1"), "biz-a")
    store.insert_invoice("inv-b", _sample_invoice("B-1"), "biz-b")

    # 1. Business A doc -> Business A invoice: accepted.
    doc_a, path_a = _sample_doc("doc-a", "biz-a", "inv-a", status="extracted")
    store.insert_document(doc_a, path_a)

    # 2. Business A doc -> Business B invoice: rejected.
    doc_cross, path_cross = _sample_doc("doc-cross", "biz-a", "inv-b", status="extracted")
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_document(doc_cross, path_cross)

    # 3. Legacy unowned doc (business_id=NULL) -> existing invoice: accepted.
    doc_legacy, path_legacy = _sample_doc("doc-legacy", None, "inv-b", status="extracted")
    store.insert_document(doc_legacy, path_legacy)

    # 4. Deleting invoice referenced by owned document: rejected.
    with pytest.raises(sqlite3.IntegrityError):
        with store.connection(write=True) as conn:
            conn.execute("DELETE FROM invoices WHERE invoice_id = 'inv-a'")

    # 5. Deleting invoice referenced by legacy document: rejected.
    with pytest.raises(sqlite3.IntegrityError):
        with store.connection(write=True) as conn:
            conn.execute("DELETE FROM invoices WHERE invoice_id = 'inv-b'")

    # 6. Ownership remains unchanged after rejected deletions.
    assert store.get_document("doc-a")[0].business_id == "biz-a"
    assert store.get_document("doc-legacy")[0].business_id is None


# --------------------------------------------------------------------------
# Migration, Backup Integrity, Conflicts & Broken References
# --------------------------------------------------------------------------


def test_migration_on_fresh_dir_is_noop(tmp_path):
    assert migrate_records_json_to_sqlite(tmp_path) == []
    assert not (tmp_path / "records.sqlite3").exists()


def test_migration_records_backups_runs_and_handles_stale_backup(tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    doc_dict = _sample_doc("doc-1", "biz-a", "inv-1", status="extracted")[0].model_dump(mode="json")
    inv_dict = _sample_invoice("INV-1").model_dump(mode="json")

    (tmp_path / "invoices.json").write_text(
        json.dumps({"schema_version": 2, "records": {"inv-1": {"business_id": "biz-a", "invoice": inv_dict}}}),
        encoding="utf-8",
    )
    (tmp_path / "documents.json").write_text(
        json.dumps({"doc-1": {"record": doc_dict, "storage_path": str(storage_root / "file.pdf")}}),
        encoding="utf-8",
    )
    # Seed a stale backup with mismatched content.
    (tmp_path / "invoices.json.pre-sqlite.bak").write_text('{"stale": true}', encoding="utf-8")

    migrated = migrate_records_json_to_sqlite(tmp_path, storage_root=storage_root)
    assert set(migrated) == {"invoices.json", "documents.json"}
    assert not (tmp_path / "invoices.json").exists()
    assert not (tmp_path / "documents.json").exists()

    # Stale backup was preserved untouched and a timestamped backup was created.
    assert (tmp_path / "invoices.json.pre-sqlite.bak").read_text(encoding="utf-8") == '{"stale": true}'
    timestamped = list(tmp_path.glob("invoices.json.pre-sqlite.*.bak"))
    assert len(timestamped) == 1

    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        runs = conn.execute("SELECT status, invoices_migrated, documents_migrated FROM migration_runs").fetchall()
        backups = conn.execute("SELECT source_name, record_count FROM migration_backups").fetchall()
    assert len(runs) == 1 and runs[0]["status"] == "completed"
    assert runs[0]["invoices_migrated"] == 1 and runs[0]["documents_migrated"] == 1
    assert {b["source_name"] for b in backups} == {"invoices.json", "documents.json"}


def test_migration_rejects_duplicate_json_keys_and_malformed_json(tmp_path):
    (tmp_path / "invoices.json").write_text('{"a": {}, "a": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        migrate_records_json_to_sqlite(tmp_path)
    assert (tmp_path / "invoices.json").exists()

    (tmp_path / "invoices.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        migrate_records_json_to_sqlite(tmp_path)
    assert (tmp_path / "invoices.json").exists()


def test_migration_rejects_missing_and_cross_business_invoice_references(tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    doc_dict = _sample_doc("doc-broken", "biz-a", "missing-inv", status="extracted")[0].model_dump(mode="json")
    (tmp_path / "documents.json").write_text(
        json.dumps({"doc-broken": {"record": doc_dict, "storage_path": str(storage_root / "file.pdf")}}),
        encoding="utf-8",
    )

    with pytest.raises(MigrationConflictError, match="missing invoice 'missing-inv'"):
        migrate_records_json_to_sqlite(tmp_path, storage_root=storage_root)
    assert (tmp_path / "documents.json").exists()

    # Cross-business reference
    inv_dict = _sample_invoice("INV-B").model_dump(mode="json")
    (tmp_path / "invoices.json").write_text(
        json.dumps({"schema_version": 2, "records": {"inv-b": {"business_id": "biz-b", "invoice": inv_dict}}}),
        encoding="utf-8",
    )
    doc_cross = _sample_doc("doc-cross", "biz-a", "inv-b", status="extracted")[0].model_dump(mode="json")
    (tmp_path / "documents.json").write_text(
        json.dumps({"doc-cross": {"record": doc_cross, "storage_path": str(storage_root / "file.pdf")}}),
        encoding="utf-8",
    )

    with pytest.raises(MigrationConflictError, match="cross-business invoice"):
        migrate_records_json_to_sqlite(tmp_path, storage_root=storage_root)
    assert (tmp_path / "documents.json").exists()
    assert (tmp_path / "invoices.json").exists()


def test_migration_aborts_on_conflicting_existing_sqlite_record_and_recovers_interrupted_run(tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    store = RecordsStore(storage_root=storage_root)
    store.insert_invoice("inv-1", _sample_invoice("ORIGINAL"), "biz-a")

    # Interrupted recovery: matching content succeeds and removes JSON.
    (tmp_path / "invoices.json").write_text(
        json.dumps({"schema_version": 2, "records": {"inv-1": {"business_id": "biz-a", "invoice": _sample_invoice("ORIGINAL").model_dump(mode="json")}}}),
        encoding="utf-8",
    )
    migrate_records_json_to_sqlite(tmp_path, storage_root=storage_root)
    assert not (tmp_path / "invoices.json").exists()

    # Conflicting content: aborts and preserves JSON.
    (tmp_path / "invoices.json").write_text(
        json.dumps({"schema_version": 2, "records": {"inv-1": {"business_id": "biz-a", "invoice": _sample_invoice("CONFLICT").model_dump(mode="json")}}}),
        encoding="utf-8",
    )
    with pytest.raises(MigrationConflictError, match="Conflicting existing invoice"):
        migrate_records_json_to_sqlite(tmp_path, storage_root=storage_root)
    assert (tmp_path / "invoices.json").exists()
    assert store.get_invoice("inv-1")[0].invoice_number == "ORIGINAL"


# --------------------------------------------------------------------------
# Path Security (CWD Independence, Traversal, Symlink Escapes)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("workdir", [BACKEND_ROOT, BACKEND_ROOT.parent, None])
def test_relative_storage_path_resolution_is_cwd_independent(monkeypatch, tmp_path, workdir):
    monkeypatch.chdir(tmp_path if workdir is None else workdir)
    monkeypatch.setattr(settings, "storage_root", ".data/private-documents")

    root = resolve_storage_root()
    assert root == (BACKEND_ROOT / ".data" / "private-documents").resolve()
    resolved = resolve_safe_storage_path(".data/private-documents", ".data\\private-documents\\sample.jpg")
    assert resolved == root / "sample.jpg"


def test_storage_path_rejects_traversal_outside_absolute_and_symlink_escape(tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)

    # Valid absolute path inside storage_root
    valid = resolve_safe_storage_path(storage_root, storage_root / "ok.pdf")
    assert valid == (storage_root / "ok.pdf").resolve()

    # .. traversal
    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_storage_path(storage_root, storage_root / ".." / "auth.sqlite3")

    # Outside absolute path
    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_storage_path(storage_root, tmp_path / "outside.pdf")

    # Symlink escape (best-effort if OS permits symlink creation)
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")
    link_path = storage_root / "escape.pdf"
    try:
        os.symlink(outside_file, link_path)
    except OSError:
        pytest.skip("OS does not permit unprivileged symlink creation")

    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_storage_path(storage_root, link_path)


def test_storage_path_rejects_simulated_symlink_escape(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-secret.pdf"
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "symlink-escape.pdf":
            return outside
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_storage_path(storage_root, storage_root / "symlink-escape.pdf")


# --------------------------------------------------------------------------
# Persistence, Failure Cleanup & Concurrency
# --------------------------------------------------------------------------


def test_upload_cleans_up_binary_file_when_metadata_insert_fails(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    monkeypatch.setattr(settings, "storage_root", str(storage_root))
    service = DocumentService()

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("db write failed")

    monkeypatch.setattr(service.store, "insert_document", boom)

    with pytest.raises(sqlite3.OperationalError, match="db write failed"):
        asyncio.run(service.upload(_png_upload(), business_id="biz-a"))

    assert list(storage_root.iterdir()) == []


def test_extraction_rolls_back_atomically_and_persists_across_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "private-documents"))
    audit = AuditService()
    documents = DocumentService(audit=audit)
    pipeline = ExtractionService(documents, FakeGemini(), ValidationEngine(), audit=audit)

    uploaded = asyncio.run(documents.upload(_png_upload(), business_id="biz-a"))
    updated_doc, invoice_id, _ = pipeline.extract(uploaded.document_id, business_id="biz-a")
    assert updated_doc.status == "extracted"
    assert updated_doc.invoice_id == invoice_id

    restarted_docs = DocumentService()
    restarted_ext = ExtractionService(restarted_docs, FakeGemini(), ValidationEngine())
    assert restarted_docs.get_owned(uploaded.document_id, "biz-a").invoice_id == invoice_id
    assert restarted_ext.invoice_owned(invoice_id, "biz-a").invoice_number == "INV-EXTRACTED"


def test_concurrent_document_inserts_succeed(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "private-documents"))
    store = RecordsStore()

    def worker(i: int) -> str:
        rec, path = _sample_doc(f"doc-{i}", f"biz-{i % 2}", storage_path=f"file-{i}.pdf")
        store.insert_document(rec, path)
        return rec.document_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(worker, range(20)))

    assert len(set(ids)) == 20
    assert len(store.list_owned_documents("biz-0")) == 10
    assert len(store.list_owned_documents("biz-1")) == 10


# --------------------------------------------------------------------------
# Lifespan Startup Migration Orchestration
# --------------------------------------------------------------------------


def test_document_service_constructor_does_not_migrate_json(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", str(storage_root))

    (tmp_path / "invoices.json").write_text(
        json.dumps({"inv-legacy": _sample_invoice("LEG-1").model_dump(mode="json")}),
        encoding="utf-8",
    )

    DocumentService()
    # Constructor must not migrate or delete legacy JSON files.
    assert (tmp_path / "invoices.json").exists()
    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0


def test_lifespan_startup_migrates_pre_ownership_and_is_idempotent_on_restart(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", str(storage_root))

    # Pre-ownership legacy invoice (plain map, no schema_version or business_id)
    (tmp_path / "invoices.json").write_text(
        json.dumps({"inv-legacy": _sample_invoice("LEG-1").model_dump(mode="json")}),
        encoding="utf-8",
    )
    # Pre-ownership legacy document (no business_id)
    legacy_doc = _sample_doc("doc-legacy", None, "inv-legacy", status="extracted")[0].model_dump(mode="json")
    legacy_doc.pop("business_id")
    (tmp_path / "documents.json").write_text(
        json.dumps({"doc-legacy": {"record": legacy_doc, "storage_path": str(storage_root / "file.pdf")}}),
        encoding="utf-8",
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    assert not (tmp_path / "invoices.json").exists()
    assert not (tmp_path / "documents.json").exists()
    assert (tmp_path / "invoices.json.pre-ownership.bak").exists()
    assert (tmp_path / "documents.json.pre-ownership.bak").exists()
    assert (tmp_path / "invoices.json.pre-sqlite.bak").exists()
    assert (tmp_path / "documents.json.pre-sqlite.bak").exists()
    assert (tmp_path / "storage_schema.json").exists()

    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        inv = conn.execute("SELECT invoice_id, business_id FROM invoices").fetchone()
        doc = conn.execute("SELECT document_id, business_id, invoice_id FROM documents").fetchone()
    assert inv["invoice_id"] == "inv-legacy" and inv["business_id"] is None
    assert doc["document_id"] == "doc-legacy" and doc["business_id"] is None and doc["invoice_id"] == "inv-legacy"

    # Restarting the app again must be a no-op with no duplicates.
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_lifespan_startup_with_owned_json_fresh_dir_and_interrupted_recovery(monkeypatch, tmp_path):
    # 1. Fresh directory with no JSON files.
    fresh_root = tmp_path / "fresh" / "private-documents"
    monkeypatch.setattr(settings, "storage_root", str(fresh_root))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert not (tmp_path / "fresh" / "records.sqlite3").exists()

    # 2. Ownership-aware JSON + interrupted migration recovery on restart.
    owned_dir = tmp_path / "owned"
    owned_root = owned_dir / "private-documents"
    owned_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", str(owned_root))

    store = RecordsStore(storage_root=owned_root)
    store.insert_invoice("inv-owned", _sample_invoice("OWN-1"), "biz-a")
    (owned_dir / "invoices.json").write_text(
        json.dumps({"schema_version": 2, "records": {"inv-owned": {"business_id": "biz-a", "invoice": _sample_invoice("OWN-1").model_dump(mode="json")}}}),
        encoding="utf-8",
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert not (owned_dir / "invoices.json").exists()
    assert store.get_owned_invoice("inv-owned", "biz-a").invoice_number == "OWN-1"


def test_lifespan_startup_preserves_json_on_migration_failure(monkeypatch, tmp_path):
    storage_root = tmp_path / "broken" / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", str(storage_root))

    broken_doc = _sample_doc("doc-broken", "biz-a", "missing-inv", status="extracted")[0].model_dump(mode="json")
    (tmp_path / "broken" / "documents.json").write_text(
        json.dumps({"doc-broken": {"record": broken_doc, "storage_path": str(storage_root / "file.pdf")}}),
        encoding="utf-8",
    )

    with pytest.raises(MigrationConflictError):
        with TestClient(app):
            pass

    assert (tmp_path / "broken" / "documents.json").exists()


def test_lifespan_recovers_when_crash_occurs_after_records_commit_before_audit_and_marker(
    monkeypatch, tmp_path
):
    storage_root = tmp_path / "private-documents"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", str(storage_root))

    # 1. Simulate records.sqlite3 already committed and invoices.json/documents.json removed,
    #    while audit_events.json and storage_schema.json have not been finalized yet.
    store = RecordsStore(storage_root=storage_root)
    store.insert_invoice("inv-1", _sample_invoice("REC-1"), "biz-a")
    doc, doc_path = _sample_doc("doc-1", "biz-a", "inv-1", status="extracted")
    store.insert_document(doc, doc_path)

    (tmp_path / "audit_events.json").write_text(
        json.dumps(
            [
                {
                    "event_id": "evt-1",
                    "document_id": "doc-1",
                    "invoice_id": "inv-1",
                    "event_type": "extraction_completed",
                    "status": "completed",
                    "message": "Extracted",
                    "created_at": "2026-10-01T10:00:00+00:00",
                    "business_id": "biz-a",
                    "metadata": {},
                }
            ]
        ),
        encoding="utf-8",
    )
    assert not (tmp_path / "storage_schema.json").exists()

    # 2. Restart application -> lifespan finishes audit migration + writes storage_schema.json.
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    assert not (tmp_path / "audit_events.json").exists()
    assert (tmp_path / "audit_events.sqlite3").exists()
    assert (tmp_path / "storage_schema.json").exists()
    assert store.get_owned_invoice("inv-1", "biz-a").invoice_number == "REC-1"
    assert store.get_owned_document("doc-1", "biz-a")[0].invoice_id == "inv-1"

    # 3. Also verify crash after audit removal but before storage_schema.json creation recovers.
    (tmp_path / "storage_schema.json").unlink()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert (tmp_path / "storage_schema.json").exists()
    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
