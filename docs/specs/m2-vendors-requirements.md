# M2 Plan: Vendors, Requirements, Assignments, and Derived Status

Status: planning complete. M2 implementation has not started and requires separate approval.

M2 scope and exit criteria come from [AGENTS.md](../../AGENTS.md) section 16. Product rules come from [AGENTS.md](../../AGENTS.md) sections 2, 6, 7, and 10. M1 decisions are recorded in [m1-auth-orgs-audit.md](m1-auth-orgs-audit.md).

## How We Work

1. Discuss one step at a time: scope, choices, trade-offs, and open decisions.
2. Record your decision and agree on acceptance checks.
3. Implement only after you explicitly approve that step.
4. Review the change and verification results before continuing.
5. Do not start the next step without your approval.

No proposal in this plan is an approved implementation detail unless you approve it. M1 architecture decisions remain in effect.

## M1 Review Gate

The M1 follow-up findings reviewed on 2026-12-06 are addressed in the current implementation:
- Invitation and password-reset delivery use an `EmailSender` interface and development SMTP configured for MailHog.
- Invitation resend exists, rotates the token, delivers the new token, and has integration coverage.
- Last-active-Admin updates lock the organization row; the concurrent demotion test verifies one active Admin remains.

Verification after these changes: 105 tests passed, including Testcontainers Postgres/Redis integration tests; Ruff, formatting, strict mypy, Alembic single-head, and Compose validation passed.

Production-readiness note: `SMTPEmailSender` is development-only and refuses to run in production. A production email-provider implementation/configuration remains required before production deployment, but does not block M2 planning or local M2 implementation.

## Progress

| Step | Topic | Status |
|---|---|---|
| 1 | Vendor identity and lifecycle | Complete |
| 2 | Requirement model and organization defaults | Approved |
| 3 | Vendor-requirement assignment | Approved |
| 4 | Derived status contract | Approved |
| 5 | API, permissions, and audit | Approved |
| 6 | Isolation, migrations, and acceptance tests | Approved |

## Step 1: Vendor Identity and Lifecycle

**Goal:** Agree what a vendor record means and how it is named, searched, updated, archived, and restored (if restoration is supported).

Discuss:
- Required vendor fields and contact fields.
- Whether an external identifier must also be unique within an organization.
- Email/domain normalization and duplicate detection behavior.
- Whether archive is reversible, and what happens to assignments and future documents when archived.
- Search fields and deterministic cursor ordering.

**Baseline:** Vendors are tenant-owned. Every query is organization-scoped. Admins and Compliance Officers may create/update vendors. Archive requires Admin or an explicit `can_archive` grant. Read-only users may view them.

**Decision recorded:** Vendor names are unique within an organization after trimming surrounding whitespace and case-folding. For example, `Acme Ltd` and ` acme ltd ` are the same name for uniqueness checks.

**Decision recorded:** A vendor may have multiple contacts.

**Decision recorded:** Vendor archiving is soft and reversible. Archiving retains contacts and assignments, hides the vendor from default lists, and freezes vendor/contact mutations and new assignments until restore. Authorized users may still read an archived vendor by ID. Restore is an explicit action using the same permission as archive: Admin, or Compliance Officer with `can_archive=true`. Archive and restore are audited.

**Suggested M2 fields (for review):**
- Vendor: required `name`; optional `legal_name`, `website`, `external_reference`, and `notes`; system-managed `id`, `organization_id`, `created_at`, `updated_at`, and `archived_at`.
- Vendor contact (separate tenant-scoped row): required `first_name` and `last_name`; optional `email`, `phone`, and `job_title`; `is_primary` plus system-managed `id`, `organization_id`, `vendor_id`, `created_at`, and `updated_at`.
- Allow multiple contacts per vendor, but at most one primary contact. Require each contact to have at least an email address or phone number.
- Keep compliance `status` out of the vendor table; it is derived under Step 4. Avoid tax IDs and other sensitive identifiers in M2 unless a defined workflow requires them.

**Fields approved:** `name` is the only required vendor business field. Every contact must provide at least one of `email` or `phone`.
`external_reference` is optional and unique within its organization when present; trim surrounding whitespace and preserve case.
Vendor domains and contact email domains are not unique and do not block vendor creation. A matching domain may be used for a non-blocking duplicate warning later.
Vendor search `q` matches `name`, `legal_name`, `external_reference`, and website/domain case-insensitively with partial matching. It does not search notes or contact fields in M2. Default lists exclude archived vendors; `include_archived=true` includes them for callers with vendor-view permission.
Vendor lists sort newest-first by `(created_at DESC, id DESC)`. Clients cannot change ordering in M2.

