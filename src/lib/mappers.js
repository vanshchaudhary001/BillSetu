import { normalizeDate } from './intake.js';
import { STATE_CODES } from './gst.js';

// Shown when the list endpoint's invoice has no validation result attached yet.
// A record can only be confirmed once the backend has validated it.
export const SERVER_VALIDATION_PENDING = 'No backend validation result has been loaded for this invoice yet. Open the record to request one from Bill Setu.';

const numberValue = value => {
  if (value === null || value === undefined || value === '') return 0;
  const number = Number(value);
  return Number.isFinite(number) ? number : 0;
};

const validationStatuses = {
  validated: 'ready',
  review_required: 'review',
  blocked: 'blocked',
};

export function mapBackendValidationToFrontendInvoice(invoice, validation, validationError = '') {
  if (validation) {
    const validStatus = Object.hasOwn(validationStatuses, validation.status);
    const validIssues = Array.isArray(validation.issues)
      && validation.issues.every(issue => issue
        && typeof issue.rule_id === 'string'
        && ['advisory', 'warning', 'error', 'critical'].includes(issue.severity)
        && typeof issue.message_en === 'string');
    if (!validStatus
      || !validIssues
      || !Array.isArray(validation.confidence)
      || typeof validation.fingerprint !== 'string'
      || typeof validation.export_ready !== 'boolean'
      || !validation.summary
      || typeof validation.summary !== 'object'
      || typeof validation.summary.headline !== 'string'
      || typeof validation.summary.message !== 'string') {
      throw new Error('The backend returned an unexpected validation response.');
    }
  }

  const ruleOccurrences = new Map();
  const findings = validation
    ? validation.issues.map(issue => {
      const occurrence = ruleOccurrences.get(issue.rule_id) || 0;
      ruleOccurrences.set(issue.rule_id, occurrence + 1);
      return {
        id: occurrence ? `${issue.rule_id}-${occurrence}` : issue.rule_id,
        ruleId: issue.rule_id,
        label: issue.rule_id,
        severity: ['error', 'critical'].includes(issue.severity) ? 'error' : 'warning',
        message: issue.message_en,
        field: issue.field_path || '',
        suggestedFix: issue.suggested_value || '',
        authority: 'backend',
      };
    })
    : validationError
      ? [{
        id: 'BACKEND_VALIDATION',
        label: 'Backend validation unavailable',
        severity: 'error',
        message: validationError,
        field: 'validation',
        suggestedFix: '',
        authority: 'backend',
      }]
      : [];
  const backendBucket = validation?.gstr1_bucket;

  return {
    ...invoice,
    validationAuthority: 'backend',
    backendValidation: validation || null,
    backendValidationStatus: validation?.status || null,
    backendValidationError: validation ? '' : validationError,
    backendValidationStale: Boolean(invoice.backendValidationStale),
    backendConfidence: validation?.confidence || [],
    backendGstr1: invoice.backendGstr1 || null,
    backendGstr1Status: invoice.backendGstr1
      ? 'available'
      : validation
        ? invoice.backendGstr1Status || 'pending'
        : invoice.backendGstr1Status || '',
    backendGstr1Error: invoice.backendGstr1 ? '' : invoice.backendGstr1Error || '',
    findings,
    status: invoice.direction === 'purchase'
      ? 'purchase'
      : invoice.backendQuarantined
        ? 'blocked'
        : validation
          ? validationStatuses[validation.status]
          : 'review',
    bucket: backendBucket ? backendBucket.toUpperCase() : invoice.direction === 'purchase' ? 'Purchase' : 'Review',
    issues: validation
      ? findings.map(finding => finding.label)
      : validationError
        ? [`Backend validation unavailable: ${validationError}`]
        : [],
  };
}

