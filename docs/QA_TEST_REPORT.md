# BillSetu — Full Product QA & Verification Report

**Tested Release:** `main` @ `997ff187f75e6fba2cf7ceca32a447cd7f78044c` (plus post-QA UI fixes)  
**Test Environment:** Single-worker FastAPI backend (`uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1`) + Vite frontend (`http://localhost:4173`)  
**Sample Invoice Tested:** `BillSetu_Sample_GST_Invoice.pdf` (*SAMPLE / DEMONSTRATION INVOICE — NOT A REAL TAX DOCUMENT*)

---

## 1. Summary of Automated & Live Verification

| Suite / Check | Command / Channel | Result |
| --- | --- | --- |
| **Backend Pytest Suite** | `..\.venv\Scripts\python.exe -u -m pytest tests -v` (from `backend/`) | **252 passed, 1 skipped** (`test_storage_path_rejects_traversal_outside_absolute_and_symlink_escape` skipped on Windows symlink privilege) |
| **Frontend Workflow Tests** | `node --test tests/m5c2_review_workflow.test.mjs` | **10 passed, 0 failed** (including regression test 19) |
| **Frontend Production Build** | `npm run build` (`vite build`) | **Succeeded** (`2167 modules transformed`, built in `1.45s`) |
| **Live API E2E (Auth, Isolation, Upload, Gemini, R01–R12, Patch, Confirm, Audit, GSTR-1, Exports)** | Live HTTP (`127.0.0.1:8000`) + SQLite audit chain check | **Passed** (`hash_chain_valid: true`, `65` events verified) |
| **Live Browser UI E2E** | Browser subagent on `http://localhost:4173` (50 requests, 0 console errors) | **Passed with 5 UI/UX defects identified & fixed** |

---

## 2. Functional Test Cases (Parts 3A–3J)

### A. Authentication & Session Management
| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| Unauthenticated `GET /api/auth/me`, `/api/invoices`, `/api/documents` | `401 Unauthorized` | Returned `401` on all three | **PASS** |
| Register clean demo account (`POST /api/auth/register`) | `201 Created` + `HttpOnly` session cookie | `201 Created`; `GET /api/auth/me` returned `200` | **PASS** |
| Invalid password login (`POST /api/auth/login`) | `401 Unauthorized` | Returned `401` | **PASS** |
| Logout (`POST /api/auth/logout`) | `200 OK` + session revoked | `200 OK`; subsequent `GET /api/auth/me` returned `401` | **PASS** |
| Browser reload session persistence | Active session & workspace persist across reload | Reloaded `http://localhost:4173`; session & `My Business` persisted | **PASS** |

### B. Business Workspace & Cross-Business Isolation
| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| Distinct business per account (`GET /api/businesses/current`) | Business A and Business B receive distinct `id`s | Distinct UUIDs returned (`200 OK`) | **PASS** |
| Cross-business document & content access | Business B gets `404` for Business A's document | `GET /api/documents/{id}` → `404`; `/content` → `404` | **PASS** |
| Cross-business invoice read, patch, confirm | Business B gets `404` on all operations | `GET`, `PATCH`, and `POST /confirm` all returned `404` | **PASS** |

