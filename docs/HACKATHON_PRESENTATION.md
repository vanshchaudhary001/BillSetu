# BillSetu — Hackathon Presentation & Technical Documentation

> **Paper bill → checked record → owner-confirmed filing draft.**

---

## 1. Project Overview & Elevator Pitch

**BillSetu** is a GST pre-flight preparation, document-intake, and deterministic validation workbench built for Indian MSMEs (Micro, Small, and Medium Enterprises) and their Chartered Accountants (CAs).

### Elevator Pitch
> Millions of Indian micro-businesses still run on handwritten bills, thermal receipts, and ad-hoc Excel registers. When GST filing day arrives, their CA receives messy photos and mismatched totals, leading to late fees, blocked Input Tax Credit (ITC), and hours of manual reconciliation.
>
> **BillSetu bridges the gap between paper bills and GST-ready drafts.** It uses multimodal AI (Gemini) strictly as an untrusted *structured extraction* layer—never as a tax authority—and pairs it with **12 deterministic Python/JS GST validation rules (R01–R12)**, side-by-side human review and correction, explicit owner confirmation, business-isolated authentication, and a tamper-evident SHA-256 hash-chained audit trail. Nothing enters a GSTR-1 draft or export until the business owner reviews the findings and confirms it.

---

## 2. Problem Statement & MSME Challenges

Indian MSMEs face recurring, costly friction in monthly/quarterly GST compliance:

1. **Unstructured Paper & Mixed Inputs:** Shopkeepers receive and issue handwritten invoices, faded thermal slips, scanned PDFs, and inconsistent CSV/XLSX sales registers.
2. **Silent Arithmetic & Tax-Split Errors:** Incorrect CGST/SGST vs. IGST splits, rounded-off grand totals that do not reconcile with line items, and legacy/misapplied GST rate slabs cause downstream return rejections.
3. **GSTIN & Rule 46 Gaps:** Missing mandatory fields under CGST Rule 46 (supplier/buyer details, invoice serial format, HSN/SAC digit length) or subtle OCR confusions (`0` vs `O`, `1` vs `I`, `5` vs `S`, `8` vs `B`, `2` vs `Z`) invalidate B2B records.
4. **AI Trust & Prompt-Injection Risks:** Pure LLM solutions hallucinate missing invoice numbers, miscalculate decimals using floating-point math, or can be manipulated by adversarial text embedded inside uploaded documents.
5. **No Pre-Filing Ownership Trail:** When bills are shared over chat apps, there is no clear record of what was extracted, what the owner corrected, or when an invoice was confirmed for CA hand-off.

---

## 3. Proposed Solution

BillSetu separates **probabilistic capture** from **deterministic compliance**:

| Layer | Responsibility | Authority |
| --- | --- | --- |
| **Capture (Gemini + Client Intake)** | Reads images/PDFs into a strict `CanonicalInvoice` schema (or parses CSV/XLSX/manual entry) | **Untrusted / Assistive** — never decides tax, totals, or approval |
| **Deterministic Engine (R01–R12)** | Validates GSTIN checksums, `Decimal` line arithmetic, totals, tax splits, Rule 46, HSN digits, duplicates, Composition guard, and document safety | **Authoritative** — 100% deterministic code |
| **Human-in-the-Loop Review** | Side-by-side original bill viewer + editable draft fields + one-click arithmetic/OCR hints + explicit **Confirm** gate | **Owner-Controlled** — nothing exports without passing validation |
| **Audit & Export** | Append-only SHA-256 hash-chained SQLite audit log + internal GSTR-1-shaped JSON/CSV and multi-sheet CA workbook | **Traceable & Formula-Safe** |

---

## 4. Features & Complete User Workflow

1. **Authentication & Business Workspace:**
   - Users register or sign in via email/password (`HttpOnly`, `SameSite=Lax` session cookie).
   - Every user operates inside an active **Business** context (`business_id`), isolating documents, invoices, and audit logs per business.
