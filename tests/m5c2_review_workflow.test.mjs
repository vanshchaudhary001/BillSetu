import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createServer } from 'vite';

function createMemoryStorage() {
  const store = new Map();
  return {
    store,
    getItem(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setItem(key, value) {
      store.set(key, String(value));
    },
    removeItem(key) {
      store.delete(key);
    },
    clear() {
      store.clear();
    },
  };
}

function makeBackendInvoice(overrides = {}) {
  return {
    id: 'inv-1',
    backendInvoiceId: 'inv-1',
    backendDocumentId: 'doc-1',
    businessId: 'biz-1',
    no: 'INV-001',
    isoDate: '2026-11-15',
    date: '2026-11-15',
    party: 'Acme Traders',
    gstin: '27ABCDE1234F1Z5',
    buyerAddress: 'Mumbai, MH',
    pos: 'Maharashtra',
    posStateCode: '27',
    amount: 1000,
    tax: 180,
    cgst: 90,
    sgst: 90,
    igst: 0,
    cess: 0,
    totalWritten: 1180,
    hsn: '8517',
    supplier: 'Sharma Electricals',
    supplierGstin: '09ABCDE1234F1ZY',
    supplierStateCode: '09',
    bucket: 'B2B',
    status: 'review',
    confirmed: false,
    validationAuthority: 'backend',
    backendValidationStale: false,
    items: [
      { description: 'LED Panel', hsn: '8517', quantity: 2, rate: 500, discount: 0 },
    ],
    ...overrides,
  };
}

let viteServer;
let appModule;
let mappersModule;

test.before(async () => {
  globalThis.localStorage = createMemoryStorage();
  globalThis.window = globalThis;
  viteServer = await createServer({
    server: { middlewareMode: true },
    appType: 'custom',
    logLevel: 'silent',
  });
  appModule = await viteServer.ssrLoadModule('/src/App.jsx');
  mappersModule = await viteServer.ssrLoadModule('/src/lib/mappers.js');
});

test.after(async () => {
  await viteServer?.close();
});

test('1 & 2. Draft isolation: editing draft and nested fields does not mutate saved invoice or other invoices', () => {
  const savedA = makeBackendInvoice({
    id: 'inv-a',
    backendInvoiceId: 'inv-a',
    supplier: { name: 'Sharma Electricals', gstin: '09ABCDE1234F1ZY', state_code: '09', address_present: true },
    buyer: { name: 'Acme Traders', gstin: '27ABCDE1234F1Z5', state_code: '27', address_present: true },
    totals: { taxable_value: '1000', cgst_total: '90', sgst_total: '90', igst_total: '0', cess_total: '0', grand_total: '1180' },
  });
  const savedB = makeBackendInvoice({ id: 'inv-b', backendInvoiceId: 'inv-b', no: 'INV-002' });

  const session = appModule.createDraftSession(savedA);
  let draft = appModule.updateDraftField(session.draft, 'no', 'INV-001-EDITED');
  draft = appModule.updateDraftField(draft, 'supplier', { name: 'Sharma Updated' });
  draft = appModule.updateDraftField(draft, 'buyer', { name: 'Acme Updated' });
  draft = appModule.updateDraftField(draft, 'totals', { taxable_value: '1500', grand_total: '1680' });
  draft = appModule.updateDraftField(draft, 'items', [
    { description: 'Updated LED Panel', hsn: '8517', quantity: 3, rate: 500, discount: 0 },
  ]);

  assert.equal(savedA.no, 'INV-001');
  assert.equal(savedA.supplier.name, 'Sharma Electricals');
  assert.equal(savedA.buyer.name, 'Acme Traders');
  assert.equal(savedA.totals.taxable_value, '1000');
  assert.equal(savedA.items[0].quantity, 2);
  assert.equal(savedB.no, 'INV-002');
  assert.equal(appModule.hasUnsavedDraftChanges(draft, session.base), true);
});

test('3, 4 & 5. Successful PATCH sends minimal whitelisted payload, maps canonical response, and updates baseline for reopen', async () => {
  const base = makeBackendInvoice();
  const session = appModule.createDraftSession(base);
  const draft = appModule.updateDraftField(session.draft, 'no', 'INV-001-REV');

  const patchCalls = [];
  const fakePatch = async (invoiceId, patch) => {
    patchCalls.push({ invoiceId, patch });
    return {
      invoice_id: invoiceId,
      review_status: 'pending_review',
      confirmed_at: null,
      confirmed_by_user_id: null,
      validated_at: '2026-12-04T15:00:00Z',
      invoice: {
        invoice_number: 'INV-001-REV',
        invoice_date: '2026-11-15',
        place_of_supply_state_code: '27',
        document_type: 'tax_invoice',
        transaction_direction: 'outward_sale',
        supplier: { name: 'Sharma Electricals', gstin: '09ABCDE1234F1ZY', state_code: '09' },
        buyer: { name: 'Acme Traders', gstin: '27ABCDE1234F1Z5', state_code: '27' },
        totals: { taxable_value: '1000', cgst_total: '90', sgst_total: '90', igst_total: '0', cess_total: '0', grand_total: '1180' },
        line_items: [{ description: 'LED Panel', hsn_sac: '8517', quantity: '2', unit_rate: '500', discount: '0' }],
      },
      validation: null,
    };
  };

  const result = await appModule.saveBackendInvoiceDraft({
    draft,
    base: session.base,
    patchFn: fakePatch,
    mapFn: mappersModule.mapBackendReviewToFrontendInvoice,
  });

  assert.equal(result.status, 'saved');
  assert.equal(patchCalls.length, 1);
  assert.equal(patchCalls[0].invoiceId, 'inv-1');
  assert.deepEqual(patchCalls[0].patch, { invoice_number: 'INV-001-REV' });
  assert.equal(result.savedInvoice.no, 'INV-001-REV');
  assert.equal(result.savedInvoice.businessId, 'biz-1');

  // Reopening uses the backend-saved invoice as baseline with no unsaved changes
  const reopened = appModule.createDraftSession(result.savedInvoice);
  assert.equal(reopened.draft.no, 'INV-001-REV');
  assert.equal(appModule.hasUnsavedDraftChanges(reopened.draft, reopened.base), false);
});

test('6 & 7. Discard restores saved baseline without PATCH and detects unsaved changes on close', () => {
  const base = makeBackendInvoice();
  const session = appModule.createDraftSession(base);
  const edited = appModule.updateDraftField(session.draft, 'party', 'Changed Buyer');

  assert.equal(appModule.hasUnsavedDraftChanges(edited, session.base), true);
  const discarded = appModule.discardInvoiceDraft(session.base);
  assert.equal(discarded.draft.party, 'Acme Traders');
  assert.equal(appModule.hasUnsavedDraftChanges(discarded.draft, discarded.base), false);
});

test('8, 9, 10 & 11. Failed PATCH (401, 403, 404, 409, 422, 429, 5xx) retains draft and formats clear error messages', async () => {
  const base = makeBackendInvoice();
  const session = appModule.createDraftSession(base);
  const draft = appModule.updateDraftField(session.draft, 'amount', 1200);

  const statuses = [
    [401, '', /session is not active/i],
    [403, '', /permission/i],
    [404, '', /could not be found/i],
    [409, 'Blocking validation conflict', /conflict|Blocking validation conflict/i],
    [422, [{ loc: ['body', 'totals', 'taxable_value'], msg: 'must be positive' }], /taxable_value: must be positive/i],
    [429, '', /Too many save attempts/i],
    [500, 'Internal error', /server error/i],
  ];

  for (const [status, detail, expectedPattern] of statuses) {
    const err = Object.assign(new Error('Request failed'), { status, detail });
    await assert.rejects(
      () => appModule.saveBackendInvoiceDraft({
        draft,
        base: session.base,
        patchFn: async () => { throw err; },
        mapFn: mappersModule.mapBackendReviewToFrontendInvoice,
      }),
    );
    const formatted = appModule.formatPatchErrorMessage(err);
    assert.match(formatted, expectedPattern);
    // Draft remains untouched after failure
    assert.equal(draft.amount, 1200);
    assert.equal(base.amount, 1000);
  }
});

test('12. Duplicate Save prevention: App.jsx guards concurrent submissions via savingDraftRef and disabled Save button', () => {
  const appSource = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
  assert.match(appSource, /if\s*\(savingDraftRef\.current\s*\|\|\s*activeDraftSession\.saving\)\s*return;/);
  assert.match(appSource, /disabled=\{saving\}/);
});

test('13 & 14. Nested supplier, buyer, totals, and line-item changes generate minimal canonical PATCH payloads', () => {
  const base = makeBackendInvoice({
    supplier: { name: 'Supplier A', gstin: '09ABCDE1234F1ZY', state_code: '09', address_present: true },
    buyer: { name: 'Buyer A', gstin: '27ABCDE1234F1Z5', state_code: '27', address_present: true },
    totals: { taxable_value: '1000', cgst_total: '90', sgst_total: '90', igst_total: '0', cess_total: '0', grand_total: '1180' },
    items: [{ description: 'Item 1', hsn: '8517', quantity: 1, rate: 1000, discount: 0 }],
  });
  let draft = appModule.cloneInvoiceDraft(base);
  draft = appModule.updateDraftField(draft, 'supplier', { name: 'Supplier B' });
  draft = appModule.updateDraftField(draft, 'buyer', { gstin: '29ABCDE1234F1Z1' });
  draft = appModule.updateDraftField(draft, 'totals', { taxable_value: '1200', grand_total: '1380' });
  draft = appModule.updateDraftField(draft, 'items', [
    { description: 'Item 1', hsn: '8517', quantity: 2, rate: 600, discount: 0 },
  ]);

  const patch = mappersModule.buildCanonicalPatchPayload(draft, base);
  assert.deepEqual(patch, {
    supplier: { name: 'Supplier B' },
    buyer: { gstin: '29ABCDE1234F1Z1' },
    totals: { taxable_value: '1200', grand_total: '1380' },
    line_items: [{ description: 'Item 1', hsn_sac: '8517', quantity: '2', unit_rate: '600', discount: '0' }],
  });
});

test('15 & 16. No localStorage or IndexedDB draft persistence during draft editing or discard', async () => {
  const storage = createMemoryStorage();
  let setItemCalls = 0;
  storage.setItem = () => { setItemCalls += 1; };
  globalThis.localStorage = storage;

  let indexedDbOpenCalls = 0;
  globalThis.indexedDB = {
    open() {
      indexedDbOpenCalls += 1;
      throw new Error('indexedDB must not be called for drafts');
    },
  };

  const base = makeBackendInvoice();
  const session = appModule.createDraftSession(base);
  const draft = appModule.updateDraftField(session.draft, 'no', 'INV-UNSAVED');
  appModule.hasUnsavedDraftChanges(draft, session.base);
  appModule.discardInvoiceDraft(session.base);

  assert.equal(setItemCalls, 0);
  assert.equal(indexedDbOpenCalls, 0);
});

test('17. Invoice isolation: switching between invoices creates independent draft sessions', () => {
  const inv1 = makeBackendInvoice({ id: 'inv-1', backendInvoiceId: 'inv-1', no: 'INV-001', businessId: 'biz-1' });
  const inv2 = makeBackendInvoice({ id: 'inv-2', backendInvoiceId: 'inv-2', no: 'INV-002', businessId: 'biz-1' });

  const s1 = appModule.createDraftSession(inv1);
  const d1 = appModule.updateDraftField(s1.draft, 'no', 'INV-001-DRAFT');
  const s2 = appModule.createDraftSession(inv2);

  assert.equal(d1.no, 'INV-001-DRAFT');
  assert.equal(s2.draft.no, 'INV-002');
  assert.equal(s2.base.businessId, 'biz-1');
  assert.equal(appModule.hasUnsavedDraftChanges(s2.draft, s2.base), false);
});

test('18. Backend confirmation persistence: confirmBackendInvoiceRecord syncs confirmed state and handles errors', async () => {
  const base = makeBackendInvoice({ status: 'ready', confirmed: false });
  const confirmCalls = [];
  const fakeConfirm = async invoiceId => {
    confirmCalls.push(invoiceId);
    return {
      invoice_id: invoiceId,
      review_status: 'confirmed',
      confirmed_at: '2026-12-12T00:30:00Z',
      confirmed_by_user_id: 'user-1',
      validated_at: '2026-12-12T00:29:00Z',
      invoice: {
        invoice_number: 'INV-001',
        invoice_date: '2026-11-15',
        place_of_supply_state_code: '27',
        document_type: 'tax_invoice',
        transaction_direction: 'outward_sale',
        supplier: { name: 'Sharma Electricals', gstin: '09ABCDE1234F1ZY', state_code: '09' },
        buyer: { name: 'Acme Traders', gstin: '27ABCDE1234F1Z5', state_code: '27' },
        totals: { taxable_value: '1000', cgst_total: '90', sgst_total: '90', igst_total: '0', cess_total: '0', grand_total: '1180' },
        line_items: [{ description: 'LED Panel', hsn_sac: '8517', quantity: '2', unit_rate: '500', discount: '0' }],
      },
      validation: null,
    };
  };

  const { confirmedInvoice } = await appModule.confirmBackendInvoiceRecord({
    invoice: base,
    confirmFn: fakeConfirm,
    mapFn: mappersModule.mapBackendReviewToFrontendInvoice,
  });

  assert.deepEqual(confirmCalls, ['inv-1']);
  assert.equal(confirmedInvoice.confirmed, true);
  assert.equal(confirmedInvoice.reviewStatus, 'confirmed');
  assert.equal(confirmedInvoice.confirmedAt, '2026-12-12T00:30:00Z');
  assert.equal(confirmedInvoice.confirmedByUserId, 'user-1');

  // Rejection leaves base invoice unconfirmed
  await assert.rejects(
    () => appModule.confirmBackendInvoiceRecord({
      invoice: base,
      confirmFn: async () => { throw Object.assign(new Error('Conflict'), { status: 409 }); },
      mapFn: mappersModule.mapBackendReviewToFrontendInvoice,
    }),
  );
  assert.equal(base.confirmed, false);

  const appSource = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
  assert.match(appSource, /confirmBackendInvoice/);
  assert.match(appSource, /confirmBackendInvoiceRecord/);
});

test('19. Uploaded PDF media type and BackendGstr1Results invoice number fallback', () => {
  const appSource = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
  assert.match(appSource, /sourceMediaType:\s*result\[0\]\.sourceMediaType\s*\|\|\s*file\.type/);
  assert.match(appSource, /sourceMediaType\?\.startsWith\('application\/pdf'\)/);
  assert.match(appSource, /invoice\.no\s*\|\|\s*invoice\.invoiceNumber\s*\|\|\s*result\?\.invoice_number/);
});
