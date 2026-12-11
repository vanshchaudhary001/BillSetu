import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from uuid import UUID

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient
from PIL import Image

from app.api.routes import documents as documents_routes
from app.api.routes import invoices as invoices_routes
from app.api.routes.documents import extraction
from app.core.config import settings
from app.main import app
from app.schemas.invoice import CanonicalInvoice, InvoiceTotals, LineItem, Party
from app.services.audit_service import AuditIntegrityError, AuditService
from app.services.document_service import DocumentService
from app.services.extraction_service import ExtractionService
from app.services.validation_engine import ValidationEngine
from app.storage.migrations import migrate_audit_json_to_sqlite, migrate_persistent_storage
from app.validators.r01_gstin import _checksum
from tests.conftest import own_invoice


def gstin(prefix: str = "09ABCDE1234F1Z") -> str:
    return prefix + _checksum(prefix)


def png_upload() -> UploadFile:
    image = Image.new("RGB", (32, 32), "white")
    stream = BytesIO()
    image.save(stream, format="PNG")
    stream.seek(0)
    return UploadFile(file=stream, filename="invoice.png", headers={"content-type": "image/png"})


def invoice() -> CanonicalInvoice:
    return CanonicalInvoice(
        invoice_number="SH/26-27/0041",
        invoice_date=date(2026, 10, 14),
        supplier=Party(name="Sharma Electricals", gstin=gstin(), state_code="09"),
        buyer=Party(
            name="Verma Builders",
            gstin=gstin("09XYZAB5678K1Z"),
            state_code="09",
            address_present=True,
        ),
        place_of_supply_state_code="09",
        line_items=[
            LineItem(
                description="LED Flood Light",
                hsn_sac="8539",
                quantity=Decimal("100"),
                unit_rate=Decimal("450"),
                taxable_value=Decimal("45000"),
                gst_rate_pct=Decimal("18"),
                cgst_amount=Decimal("4050"),
                sgst_amount=Decimal("4050"),
            )
        ],
        totals=InvoiceTotals(
            taxable_value=Decimal("45000"),
            cgst_total=Decimal("4050"),
            sgst_total=Decimal("4050"),
            grand_total=Decimal("53100"),
        ),
    )


class FakeGemini:
    def __init__(self, value: CanonicalInvoice | None = None, error: Exception | None = None):
        self.value = value or invoice()
        self.error = error

    def extract(self, data: bytes, mime_type: str) -> CanonicalInvoice:
        if self.error:
            raise self.error
        return self.value


@pytest.fixture
def audit(tmp_path, monkeypatch) -> AuditService:
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "private-documents"))
    return AuditService()


def test_record_creates_uuid_and_utc_timestamp(audit, tmp_path):
    event = audit.record(
        event_type="document_uploaded",
        status="completed",
        message="Document uploaded.",
        document_id="doc-1",
    )

    assert UUID(event.event_id)
    assert event.created_at.tzinfo is not None
    assert event.created_at.utcoffset() == timedelta(0)
    assert (tmp_path / "audit_events.sqlite3").exists()
    assert not (tmp_path / "audit_events.json").exists()


def test_events_survive_service_reload(audit):
    first = audit.record(
        event_type="document_uploaded",
        status="completed",
        message="Document uploaded.",
        document_id="doc-1",
    )

    reloaded = AuditService()
    restored = reloaded.list_for_document("doc-1", None)

    assert [event.event_id for event in restored] == [first.event_id]
    assert restored[0].event_type == "document_uploaded"


def test_missing_audit_file_behaves_as_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "private-documents"))
    service = AuditService()

    assert service.list_for_document("missing", None) == []
    assert service.list_for_invoice("missing", None) == []
    assert not (tmp_path / "audit_events.json").exists()


def test_listing_filters_and_orders_chronologically(audit):
    audit.record(event_type="document_uploaded", status="completed", message="a", document_id="doc-1")
    audit.record(event_type="security_checked", status="completed", message="b", document_id="doc-1")
    audit.record(event_type="document_uploaded", status="completed", message="c", document_id="doc-2")
    audit.record(
        event_type="extraction_completed",
        status="completed",
        message="d",
        document_id="doc-1",
        invoice_id="inv-1",
    )

    document_events = audit.list_for_document("doc-1", None)
    invoice_events = audit.list_for_invoice("inv-1", None)

    assert [event.event_type for event in document_events] == [
        "document_uploaded",
        "security_checked",
        "extraction_completed",
    ]
    assert [event.event_type for event in invoice_events] == ["extraction_completed"]
    assert [event.message for event in document_events] == ["a", "b", "d"]
    assert document_events == sorted(document_events, key=lambda event: event.created_at)