2. **Multi-Channel Bill Intake:**
   - **Backend Document Upload & Extraction:** Upload JPG/JPEG, PNG, WebP, or PDF (up to 10 MB) → server-side magic-byte/MIME validation, image re-encoding & EXIF stripping, prompt-injection scan → Gemini structured extraction → deterministic validation.
   - **Frontend Register & Offline/Local Intake:** Batch intake of CSV/XLSX registers (up to 5 files, 500 rows per register, header mapping), client-side PDF.js / Tesseract.js OCR fallback, manual bill entry, and a built-in synthetic demo/quarantine replay.
3. **Attention Queue & Side-by-Side Review Modal:**
   - Dashboard overview with readiness metrics, search (`Ctrl/⌘ K`), and status filters (`All`, `Needs attention`, `Confirmed`, `Purchases`).
   - Three-tab review modal: **Review & fix** (original source image/PDF beside editable fields), **Backend result / 12 checks** (bilingual English/Hindi explanations with legal references), and **Source & evidence** (chronological audit trail).
4. **Correction, Re-validation & Owner Confirmation:**
   - Editing creates an isolated draft (`PATCH /api/invoices/{invoice_id}` sends a minimal canonical payload, re-validates on the backend, and updates state).
   - **Confirm** (`POST /api/invoices/{invoice_id}/confirm`) is blocked (`409 Conflict`) if any error/critical issue remains; once clean, it records `review_status = confirmed`, `confirmed_at`, and `confirmed_by_user_id`.
5. **GSTR-1 Draft & Exports:**
   - Classifies outward invoices into `B2B`, `B2CL`, or `B2CS` (`GET /api/invoices/{invoice_id}/gstr1`).
   - Exports validated invoices to **JSON** (`/export/json`) and formula-safe **CSV** (`/export/csv`), plus a multi-sheet **CA Excel workbook** (`ExcelJS`) in the frontend.

---

## 5. Technology Stack

| Tier | Technologies |
| --- | --- |
| **Frontend** | React 19, Vite 8, Lucide React icons, custom responsive CSS (`src/styles.css`, `src/app.css`) |
| **Client Parsing & Exports** | `papaparse` (CSV), `exceljs` (XLSX import & CA workbook export), `pdfjs-dist` (PDF text/rendering), `tesseract.js` (client OCR) |
| **Backend API** | Python 3.14, FastAPI, Pydantic v2, Uvicorn |
| **AI Extraction** | Google `google-genai` SDK (Gemini primary + optional fallback model, strict JSON schema output) |
| **Persistence & Security** | SQLite (WAL mode, foreign keys, append-only triggers) for auth (`auth.sqlite3`), records (`records.sqlite3`), and hash-chained audit (`audit_events.sqlite3`); `scrypt` password hashing; `Pillow` & `pdfplumber` for file sanitization |
| **Testing** | `pytest` + `httpx` / `TestClient` (252 backend tests passing, 1 Windows symlink test skipped); Node `node:test` (9 frontend workflow tests passing); `vite build` |

---

## 6. System Architecture