export function mapBackendGstr1ToFrontendInvoice(invoice, gstr1Record) {
  const amountFields = ['taxable_value', 'cgst_total', 'sgst_total', 'igst_total', 'cess_total', 'grand_total'];
  const validRecord = gstr1Record
    && typeof gstr1Record === 'object'
    && typeof gstr1Record.invoice_number === 'string'
    && typeof gstr1Record.invoice_date === 'string'
    && ['B2B', 'B2CL', 'B2CS'].includes(gstr1Record.invoice_type)
    && amountFields.every(field => Number.isFinite(Number(gstr1Record[field])))
    && Array.isArray(gstr1Record.line_items)
    && gstr1Record.line_items.every(item => item && typeof item === 'object');
  if (!validRecord) {
    throw new Error('The backend returned an unexpected GSTR-1 response.');
  }

  return {
    ...invoice,
    backendGstr1: gstr1Record,
    backendGstr1Status: 'available',
    backendGstr1Error: '',
  };
}

export function markBackendGstr1Unavailable(invoice, error) {
  return {
    ...invoice,
    backendGstr1: invoice.backendGstr1 || null,
    backendGstr1Status: invoice.backendGstr1 ? 'available' : 'unavailable',
    backendGstr1Error: invoice.backendGstr1 ? '' : error,
  };
}

export function mapCanonicalInvoiceToFrontendInvoice(canonicalInvoice, metadata = {}) {
  if (!canonicalInvoice || typeof canonicalInvoice !== 'object') {
    throw new Error('The backend returned an unexpected extraction response.');
  }

  const invoice = canonicalInvoice;
  const totals = invoice.totals || {};
  const buyer = invoice.buyer || {};
  const supplier = invoice.supplier || {};
  const isoDate = normalizeDate(invoice.invoice_date || '') || '';
  const taxable = numberValue(totals.taxable_value);
  const cgst = numberValue(totals.cgst_total);
  const sgst = numberValue(totals.sgst_total);
  const igst = numberValue(totals.igst_total);
  const cess = numberValue(totals.cess_total);
  const tax = cgst + sgst + igst + cess;
  const grandTotal = numberValue(totals.grand_total);
  const direction = invoice.transaction_direction === 'inward_purchase' ? 'purchase' : 'sale';
  const quarantine = invoice.suspicious_instruction_text_detected || invoice.document_type === 'unreadable';
  const sharpness = invoice.image_sharpness;
  const confidence = sharpness === null || sharpness === undefined
    ? 82
    : Math.round(Math.max(0, Math.min(1, numberValue(sharpness))) * 100);
  const items = Array.isArray(invoice.line_items)
    ? invoice.line_items.map(item => ({
      description: item.description || '',
      quantity: numberValue(item.quantity),
      rate: numberValue(item.unit_rate),
      discount: numberValue(item.discount),
      hsn: item.hsn_sac || '',
    }))
    : [];

  // The CanonicalInvoice has no frontend party-address or review-confidence
  // equivalent; address is set by App.jsx profile context and existing defaults
  // are used for missing extracted values.
  const frontendInvoice = {
    id: metadata.invoiceId || metadata.documentId || `api-${crypto.randomUUID()}`,
    no: String(invoice.invoice_number || '').trim() || 'Invoice to identify',
    party: String(buyer.name || '').trim() || 'Buyer to confirm',
    gstin: String(buyer.gstin || '').trim() || 'Unregistered',
    date: isoDate,
    isoDate,
    amount: taxable,
    tax,
    cgst,
    sgst,
    igst,
    cess,
    taxHeadsCaptured: [cgst, sgst, igst, cess].some(value => value > 0),
    totalWritten: grandTotal || taxable + tax,
    bucket: 'Review',
    status: quarantine ? 'blocked' : 'review',
    issues: quarantine
      ? ['Backend quarantined this document for manual review']
      : ['Backend extraction — compare each field with the original document'],
    source: metadata.fileName || 'Backend extraction',
    confidence,
    color: 'mint',
    kind: invoice.document_type === 'credit_note' ? 'Credit note' : 'Tax invoice',
    supplier: String(supplier.name || '').trim(),
    supplierGstin: String(supplier.gstin || '').trim(),
    supplierStateCode: String(supplier.state_code || '').trim(),
    buyerAddress: '',
    pos: '',
    posStateCode: String(invoice.place_of_supply_state_code || '').trim(),
    hsn: String(items[0]?.hsn || ''),
    direction,
    rawText: '',
    items,
    backendDocumentId: metadata.documentId || '',
    backendInvoiceId: metadata.invoiceId || '',
    businessId: metadata.businessId || '',
    extractionSource: 'backend',
  };

  return mapBackendValidationToFrontendInvoice(
    frontendInvoice,
    metadata.validation || null,
    metadata.validationError || '',
  );
}