def test_upload_records_document_and_security_events(audit):
    documents = DocumentService(audit=audit)

    uploaded = asyncio.run(documents.upload(png_upload()))

    events = audit.list_for_document(uploaded.document_id, None)
    assert [event.event_type for event in events] == ["document_uploaded", "security_checked"]
    assert all(event.status == "completed" for event in events)
    assert events[0].metadata["sha256"] == uploaded.sha256


def test_extraction_records_pipeline_events(audit, tmp_path):
    documents = DocumentService(audit=audit)
    uploaded = asyncio.run(documents.upload(png_upload()))
    pipeline = ExtractionService(documents, FakeGemini(), ValidationEngine(), audit=audit)

    _, invoice_id, validation = pipeline.extract(uploaded.document_id)

    document_events = audit.list_for_document(uploaded.document_id, None)
    assert [event.event_type for event in document_events] == [
        "document_uploaded",
        "security_checked",
        "extraction_started",
        "extraction_completed",
        "validation_completed",
    ]
    assert document_events[2].status == "started"
    assert document_events[-1].status == "completed"
    assert validation.status == "validated"

    invoice_events = audit.list_for_invoice(invoice_id, None)
    assert [event.event_type for event in invoice_events] == [
        "extraction_completed",
        "validation_completed",
    ]


def test_gstr1_generation_records_event(audit, monkeypatch, sign_in):
    client = TestClient(app)
    business_id = sign_in(client)

    documents = DocumentService(audit=audit)
    uploaded = asyncio.run(documents.upload(png_upload(), business_id=business_id))
    pipeline = ExtractionService(documents, FakeGemini(), ValidationEngine(), audit=audit)
    _, invoice_id, _ = pipeline.extract(uploaded.document_id, business_id=business_id)

    monkeypatch.setattr(invoices_routes, "extraction", pipeline)
    monkeypatch.setattr(invoices_routes, "audit", audit)

    response = client.get(f"/api/invoices/{invoice_id}/gstr1")

    assert response.status_code == 200
    assert response.json()["invoice_type"] == "B2B"
    events = audit.list_for_invoice(invoice_id, business_id)
    assert events[-1].event_type == "gstr1_generated"
    assert events[-1].status == "completed"
    assert events[-1].metadata["invoice_type"] == "B2B"


def test_extraction_failure_is_recorded_and_original_exception_preserved(audit):
    documents = DocumentService(audit=audit)
    uploaded = asyncio.run(documents.upload(png_upload()))
    pipeline = ExtractionService(
        documents,
        FakeGemini(error=RuntimeError("provider down")),
        ValidationEngine(),
        audit=audit,
    )

    with pytest.raises(RuntimeError, match="provider down"):
        pipeline.extract(uploaded.document_id)

    events = audit.list_for_document(uploaded.document_id, None)
    assert [event.event_type for event in events] == [
        "document_uploaded",
        "security_checked",
        "extraction_started",
        "extraction_failed",
    ]
    assert events[-1].status == "failed"
    assert events[-1].metadata["error_type"] == "RuntimeError"


def test_audit_failure_does_not_break_upload(audit, monkeypatch):
    def explode(**kwargs):
        raise OSError("audit storage unavailable")

    monkeypatch.setattr(audit, "record", explode)
    documents = DocumentService(audit=audit)

    uploaded = asyncio.run(documents.upload(png_upload()))

    assert uploaded.status == "uploaded"
    assert uploaded.size_bytes > 0


def test_audit_failure_does_not_mask_extraction_error(audit, monkeypatch):
    documents = DocumentService(audit=audit)
    uploaded = asyncio.run(documents.upload(png_upload()))

    def explode(**kwargs):
        raise OSError("audit storage unavailable")

    monkeypatch.setattr(audit, "record", explode)
    pipeline = ExtractionService(
        documents,
        FakeGemini(error=RuntimeError("provider down")),
        ValidationEngine(),
        audit=audit,
    )

    with pytest.raises(RuntimeError, match="provider down"):
        pipeline.extract(uploaded.document_id)


def test_invoice_audit_endpoint_returns_history(audit, monkeypatch, clean_invoice, sign_in):
    client = TestClient(app)
    business_id = sign_in(client)
    audit.record(
        event_type="extraction_completed",
        status="completed",
        message="Canonical invoice created.",
        document_id="doc-1",
        invoice_id="inv-1",
        business_id=business_id,
    )
    audit.record(
        event_type="validation_completed",
        status="review_required",
        message="Validation finished.",
        document_id="doc-1",
        invoice_id="inv-1",
        business_id=business_id,
    )
    own_invoice(monkeypatch, extraction, "inv-1", clean_invoice, business_id)
    monkeypatch.setattr(invoices_routes, "audit", audit)

    response = client.get("/api/invoices/inv-1/audit")

    assert response.status_code == 200
    payload = response.json()
    assert [event["event_type"] for event in payload] == [
        "extraction_completed",
        "validation_completed",
    ]
    assert payload[0]["created_at"] <= payload[1]["created_at"]


