# BillSetu — Hackathon Demonstration Script (5–7 Minutes)

---

## 1. Screen Recording Setup (OBS Studio Recommended)

Because `ffmpeg` and `obs64` are not installed in this environment, record the live run using **OBS Studio** with these exact settings:

| Setting | Recommended Value |
| --- | --- |
| **Base (Canvas) Resolution** | `1920×1080` (16:9) |
| **Output (Scaled) Resolution** | `1920×1080` |
| **Common FPS Values** | `30` |
| **Recording Format** | `.mp4` (or `.mkv` remuxed to `.mp4`) |
| **Encoder** | `x264` or hardware `NVENC H.264` (`CBR`, `6000–8000 Kbps`) |
| **Browser Window** | Fullscreen / clean Chrome or Edge window at `http://localhost:4173`, DevTools closed, bookmarks bar hidden |
| **Demo Account** | Clean synthetic account (e.g., `demo@example.com`) — never show `.env`, API keys, or real customer data |
| **Backend Server** | `uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1` |

---

## 2. Timestamped Demonstration Sequence

### `0:00 – 0:30` — Introduction & Problem Statement
- **Screen:** BillSetu **Overview** dashboard (`http://localhost:4173`).
- **Clicks:** None (keep dashboard clean and readable).
- **Narration:**
  > "Indian MSMEs still deal with handwritten bills, thermal receipts, and inconsistent PDFs. When GST filing arrives, mismatched tax splits and arithmetic errors cost hours of CA rework. BillSetu bridges paper bills to owner-confirmed GST drafts: AI extracts the fields, deterministic Python rules validate them, and the owner confirms before anything exports."
- **Expected Visible Output:** Overview hero card, readiness percentage, and `BACKEND CONNECTED` status.

### `0:30 – 1:00` — Authentication & Business Workspace
- **Screen:** Sign-in screen → Overview workspace (`My Business`).
- **Clicks:** Sign in with your clean demo account → point to the active workspace in the sidebar → reload the page (`F5`) once to show session persistence.
- **Narration:**
  > "Every account operates inside an isolated business workspace backed by salted scrypt passwords and HttpOnly session cookies. One business can never read or modify another business's documents or invoices."
- **Expected Visible Output:** Authenticated workspace loads immediately after reload.

### `1:00 – 2:00` — Invoice Upload & Gemini Extraction
- **Screen:** Overview / Records → Upload modal → Review modal (`ABS/2026/00127`).
- **Clicks:** Click **Add files** (or **Upload**) → select `BillSetu_Sample_GST_Invoice.pdf` → wait for upload, Gemini extraction, and validation progress bar to finish → Review modal opens automatically.
- **Narration:**
  > "Let's upload a sample tax invoice PDF. The backend validates magic bytes, hashes the file, and sends it to Gemini strictly to populate our `CanonicalInvoice` schema—never to decide tax or approval. Every line item, HSN `8471`, taxable value ₹18,000, and CGST/SGST ₹1,620 each is extracted beside the original PDF."
- **Expected Visible Output:** Original PDF rendered on the left; extracted fields on the right.

### `2:00 – 3:00` — Deterministic GST Validation (R01–R12)
- **Screen:** Review modal (`Review & fix` + `Backend result` tabs).
- **Clicks:** Point to the **Expected total ₹21,240.00 (`₹4,640.00 difference`)** banner and the **What needs a look** findings (`R03` grand total mismatch + `R01` GSTIN Mod-36 checksum). Click **Backend result** tab briefly to show bilingual English/Hindi rule cards.
- **Narration:**
  > "Notice the printed grand total on the PDF is ₹25,880, while the line items and taxes add up to ₹21,240. Our deterministic R03 rule catches the ₹4,640 discrepancy immediately, and R01 flags the synthetic placeholder GSTINs via Mod-36 checksum. AI proposes; deterministic code disposes."
- **Expected Visible Output:** `3` blocking issues (`R03` + `2× R01`); **Confirm** is blocked (`409` if attempted).

### `3:00 – 4:00` — Correction, Revalidation & Confirmation
- **Screen:** Review modal (`Review & fix` tab).
- **Clicks:** Change **Grand total on bill (₹)** from `25880` to `21240` → click **Save changes** → show `R03` clears and Expected total updates to **Total matches** (`3 → 2` issues). (If demonstrating full confirmation on a clean invoice with valid Mod-36 GSTINs, click **Confirm** and show the `Confirmed` badge.)
- **Narration:**
  > "Saving sends a minimal canonical `PATCH` to the backend, which re-runs all 12 rules using exact `Decimal` arithmetic. R03 clears immediately while R01 continues protecting the filing from invalid GSTINs."
- **Expected Visible Output:** Toast `Changes saved`, `R03` removed, `Total matches`.

### `4:00 – 5:00` — Hash-Chained Audit Trail & Safety Replay
- **Screen:** Review modal (`Source & evidence` tab) → **Help centre → Test document safety**.
- **Clicks:** Open **Source & evidence** tab to show chronological backend audit events (`document_uploaded`, `security_checked`, `extraction_started`, `extraction_completed`, `validation_completed`, `invoice_updated`). Close modal → open **Help centre → Test document safety** to show `R12` quarantining prompt-injection text.
- **Narration:**
  > "Every action is recorded in an append-only SQLite audit log protected by SHA-256 hash chaining and database triggers. And if an invoice contains prompt-injection instructions, R12 quarantines it before it can hijack extraction."
- **Expected Visible Output:** Chronological audit list + `SAFE/TEST/001` quarantined in demo mode; click **Exit demo** to return to `My Business`.

### `5:00 – 6:00` — GSTR-1 & Exports
- **Screen:** **Exports** view.
- **Clicks:** Open **Exports** → show **Authoritative backend GSTR-1 results** (`B2B`, ₹18,000 taxable, ₹1,620 CGST, ₹1,620 SGST, ₹21,240 grand total) → expand `View response` → point to JSON, formula-safe CSV, and CA Excel workbook downloads.
- **Narration:**
  > "Validated invoices map into internal GSTR-1 buckets (`B2B`, `B2CL`, `B2CS`) and export as JSON or formula-safe CSV—blocked with `409 Conflict` until validation passes."
- **Expected Visible Output:** `ABS/2026/00127` row in `Authoritative backend GSTR-1 results` with expanded GSTR-1 JSON.

### `6:00 – 7:00` — Closing & Honest Limitations
- **Screen:** **Overview** dashboard.
- **Narration:**
  > "BillSetu turns messy MSME bills into owner-confirmed, audit-backed drafts in minutes. To be transparent about current scope: BillSetu is a pre-flight preparation workbench—it does not file directly to GSTN, verify live GSTIN status, or check GSTR-2B ITC, and its JSON is a draft format rather than a certified GSTN Offline Tool payload. Thank you."

---

## 3. Recovery Instructions If a Demo Step Fails

| Failure | Immediate Recovery |
| --- | --- |
| **Backend shows `Unavailable`** | Confirm `uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1` is running in `backend/`; reload `http://localhost:4173`. |
| **Gemini API quota / timeout** | Re-upload `BillSetu_Sample_GST_Invoice.pdf` — `_extract_pdf_deterministic` automatically extracts searchable PDFs if Gemini fails. |
| **Rate limit (`429`) on login/register** | Wait the `Retry-After` window or use an already-registered demo account. |
| **Demo mode left active** | Click **Exit demo** in the top green banner to restore your authenticated workspace. |
