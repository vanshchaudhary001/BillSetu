from datetime import date
from decimal import Decimal
import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.api.routes import documents as documents_routes
from app.api.routes import invoices as invoices_routes
from app.core.config import settings
from app.main import app
from app.schemas.invoice import CanonicalInvoice, InvoiceTotals, LineItem, Party
from app.services.audit_service import AuditService
from app.services.document_service import DocumentService
from app.services.export_service import ExportService
from app.services.extraction_service import ExtractionService
from app.services.gemini_service import GeminiService
from app.services.gstr1_service import GSTR1Service
from app.services.validation_engine import ValidationEngine
from app.storage.records_store import RecordsStore, ensure_records_schema
from tests.conftest import own_invoice, valid_gstin


@pytest.fixture
def env(monkeypatch, tmp_path, sign_in):
    storage_root = tmp_path / "private-documents"
    audit_db = tmp_path / "audit_events.sqlite3"
    monkeypatch.setattr(settings, "storage_root", str(storage_root))

    def _build_services():
        store = RecordsStore(storage_root=storage_root)
        audit = AuditService(audit_db)
        docs = DocumentService(audit=audit, store=store)
        ext = ExtractionService(docs, GeminiService(), ValidationEngine(), audit=audit)
        monkeypatch.setattr(documents_routes, "audit", audit)
        monkeypatch.setattr(documents_routes, "documents", docs)
        monkeypatch.setattr(documents_routes, "extraction", ext)
        monkeypatch.setattr(invoices_routes, "audit", audit)
        monkeypatch.setattr(invoices_routes, "extraction", ext)
        monkeypatch.setattr(invoices_routes, "gstr1", GSTR1Service())
        monkeypatch.setattr(invoices_routes, "exports", ExportService(GSTR1Service()))
        return store, audit, docs, ext

    store, audit, docs, ext = _build_services()
    client = TestClient(app)
    business_id = sign_in(client, "owner@example.com")
    return {
        "client": client,
        "business_id": business_id,
        "sign_in": sign_in,
        "store": store,
        "audit": audit,
        "docs": docs,
        "ext": ext,
        "rebuild": _build_services,
        "storage_root": storage_root,
        "audit_db": audit_db,
    }