**Done when:** Approved. Vendor fields, uniqueness, lifecycle, search, archive, ordering, and acceptance checks are agreed.

**Approval gate:** Step 1 is approved and closed.

## Step 2: Requirement Model and Organization Defaults

**Goal:** Agree how organizations define reusable vendor requirements.

Discuss:
- Requirement fields, types, descriptions, document category, and validation rules.
- Which requirement data is structured versus free text.
- Optional organization-wide defaults and per-requirement overrides, following AGENTS.md assumption Q9.
- Whether disabled requirements remain assignable or are retained only for history.
- Whether changing a requirement affects existing vendor assignments immediately or requires an explicit re-application.

**Baseline:** Requirements are organization-owned. The M1 permission matrix makes requirement editing Admin-only; active organization members may read them.

**Suggested M2 shape (for review):**
- Required `name`, unique within the organization after trimming and case-folding.
- Required human-readable `description` explaining what the vendor must provide.
- Required controlled `document_type` identifying the expected document category.
- `is_active` for whether an Admin may assign the requirement to vendors; default `true`.
- System-managed UUID, `organization_id`, and timestamps.
- Defer detailed `conditions` and threshold/default fields until the assessment rules are planned in M6. Avoid an unvalidated free-form JSON conditions field in M2; introduce a typed, versioned schema when its consumers are defined.

**Suggested initial `document_type` catalog (for review):** `certificate_of_insurance`, `security_certification`, `business_license`, `tax_form`, `privacy_policy`, `data_processing_agreement`, `security_questionnaire`, `financial_statement`, `contract`, and `other`. Store stable codes separately from display labels; keep the list system-controlled and extendable. These are document categories, not file formats; PDF and DOCX remain the supported formats.

This gives M2 enough structure for CRUD and assignment while avoiding premature assessment-schema commitments.

**Fields approved:** Required name, description, and controlled document type; `is_active` defaults to true; UUID, organization ID, and timestamps are system-managed. Assessment conditions and thresholds are deferred to M6.

**Edit semantics approved:** Requirement definitions are versioned. An Admin edit creates a new immutable revision. Existing vendor assignments continue to reference their current revision until an Admin explicitly applies the newer revision; new assignments use the latest active revision. Deactivation prevents new assignments but does not remove existing assignments or rewrite their revision. This protects future M6 findings and decisions from silent changes.

**Organization-default precedence approved:** An explicit requirement-level value overrides an optional organization-wide default. Threshold/default fields are deferred until M6 defines supported assessment conditions, types, and validation.

**Done when:** Requirement fields, controlled document types, defaults precedence, edit lifecycle, and existing-assignment behavior are agreed. Ready for user review.

**Approval gate:** Step 2 is approved and closed.

## Step 3: Vendor-Requirement Assignment

**Goal:** Define how requirements are applied to vendors and how the relationship is maintained.

Discuss:
- Assignment endpoint contract and allowed role(s).
- Whether assignment replaces the vendor's complete requirement set or adds selected requirements.
- Duplicate assignment behavior and idempotency.
- Whether assignments can be removed, disabled, or only archived.
- Uniqueness and tenant-aware foreign keys for `(organization_id, vendor_id, requirement_id)`.
- Audit events for assignment changes.

**Baseline:** Assignments belong to the same organization as both their vendor and requirement. IDs supplied by clients are always looked up inside the caller's organization.

**Assignment semantics approved:** Assignment is additive: the request adds only the selected requirements and never replaces or removes other assignments. Re-assigning the same requirement revision is an idempotent no-op. Use an `Idempotency-Key` for request retries. Requirement removal or applying a newer revision should be explicit, separately audited operations; do not make replacement an implicit side effect of POST.

**Assignment permissions approved:** Admins and Compliance Officers may assign requirements to vendors. Only Admins may create, edit, activate, or deactivate requirement definitions. Read-only users may view assignments but cannot change them.

**Assignment removal approved:** Admins and Compliance Officers may explicitly unassign a requirement using a soft deactivation, recording who removed it and when. Keep the assigned requirement revision for history, emit an audit event, and require an `Idempotency-Key`. Re-assigning later creates a new active assignment rather than erasing the old one.

**Revision-upgrade permission approved:** Admins only may explicitly move an existing assignment to a newer requirement revision. This changes the policy applied to that vendor; it remains a separate, audited, idempotent operation. Compliance Officers may continue to add or remove assignments, but cannot change an assigned requirement's revision.

