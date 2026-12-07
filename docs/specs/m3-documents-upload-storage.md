# M3 Plan: Document Upload, Storage, Versioning, and Download

Status: implementation complete; local release checks passed. CI verification and milestone closure await review.

M3 scope and exit criteria come from [AGENTS.md](../../AGENTS.md) section 16. Document and API rules come from [AGENTS.md](../../AGENTS.md) sections 2, 6, 7, 8, and 10. M1 and M2 decisions are recorded in [m1-auth-orgs-audit.md](m1-auth-orgs-audit.md) and [m2-vendors-requirements.md](m2-vendors-requirements.md).

## How We Work

1. Discuss one step at a time: scope, choices, trade-offs, and open decisions.
2. Record your decision and agree on acceptance checks.
3. Implement only after you explicitly approve that step.
4. Review the change and verification results before continuing.
5. Do not start the next step without your approval.

No proposal in this plan is an approved implementation detail unless you approve it. M1/M2 architecture decisions remain in effect.

## M3 Scope

In scope:
- Logical `Document` slots per vendor and document type.
- Append-only `DocumentVersion` records.
- PDF/DOCX validation, size/page limits, streaming storage, hash computation, and duplicate confirmation.
- Authorized version download and archive behavior.
- Alembic schema, tenant RLS, and M3 isolation/acceptance tests.

M4 owns Celery worker runtime, LangGraph processing, checkpoints, retries, and manual processing retry. M3 must agree how an upload is represented before M4 consumes it; it must not implement the workflow engine early.

## Progress

| Step | Topic | Status |
|---|---|---|
| 1 | Document slots, types, and versions | Implemented and reviewed |
| 2 | Upload contract and validation | Implemented and reviewed |
| 3 | Storage and transaction boundary | Implemented and reviewed |
| 4 | Duplicate handling and replacement | Implemented and reviewed |
| 5 | Download and archive | Implemented and reviewed |
| 6 | API, permissions, and audit | Implemented and reviewed |
| 7 | Migrations, isolation, and acceptance tests | Local checks passed; CI and review pending |

## Step 1: Document Slots, Types, and Versions

**Goal:** Define the stable document identity and version history.

**Baseline from AGENTS.md:** `Document` is the logical slot `(vendor, type)`. `DocumentVersion` stores the file metadata, SHA-256, page count, uploader, and processing status. Replacing a file creates a new version; old versions remain traceable, and a new version does not inherit an older approval.

**Step 1 decisions approved:**
- Reuse the system-controlled document types approved in M2. For `other`, require a trimmed custom label and include that normalized label in the logical slot key, so a vendor can have multiple distinct miscellaneous document slots.
- One logical slot per `(organization_id, vendor_id, document_type, custom_type_label)`; for standard types, `custom_type_label` is null. Archive applies to a version, not the logical slot, so a later upload can create a new version in the same slot.
- Give each version a positive, monotonically increasing `version_number` per document. Allocate it while locking the logical document row and enforce unique `(organization_id, document_id, version_number)`.
- Store `id`, organization/document IDs, version number, private object key, sanitized original filename, detected MIME type, byte size, SHA-256, page count, uploader ID, created timestamp, and processing status.
- Treat object key, filename, content type, size, hash, page count, uploader, and creation time as immutable after insertion. Only controlled lifecycle status/archive fields may change, with audit as applicable.
- Derive the current version as the highest-numbered non-archived version; do not persist a separate `current_version_id` in M3. If the newest version is archived, the prior non-archived version becomes current.
- A newly committed upload starts as `uploaded`. M4 owns transitions that require workers (`pending_processing`, `processing`, retry/failure workflow); M3 does not start processing jobs.
- Use tenant-aware composite foreign keys and indexes for `(organization_id, vendor_id, document_type)` and `(organization_id, document_id, version_number)`.

**Done when:** Slot uniqueness, type catalog, version numbering, metadata, current-version behavior, and acceptance cases are agreed.

## Step 2: Upload Contract and Validation

**Goal:** Accept only authorized, bounded, supported files without buffering whole documents in application memory.