/**
 * One invoice as returned by the business-scoped list endpoint.
 *
 * The list carries invoice-header facts only, so nothing here downloads line
 * items or document contents. Validation is requested later, on demand, when
 * the record is opened.
 */
export function mapServerInvoiceSummaryToFrontendInvoice(summary, metadata = {}) {
  if (!summary || typeof summary !== 'object' || typeof summary.invoice_id !== 'string') {
    throw new Error('The backend returned an unexpected invoice list row.');
  }

  const isoDate = normalizeDate(summary.invoice_date || '') || '';
  const taxable = numberValue(summary.taxable_value);
  const cgst = numberValue(summary.cgst_total);
  const sgst = numberValue(summary.sgst_total);
  const igst = numberValue(summary.igst_total);
  const cess = numberValue(summary.cess_total);
  const tax = cgst + sgst + igst + cess;
  const grandTotal = numberValue(summary.grand_total);
  const direction = summary.transaction_direction === 'inward_purchase' ? 'purchase' : 'sale';
  const posStateCode = String(summary.place_of_supply_state_code || '').trim();
  const document = metadata.document || null;

  const frontendInvoice = {
    // The backend invoice id is the authoritative identity for a persisted
    // invoice, so it is also the local row key. That keeps cache reconciliation
    // a plain id match instead of a second identifier scheme.
    id: summary.invoice_id,
    no: String(summary.invoice_number || '').trim() || 'Invoice to identify',
    party: String(summary.buyer_name || '').trim() || 'Buyer to confirm',
    gstin: String(summary.buyer_gstin || '').trim() || 'Unregistered',
    date: isoDate,
    isoDate,
    amount: taxable,
    tax,
    cgst,
    sgst,
    igst,
    cess,
    taxHeadsCaptured: [cgst, sgst, igst, cess].some(value => value > 0),
    totalWritten: grandTotal || taxable + tax,
    bucket: 'Review',
    status: direction === 'purchase' ? 'purchase' : 'review',
    issues: [],
    source: document?.filename || 'Bill Setu business record',
    confidence: 82,
    color: 'mint',
    kind: 'Tax invoice',
    supplier: String(summary.supplier_name || '').trim(),
    supplierGstin: '',
    supplierStateCode: '',
    supplierAddress: '',
    buyerAddress: '',
    pos: STATE_CODES[posStateCode] || '',
    posStateCode,
    hsn: '',
    direction,
    rawText: '',
    items: [],
    backendDocumentId: summary.document_id || '',
    backendInvoiceId: summary.invoice_id,
    businessId: metadata.businessId || '',
    extractionSource: 'backend',
    serverLoadedAt: metadata.loadedAt || '',
  };

  return mapBackendValidationToFrontendInvoice(
    frontendInvoice,
    metadata.validation || null,
    metadata.validationError || SERVER_VALIDATION_PENDING,
  );
}

const PROTECTED_OR_UI_ONLY_KEYS = new Set([
  'id',
  'invoice_id',
  'business_id',
  'businessId',
  'backendInvoiceId',
  'backendDocumentId',
  'review_status',
  'reviewStatus',
  'confirmed',
  'confirmed_at',
  'confirmedAt',
  'confirmed_by_user_id',
  'confirmedByUserId',
  'validated_at',
  'validatedAt',
  'bucket',
  'status',
  'issues',
  'findings',
  'backendValidation',
  'backendValidationStatus',
  'backendValidationError',
  'backendValidationStale',
  'backendConfidence',
  'backendGstr1',
  'backendGstr1Status',
  'backendGstr1Error',
  'validationAuthority',
  'extractionSource',
]);

