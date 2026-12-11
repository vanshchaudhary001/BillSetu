from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app
from app.schemas.invoice import (
    CanonicalInvoice,
    InvoiceTotals,
    InvoiceValidationRequest,
    LineItem,
    Party,
)
from app.services.validation_engine import ValidationEngine
from app.validators.common import MAX_MONETARY_AMOUNT, money, to_decimal
from app.validators.r01_gstin import _checksum


def _gstin(prefix: str = "09ABCDE1234F1Z") -> str:
    return prefix + _checksum(prefix)


def _base_invoice(
    *,
    supplier_state: str = "09",
    pos_state: str = "09",
    line_items: list[LineItem] | None = None,
    totals: InvoiceTotals | None = None,
) -> CanonicalInvoice:
    return CanonicalInvoice(
        invoice_number="INV/26-27/0101",
        invoice_date=date(2026, 10, 14),
        supplier=Party(name="Sharma Electricals", gstin=_gstin(f"{supplier_state}ABCDE1234F1Z"), state_code=supplier_state),
        buyer=Party(name="Verma Builders", gstin=_gstin(f"{pos_state}XYZAB5678K1Z"), state_code=pos_state, address_present=True),
        place_of_supply_state_code=pos_state,
        line_items=line_items or [
            LineItem(
                description="Item A",
                hsn_sac="8539",
                quantity=Decimal("1"),
                unit_rate=Decimal("100.00"),
                taxable_value=Decimal("100.00"),
                gst_rate_pct=Decimal("18"),
                cgst_amount=Decimal("9.00"),
                sgst_amount=Decimal("9.00"),
            )
        ],
        totals=totals or InvoiceTotals(
            taxable_value=Decimal("100.00"),
            cgst_total=Decimal("9.00"),
            sgst_total=Decimal("9.00"),
            grand_total=Decimal("118.00"),
        ),
    )


def test_paise_level_round_half_up_behavior():
    # ROUND_HALF_UP rounds .xx5 away from zero (unlike ROUND_HALF_EVEN).
    assert money("0.005") == Decimal("0.01")
    assert money("2.345") == Decimal("2.35")
    assert money("2.344") == Decimal("2.34")
    assert money("10.125") == Decimal("10.13")
    assert money("-2.345") == Decimal("-2.35")


def test_very_small_and_large_valid_amounts():
    assert money("0.01") == Decimal("0.01")
    assert money("0.001") == Decimal("0.00")
    assert money("0.0049") == Decimal("0.00")

    large = Decimal("999999999999.99")
    assert money(large) == large
    assert to_decimal(MAX_MONETARY_AMOUNT) == MAX_MONETARY_AMOUNT

    with pytest.raises(ValueError, match="magnitude"):
        money("1000000000000.01")


def test_decimal_precision_avoids_binary_float_drift():
    # 0.1 + 0.2 in binary float is 0.30000000000000004; via to_decimal it is exact.
    assert to_decimal(0.1) + to_decimal(0.2) == Decimal("0.3")
    assert money(to_decimal("19.99") * to_decimal("3")) == Decimal("59.97")

    line = LineItem(
        description="Precision Item",
        hsn_sac="8539",
        quantity=Decimal("3"),
        unit_rate=Decimal("19.99"),
        taxable_value=Decimal("59.97"),
        gst_rate_pct=Decimal("18"),
        cgst_amount=Decimal("5.40"),
        sgst_amount=Decimal("5.40"),
    )
    invoice = _base_invoice(
        line_items=[line],
        totals=InvoiceTotals(
            taxable_value=Decimal("59.97"),
            cgst_total=Decimal("5.40"),
            sgst_total=Decimal("5.40"),
            grand_total=Decimal("70.77"),
        ),
    )
    result = ValidationEngine().validate(invoice)
    assert result.status == "validated"
    assert result.issues == []


@pytest.mark.parametrize("bad_value", ["abc", "", "   ", True, False, None])
def test_invalid_numeric_values_are_rejected(bad_value):
    with pytest.raises(ValueError):
        to_decimal(bad_value)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        money(bad_value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "non_finite",
    [
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "Infinity",
        "-Infinity",
    ],
)
def test_nan_and_infinity_rejected_in_helpers_and_schemas(non_finite):
    with pytest.raises(ValueError):
        to_decimal(non_finite)
    with pytest.raises(ValueError):
        money(non_finite)
    with pytest.raises(ValidationError):
        LineItem(unit_rate=non_finite)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        InvoiceTotals(grand_total=non_finite)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        InvoiceValidationRequest(invoice=_base_invoice(), annual_turnover=non_finite)  # type: ignore[arg-type]