**Bulk assignment approved:** Accept a list of requirement IDs in one request and apply it atomically. If any ID is missing, inactive, or outside the organization, reject the whole request without partial assignments. Repeated IDs in the request are invalid; requirements already actively assigned at their current revision are no-ops. Require an `Idempotency-Key` and return the resulting assignment set.

**Acceptance checks:**
- Bulk assignment creates only missing active assignments for the selected latest active requirement revisions.
- Repeating an actively assigned revision is a no-op; repeating the same idempotency key and payload replays the stored response.
- Invalid, inactive, or cross-organization requirement IDs reject the entire transaction without partial writes.
- Unassignment preserves the row, revision, actor, and timestamp and is audited.
- Revision upgrade is Admin-only, explicit, audited, and idempotent.
- Assignment mutations are denied to Read-only users; unauthorized visible resources return `403`, cross-organization resources `404`.

**Approval gate:** Step 3 is approved and closed.

## Step 4: Derived Vendor Status Contract

**Goal:** Define status as a deterministic calculation, never a free-form database field.

**Baseline from AGENTS.md:** Status is computed from assignments, current document versions, findings, and the latest human decision. Priority is `Rejected > Action Required > Under Review > Approved > Draft`.

**M2 status-function approach approved:** Define the typed input snapshot and a pure status function using AGENTS.md's precedence. Do not persist status on `vendors`. In M2, test the function with synthetic snapshots. Defer status filtering and API exposure until M3/M6 provide the real inputs. AI findings remain advisory and cannot themselves create a human `Approved` or `Rejected` decision.

**Approved-state rule approved:** A vendor is `Approved` only when the latest human review decision is `approved` and all current required findings are `satisfied`.

**Rejected-state rule approved:** `Rejected` is produced only by an explicit human `rejected` review decision. A finding that indicates a gap contributes to `Action Required`; AI findings cannot reject a vendor.

**Finding-state mapping approved:** Any current required finding in `gap` or `insufficient_evidence`, or a latest human `changes_requested` decision, yields `Action Required`. A current `unable_to_determine` finding yields `Under Review` because the evidence still needs human assessment. `satisfied` findings alone do not produce `Approved` without the required human approval decision.

**Under Review/Draft rules approved:** `Under Review` means evidence exists but processing or human review is not complete, or a required finding is `unable_to_determine`. `Draft` means no active requirements are assigned. If requirements are assigned but their required evidence has not been submitted, use `Action Required` rather than `Draft`.

M2 precedes document versions (M3), findings (M6), and review decisions (M6). The approved M2 scope is only the pure function and synthetic tests. Later milestones connect the growing typed snapshot to persisted evidence and decisions. Status remains derived and is not stored; API exposure and status filtering are deferred until the real inputs exist.

**Done when:** Approved. Status inputs, precedence, no-evidence behavior, and M2-versus-later scope are explicit and unit-testable.

**Approval gate:** Step 4 is approved and closed. M2 tests the pure function with typed synthetic snapshots; persisted status, API exposure, and filters remain deferred until M3/M6 data exists.

## Step 5: API, Permissions, and Audit

**Goal:** Agree on the M2 endpoint contracts and enforce the M1 policy and audit rules.

Proposed endpoints from AGENTS.md section 7:
- `POST /vendors`
- `GET /vendors` with search and supported filters
- `GET /vendors/{id}`
- `PATCH /vendors/{id}`
- `POST /vendors/{id}/archive`
- `POST /vendors/{id}/restore`
- `GET /vendors/{id}/activity`
- Contacts: `GET/POST /vendors/{id}/contacts`, `PATCH /vendors/{id}/contacts/{contact_id}`, and `DELETE /vendors/{id}/contacts/{contact_id}` with soft-deactivation semantics.
- `GET /requirements`
- `POST /requirements`
- `PATCH /requirements/{id}`
- `POST /vendors/{id}/assignments`

Use the shared opaque cursor pagination approved in M1 for lists. Every protected route declares a named policy action. Cross-organization resources return `404`; insufficient permission on a visible resource returns `403`. Mutations that can cause duplicate effects use idempotency keys. Write the state change and tenant audit event in one transaction.

**Endpoint-action map approved:**