def test_unknown_invoice_audit_returns_404(sign_in):
    client = TestClient(app)
    sign_in(client)

    response = client.get("/api/invoices/does-not-exist/audit")

    assert response.status_code == 404
    assert response.json() == {"detail": "Invoice not found"}


def test_document_audit_endpoint_returns_history(audit, monkeypatch, sign_in):
    client = TestClient(app)
    business_id = sign_in(client)
    documents = DocumentService(audit=audit)
    uploaded = asyncio.run(documents.upload(png_upload(), business_id=business_id))
    monkeypatch.setattr(documents_routes, "documents", documents)
    monkeypatch.setattr(documents_routes, "audit", audit)

    response = client.get(f"/api/documents/{uploaded.document_id}/audit")

    assert response.status_code == 200
    assert [event["event_type"] for event in response.json()] == [
        "document_uploaded",
        "security_checked",
    ]


def test_unknown_document_audit_returns_404(sign_in):
    client = TestClient(app)
    sign_in(client)

    response = client.get("/api/documents/does-not-exist/audit")

    assert response.status_code == 404
    assert response.json() == {"detail": "Document not found"}


def _raw_rows(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT seq, event_id, previous_hash, event_hash, business_id, message FROM audit_events ORDER BY seq ASC"
        ).fetchall()


def test_append_multiple_events_builds_valid_sha256_hash_chain(audit, tmp_path):
    e1 = audit.record(
        event_type="document_uploaded",
        status="completed",
        message="first",
        document_id="doc-1",
        business_id="biz-1",
    )
    e2 = audit.record(
        event_type="security_checked",
        status="completed",
        message="second",
        document_id="doc-1",
        business_id="biz-1",
    )
    e3 = audit.record(
        event_type="extraction_started",
        status="started",
        message="third",
        document_id="doc-1",
        business_id="biz-1",
    )

    rows = _raw_rows(tmp_path / "audit_events.sqlite3")
    assert [r["event_id"] for r in rows] == [e1.event_id, e2.event_id, e3.event_id]
    assert [r["seq"] for r in rows] == [1, 2, 3]
    assert rows[0]["previous_hash"] == ""
    assert rows[1]["previous_hash"] == rows[0]["event_hash"]
    assert rows[2]["previous_hash"] == rows[1]["event_hash"]
    assert len(rows[0]["event_hash"]) == 64

    status = audit.verify_chain()
    assert status.valid is True
    assert status.event_count == 3
    assert status.head_hash == rows[2]["event_hash"]


def test_sqlite_triggers_reject_update_and_delete(audit, tmp_path):
    audit.record(
        event_type="document_uploaded",
        status="completed",
        message="immutable",
        document_id="doc-1",
        business_id="biz-1",
    )
    db_path = tmp_path / "audit_events.sqlite3"
    with sqlite3.connect(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_events SET message = 'tampered' WHERE seq = 1")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_events WHERE seq = 1")


def test_detects_modified_event_in_chain(audit, tmp_path):
    audit.record(event_type="document_uploaded", status="completed", message="one", document_id="doc-1", business_id="biz-1")
    audit.record(event_type="security_checked", status="completed", message="two", document_id="doc-1", business_id="biz-1")

    db_path = tmp_path / "audit_events.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER audit_events_no_update")
        conn.execute("UPDATE audit_events SET message = 'tampered' WHERE seq = 1")

    status = audit.verify_chain()
    assert status.valid is False
    assert status.broken_seq == 1
    with pytest.raises(AuditIntegrityError):
        audit.list_for_document("doc-1", "biz-1")


def test_detects_deleted_event_in_chain(audit, tmp_path):
    audit.record(event_type="document_uploaded", status="completed", message="one", document_id="doc-1", business_id="biz-1")
    audit.record(event_type="security_checked", status="completed", message="two", document_id="doc-1", business_id="biz-1")
    audit.record(event_type="extraction_started", status="started", message="three", document_id="doc-1", business_id="biz-1")

    db_path = tmp_path / "audit_events.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER audit_events_no_delete")
        conn.execute("DELETE FROM audit_events WHERE seq = 2")

    status = audit.verify_chain()
    assert status.valid is False
    assert status.broken_seq == 3
    with pytest.raises(AuditIntegrityError):
        audit.list_for_business("biz-1")