function decimalInput(value, fieldLabel = 'numeric field', { required = false } = {}) {
  if (value === undefined || value === null) {
    if (required) {
      throw new Error(`Invalid ${fieldLabel}: a numeric value is required.`);
    }
    return null;
  }
  if (typeof value === 'boolean') {
    throw new Error(`Invalid ${fieldLabel}: boolean is not a valid decimal.`);
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      throw new Error(`Invalid ${fieldLabel}: must be a finite number.`);
    }
    return String(value);
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      if (required) {
        throw new Error(`Invalid ${fieldLabel}: a numeric value is required.`);
      }
      return null;
    }
    if (!/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(trimmed)) {
      throw new Error(`Invalid ${fieldLabel}: "${value}" is not a valid decimal.`);
    }
    return trimmed;
  }
  throw new Error(`Invalid ${fieldLabel}: unsupported value type.`);
}

function sameValue(left, right) {
  if (left === right) {
    return true;
  }
  if (left == null && right == null) {
    return true;
  }
  if (typeof left === 'object' || typeof right === 'object') {
    return JSON.stringify(left ?? null) === JSON.stringify(right ?? null);
  }
  return String(left) === String(right);
}

function pickBuyerForPatch(invoice) {
  if (invoice.buyer && typeof invoice.buyer === 'object') {
    const b = invoice.buyer;
    const out = {};
    if ('name' in b) out.name = b.name ?? null;
    if ('gstin' in b) out.gstin = b.gstin ?? null;
    if ('state_code' in b || 'stateCode' in b) out.state_code = b.state_code ?? b.stateCode ?? null;
    if ('address_present' in b || 'addressPresent' in b) {
      out.address_present = Boolean(b.address_present ?? b.addressPresent);
    }
    return out;
  }
  const out = {};
  if ('party' in invoice) out.name = invoice.party ?? null;
  if ('gstin' in invoice) out.gstin = invoice.gstin ?? null;
  if ('buyerStateCode' in invoice || 'buyer_state_code' in invoice) {
    out.state_code = invoice.buyerStateCode ?? invoice.buyer_state_code ?? null;
  }
  if ('buyerAddress' in invoice) {
    out.address_present = Boolean(String(invoice.buyerAddress || '').trim());
  }
  return Object.keys(out).length > 0 ? out : null;
}

function pickSupplierForPatch(invoice) {
  if (invoice.supplier && typeof invoice.supplier === 'object') {
    const s = invoice.supplier;
    const out = {};
    if ('name' in s) out.name = s.name ?? null;
    if ('gstin' in s) out.gstin = s.gstin ?? null;
    if ('state_code' in s || 'stateCode' in s) out.state_code = s.state_code ?? s.stateCode ?? null;
    if ('address_present' in s || 'addressPresent' in s) {
      out.address_present = Boolean(s.address_present ?? s.addressPresent);
    }
    return out;
  }
  const out = {};
  if (typeof invoice.supplier === 'string') out.name = invoice.supplier;
  if ('supplierGstin' in invoice) out.gstin = invoice.supplierGstin ?? null;
  if ('supplierStateCode' in invoice) out.state_code = invoice.supplierStateCode ?? null;
  return Object.keys(out).length > 0 ? out : null;
}

function pickTotalsForPatch(invoice) {
  if (invoice.totals && typeof invoice.totals === 'object') {
    const t = invoice.totals;
    const mapping = [
      ['taxable_value', 'taxableValue'],
      ['cgst_total', 'cgstTotal'],
      ['sgst_total', 'sgstTotal'],
      ['igst_total', 'igstTotal'],
      ['cess_total', 'cessTotal'],
      ['round_off', 'roundOff'],
      ['grand_total', 'grandTotal'],
    ];
    const out = {};
    for (const [snake, camel] of mapping) {
      if (snake in t || camel in t) {
        out[snake] = decimalInput(t[snake] ?? t[camel], snake, { required: true });
      }
    }
    return Object.keys(out).length > 0 ? out : null;
  }
  const out = {};
  const frontendMapping = [
    ['taxable_value', 'amount'],
    ['cgst_total', 'cgst'],
    ['sgst_total', 'sgst'],
    ['igst_total', 'igst'],
    ['cess_total', 'cess'],
    ['round_off', 'roundOff'],
    ['grand_total', 'totalWritten'],
  ];
  for (const [snake, frontKey] of frontendMapping) {
    if (frontKey in invoice) {
      out[snake] = decimalInput(invoice[frontKey], snake, { required: true });
    }
  }
  return Object.keys(out).length > 0 ? out : null;
}

