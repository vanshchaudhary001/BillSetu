from uuid import uuid4

from app.schemas.documents import DocumentRecord
from app.schemas.invoice import CanonicalInvoice, InvoicePatchRequest
from app.schemas.validation import ValidationResponse
from app.services.audit_service import AuditService, record_safely
from app.services.document_service import DocumentService
from app.services.gemini_service import GeminiService
from app.services.validation_engine import ValidationEngine
from app.storage.records_store import InvoiceRecordState


class DocumentQuarantinedError(RuntimeError):
    """Raised when a quarantined document is submitted for extraction."""


class OwnershipConflictError(RuntimeError):
    """Raised when a document would produce an invoice for another business."""


class InvoiceConfirmationBlockedError(RuntimeError):
    """Raised when an invoice has blocking validation errors and cannot be confirmed."""


VALIDATION_AUDIT_STATUS = {
    "validated": "completed",
    "review_required": "review_required",
    "blocked": "blocked",
}


class ExtractionService:
    def __init__(
        self,
        documents: DocumentService,
        gemini: GeminiService,
        validator: ValidationEngine,
        audit: AuditService | None = None,
    ) -> None:
        self.documents = documents
        self.gemini = gemini
        self.validator = validator
        self.audit = audit
        self._store = documents.store
        self.validations: dict[str, ValidationResponse] = {}

    def extract(
        self, document_id: str, business_id: str | None = None
    ) -> tuple[DocumentRecord, str, ValidationResponse]:
        document = self.documents.get(document_id)
        owner_id = self._resolve_owner(document, business_id)

        if document.status == "quarantined":
            record_safely(
                self.audit,
                event_type="extraction_failed",
                status="blocked",
                message="Extraction refused because the document is quarantined.",
                document_id=document_id,
                business_id=owner_id,
            )
            raise DocumentQuarantinedError(
                "Document is quarantined and cannot be sent to Gemini"
            )

        record_safely(
            self.audit,
            event_type="extraction_started",
            status="started",
            message="Extraction request sent to the configured extraction provider.",
            document_id=document_id,
            business_id=owner_id,
            metadata={"media_type": document.media_type},
        )

        try:
            invoice = self.gemini.extract(
                self.documents.bytes_for(document_id),
                document.media_type,
            )
        except Exception as error:
            record_safely(
                self.audit,
                event_type="extraction_failed",
                status="failed",
                message="Extraction provider failed.",
                document_id=document_id,
                business_id=owner_id,
                metadata={"error_type": type(error).__name__},
            )
            raise

        invoice_id = str(uuid4())

        # Persist invoice and mark document in one atomic SQLite transaction
        # after the external AI call completes.
        updated_document = self._store.save_extracted_invoice_and_mark_document(
            invoice_id=invoice_id,
            invoice=invoice,
            invoice_business_id=owner_id,
            document_id=document_id,
        )

        record_safely(
            self.audit,
            event_type="extraction_completed",
            status="completed",
            message="Canonical invoice created from the extracted document.",
            document_id=document_id,
            invoice_id=invoice_id,
            business_id=owner_id,
            metadata={"invoice_number": invoice.invoice_number},
        )

        validation = self.validator.validate(invoice)

        if owner_id is not None:
            self._store.save_validation_state(
                invoice_id=invoice_id,
                business_id=owner_id,
                validation=validation,
            )

        self._record_validation(document_id, invoice_id, validation)

        self.validations[invoice_id] = validation

        return updated_document, invoice_id, validation

    def invoice(self, invoice_id: str) -> CanonicalInvoice:
        result = self._store.get_invoice(invoice_id)
        if result is None:
            raise KeyError(invoice_id)
        return result[0]

    def invoice_owned(self, invoice_id: str, business_id: str) -> CanonicalInvoice:
        """Business-scoped invoice lookup: id and owner are resolved together.

        A missing invoice, a legacy unowned invoice and an invoice owned by
        another business raise the same `KeyError`, so a caller cannot learn
        that a record exists outside its own business.
        """
        invoice = self._store.get_owned_invoice(invoice_id, business_id)
        if invoice is None:
            raise KeyError(invoice_id)
        return invoice

    def list_owned(self, business_id: str) -> list[tuple[str, CanonicalInvoice]]:
        """Invoices owned by `business_id`; legacy unowned records are excluded."""
        return self._store.list_owned_invoices(business_id)

    def invoice_business_id(self, invoice_id: str) -> str | None:
        """Owning business of a stored invoice, or None for a legacy record."""
        result = self._store.get_invoice(invoice_id)
        if result is None:
            raise KeyError(invoice_id)
        return result[1]

    def _resolve_owner(
        self, document: DocumentRecord, requested_business_id: str | None
    ) -> str | None:
        """Keep a document and the invoice extracted from it under one owner."""
        document_owner = document.business_id
        if (
            document_owner is not None
            and requested_business_id is not None
            and document_owner != requested_business_id
        ):
            raise OwnershipConflictError(
                "Document belongs to a different business than the requested context"
            )
        if document_owner is not None:
            return document_owner
        # Legacy unowned document: the new invoice is created under the caller's
        # business, while the document itself is not retroactively claimed.
        return requested_business_id

    def validation(self, invoice_id: str) -> ValidationResponse:
        invoice = self.invoice(invoice_id)
        validation = self.validator.validate(invoice)
        self.validations[invoice_id] = validation
        self._record_validation(
            self.documents.find_by_invoice(
                invoice_id, self.invoice_business_id(invoice_id)
            ),
            invoice_id,
            validation,
        )
        return validation

    def validation_owned(
        self, invoice_id: str, business_id: str
    ) -> ValidationResponse:
        invoice = self.invoice_owned(invoice_id, business_id)
        validation = self.validator.validate(invoice)
        self.validations[invoice_id] = validation
        self._store.save_validation_state(
            invoice_id=invoice_id,
            business_id=business_id,
            validation=validation,
        )
        self._record_validation(
            self.documents.find_by_invoice(invoice_id, business_id),
            invoice_id,
            validation,
        )
        return validation

    def update_owned(
        self, invoice_id: str, business_id: str, patch: InvoicePatchRequest
    ) -> InvoiceRecordState:
        state = self._store.get_owned_invoice_state(invoice_id, business_id)
        if state is None:
            raise KeyError(invoice_id)

        updated_invoice, changed_fields = _apply_invoice_patch(state.invoice, patch)
        validation = self.validator.validate(updated_invoice)
        self.validations[invoice_id] = validation

        document_id = self.documents.find_by_invoice(invoice_id, business_id)
        new_state = self._store.update_invoice_with_outbox(
            invoice_id=invoice_id,
            business_id=business_id,
            invoice=updated_invoice,
            validation=validation,
            document_id=document_id,
            outbox_metadata={
                "changed_fields": ",".join(changed_fields),
                "changed_count": len(changed_fields),
                "previous_review_status": state.review_status,
                "validation_status": validation.status,
                "error_count": validation.summary.error_count,
                "export_ready": validation.export_ready,
            },
        )
        self._store.deliver_pending_audit_events(self.audit, business_id=business_id)
        return new_state

    def confirm_owned(
        self, invoice_id: str, business_id: str, user_id: str
    ) -> InvoiceRecordState:
        state = self._store.get_owned_invoice_state(invoice_id, business_id)
        if state is None:
            raise KeyError(invoice_id)

        validation = self.validator.validate(state.invoice)
        self.validations[invoice_id] = validation
        if validation.summary.error_count > 0:
            self._store.save_validation_state(
                invoice_id=invoice_id,
                business_id=business_id,
                validation=validation,
            )
            raise InvoiceConfirmationBlockedError(
                f"Invoice has {validation.summary.error_count} blocking validation error(s) "
                "and cannot be confirmed."
            )

        document_id = self.documents.find_by_invoice(invoice_id, business_id)
        new_state = self._store.confirm_invoice_with_outbox(
            invoice_id=invoice_id,
            business_id=business_id,
            user_id=user_id,
            validation=validation,
            document_id=document_id,
            outbox_metadata={
                "confirmed_by_user_id": user_id,
                "validation_status": validation.status,
                "warning_count": validation.summary.warning_count,
                "export_ready": validation.export_ready,
            },
        )
        self._store.deliver_pending_audit_events(self.audit, business_id=business_id)
        return new_state

    def recover_pending_audit_events(self, business_id: str | None = None) -> int:
        return self._store.deliver_pending_audit_events(
            self.audit, business_id=business_id
        )

    def _record_validation(
        self,
        document_id: str | None,
        invoice_id: str,
        validation: ValidationResponse,
    ) -> None:
        if document_id is None:
            return
        record_safely(
            self.audit,
            event_type="validation_completed",
            status=VALIDATION_AUDIT_STATUS[validation.status],
            message=f"Deterministic validation finished with status '{validation.status}'.",
            document_id=document_id,
            invoice_id=invoice_id,
            business_id=self.invoice_business_id(invoice_id),
            metadata={
                "issue_count": len(validation.issues),
                "error_count": validation.summary.error_count,
                "warning_count": validation.summary.warning_count,
            },
        )