**Baselines from AGENTS.md:** PDF and DOCX only; 25 MB maximum; 50-page maximum. Validate extension, declared MIME type, and file signature. Stream upload while computing SHA-256. Scanned PDFs with no usable text layer are `unsupported`.

**M3 size limit selected:** 25 MiB = 26,214,400 bytes (inclusive maximum; reject any upload exceeding this number of bytes).

**DOCX expansion limit approved:** Reject DOCX ZIP packages whose combined expanded entry size exceeds 250 MiB with `413`; the 25 MiB uploaded-file limit remains unchanged.

**Page-limit scope approved:** In M3, count PDF pages and reject PDFs over 50 pages. DOCX remains subject to the 25 MiB limit; defer reliable DOCX page-count enforcement until M4 can render/parse it. Clarify the M3 exit-criteria wording in AGENTS.md before M3 implementation.

**File type validation approved:**
- PDF: `.pdf` extension, `%PDF-` signature, and server-side parsing confirms a readable PDF. Expected MIME is `application/pdf`.
- DOCX: `.docx` extension, expected MIME is `application/vnd.openxmlformats-officedocument.wordprocessingml.document`, and the ZIP package contains required OOXML parts; arbitrary ZIPs are rejected.
- Extension and detected structure must agree. Reject a conflicting specific MIME. Accept absent or generic `application/octet-stream` MIME only when extension and server-side structure agree; store detected MIME, not the client value.
- Return `415` for unsupported or mismatched types, `422` for malformed/corrupt/encrypted supported formats, and `413` for size/page limits. Validation failures do not create a `DocumentVersion`; remove temporary data.

**Upload behavior approved:**
- Enforce 25 MiB while streaming for both formats.
- Count PDF pages in M3 and reject over 50 pages with `413`. DOCX has no reliable page count in its file structure; do not use a word-count heuristic. Defer DOCX page-count enforcement until M4 can render/parse it. Align AGENTS.md's M3 exit-criteria wording before M3 implementation.
- Accept a structurally valid, in-limit scanned PDF as `uploaded`; M4 detects the missing usable text layer and changes it to `unsupported`. No OCR in M3.
- Require `Idempotency-Key` for initial upload and replacement. Same key/payload replays the original `202`; different payload returns `409`.
- If a client disconnects before commit, roll back metadata and remove the temporary object. Do not start worker processing in M3; hand off from the committed `uploaded` version to M4 through the approved durable boundary.
- Never trust the client filename or MIME header by itself. Sanitize filename for response metadata and keep it out of the storage key.

**Done when:** Approved. File acceptance matrix, limits, validation timing, error responses, and failure cleanup are agreed.

**Approval gate:** Step 2 is approved and closed. Before M3 implementation, update AGENTS.md to clarify that the 50-page limit applies to PDFs in M3 and DOCX page counting follows in M4.

## Step 3: Storage and Transaction Boundary

**Goal:** Store files privately and keep database metadata consistent with object storage.

**Baselines from AGENTS.md:** Use a `StorageBackend` interface; local disk for development and S3-compatible storage for production. Object keys are random and organization-prefixed. Files stay outside the web root and downloads pass through authorization.

**Step 3 decisions approved:**
- Development: local filesystem storage through `StorageBackend`, rooted outside the web directory and mounted as a named Docker volume shared by API and future worker containers. Tests use temporary directories.
- Production: private S3-compatible bucket, TLS, server-side encryption, credentials only from secrets/config, and no public bucket or object URLs.
- Object keys: random UUID-based keys prefixed by organization ID. Never put original filenames, vendor names, emails, or document types in object keys. Keep the sanitized original filename only in database metadata.
- Upload flow, following the approved architecture: stream to a temporary random key while enforcing size and computing SHA-256; validate the file; in one DB transaction create the logical document/version metadata, audit event, and durable outbox record; commit; then promote the object to its final random key. Return `202 Accepted` after the database commit. M3 does not execute workflow tasks.
- Outbox: create a durable upload event in M3; M4's relay/worker may process it only after the object is finalized and readable. Make finalization idempotent so retries can safely complete it.
- Failure recovery: before DB commit, storage/validation failure returns a problem response and removes temporary bytes. If DB commit fails, delete the temp object best-effort. If the process dies after commit or promotion fails, leave a retryable outbox state and let M4 reconcile; periodically remove unreferenced temporary objects. Never expose a database version whose object key is public.
- Keep `DocumentVersion.status` as `uploaded` in M3; M4 owns processing transitions. Storage-finalization state, if needed to distinguish pending promotion from a usable object, is separate from document-processing status.
- Local cleanup/reconciliation must be safe to run repeatedly. Production object cleanup must never delete a key referenced by a committed version.