### C. Invoice Upload & File Security
| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| Disallowed extension (`evil.exe`) | Rejected (`415`) | Returned `415` | **PASS** |
| Spoofed PDF (`fake.pdf` without PDF magic bytes) | Rejected (`415`) | Returned `415` | **PASS** |
| Valid PDF (`BillSetu_Sample_GST_Invoice.pdf`) | `201 Created`, `status: uploaded`, matching SHA-256 | `201 Created`, `status: uploaded`, `sha256` matched local file | **PASS** |
| Duplicate Save/Confirm guard in UI | Concurrent Save disabled via `savingDraftRef` | Verified in `m5c2_review_workflow.test.mjs` (#12) | **PASS** |

### D. AI Extraction (Gemini vs. Deterministic Fallback)
| Field | Expected (from Sample PDF) | Actual Extracted (`POST /api/documents/{id}/extract`) | Status |
| --- | --- | --- | --- |
| **Extraction Engine** | Gemini (`document_quality_notes: []`) | Gemini used (`document_quality_notes: []`; fallback adds `"Extracted via local deterministic engine"`) | **PASS** |
| **Supplier** | `ABC OFFICE SOLUTIONS PRIVATE LIMITED`, `07AABCA1234C1Z5`, State `07` | `ABC OFFICE SOLUTIONS PRIVATE LIMITED`, `07AABCA1234C1Z5`, State `07` | **PASS** |
| **Buyer** | `XYZ RETAIL TRADERS`, `07AABCT5678D1Z3`, State `07` | `XYZ RETAIL TRADERS`, `07AABCT5678D1Z3`, State `07` | **PASS** |
| **Invoice No & Date** | `ABS/2026/00127`, `23-Nov-2026` | `ABS/2026/00127`, `2026-11-23` | **PASS** |
| **Place of Supply** | Delhi (`07`) | `07` | **PASS** |
| **Line Items (3)** | Keyboard (8471, 5×₹1,200=₹6,000, 18%), Dock (8471, 2×₹4,500=₹9,000, 18%), Mouse (8471, 5×₹600=₹3,000, 18%) | All 3 items, HSN `8471`, quantities, rates, taxable values, CGST/SGST extracted identically | **PASS** |
| **Totals** | Taxable ₹18,000, CGST ₹1,620, SGST ₹1,620, Printed Grand Total ₹25,880 | `18000.0`, `1620.0`, `1620.0`, `25880.0` | **PASS** |
| **Due Date / Payment Terms / Amount in Words** | `23-Dec-2026`, `Net 30`, `Twenty-Five Thousand Eight Hundred Eighty Only` | **Not extracted** — these fields are not in `CanonicalInvoice` schema | **GAP (Documented)** |

### E. Deterministic GST Validation (R01–R12)
| Rule / Check | Expected Behavior | Actual Result | Status |
| --- | --- | --- | --- |
| **R03 (Grand Total)** | Detect ₹25,880 vs ₹21,240 (`₹4,640` difference) | Triggered `R03` (`error`, `totals.grand_total`): *"Grand total does not reconcile with taxable value and taxes."* | **PASS** |
| **R01 (GSTIN Mod-36)** | Check `07AABCA1234C1Z5` & `07AABCT5678D1Z3` | Both synthetic GSTINs failed Mod-36 checksum → 2 `R01` `error` issues (expected; validator not weakened) | **PASS** |
| **R02, R04, R06, R07, R08, R10** | Line math, CGST+SGST split, serial, Rule 46, HSN `8471`, `b2b` bucket | All passed; `gstr1_bucket: "b2b"` | **PASS** |
| **Amount-in-Words Consistency** | Cross-check printed words against numeric total | **Not implemented** in `CanonicalInvoice` or R01–R12 | **GAP (Documented)** |

### F. Review, Correction & Revalidation
| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| Edit `grand_total` `25880` → `21240` (`PATCH /api/invoices/{id}`) | `200 OK`, `R03` clears, `R01` remains | `200 OK`; issue count dropped `3 → 2`; `R03` cleared; Expected total showed `Total matches` | **PASS** |
| UI Discard on unsaved edit | Reverts to saved baseline without `PATCH` | `HSN / SAC` edit (`8471 → 9999`) reverted to `8471` on `Discard` | **PASS** |
| Blocked confirm & export while `R01` errors remain | `409 Conflict` | `POST /confirm` → `409`; `GET /export/json` & `/export/csv` → `409` | **PASS** |

### G. Confirmation & Idempotency
*(Verified with valid Mod-36 check digits on a separate clean test invoice derived from the sample PDF)*

| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| `POST /api/invoices/{id}/confirm` when `export_ready: true` | `200 OK`, `review_status: confirmed` | `200 OK`, `review_status: "confirmed"`, `confirmed_at` persisted | **PASS** |
| Duplicate `POST /api/invoices/{id}/confirm` | Idempotent `200 OK`, same `confirmed_at` | `200 OK`, `confirmed_at` identical (`True`) | **PASS** |

### H. Audit Trail & Hash-Chain Integrity
| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| Invoice & document audit logs | Chronological events for upload, security, extraction, validation, update | `GET /api/invoices/{id}/audit` & `/documents/{id}/audit` returned full sequence | **PASS** |
| SQLite SHA-256 hash chain | `verify_audit_connection()` returns `valid=True` | `valid: true`, `event_count: 65`, `reason: null` | **PASS** |

### I. GSTR-1 & Exports
| Case | Expected | Actual | Status |
| --- | --- | --- | --- |
| `GET /api/invoices/{id}/gstr1` | `B2B`, taxable `18000.00`, CGST `1620.00`, SGST `1620.00`, total `21240.00`, 3 lines | `200 OK` with exact values | **PASS** |
| `GET /api/invoices/{id}/export/json` & `/export/csv` | `200 OK` attachment downloads when `export_ready: true` | JSON (`1246` bytes) & CSV (`826` bytes) downloaded with sanitized filenames | **PASS** |
| Format limitation | Internal normalized draft only | Not certified against official GSTN Offline Tool schema; does not file returns | **Disclosed** |

### J. Other Implemented UI Features
- **30-second demo (`Try Demo`)**, **Help centre → Test document safety (`R12` quarantine replay)**, **GST rule guide (`R01–R12`)**, and **Overview / Exports** views all verified in the live browser session with `0` console errors.

---

## 3. Prioritized Defect Report & Fixes

| ID | Severity | Defect | Root Cause | Fix & Regression Test |
| --- | --- | --- | --- | --- |
| **DEF-1** | **P2** | Uploaded PDF rendered as broken `<img>` instead of `<iframe>` in `ReviewModal` | `processFiles` in `src/App.jsx` set `fileUrl` without `sourceMediaType: file.type`, and `kind` was `'Tax invoice'` | Set `sourceMediaType: result[0].sourceMediaType \|\| file.type \|\| ''` and matched `sourceMediaType?.startsWith('application/pdf')` (`tests/m5c2_review_workflow.test.mjs` #19) |
| **DEF-2** | **P2** | Exports `BackendGstr1Results` showed `'Invoice'` + supplier GSTIN (`07AABCA1234C1Z5`) and `'Loading'` when `backendGstr1` was unset | Line 1257 referenced `invoice.invoiceNumber` (undefined; mapped property is `invoice.no`) and defaulted status to `'Loading'` | Changed to `invoice.no \|\| invoice.invoiceNumber \|\| result?.invoice_number \|\| 'Invoice'` and status fallback to `'Pending'` (`tests/m5c2_review_workflow.test.mjs` #19) |
| **DEF-3** | **P3** | Two `R01` cards in `ReviewModal` did not distinguish `supplier.gstin` vs `buyer.gstin` | Finding card rendered `finding.label` without `finding.field` | Appended `· Supplier GSTIN` / `· Buyer GSTIN` based on `finding.field` |
| **DEF-4** | **P3** | Long email overflowed sidebar footer | `.profile-row-v2 .profile-v2 small` lacked truncation rules in `src/app.css` | Added `min-width: 0` on `>div` and `overflow: hidden; text-overflow: ellipsis; white-space: nowrap` |
| **DEF-5** | **P3** | Singular grammar `"1 record need a closer look"` in Overview | Missing `s` on `need` when `issueCount === 1` in `src/App.jsx` | Fixed to `need${issueCount===1?'s':''}` |

---

## 4. Known Limitations

1. **No live GSTN filing, GSTIN portal lookup, or GSTR-2B ITC verification.**
2. **Sample invoice synthetic GSTINs (`07AABCA1234C1Z5`, `07AABCT5678D1Z3`)** intentionally fail R01 Mod-36 checksums; validators were preserved without weakening.
3. **`due_date`, `payment_terms`, and `amount_in_words`** are outside `CanonicalInvoice` and are not extracted or cross-checked.
4. **Screen recording:** `ffmpeg` and `obs` / `obs64` are not installed on `PATH`, so no `.mp4` was generated; see [DEMO_SCRIPT.md](file:///d:/BillSetu-frontend/docs/DEMO_SCRIPT.md) for exact OBS Studio recording settings.