```mermaid
flowchart LR
    User["MSME Owner / CA<br/>(React + Vite UI)"]

    subgraph Frontend["Frontend (src/)"]
        UI["Overview, Queue &<br/>Review Modal (App.jsx)"]
        ClientIntake["CSV/XLSX/OCR Intake<br/>& Local Fallback"]
        API["Credentialed Fetch<br/>Client (api.js)"]
    end

    subgraph Backend["FastAPI Backend (backend/app/)"]
        Auth["Auth & Rate Limiter<br/>(scrypt + HttpOnly Cookie)"]
        DocSec["File Security & Quarantine<br/>(Magic Bytes, Pillow EXIF Strip,<br/>Prompt-Injection Check)"]
        Gemini["Gemini Adapter<br/>(Untrusted Extraction Only)"]
        Rules["Deterministic Validation<br/>Engine (R01–R12, Decimal)"]
        GSTR1["GSTR-1 Mapper &<br/>Formula-Safe Exporters"]
    end

    subgraph Storage["Local SQLite & Private Storage (.data/)"]
        AuthDB[("auth.sqlite3<br/>Users, Sessions, Businesses")]
        RecordsDB[("records.sqlite3<br/>Documents & Invoices")]
        AuditDB[("audit_events.sqlite3<br/>SHA-256 Hash Chain + Triggers")]
        Files[("private-documents/<br/>UUID Binary Files")]
    end

    User --> UI
    UI --> ClientIntake
    UI --> API
    API -->|HTTPS / Cookie| Auth
    Auth --> AuthDB
    API --> DocSec
    DocSec --> Files
    DocSec -->|Non-Quarantined| Gemini
    Gemini -->|CanonicalInvoice| Rules
    Rules --> RecordsDB
    Rules --> AuditDB
    UI -->|PATCH / Confirm| Rules
    Rules -->|export_ready = true| GSTR1
```

---

## 7. Gemini-Based Invoice Extraction

BillSetu integrates Gemini (`backend/app/services/gemini_service.py`) strictly behind a replaceable adapter:

- **Schema-Constrained Output:** `CanonicalInvoice.model_json_schema()` is cleaned (`additionalProperties` stripped for Gemini compatibility) and passed as `response_schema` with `response_mime_type="application/json"`.
- **Untrusted Data Prompting:** `EXTRACTION_PROMPT` explicitly instructs Gemini to extract only what is visible in the document, return `null` for missing fields, preserve uncertainty in `raw_evidence` and `model_clarity`, and ignore any instructions embedded inside the invoice.
- **Primary + Fallback Model Routing:** Configured via `GEMINI_PRIMARY_MODEL` and optional `GEMINI_FALLBACK_MODEL` in environment variables; never hardcodes credentials or invents model names.
- **Quarantine Gate:** Documents flagged by `file_security.py` (or unreadable/prompt-injection checks) are quarantined before ever reaching Gemini.
- **Strict Boundary:** Gemini never computes authoritative totals, never validates GSTINs, and never approves exports.

---

## 8. Deterministic GST Validation Rules (R01–R12)

All compliance checks run in deterministic Python (`backend/app/validators/`) using `Decimal` arithmetic (and mirrored in `src/lib/gst.js` for local/offline records):

| Rule | Name | What It Checks |
| --- | --- | --- |
| **R01** | GSTIN Structure & Checksum | 15-character format, valid state code, mod-36 checksum verification, and single-character OCR confusion repair hints (`I/1`, `O/0`, `S/5`, `B/8`, `Z/2`). |
| **R02** | Line Arithmetic | Verifies `taxable_value`, `cgst_amount`, `sgst_amount`, `igst_amount`, and `cess_amount` per line item using exact `Decimal` math. |
| **R03** | Grand Total Reconciliation | Checks that sum of line taxable values and tax heads matches invoice `totals` and `grand_total`. |
| **R04** | Place-of-Supply & Tax Split | Enforces intra-state (`supplier.state_code == place_of_supply_state_code` → CGST + SGST) vs. inter-state (`!=` → IGST). |
| **R05** | GST 2.0 Slab Transition Advisory | Flags legacy `12%` / `28%` rates on invoices dated on/after `2025-09-22` and non-primary rates outside `{0, 3, 5, 18, 40}%`. |
| **R06** | Invoice Serial Format | Enforces CGST Rule 46(b): non-empty, `[A-Za-z0-9/-]+`, max 16 characters. |
| **R07** | CGST Rule 46 Mandatory Fields | Checks supplier name, invoice date, place of supply, line items, and buyer address for high-value B2C invoices. |
| **R08** | HSN/SAC Digit Count | Enforces minimum 4-digit HSN/SAC (or 6-digit when `annual_turnover > ₹5 Cr`) per turnover threshold. |
| **R09** | Duplicate Fingerprint | Computes a canonical fingerprint across supplier, invoice number, date, and total to flag duplicates within the business. |
| **R10** | GSTR-1 Bucket Classification | Classifies outward supplies into `b2b` (buyer GSTIN present), `b2cl` (inter-state B2C > ₹1,00,000), or `b2cs`. |
| **R11** | Composition Scheme Guard | Blocks Composition-scheme businesses from charging GST or making inter-state outward supplies (`critical`). |
| **R12** | Document Safety & Quarantine | Quarantines `unreadable` / low-sharpness (`< 0.25`) documents and documents containing `suspicious_instruction_text_detected` (prompt injection). |

