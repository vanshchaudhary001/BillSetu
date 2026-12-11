from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import math
from typing import Iterable

from app.schemas.invoice import CanonicalInvoice
from app.schemas.validation import ValidationIssue

MONEY_QUANT = Decimal("0.01")
MONEY_TOLERANCE = Decimal("1.00")
MAX_MONETARY_AMOUNT = Decimal("1000000000000")  # 10^12 INR


def to_decimal(value: Decimal | str | int | float, *, max_abs: Decimal | None = MAX_MONETARY_AMOUNT) -> Decimal:
    """Convert a numeric input to a finite Decimal via string representation.

    Rejects booleans, NaN, Infinity, invalid numeric strings, and magnitudes
    exceeding `max_abs`. Binary floats are converted through `str(value)` rather
    than `Decimal.from_float` to avoid binary representation noise.
    """
    if isinstance(value, bool):
        raise ValueError("Monetary value cannot be a boolean.")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Monetary value must be finite.")
        raw = str(value)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Monetary value must be finite.")
        raw = None
    elif isinstance(value, (int, str)):
        raw = str(value).strip() if isinstance(value, str) else str(value)
        if not raw:
            raise ValueError("Monetary value cannot be empty.")
    else:
        raise ValueError(f"Unsupported monetary value type: {type(value).__name__}")

    try:
        parsed = value if raw is None else Decimal(raw)
    except InvalidOperation as error:
        raise ValueError(f"Invalid monetary value: {value!r}") from error

    if not parsed.is_finite():
        raise ValueError("Monetary value must be finite.")
    if max_abs is not None and abs(parsed) > max_abs:
        raise ValueError("Monetary value exceeds allowed magnitude.")
    return parsed


def issue(rule_id: str, severity: str, field_path: str, en: str, hi: str, suggested: str | None = None, legal_ref: str | None = None) -> ValidationIssue:
    return ValidationIssue(rule_id=rule_id, severity=severity, field_path=field_path, message_en=en, message_hi=hi, suggested_value=suggested, legal_ref=legal_ref)


def money(value: Decimal | str | int | float) -> Decimal:
    """Quantize a monetary value to 2 decimal places (paise) using ROUND_HALF_UP."""
    return to_decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def fingerprint(invoice: CanonicalInvoice, tenant_id: str = "local") -> str:
    supplier = (invoice.supplier.gstin or invoice.supplier.name or "").strip().upper()
    basis = "|".join([tenant_id, supplier, invoice.invoice_number.strip().upper(), str(invoice.invoice_date or "")])
    return sha256(basis.encode("utf-8")).hexdigest()


def all_issues(results: Iterable[list[ValidationIssue]]) -> list[ValidationIssue]:
    return [item for result in results for item in result]