| Endpoint | Action | Allowed roles |
|---|---|---|
| `POST /vendors` | `vendors.manage` | Admin, Compliance Officer |
| `GET /vendors`, `GET /vendors/{id}` | `vendors.view` | Admin, Compliance Officer, Read-only |
| `PATCH /vendors/{id}` | `vendors.manage` | Admin, Compliance Officer |
| `POST /vendors/{id}/archive`, `POST /vendors/{id}/restore` | `vendors.archive` | Admin; Compliance Officer with `can_archive` |
| `GET /vendors/{id}/activity` | `audit.read` | Admin, Compliance Officer, Read-only |
| `GET/POST /vendors/{id}/contacts` | `vendors.view` / `vendors.manage` | View: all roles; mutate: Admin, Compliance Officer |
| `PATCH/DELETE /vendors/{id}/contacts/{contact_id}` | `vendors.manage` | Admin, Compliance Officer |
| `GET /requirements` | `requirements.view` | Admin, Compliance Officer, Read-only |
| `POST /requirements`, `PATCH /requirements/{id}` | `requirements.manage` | Admin |
| `POST /vendors/{id}/assignments`, `DELETE /vendors/{id}/assignments/{assignment_id}` | `assignments.manage` | Admin, Compliance Officer |
| `POST /vendors/{id}/assignments/{assignment_id}/apply-latest` | `assignments.revision.apply` | Admin |

These M2 action names are approved for the existing central policy module. `PATCH /requirements/{id}` creates a new immutable revision. The explicit `apply-latest` operation changes an existing assignment to that revision.

**Done when:** Request/response shapes, status codes, action mapping, audit events, and API acceptance cases are agreed.

**M2 role baseline approved:** Admin and Compliance Officer may create/update vendors and add/remove requirement assignments. Admin alone manages requirement definitions and applies new requirement revisions to vendor assignments. Archive/restore requires Admin or Compliance Officer with `can_archive`. Read-only may view but not mutate.

**Vendor request contract approved:** Create requires `name`; accepts optional `legal_name`, `website`, `external_reference`, and `notes`. `PATCH /vendors/{id}` accepts any subset of the same business fields; omitted fields remain unchanged and explicit `null` clears an optional field. Trim surrounding whitespace from names and identifiers, preserve external-reference case, and validate website as a URL. The client cannot set `id`, `organization_id`, timestamps, or `archived_at`; contacts remain separate nested resources.

**M2 audit scope approved:** Every successful M2 mutation writes an audit event in the same transaction: vendor create/update/archive/restore; requirement create/revise/activate/deactivate; and assignment add/unassign/revision-upgrade. Events follow M1's tenant audit schema and exclude secrets and unnecessary personal data.

**M2 error responses approved:** Use RFC 9457 Problem Details. Duplicate normalized vendor names or duplicate non-null external references return `409 Conflict`; malformed or invalid request fields return `422 Unprocessable Content`. Missing or cross-organization resources remain `404`, and insufficient permission on a visible resource remains `403`.

**M2 idempotency policy approved:** Require `Idempotency-Key` on every M2 state-changing request, including POST, PATCH, and DELETE. Scope keys by organization and action. Same key plus same payload replays the original status/body; same key with a different payload returns `409`. Persist the key, response, state change, and audit event in one transaction. Reuse M1's 24-hour retention.

**Primary-contact behavior approved:** A vendor may have zero or one active primary contact. Setting a contact as primary clears the previous primary atomically. Deactivating the primary leaves the vendor with no primary; do not silently promote another contact.

**Contact-deactivation contract approved:** `DELETE /vendors/{vendor_id}/contacts/{contact_id}` sets `deactivated_at` and retains the row. Repeated DELETE returns `204`; re-adding the same person creates a new contact row.

**Contact-list behavior approved:** `GET /vendors/{vendor_id}/contacts` returns active contacts by default. `include_deactivated=true` includes historical contacts for organization members with vendor-view permission; this filter does not change authorization.

## Step 6: Isolation, Migrations, and Acceptance Tests

**Goal:** Verify M2 schema and behavior under the real application role and preserve M1 tenant isolation.

**M2 schema scope approved:** Add tenant-scoped `vendors`, `vendor_contacts`, `requirements`, `requirement_revisions`, and `vendor_requirement_assignments`. Every table includes a required `organization_id`, UUID primary key, timestamps, organization-aware foreign keys, and forced RLS. Use composite foreign keys so contacts/assignments cannot refer across organizations. Keep immutable definition fields (`name`, `description`, `document_type`) in `requirement_revisions`; keep lifecycle/current-revision state in `requirements`; assignments reference a specific revision. Use `archived_at` for vendors and `deactivated_at` for contacts/assignments rather than deleting historical rows. All schema, indexes, constraints, and RLS policies are delivered through Alembic.