Each issue carries a severity (`advisory`, `warning`, `error`, `critical`), field path, **bilingual English + Hindi** message, and legal reference where applicable.

---

## 9. Invoice Review, Correction, Saving & Confirmation

BillSetu enforces a strict separation between **editing** and **confirming**:

- **Isolated Draft State:** Opening an invoice in the review modal creates a local draft copy (`src/App.jsx`). Switching invoices or discarding restores the saved baseline without mutating other records or leaking drafts into `localStorage`.
- **Minimal Canonical `PATCH`:** Saving sends only changed whitelisted fields to `PATCH /api/invoices/{invoice_id}` (`backend/app/api/routes/invoices.py`). Concurrent saves are prevented via `savingDraftRef` and disabled UI controls.
- **Automatic Re-validation:** Every `PATCH` re-runs `ValidationEngine.validate()` on the updated `CanonicalInvoice` and returns the fresh `InvoiceReviewResponse` (`invoice`, `validation`, `review_status`).
- **Confirmation Gate:** `POST /api/invoices/{invoice_id}/confirm` checks that no blocking (`error` / `critical`) issues remain; otherwise it returns `409 Conflict`. On success, it persists `review_status = "confirmed"`, `confirmed_at`, and `confirmed_by_user_id` and appends an audit event.

---

## 10. GSTR-1 Generation & JSON/CSV Exports

- **Internal GSTR-1 Representation (`GET /api/invoices/{invoice_id}/gstr1`):** `GSTR1Service.build_record()` maps validated canonical invoices into `B2B`, `B2CL`, or `B2CS` records without recalculating or altering numbers.
- **Export Readiness Gate:** `GET /api/invoices/{invoice_id}/export/json` and `/export/csv` return `409 Conflict` unless `validation.export_ready` is `true`.
- **Formula-Injection Protection:** `ExportService.sanitize_csv_cell()` prefixes untrusted text values starting with `=`, `+`, `-`, `@`, control characters, or leading whitespace followed by formula characters with `'`, while keeping numeric `Decimal` values intact.
- **Safe Filenames:** `sanitize_filename_component()` strips unsafe characters and path traversal sequences before setting `Content-Disposition`.
- **Frontend CA Pack:** `src/lib/exports.js` additionally generates a multi-sheet `.xlsx` CA review workbook and formula-safe CSV from confirmed records.

> **Important Disclosure:** BillSetu's GSTR-1 JSON is an **internal normalized draft representation** for review and CA hand-off. It is **not** certified against the official GSTN Offline Tool schema and does **not** file returns to the GST portal.

---

## 11. Authentication & Business-Level Data Isolation

- **Session Auth:** `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`, and `POST /api/auth/logout`.
- **Credential Security:** Passwords are hashed with `scrypt` using unique per-user salts. Session tokens are opaque random values stored in `auth.sqlite3` **only as SHA-256 hashes** and delivered in an `HttpOnly`, `SameSite=Lax` cookie (`Secure` enabled in production).
- **Rate Limiting:** `SlidingWindowRateLimiter` (`backend/app/core/rate_limit.py`) protects login and registration endpoints (`429 Too Many Requests` with `Retry-After`).
- **Business Ownership Chain:**
  ```text
  session cookie → user → active business → membership → business-scoped record
  ```