**Done when:** Storage interface, object-key format, transaction/failure recovery, and M4 handoff are agreed.

## Step 4: Duplicate Handling and Replacement

**Goal:** Prevent accidental duplicate uploads while preserving explicit replacement history.

**Approved architecture recommendation:** Same SHA-256 for the same vendor returns `409` with the existing version reference unless the client retries with `confirm_duplicate=true`. No unique hash constraint: confirmed duplicates may be intentionally retained.

**Baseline:** Replacing a file adds a new `DocumentVersion`; it never overwrites the old object or its metadata. M1's 24-hour idempotency behavior applies to initial upload and replacement.

**Step 4 duplicate/replacement decisions approved:**
- Compute SHA-256 during streaming and compare against all versions for the same vendor, across document types and including archived versions. Do not create a unique hash constraint.
- On a duplicate, return RFC 9457 `409` with the existing version/document reference(s) and `confirm_duplicate=true` retry guidance. Do not create a `DocumentVersion` on that attempt.
- If retried with `confirm_duplicate=true`, create a new `DocumentVersion` in the requested logical slot and retain the prior version. Record the duplicate relationship/reference for audit/traceability.
- `POST /vendors/{vendor_id}/documents` creates a new logical document slot only. If that `(document_type, other-label)` slot already exists, return `409` with its document ID and direct the caller to the replacement endpoint.
- `POST /documents/{document_id}/versions` is the replacement path and always adds a version to that existing slot; its document type is unchanged.
- Duplicate hash detection applies to both initial uploads and replacements. A duplicate in the same slot or another slot follows the same confirmation flow.
- `Idempotency-Key` is required. Same key/payload replays the original response; changed payload with the same key returns `409`. A confirmed duplicate retry uses a distinct idempotency key because its request payload changes.
- Successful initial upload/replacement returns `202` with the new document/version reference and `uploaded` status. Duplicate rejection creates no version and performs no upload-success audit event.

**Done when:** Approved. Duplicate scope, confirmation behavior, replacement semantics, and audit events are recorded.

**Approval gate:** Step 4 is approved and closed.

## Step 5: Download and Archive

**Goal:** Provide secure file access and preserve version history.

Discuss:
- Download authorization for each role; default is all active organization roles can read.
- Whether archived document slots/versions can still be downloaded by authorized organization members.
- Streaming response headers, safe filename handling, content disposition, and range requests.
- Whether archiving applies to a logical `Document`, one `DocumentVersion`, or both.
- Whether archiving the current version exposes an earlier non-archived version as current.
- Archive/restore permissions: Admin or Compliance Officer with `can_archive`, matching M1/M2.

**Baseline:** Files are never served from a public/static path. Lookup is scoped by `organization_id`; another organization's version ID returns `404`. Archive is a state change, not physical file deletion.