**M2 migration test strategy approved:** Keep using the isolated Testcontainers PostgreSQL database and Alembic configuration. The existing per-test fixture already upgrades a fresh database to `head`; extend the schema inspector assertions for M2 tables, constraints, indexes, roles, and RLS policies. Add distinct cases for:
- Existing M1 database with seeded organization/user/membership data: upgrade from the current M1 head (`e5f6a7b8c9d0`) to M2 `head`; assert M1 rows and RLS remain intact and M2 schema is present.
- Downgrade: on a disposable database with no M2 business rows, downgrade to the M1 head and assert M2 objects are removed while M1 schema/security remains. Do not use a destructive downgrade as the production rollback plan.
- Migration graph: assert exactly one Alembic head in CI.

Plan tests for:
- Alembic upgrade and downgrade of M2 schema.
- Required `organization_id`, unique constraints, foreign keys, and indexes.
- Direct-SQL RLS matrix, run as the real `clearproof_app` role for each M2 tenant table (`vendors`, `vendor_contacts`, `requirements`, `requirement_revisions`, `vendor_requirement_assignments`):
	- Missing `app.org_id`: reads return zero rows and tenant writes are rejected.
	- Matching organization context: only that organization's rows are visible and writable.
	- Mismatched/cross-organization context: other tenant rows are invisible; cross-tenant inserts/updates are rejected.
- Repository scoping and endpoint `404` behavior for another organization's IDs.
- Permission matrix for vendor, requirement, archive, and assignment actions.
- Vendor/requirement CRUD, archive behavior, assignment idempotency, and audit writes.
- Pure status-function precedence and boundary cases.

**Exit criteria from AGENTS.md:** CRUD is tested and the status function is unit-tested. Tests run in CI alongside the existing M1 gates.

**M2 CI gate approved:** Keep M2 unit, integration, direct-SQL RLS, and migration tests in the existing backend pytest job so they block pull requests. Add a check that Alembic has exactly one head. Require the backend and Compose validation jobs in branch protection; do not make integration tests optional or `continue-on-error`.

**Done when:** Acceptance checks pass in CI and you approve closing M2.

## Decision Log