def test_cgst_sgst_consistency_and_mismatch_detection():
    # Within 0.05 tolerance passes R04.
    ok_invoice = _base_invoice(
        line_items=[
            LineItem(
                description="Item",
                hsn_sac="8539",
                quantity=Decimal("1"),
                unit_rate=Decimal("100.05"),
                taxable_value=Decimal("100.05"),
                gst_rate_pct=Decimal("5"),
                cgst_amount=Decimal("2.50"),
                sgst_amount=Decimal("2.50"),
            )
        ],
        totals=InvoiceTotals(
            taxable_value=Decimal("100.05"),
            cgst_total=Decimal("2.50"),
            sgst_total=Decimal("2.50"),
            grand_total=Decimal("105.05"),
        ),
    )
    assert ValidationEngine().validate(ok_invoice).status == "validated"

    # Unequal CGST and SGST (> 0.05) triggers R04.
    bad_split = _base_invoice(
        totals=InvoiceTotals(
            taxable_value=Decimal("100.00"),
            cgst_total=Decimal("9.10"),
            sgst_total=Decimal("8.90"),
            grand_total=Decimal("118.00"),
        )
    )
    issues = ValidationEngine().validate(bad_split).issues
    assert any(item.rule_id == "R04" for item in issues)


def test_igst_interstate_calculation_consistency():
    interstate = _base_invoice(
        supplier_state="07",
        pos_state="09",
        line_items=[
            LineItem(
                description="Interstate Item",
                hsn_sac="8539",
                quantity=Decimal("2"),
                unit_rate=Decimal("123.45"),
                taxable_value=Decimal("246.90"),
                gst_rate_pct=Decimal("18"),
                igst_amount=Decimal("44.44"),
            )
        ],
        totals=InvoiceTotals(
            taxable_value=Decimal("246.90"),
            igst_total=Decimal("44.44"),
            grand_total=Decimal("291.34"),
        ),
    )
    result = ValidationEngine().validate(interstate)
    assert result.status == "validated"
    assert result.issues == []


def test_invoice_total_consistency_with_cess_and_round_off():
    invoice = _base_invoice(
        line_items=[
            LineItem(
                description="A",
                hsn_sac="8539",
                quantity=Decimal("1.5"),
                unit_rate=Decimal("33.33"),
                taxable_value=Decimal("50.00"),
                gst_rate_pct=Decimal("18"),
                cgst_amount=Decimal("4.50"),
                sgst_amount=Decimal("4.50"),
                cess_amount=Decimal("1.25"),
            )
        ],
        totals=InvoiceTotals(
            taxable_value=Decimal("50.00"),
            cgst_total=Decimal("4.50"),
            sgst_total=Decimal("4.50"),
            cess_total=Decimal("1.25"),
            round_off=Decimal("-0.25"),
            grand_total=Decimal("60.00"),
        ),
    )
    result = ValidationEngine().validate(invoice)
    assert result.status == "validated"
    assert not any(item.rule_id == "R03" for item in result.issues)


def test_r08_turnover_boundary_uses_exact_decimal():
    invoice = _base_invoice()
    # 50,000,000 -> 4-digit HSN allowed.
    at_limit = ValidationEngine().validate(invoice, annual_turnover="50000000.00")
    assert not any(item.rule_id == "R08" for item in at_limit.issues)

    # 50,000,000.01 -> requires 6-digit HSN.
    just_above = ValidationEngine().validate(invoice, annual_turnover="50000000.01")
    assert any(item.rule_id == "R08" for item in just_above.issues)


def test_api_validation_serialization_compatibility():
    payload = _base_invoice().model_dump(mode="json")
    response = TestClient(app).post("/api/invoices/validate", json={"invoice": payload})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "validated"
    assert body["gstr1_bucket"] == "b2b"
    assert body["export_ready"] is True

    # Non-finite values in JSON payload are rejected with 422.
    bad_payload = _base_invoice().model_dump(mode="json")
    bad_payload["totals"]["grand_total"] = "Infinity"
    bad_response = TestClient(app).post("/api/invoices/validate", json={"invoice": bad_payload})
    assert bad_response.status_code == 422