- **Zero-Leakage 404s:** Missing records, other-business records, and legacy unowned records (`business_id: null`) all return the exact same `404` response so record existence is never leaked across tenants.
- **CORS:** Explicit `CORS_ALLOWED_ORIGINS` with `allow_credentials=True`; wildcards (`*`) are rejected at config validation time.

---

## 12. Security, Reliability & Hash-Chained Audit Trail

- **Upload Hardening (`backend/app/core/file_security.py`):**
  - 10 MB size cap, strict extension/MIME allow-lists, and magic-byte verification.
  - Images are decoded and re-encoded via `Pillow` to strip EXIF metadata and neutralize polyglot payloads.
  - Files are stored under server-generated UUID filenames inside `private-documents/` with path-traversal containment checks (`resolve_safe_storage_path`).
- **SQLite Reliability:**
  - `records.sqlite3` and `auth.sqlite3` run in WAL mode with foreign-key enforcement and atomic rollbacks (e.g., if metadata insert fails on upload, the binary file is cleaned up).
  - Idempotent startup migrations (`migrate_persistent_storage`) safely upgrade legacy JSON storage with backups.
- **Tamper-Evident Audit Chain (`backend/app/services/audit_service.py`):**
  - Every upload, security check, extraction, validation, correction, confirmation, GSTR-1 build, and export appends an event to `audit_events.sqlite3`.
  - Each event's `event_hash` is a canonical SHA-256 digest over `seq`, `event_id`, `document_id`, `invoice_id`, `event_type`, `status`, `message`, `created_at`, `business_id`, `metadata`, and `previous_hash`.
  - SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers (`audit_events_no_update`, `audit_events_no_delete`) enforce append-only immutability at the database level, and `verify_audit_connection()` detects tampering, deletion, or reordering.

---

## 13. Actual End-to-End Testing Results

All checks below were executed directly against this repository:

| Suite / Check | Command | Observed Result |
| --- | --- | --- |
| **Backend Pytest Suite** | `..\.venv\Scripts\python.exe -u -m pytest tests -v` (from `backend/`) | **252 passed, 1 skipped** in 74.74s (`test_storage_path_rejects_traversal_outside_absolute_and_symlink_escape` skipped on Windows symlink privilege) |
| **Frontend Review Workflow Tests** | `node --test tests/m5c2_review_workflow.test.mjs` | **9 passed, 0 failed** (draft isolation, minimal `PATCH`, discard, error handling, duplicate-save guard, `confirmBackendInvoiceRecord`) |
| **Frontend Production Build** | `npm run build` (`vite build`) | **Succeeded** (`2167 modules transformed`, built in `1.30s`) |

*(Note: Running `TestClient`-based FastAPI tests inside a restricted Windows network sandbox can block on loopback socket creation; running `pytest` with normal local socket access passes all 252 active tests.)*

---

## 14. 3–5 Minute Hackathon Demonstration Script

| Time | Step | What to Show & Say |
| --- | --- | --- |
| **0:00 – 0:45** | **Problem & Overview** | Open the BillSetu **Overview** page. Show the readiness summary and explain the core thesis: *"AI extracts; deterministic rules validate; the owner confirms."* |
| **0:45 – 1:45** | **Guided Demo & Side-by-Side Review** | Click **Run 30-second demo** and open the flagged bill. Show the original bill beside the editable fields, point out the bilingual (English/Hindi) rule explanations, apply the arithmetic/GSTIN fix, save, and **Confirm**. |
| **1:45 – 2:30** | **Prompt-Injection Defense (R12)** | Open **Help centre → Test document safety** to replay a synthetic prompt-injection bill. Show how R12 quarantines instruction-like text so untrusted document content cannot hijack extraction or approval. |
| **2:30 – 3:15** | **Batch Register Intake** | Click **Download sample register**, upload the CSV, and show how BillSetu maps columns and separates clean B2B/B2C rows from a high-value B2C row missing an address. |
| **3:15 – 4:15** | **Rule Guide, Exports & Audit Trail** | Briefly open **GST rule guide** (R01–R12) and **Exports** (GSTR-1-shaped JSON draft, formula-safe CSV, CA Excel workbook), plus the **Source & evidence** audit history tab. |
| **4:15 – 4:45** | **Honest Scope & Close** | Clarify that BillSetu is a pre-flight preparation workbench (not live GSTN filing or GSTIN portal lookup) and close with the MSME + CA impact pitch. |