**Step 5 decisions approved:**
- All active organization roles may download any version in their organization, including archived versions. Another organization's or nonexistent version ID returns `404`.
- Stream file bytes through the API after authorization. Respond with the server-detected content type, sanitized original filename in `Content-Disposition: attachment`, and `X-Content-Type-Options: nosniff`. Never return public or presigned object URLs. Omit HTTP Range support in M3 because each file is limited to 25 MiB.
- Archive applies to an individual `DocumentVersion`, not the logical `Document` slot. It sets `archived_at`; it never deletes the object or row. Archive requires Admin or Compliance Officer with `can_archive` and an `Idempotency-Key`; record `document_version.archived` in the same transaction.
- The current version remains the highest-numbered non-archived version, as approved in Step 1. Archiving the latest version therefore makes the prior non-archived version current; its review decision remains attached only to that version and is not copied to another version.
- Audit successful downloads as `document_version.downloaded` with organization, actor, version ID, and timestamp only; never include filename, document content, storage key, or download URL in audit metadata. Do not audit failed authorization attempts as tenant audit events.

This favors traceable, private downloads and preserves earlier versions without silently transferring their decisions.

**Done when:** Download and archive behavior, response headers, permissions, audit events, and tests are agreed.

**Approval gate:** Step 5 is approved and closed.

## Step 6: API, Permissions, and Audit

**Goal:** Finalize M3 endpoint contracts and authorization.

Proposed endpoints from AGENTS.md:
- `POST /vendors/{vendor_id}/documents` (initial upload; `202 Accepted`)
- `POST /documents/{document_id}/versions` (replacement upload)
- `GET /documents/{document_id}`
- `GET /documents/{document_id}/versions`
- `GET /document-versions/{version_id}/download`
- `POST /document-versions/{version_id}/archive`

Also decide whether M3 includes the planned retry endpoint despite M4 owning worker retries. Do not expose a successful retry action until there is durable work to retry.

**Permission baseline:** Admin and Compliance Officer may upload/replace. All active roles may view and download within their organization. Archive requires Admin or `can_archive` grant. Every mutation uses an idempotency key and writes its tenant audit event in the same transaction.

**Step 6 endpoint/action contract approved:**

| Endpoint | Action | Allowed roles | Contract |
|---|---|---|---|
| `POST /vendors/{vendor_id}/documents` | `documents.upload` | Admin, Compliance Officer | Multipart file, controlled document type, optional `other` label and `confirm_duplicate`; idempotency key; returns `202` with document/version IDs and `uploaded`. |
| `POST /documents/{document_id}/versions` | `documents.upload` | Admin, Compliance Officer | Multipart replacement; immutable new version; idempotency key; returns `202`. |
| `GET /documents/{document_id}` | `documents.view` | All active organization roles | Metadata and current non-archived version summary. |
| `GET /documents/{document_id}/versions` | `documents.view` | All active organization roles | Cursor-paginated version history, including archived versions. |
| `GET /document-versions/{version_id}/download` | `documents.view` | All active organization roles | Authorized streamed attachment; archived versions remain downloadable. |
| `POST /document-versions/{version_id}/archive` | `documents.archive` | Admin; Compliance Officer with `can_archive` | Soft-archive one version; idempotency key; returns the updated version. |

Use the M1 error behavior: `404` for missing/cross-organization IDs, `403` for insufficient permission on a visible record, `409` for duplicate detection/idempotency conflicts, `413` for size/page limits, `415` for unsupported/mismatched file type, and `422` for malformed supported files. Successful uploads are audited transactionally. Successful downloads use the approved minimal `document_version.downloaded` audit event. Do not expose a retry endpoint in M3; M4 owns retry once worker processing exists.

**Done when:** Approved. Request/response types, status codes, action names, audit events, retry boundary, and endpoint tests are recorded.

**Approval gate:** Step 6 is approved and closed.

## Step 7: Migrations, Isolation, and Acceptance Tests

**Goal:** Verify M3 schema, storage, API, and tenant boundaries before closing the milestone.