def _apply_invoice_patch(
    current: CanonicalInvoice, patch: InvoicePatchRequest
) -> tuple[CanonicalInvoice, list[str]]:
    """Merge explicitly supplied `patch` fields into `current`, preserving Decimal precision."""
    merged = current.model_dump(mode="python")
    changed_fields: list[str] = []

    for field_name in patch.model_fields_set:
        if field_name in {"supplier", "buyer"}:
            sub_patch = getattr(patch, field_name)
            if sub_patch is None:
                raise ValueError(f"'{field_name}' cannot be null.")
            party_dict = dict(merged[field_name])
            for sub_field in sub_patch.model_fields_set:
                party_dict[sub_field] = getattr(sub_patch, sub_field)
                changed_fields.append(f"{field_name}.{sub_field}")
            merged[field_name] = party_dict
        elif field_name == "totals":
            totals_patch = patch.totals
            if totals_patch is None:
                raise ValueError("'totals' cannot be null.")
            totals_dict = dict(merged["totals"])
            for sub_field in totals_patch.model_fields_set:
                totals_dict[sub_field] = getattr(totals_patch, sub_field)
                changed_fields.append(f"totals.{sub_field}")
            merged["totals"] = totals_dict
        elif field_name == "line_items":
            merged["line_items"] = [
                item.model_dump(mode="python") for item in patch.line_items
            ]
            changed_fields.append("line_items")
        else:
            merged[field_name] = getattr(patch, field_name)
            changed_fields.append(field_name)

    return CanonicalInvoice.model_validate(merged), changed_fields