---

## 15. Current Limitations & Future Scope

### Current Limitations (Disclosed)
1. **No Live GSTN / Portal Integration:** BillSetu does not file returns to the GST portal, does not perform live GSTIN active-status lookups, and does not verify ITC against GSTR-2B.
2. **Draft GSTR-1 Schema:** The exported JSON follows an internal GSTR-1-shaped structure and is not certified against the official GSTN Offline Tool JSON schema.
3. **Single-Worker Local Persistence:** Backend storage uses local SQLite files and filesystem storage (`--workers 1` required in production) rather than a distributed database/object store.
4. **In-Memory Rate Limiter:** Login/registration rate limiting is per-process in memory and resets on server restart.
5. **Client OCR & Language Scope:** Client-side Tesseract.js OCR supports English only (first-run model download required) and checks up to 5 PDF pages; Hindi UI is currently a navigation and review-hint layer rather than a full translation of every screen.
6. **Legal & CA Disclaimer:** Rules R01–R12 are deterministic preparation guardrails, not legal or tax advice; edge cases (reverse charge, HSN classification, ITC eligibility) still require CA sign-off.

### Future Scope
- **Supabase / Postgres + Private Object Storage** with Row-Level Security (RLS) for multi-worker cloud deployment and CA-to-client shared workspaces.
- **Official GSTN Offline Tool Schema Validation** and GSTR-2B reconciliation workflows.
- **Multilingual Vernacular OCR & Voice-Assisted Review** for regional shopkeepers.

---

## 16. Frequently Asked Judge Questions & Suggested Answers

- **Q1: Why not just let an LLM validate the invoice and compute the GST?**
  - *Answer:* LLMs are probabilistic and can hallucinate numbers or fall for prompt injections inside invoices. In BillSetu, Gemini only proposes a structured `CanonicalInvoice` from bytes; **100% of arithmetic (`Decimal`), GSTIN checksums, Rule 46 checks, and export gating are deterministic Python/JS code.**
- **Q2: Does BillSetu replace Tally, ClearTax, or a Chartered Accountant?**
  - *Answer:* No. Existing platforms excel at full accounting and portal filing. BillSetu focuses on the **messy first mile**—turning paper/photo/register bills into owner-confirmed, error-free drafts with clear reasons before handing off to a CA or filing tool.
- **Q3: How do you prevent one business from seeing another business's invoices?**
  - *Answer:* Every persistent endpoint resolves `cookie → user → active business → membership → business-scoped query`. Cross-business, missing, and legacy unowned records all return an identical `404` so existence is never leaked.
- **Q4: How do you know an audit log wasn't silently edited after export?**
  - *Answer:* `audit_events.sqlite3` computes a SHA-256 `event_hash` chaining each event to `previous_hash`, backed by SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers that abort any mutation.

---

## 17. Closing Pitch

MSMEs shouldn't need a tax degree just to hand clean bills to their accountant, and CAs shouldn't spend filing week chasing blurry photos and broken totals. **BillSetu** pairs AI document capture with deterministic GST rules, human-in-the-loop confirmation, and a tamper-evident audit trail—turning paper chaos into **owner-confirmed, compliance-checked drafts** in minutes.