**M3 acceptance matrix approved:**
- Migrations: fresh M3 upgrade, seeded M2-head (`f6a7b8c9d0e1`) upgrade preserving M1/M2 data and RLS, downgrade on a disposable empty M3 database, and exactly one Alembic head in CI.
- Tenant isolation: direct SQL as `clearproof_app` for `documents` and `document_versions`, with missing context (zero visible rows; writes rejected), matching org (own rows only), and mismatched org (cross-tenant reads invisible and writes rejected). API requests for another organization's IDs return `404`.
- File matrix: valid PDF/DOCX with expected and generic MIME, mismatched extension/MIME/signature, arbitrary ZIP as DOCX, empty/corrupt/encrypted/password-protected files, exact 25 MiB and 25 MiB + 1 byte boundaries, DOCX expanded-size boundaries at 250 MiB, 50/51-page PDF boundaries, and scanned but structurally valid PDF. Assert the agreed 415/422/413 outcomes and when a `DocumentVersion` is or is not created. DOCX physical page count remains an M4 test.
- Streaming/storage: large-file upload is streamed without whole-file buffering; SHA-256 and stored byte size match; keys are random and org-prefixed; original filenames never appear in keys; temp object cleanup, DB failure, storage failure, promotion retry, orphan reconciliation, and client disconnect are covered with a fake/test storage backend.
- Duplicate/versioning: same-vendor hash duplicate across document types and archived versions returns `409` with existing references; `confirm_duplicate=true` creates a new traceable version; duplicate hashes are not blocked by a unique constraint; replacement appends a version and preserves all prior metadata.
- Download/archive: each active role can download within-org active and archived versions; cross-tenant IDs return `404`; response is streamed as attachment with sanitized filename, detected MIME, and `nosniff`; no public/presigned URL or Range support; archiving latest version falls back to prior non-archived version without copying its review decision.
- Permissions/audit/retries: role matrix for upload/download/archive; `can_archive` enforcement; successful upload/replacement/archive/download audit events; audit is transactional; same idempotency key/payload replays the response, mismatched payload returns `409`, concurrent first use does not create duplicates.
- CI: all unit and container-backed integration tests are merge-blocking; Ruff, format, mypy, Compose validation, and single-Alembic-head checks are required.

**Exit criteria aligned with AGENTS.md:** 25 MiB enforced for PDF and DOCX; the 50-page limit enforced for PDFs in M3; versions traceable. DOCX page counting/enforcement is deferred to M4 rendering/parsing.

**Done when:** The approved acceptance matrix passes in required CI and you approve closing M3.

**Local verification:** 288 backend tests passed; two POSIX-only storage tests were skipped on Windows. The non-root Linux container separately verified private file permissions and cross-tenant symlink rejection. Ruff lint and format, strict mypy, the single-head Alembic check, Compose validation, and the API image build passed. S3 behavior was tested with SDK stubs, not a live S3-compatible service.

**Remaining review items:** Required GitHub CI and branch-protection settings are not verifiable from local execution. Review-decision inheritance requires an M6 integration test because review-decision records do not exist yet. M4 owns scheduled outbox relay, reconciliation, and document processing.

## Decision Log

| Decision | Outcome |
|---|---|
| Document slot/version model | One logical slot per vendor/type (plus custom label for `other`); versions are append-only and monotonically numbered; current version is the highest-numbered non-archived version. |
| Upload validation | 25 MiB upload limit; DOCX ZIP expansion capped at 250 MiB; PDF page count capped at 50 in M3; DOCX page counting deferred to M4; PDF/DOCX extension, MIME, and structure must agree under the approved detection rules. |
| Scanned/corrupt files | Corrupt/encrypted supported files fail synchronously without a version; valid scanned PDFs upload and M4 later marks them unsupported. |
| Storage boundary | Private `StorageBackend`; temporary random org-prefixed key, transactional metadata/audit/outbox, finalize after commit, and M4-only processing. |
| Duplicate and replacement | Same-vendor SHA-256 dedupe returns `409` unless confirmed; confirmed duplicate creates a new append-only version; replacement never overwrites. |
| Download and archive | All active organization roles can download archived or active versions through the authorized API stream. Archive applies to one version, is soft/idempotent, and uses the M1 `can_archive` permission. Current version is the highest-numbered non-archived version; prior versions remain unchanged and downloadable. Successful downloads create a minimal audit event; no object URLs or Range support in M3. |

## Next Conversation

Review Step 7 results and required CI before approving M3 closure. Do not start M4 implementation without a separately approved plan.