import asyncio
import json
import os
import sqlite3
import tempfile
from io import BytesIO

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient

from app.api.routes import documents as documents_routes
from app.core.config import settings
from app.main import app
from app.services.audit_service import AuditService
from app.services.document_service import DocumentService


def pdf_upload() -> UploadFile:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] >>",
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []

    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode())
        pdf.extend(obj)
        pdf.extend(b"\nendobj\n")

    xref_offset = len(pdf)

    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    pdf.extend(b"0000000000 65535 f \n")

    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())

    pdf.extend(
        f"trailer\n"
        f"<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n"
        f"{xref_offset}\n"
        f"%%EOF\n".encode()
    )

    return UploadFile(
        file=BytesIO(bytes(pdf)),
        filename="invoice.pdf",
        headers={"content-type": "application/pdf"},
    )


def test_upload_creates_persistent_metadata(monkeypatch, tmp_path):
    monkeypatch.setattr(
        settings,
        "storage_root",
        str(tmp_path / "private-documents"),
    )
    service = DocumentService()
    record = asyncio.run(service.upload(pdf_upload()))

    db_path = tmp_path / "records.sqlite3"
    assert db_path.exists()

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT document_id, storage_path FROM documents WHERE document_id = ?",
            (record.document_id,),
        ).fetchone()

    assert row is not None
    assert row["document_id"] == record.document_id
    assert row["storage_path"]


def test_fresh_service_retrieves_existing_document(monkeypatch, tmp_path):
    monkeypatch.setattr(
        settings,
        "storage_root",
        str(tmp_path / "private-documents"),
    )
    first_service = DocumentService()
    uploaded = asyncio.run(first_service.upload(pdf_upload()))

    fresh_service = DocumentService()
    restored = fresh_service.get(uploaded.document_id)

    assert restored == uploaded
    assert fresh_service.bytes_for(uploaded.document_id).startswith(b"%PDF-")


def test_mark_persists_changes(monkeypatch, tmp_path):
    from datetime import date
    from app.schemas.invoice import CanonicalInvoice

    monkeypatch.setattr(
        settings,
        "storage_root",
        str(tmp_path / "private-documents"),
    )
    service = DocumentService()
    uploaded = asyncio.run(service.upload(pdf_upload()))
    service.store.insert_invoice(
        "invoice-123",
        CanonicalInvoice(invoice_number="INV-123", invoice_date=date(2026, 10, 14)),
        None,
    )

    service.mark(
        uploaded.document_id,
        status="extracted",
        invoice_id="invoice-123",
    )

    fresh_service = DocumentService()
    restored = fresh_service.get(uploaded.document_id)

    assert restored.status == "extracted"
    assert restored.invoice_id == "invoice-123"


def test_unknown_document_id_returns_404_through_api(sign_in):
    client = TestClient(app)
    sign_in(client)

    response = client.get(
        "/api/documents/does-not-exist"
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Document not found"}


def test_atomic_upload_succeeds_without_leaving_temp_files(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    monkeypatch.setattr(settings, "storage_root", str(storage_root))
    service = DocumentService()

    record = asyncio.run(service.upload(pdf_upload(), business_id="business-a"))

    stored_files = list(storage_root.iterdir())
    assert len(stored_files) == 1
    assert stored_files[0].suffix == ".pdf"
    assert not any(p.name.endswith(".tmp") for p in stored_files)
    assert service.bytes_for_owned(record.document_id, "business-a").startswith(b"%PDF-")
    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        storage_path = conn.execute(
            "SELECT storage_path FROM documents WHERE document_id = ?",
            (record.document_id,),
        ).fetchone()[0]
    assert ".tmp" not in storage_path


def test_failed_temp_write_cleans_up_and_leaves_no_partial_file(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    monkeypatch.setattr(settings, "storage_root", str(storage_root))
    service = DocumentService()

    real_ntf = tempfile.NamedTemporaryFile

    class FailingTempFile:
        def __init__(self, *args, **kwargs):
            self._inner = real_ntf(*args, **kwargs)
            self.name = self._inner.name

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def write(self, data):
            self._inner.write(data[:4])
            raise OSError("disk full during temp write")

        def flush(self):
            self._inner.flush()

        def fileno(self):
            return self._inner.fileno()

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", FailingTempFile)

    with pytest.raises(OSError, match="disk full during temp write"):
        asyncio.run(service.upload(pdf_upload(), business_id="business-a"))

    assert list(storage_root.iterdir()) == []
    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0


def test_replace_failure_cleans_up_temp_file_and_leaves_no_final_file(monkeypatch, tmp_path):
    storage_root = tmp_path / "private-documents"
    monkeypatch.setattr(settings, "storage_root", str(storage_root))
    service = DocumentService()

    def failing_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError, match="replace failed"):
        asyncio.run(service.upload(pdf_upload(), business_id="business-a"))

    assert list(storage_root.iterdir()) == []
    with sqlite3.connect(tmp_path / "records.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0


def test_cross_business_document_access_remains_blocked(monkeypatch, tmp_path, sign_in):
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "private-documents"))
    audit = AuditService()
    service = DocumentService(audit=audit)
    monkeypatch.setattr(documents_routes, "audit", audit)
    monkeypatch.setattr(documents_routes, "documents", service)

    client_a = TestClient(app)
    business_a = sign_in(client_a, email="owner-a@example.com")
    uploaded = asyncio.run(service.upload(pdf_upload(), business_id=business_a))

    client_b = TestClient(app)
    business_b = sign_in(client_b, email="owner-b@example.com")
    assert business_a != business_b

    with pytest.raises(KeyError):
        service.get_owned(uploaded.document_id, business_b)
    with pytest.raises(KeyError):
        service.bytes_for_owned(uploaded.document_id, business_b)

    assert client_b.get(f"/api/documents/{uploaded.document_id}").status_code == 404
    assert client_b.get(f"/api/documents/{uploaded.document_id}/content").status_code == 404
    assert client_a.get(f"/api/documents/{uploaded.document_id}/content").status_code == 200