def test_detects_reordered_events_in_chain(audit, tmp_path):
    audit.record(event_type="document_uploaded", status="completed", message="one", document_id="doc-1", business_id="biz-1")
    audit.record(event_type="security_checked", status="completed", message="two", document_id="doc-1", business_id="biz-1")

    db_path = tmp_path / "audit_events.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER audit_events_no_update")
        conn.execute("UPDATE audit_events SET seq = 99 WHERE seq = 1")
        conn.execute("UPDATE audit_events SET seq = 1 WHERE seq = 2")
        conn.execute("UPDATE audit_events SET seq = 2 WHERE seq = 99")

    status = audit.verify_chain()
    assert status.valid is False
    assert status.broken_seq == 1


def test_concurrent_appends_preserve_valid_chain(audit):
    def worker(idx: int) -> str:
        event = audit.record(
            event_type="document_uploaded",
            status="completed",
            message=f"concurrent-{idx}",
            document_id=f"doc-{idx}",
            business_id=f"biz-{idx % 2}",
        )
        return event.event_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(worker, range(24)))

    assert len(set(ids)) == 24
    status = audit.verify_chain()
    assert status.valid is True
    assert status.event_count == 24


def test_business_isolation_in_audit_queries(audit):
    audit.record(event_type="document_uploaded", status="completed", message="legacy", document_id="doc-1", business_id=None)
    audit.record(event_type="document_uploaded", status="completed", message="biz-a", document_id="doc-1", business_id="biz-a")
    audit.record(event_type="document_uploaded", status="completed", message="biz-b", document_id="doc-1", business_id="biz-b")

    assert [e.message for e in audit.list_for_document("doc-1", "biz-a")] == ["biz-a"]
    assert [e.message for e in audit.list_for_document("doc-1", "biz-b")] == ["biz-b"]
    assert [e.message for e in audit.list_for_document("doc-1", None)] == ["legacy"]
    assert [e.message for e in audit.list_for_business("biz-a")] == ["biz-a"]
    assert audit.list_for_business("") == []


def test_interrupted_migration_recovery_and_idempotency(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "private-documents"))
    json_path = tmp_path / "audit_events.json"
    db_path = tmp_path / "audit_events.sqlite3"
    legacy_events = [
        {
            "event_id": "evt-legacy-1",
            "document_id": "doc-legacy",
            "invoice_id": None,
            "event_type": "document_uploaded",
            "status": "completed",
            "message": "Legacy upload",
            "created_at": "2026-10-01T10:00:00+00:00",
            "metadata": {"source": "json"},
        },
        {
            "event_id": "evt-owned-2",
            "document_id": "doc-owned",
            "invoice_id": "inv-owned",
            "event_type": "extraction_completed",
            "status": "completed",
            "message": "Owned extraction",
            "created_at": "2026-10-02T10:00:00+00:00",
            "business_id": "biz-a",
            "metadata": {},
        },
    ]
    # Simulate an interrupted prior run where only the first event reached SQLite
    # before the process crashed and audit_events.json still remains on disk.
    AuditService(database_path=db_path)
    with sqlite3.connect(db_path) as conn:
        from app.services.audit_service import compute_event_hash
        h1 = compute_event_hash(
            seq=1,
            event_id="evt-legacy-1",
            document_id="doc-legacy",
            invoice_id=None,
            event_type="document_uploaded",
            status="completed",
            message="Legacy upload",
            created_at="2026-10-01T10:00:00+00:00",
            business_id=None,
            metadata={"source": "json"},
            previous_hash="",
        )
        conn.execute(
            """
            INSERT INTO audit_events (
                seq, event_id, document_id, invoice_id, event_type, status,
                message, created_at, business_id, metadata_json, previous_hash, event_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1, "evt-legacy-1", "doc-legacy", None, "document_uploaded", "completed",
                "Legacy upload", "2026-10-01T10:00:00+00:00", None, '{"source":"json"}', "", h1
            ),
        )
    json_path.write_text(json.dumps(legacy_events), encoding="utf-8")

    assert migrate_audit_json_to_sqlite(json_path, db_path) is True
    assert not json_path.exists()
    assert (tmp_path / "audit_events.json.pre-sqlite.bak").exists()

    # Second run is a no-op.
    assert migrate_audit_json_to_sqlite(json_path, db_path) is False
    report = migrate_persistent_storage(tmp_path)
    assert report.applied is False

    restarted = AuditService()
    status = restarted.verify_chain()
    assert status.valid is True
    assert status.event_count == 2
    assert [e.event_id for e in restarted.list_for_document("doc-legacy", None)] == ["evt-legacy-1"]
    assert restarted.list_for_business("biz-a")[0].event_id == "evt-owned-2"