| Decision | Outcome |
|---|---|
| Vendor name uniqueness | A vendor name must be unique within its organization after trimming surrounding whitespace and case-folding. |
| Vendor contacts | A vendor may have multiple contacts. Contacts have first and last name, optional email/phone/job title, and one optional primary contact per vendor. |
| Vendor archive | Soft and reversible with `archived_at`; contacts and assignments are retained. Archived vendors are excluded from default lists and cannot be changed or receive new assignments until restored. Admin or Compliance Officer with `can_archive` may archive and restore. Both actions are audited. |
| Vendor required fields | `name` is the only required vendor business field. |
| Vendor create/update fields | Create requires `name` and permits optional `legal_name`, `website`, `external_reference`, and `notes`. PATCH is partial; omitted values stay unchanged and null clears optional values. Tenant/system fields and archive state are server-managed. |
| Contact reachability | Each contact must have an email address or phone number, or both. |
| External reference | Optional; unique within its organization when present; surrounding whitespace is trimmed and case is preserved. |
| Vendor domains | Vendor domains and contact email domains may repeat within an organization. They are not duplicate blockers; a matching domain may produce a non-blocking warning. |
| Vendor search and archived listing | `q` searches name, legal name, external reference, and website/domain case-insensitively. Notes and contacts are excluded from M2 search. Lists exclude archived vendors unless `include_archived=true`; the filter does not change authorization. |
| Requirement fields | Required name, description, controlled document type, and active flag (`true` by default); assessment conditions and thresholds are deferred to M6. |
| Requirement revisions | Requirement edits create immutable revisions. Existing assignments remain on their revision until explicitly updated; new assignments use the latest active revision. Deactivation prevents new assignments but preserves existing ones. |
| Organization defaults | Optional organization-wide assessment defaults may be overridden by an explicit requirement-level value. Threshold/default fields are deferred to M6. |
| Requirement document types | System-controlled stable codes: `certificate_of_insurance`, `security_certification`, `business_license`, `tax_form`, `privacy_policy`, `data_processing_agreement`, `security_questionnaire`, `financial_statement`, `contract`, and `other`. These are categories, separate from PDF/DOCX file formats. |
| M2 tenant schema | Add `vendors`, `vendor_contacts`, `requirements`, `requirement_revisions`, and `vendor_requirement_assignments`, each with `organization_id`, UUID, timestamps, composite tenant-aware foreign keys, and forced RLS. Requirement revisions are immutable; assignments reference a revision. Historical rows are soft-archived/deactivated. All changes go through Alembic. |
| M2 RLS tests | For every new tenant table, direct SQL as `clearproof_app` verifies missing context fails closed, matching context sees only its org, and cross-org reads/writes are blocked. |
| M2 migration tests | Extend fresh-head schema assertions; upgrade a seeded M1-head database (`e5f6a7b8c9d0`) and verify data/security survive; downgrade an empty M2 database to M1; assert a single Alembic head in CI. |
| M2 CI gates | M2 unit/integration/RLS/migration tests and Alembic single-head check block PRs; backend and Compose validation jobs are required branch-protection checks. |
| M2 endpoint-action map | Vendor, contact, requirement, assignment, archive/restore, and activity routes use the approved actions and role permissions listed in Step 5. |
| Primary contact | A vendor may have zero or one active primary contact. Setting one clears the previous primary atomically; deactivating it leaves no primary and does not auto-promote another contact. |
| Contact deactivation API | `DELETE /vendors/{vendor_id}/contacts/{contact_id}` soft-deactivates by setting `deactivated_at`; the row remains for history. Repeated DELETE returns `204`; re-adding creates a new row. |
| Assignment permissions | Admins and Compliance Officers may add requirements to vendors; Admins alone manage requirement definitions; Read-only users have view-only access. |
| Assignment removal | Admins and Compliance Officers may soft-deactivate an assignment. The actor, timestamp, assigned revision, and audit event are retained; re-assignment creates a new active row. Mutations use idempotency keys. |
| Assignment revision upgrade | Admins alone may move an existing assignment to a newer immutable requirement revision; this operation is explicit, audited, and idempotent. |
| Bulk assignment | Accept a requirement ID list atomically; any invalid ID rejects the whole request. Duplicate IDs in the payload are invalid; already-active assignments are no-ops. Requires idempotency key and returns resulting assignments. |
| M2 mutation audit | Every successful vendor, requirement, and assignment mutation is audited transactionally using the M1 tenant audit schema; omit secrets and unnecessary personal data. |
| M2 error responses | RFC 9457 Problem Details; uniqueness conflicts return `409`, request validation failures `422`, missing/cross-organization resources `404`, and insufficient permission on a visible resource `403`. |
| M2 mutation idempotency | Every state-changing POST/PATCH/DELETE requires an `Idempotency-Key`; key scoped by organization/action, same request replays stored response, different payload returns `409`; stored transactionally with mutation/audit for 24 hours. |
| Vendor contacts API | Contacts are separate nested resources with list/create/update endpoints. Removal is a soft deactivation, not a physical delete, and is audited. |
| Contact list visibility | Active contacts are returned by default. `include_deactivated=true` includes deactivated contacts for authorized organization viewers without changing authorization. |
| Vendor status | A pure function over a typed snapshot uses AGENTS.md's precedence; status is not persisted. No assignments/evidence yields `Draft`; status filters/API exposure wait until later inputs exist. AI findings alone cannot approve or reject. |
| Approved status | Requires both a latest human `approved` review decision and all current required findings in `satisfied` state. |
| Rejected status | Requires an explicit human `rejected` review decision. A gap finding contributes to `Action Required`; AI findings cannot reject a vendor. |
| Finding/status mapping | `gap` or `insufficient_evidence`, or latest human `changes_requested`, yields `Action Required`; `unable_to_determine` yields `Under Review`; `satisfied` alone does not approve. |
| Under Review and Draft | Under Review: evidence exists but processing/review is incomplete, or a required finding is `unable_to_determine`. Draft: no active requirements. Assigned requirements with missing required evidence yield Action Required. |
| Vendor list ordering | Newest-first by `(created_at DESC, id DESC)` for stable cursor pagination; clients cannot change ordering in M2. |
| Assignment semantics | Add selected requirement revisions without replacing existing assignments. Repeating the same assignment is an idempotent no-op; mutations require idempotency keys. Removal or revision upgrades are explicit and separately audited. |

## Next Conversation

M2 planning is approved and complete. Implementation has not started. Before the first M2 code change, resolve the M1 follow-up findings in the M1 Review Gate, then propose one implementation step with files, behavior, and acceptance checks for your approval.