def _blocked_invoice() -> CanonicalInvoice:
    return CanonicalInvoice(
        invoice_number="INV/26-27/001",
        invoice_date=date(2026, 10, 14),
        supplier=Party(name="Sharma Electricals", gstin=valid_gstin(), state_code="09"),
        buyer=Party(
            name="Verma Builders",
            gstin="09BADGSTIN0000",  # invalid checksum -> R01 error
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


def test_patch_persists_across_restart_updates_headers_and_unlocks_exports(env):
    client = env["client"]
    business_id = env["business_id"]
    own_invoice(None, env["ext"], "inv-1", _blocked_invoice(), business_id)

    # Blocked before correction -> export is 409, confirm is 409
    assert client.get("/api/invoices/inv-1/export/json").status_code == 409
    assert client.post("/api/invoices/inv-1/confirm").status_code == 409

    # Fix buyer GSTIN + update invoice_number/totals with exact Decimal precision
    fixed_gstin = valid_gstin("09XYZAB5678K1Z")
    res = client.patch(
        "/api/invoices/inv-1",
        json={
            "invoice_number": "INV/26-27/001R",
            "invoice_date": "2026-10-15",
            "buyer": {"gstin": fixed_gstin},
            "line_items": [
                {
                    "description": "LED Flood Light",
                    "hsn_sac": "8539",
                    "quantity": "20",
                    "unit_rate": "10.05",
                    "taxable_value": "201.00",
                    "gst_rate_pct": "18",
                    "cgst_amount": "18.09",
                    "sgst_amount": "18.09",
                }
            ],
            "totals": {
                "taxable_value": "201.00",
                "cgst_total": "18.09",
                "sgst_total": "18.09",
                "grand_total": "237.18",
            },
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["review_status"] == "pending_review"
    assert body["validation"]["status"] == "validated"
    assert body["validation"]["export_ready"] is True
    assert body["invoice"]["buyer"]["name"] == "Verma Builders"  # omitted field preserved
    assert body["invoice"]["buyer"]["gstin"] == fixed_gstin
    assert body["invoice"]["totals"]["grand_total"] == "237.18"

    # Verify indexed SQLite columns match payload_json
    with env["store"].connection(write=False) as conn:
        row = conn.execute(
            "SELECT invoice_number, invoice_date, transaction_direction, payload_json FROM invoices WHERE invoice_id = ?",
            ("inv-1",),
        ).fetchone()
    assert row["invoice_number"] == "INV/26-27/001R"
    assert row["invoice_date"] == "2026-10-15"
    assert row["transaction_direction"] == "outward_sale"
    assert json.loads(row["payload_json"])["totals"]["grand_total"] == "237.18"

    # Rebuild services to simulate server restart
    store2, _, _, _ = env["rebuild"]()
    reloaded = store2.get_owned_invoice_state("inv-1", business_id)
    assert reloaded is not None
    assert reloaded.invoice.invoice_number == "INV/26-27/001R"
    assert reloaded.invoice.totals.grand_total == Decimal("237.18")
    assert reloaded.validation is not None
    assert reloaded.validation.export_ready is True

    # Exports now succeed with the corrected invoice
    json_exp = client.get("/api/invoices/inv-1/export/json")
    assert json_exp.status_code == 200
    assert json_exp.json()["invoice_number"] == "INV/26-27/001R"
    assert json_exp.json()["grand_total"] == "237.18"

    csv_exp = client.get("/api/invoices/inv-1/export/csv")
    assert csv_exp.status_code == 200
    assert "INV/26-27/001R" in csv_exp.text


def test_patch_rejects_protected_fields(env):
    client = env["client"]
    own_invoice(None, env["ext"], "inv-prot", _blocked_invoice(), env["business_id"])

    for bad_field in (
        {"invoice_id": "other-id"},
        {"business_id": "other-biz"},
        {"review_status": "confirmed"},
        {"confirmed_at": "2026-10-15T00:00:00Z"},
        {"confirmed_by_user_id": "hacker"},
    ):
        res = client.patch("/api/invoices/inv-prot", json=bad_field)
        assert res.status_code == 422


def test_confirm_blocks_on_errors_succeeds_when_clean_is_idempotent_and_resets_on_edit(
    env, clean_invoice
):
    client = env["client"]
    business_id = env["business_id"]
    own_invoice(None, env["ext"], "inv-conf", clean_invoice, business_id)

    first = client.post("/api/invoices/inv-conf/confirm")
    assert first.status_code == 200, first.text
    b1 = first.json()
    assert b1["review_status"] == "confirmed"
    assert b1["confirmed_at"] is not None
    assert b1["confirmed_by_user_id"]

    # Repeated confirmation is safe and preserves metadata
    second = client.post("/api/invoices/inv-conf/confirm")
    assert second.status_code == 200
    b2 = second.json()
    assert b2["review_status"] == "confirmed"
    assert b2["confirmed_at"] == b1["confirmed_at"]
    assert b2["confirmed_by_user_id"] == b1["confirmed_by_user_id"]

    # Survives restart
    store2, _, _, _ = env["rebuild"]()
    reloaded = store2.get_owned_invoice_state("inv-conf", business_id)
    assert reloaded is not None
    assert reloaded.review_status == "confirmed"
    assert reloaded.confirmed_by_user_id == b1["confirmed_by_user_id"]

    # Editing a confirmed invoice resets review_status and clears confirmation metadata
    edited = client.patch(
        "/api/invoices/inv-conf",
        json={"invoice_number": "SH/26-27/0041-EDITED"},
    )
    assert edited.status_code == 200
    eb = edited.json()
    assert eb["review_status"] == "pending_review"
    assert eb["confirmed_at"] is None
    assert eb["confirmed_by_user_id"] is None


def test_business_isolation_and_auth_on_patch_and_confirm(env, clean_invoice):
    client = env["client"]
    owner_biz = env["business_id"]
    own_invoice(None, env["ext"], "inv-a", clean_invoice, owner_biz)
    env["store"].insert_invoice("inv-legacy", clean_invoice, None)

    # Unauthenticated client -> 401
    anon = TestClient(app)
    assert anon.patch("/api/invoices/inv-a", json={"invoice_number": "X"}).status_code == 401
    assert anon.post("/api/invoices/inv-a/confirm").status_code == 401

    # Different business -> 404 (non-disclosing) for both other-business and legacy-unowned
    other_client = TestClient(app)
    env["sign_in"](other_client, "other@example.com")
    assert other_client.patch("/api/invoices/inv-a", json={"invoice_number": "X"}).status_code == 404
    assert other_client.post("/api/invoices/inv-a/confirm").status_code == 404
    assert other_client.patch("/api/invoices/inv-legacy", json={"invoice_number": "X"}).status_code == 404
    assert other_client.post("/api/invoices/inv-legacy/confirm").status_code == 404


def test_audit_outbox_recovery_and_idempotent_delivery(env, clean_invoice, monkeypatch):
    client = env["client"]
    business_id = env["business_id"]
    own_invoice(None, env["ext"], "inv-outbox", clean_invoice, business_id)

    # Simulate AuditService failure during PATCH
    original_record = env["audit"].record

    def failing_record(**kwargs):
        raise RuntimeError("simulated audit db outage")

    monkeypatch.setattr(env["audit"], "record", failing_record)
    res = client.patch("/api/invoices/inv-outbox", json={"invoice_number": "SH/26-27/0099"})
    assert res.status_code == 200

    # Invoice mutation persisted, outbox has 1 pending entry with recorded failure
    pending = env["store"].pending_audit_outbox(business_id=business_id)
    assert len(pending) == 1
    assert pending[0]["event_type"] == "invoice_updated"
    assert pending[0]["delivery_attempts"] == 1
    assert "simulated audit db outage" in str(pending[0]["last_error"])

    # Restore AuditService and recover via audit endpoint (or startup recovery)
    monkeypatch.setattr(env["audit"], "record", original_record)
    audit_res = client.get("/api/invoices/inv-outbox/audit")
    assert audit_res.status_code == 200
    events = audit_res.json()
    assert len(events) == 1
    assert events[0]["event_type"] == "invoice_updated"
    assert events[0]["metadata"]["changed_fields"] == "invoice_number"

    # Outbox is now empty, and re-running delivery is idempotent (no duplicate events)
    assert env["store"].pending_audit_outbox(business_id=business_id) == []
    delivered_again = env["store"].deliver_pending_audit_events(env["audit"], business_id=business_id)
    assert delivered_again == 0
    assert env["audit"].record(
        event_id=str(pending[0]["event_id"]),
        event_type="invoice_updated",
        status="completed",
        message="duplicate test",
        document_id=str(pending[0]["document_id"]),
        invoice_id="inv-outbox",
        business_id=business_id,
    ).event_id == events[0]["event_id"]
    assert len(env["audit"].list_for_invoice("inv-outbox", business_id=business_id)) == 1


def test_legacy_records_sqlite_schema_migrates_idempotently(tmp_path, clean_invoice):
    db_path = tmp_path / "records.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # Create Milestone 4 `invoices` table without Milestone 5A columns
    conn.execute(
        """
        CREATE TABLE invoices (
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
    conn.execute(
        """
        INSERT INTO invoices (
            invoice_id, business_id, invoice_number, invoice_date,
            transaction_direction, payload_json, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "inv-old",
            "biz-1",
            clean_invoice.invoice_number,
            clean_invoice.invoice_date.isoformat(),
            clean_invoice.transaction_direction,
            json.dumps(clean_invoice.model_dump(mode="json")),
            "2026-10-14T00:00:00+00:00",
            "2026-10-14T00:00:00+00:00",
        ),
    )
    ensure_records_schema(conn)
    ensure_records_schema(conn)  # idempotent second run
    conn.commit()
    conn.close()

    store = RecordsStore(database_path=db_path, storage_root=tmp_path / "private-documents")
    state = store.get_owned_invoice_state("inv-old", "biz-1")
    assert state is not None
    assert state.review_status == "pending_review"
    assert state.confirmed_at is None
    assert state.confirmed_by_user_id is None
    assert state.validation is None