function normalizeLineItemForPatch(item) {
  if (!item || typeof item !== 'object') {
    return null;
  }
  const out = {};
  if ('description' in item) out.description = item.description ?? null;
  if ('hsn_sac' in item || 'hsn' in item) out.hsn_sac = item.hsn_sac ?? item.hsn ?? null;
  if ('unit' in item) out.unit = item.unit ?? null;
  if ('quantity' in item) out.quantity = decimalInput(item.quantity, 'quantity', { required: true });
  if ('unit_rate' in item || 'rate' in item) {
    out.unit_rate = decimalInput(item.unit_rate ?? item.rate, 'unit_rate', { required: true });
  }
  if ('discount' in item) out.discount = decimalInput(item.discount, 'discount', { required: true });
  if ('taxable_value' in item || 'taxableValue' in item) {
    out.taxable_value = decimalInput(item.taxable_value ?? item.taxableValue, 'taxable_value', { required: true });
  }
  if ('gst_rate' in item || 'gstRate' in item) {
    out.gst_rate = decimalInput(item.gst_rate ?? item.gstRate, 'gst_rate', { required: true });
  }
  if ('cgst_amount' in item) out.cgst_amount = decimalInput(item.cgst_amount, 'cgst_amount', { required: true });
  if ('sgst_amount' in item) out.sgst_amount = decimalInput(item.sgst_amount, 'sgst_amount', { required: true });
  if ('igst_amount' in item) out.igst_amount = decimalInput(item.igst_amount, 'igst_amount', { required: true });
  if ('cess_amount' in item) out.cess_amount = decimalInput(item.cess_amount, 'cess_amount', { required: true });
  if ('total_amount' in item) out.total_amount = decimalInput(item.total_amount, 'total_amount', { required: true });
  return out;
}

function pickCanonicalFields(invoice) {
  if (!invoice || typeof invoice !== 'object') {
    return {};
  }
  const result = {};

  if ('document_type' in invoice || 'documentType' in invoice) {
    result.document_type = invoice.document_type ?? invoice.documentType ?? null;
  } else if ('kind' in invoice) {
    result.document_type = invoice.kind === 'Credit note' ? 'credit_note' : 'tax_invoice';
  }

  if ('transaction_direction' in invoice || 'transactionDirection' in invoice) {
    result.transaction_direction = invoice.transaction_direction ?? invoice.transactionDirection ?? null;
  } else if ('direction' in invoice) {
    result.transaction_direction = invoice.direction === 'purchase' ? 'inward_purchase' : 'outward_sale';
  }

  if ('invoice_number' in invoice || 'invoiceNumber' in invoice || 'no' in invoice) {
    result.invoice_number = invoice.invoice_number ?? invoice.invoiceNumber ?? invoice.no ?? null;
  }
  if ('invoice_date' in invoice || 'invoiceDate' in invoice || 'isoDate' in invoice) {
    result.invoice_date = invoice.invoice_date ?? invoice.invoiceDate ?? invoice.isoDate ?? null;
  }
  if ('place_of_supply_state_code' in invoice || 'placeOfSupplyStateCode' in invoice || 'posStateCode' in invoice) {
    result.place_of_supply_state_code =
      invoice.place_of_supply_state_code ?? invoice.placeOfSupplyStateCode ?? invoice.posStateCode ?? null;
  }
  if ('reverse_charge' in invoice || 'reverseCharge' in invoice) {
    result.reverse_charge = invoice.reverse_charge ?? invoice.reverseCharge;
  }
  if ('composition_declaration_detected' in invoice || 'compositionDeclarationDetected' in invoice) {
    result.composition_declaration_detected =
      invoice.composition_declaration_detected ?? invoice.compositionDeclarationDetected;
  }
  if ('document_quality_notes' in invoice || 'documentQualityNotes' in invoice) {
    result.document_quality_notes = invoice.document_quality_notes ?? invoice.documentQualityNotes;
  }
  if ('suspicious_instruction_text_detected' in invoice || 'suspiciousInstructionTextDetected' in invoice) {
    result.suspicious_instruction_text_detected =
      invoice.suspicious_instruction_text_detected ?? invoice.suspiciousInstructionTextDetected;
  }
  if ('image_sharpness' in invoice || 'imageSharpness' in invoice) {
    result.image_sharpness = invoice.image_sharpness ?? invoice.imageSharpness ?? null;
  }

  const supplier = pickSupplierForPatch(invoice);
  if (supplier) {
    result.supplier = supplier;
  }
  const buyer = pickBuyerForPatch(invoice);
  if (buyer) {
    result.buyer = buyer;
  }
  const totals = pickTotalsForPatch(invoice);
  if (totals) {
    result.totals = totals;
  }

  const lineItems = invoice.line_items ?? invoice.lineItems ?? invoice.items;
  if (Array.isArray(lineItems)) {
    result.line_items = lineItems.map(normalizeLineItemForPatch).filter(Boolean);
  }

  for (const key of Object.keys(result)) {
    if (PROTECTED_OR_UI_ONLY_KEYS.has(key)) {
      delete result[key];
    }
  }
  return result;
}

export function mapBackendReviewToFrontendInvoice(currentInvoice, reviewResponse) {
  const safeCurrent = currentInvoice && typeof currentInvoice === 'object' ? currentInvoice : {};
  const safeReview = reviewResponse && typeof reviewResponse === 'object' ? reviewResponse : {};
  const invoiceId = safeReview.invoice_id || safeCurrent.backendInvoiceId || safeCurrent.id || '';

  const mappedBase = safeReview.invoice
    ? mapCanonicalInvoiceToFrontendInvoice(safeReview.invoice, {
        invoiceId,
        documentId: safeCurrent.backendDocumentId || '',
        businessId: safeCurrent.businessId || '',
        fileName: safeCurrent.source || '',
        validation: safeReview.validation || null,
      })
    : mapBackendValidationToFrontendInvoice(
        { ...safeCurrent },
        safeReview.validation || null,
        '',
      );

  return {
    ...safeCurrent,
    ...mappedBase,
    id: safeCurrent.id || invoiceId || mappedBase.id,
    backendInvoiceId: invoiceId || mappedBase.backendInvoiceId || '',
    backendDocumentId: safeCurrent.backendDocumentId || mappedBase.backendDocumentId || '',
    businessId: safeCurrent.businessId || mappedBase.businessId || '',
    backendValidationStale: false,
    reviewStatus: safeReview.review_status || 'pending_review',
    confirmedAt: safeReview.confirmed_at ?? null,
    confirmedByUserId: safeReview.confirmed_by_user_id ?? null,
    validatedAt: safeReview.validated_at ?? null,
  };
}

export function buildCanonicalPatchPayload(draftInvoice, baseInvoice = null) {
  const draft = pickCanonicalFields(draftInvoice);
  if (!baseInvoice) {
    return draft;
  }

  const base = pickCanonicalFields(baseInvoice);
  const patch = {};

  for (const [key, value] of Object.entries(draft)) {
    if (key === 'supplier' || key === 'buyer' || key === 'totals') {
      const baseNested = base[key] && typeof base[key] === 'object' ? base[key] : {};
      const nestedDiff = {};
      for (const [subKey, subVal] of Object.entries(value || {})) {
        if (!sameValue(subVal, baseNested[subKey])) {
          nestedDiff[subKey] = subVal;
        }
      }
      if (Object.keys(nestedDiff).length > 0) {
        patch[key] = nestedDiff;
      }
    } else if (!sameValue(value, base[key])) {
      patch[key] = value;
    }
  }

  return patch;
}
