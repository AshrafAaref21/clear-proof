# M1 Plan: Auth, Organizations, Membership, Roles, and Audit

Status: complete. M1 implementation and release gates passed.

M1 adds authentication, organizations, memberships, permissions, and an append-only audit log. Its exit criteria are a passing isolation suite and permission tests, as defined in [AGENTS.md](../../AGENTS.md). The approved architecture is described in [system-design.md](../architecture/system-design.md).

## How We Work

1. Discuss one step at a time, including its scope, options, trade-offs, and open decisions.
2. Record your decisions and agree on the step's acceptance checks.
3. Implement only after you explicitly approve that step.
4. Review the changes and verification results together before moving on.
5. Update this plan as decisions are made. Later steps may change based on what we learn.

No proposed implementation detail below is approved merely because it appears in this plan. Existing architecture decisions remain in effect unless you choose to revisit them.

## Progress

| Step | Topic | Status |
|---|---|---|
| 1 | Identity and organization decisions | Complete |
| 2 | Database and migrations | Complete |
| 3 | Authentication and sessions | Complete |
| 4 | Organizations and invitations | Complete |
| 5 | Memberships and permissions | Complete |
| 6 | Audit log | Complete |
| 7 | Isolation and release checks | Complete |

## Step 1: Identity and Organization Decisions

**Goal:** Agree on the identity and organization model before choosing tables or writing authentication code.

Discuss:
- A user belongs to one organization; no organization selector is needed for M1.
- Platform staff are provisioned through a restricted CLI, not a public API.
- An organization's first admin is assigned directly.
- The first admin must already have a registered account.
- What are the invitation lifetime and email delivery approach for M1?

**Done when:** Approved by the user; identity and organization decisions are recorded.

## Step 2: Database and Migrations

**Goal:** Establish the data and migration foundation for the agreed identity model.

Plan the entities, constraints, database roles, Alembic setup, and local migration workflow. Design how tenant context is established for requests and how pre-authentication lookups work with RLS. Do not rely on client-provided IDs as authorization.

**First-migration entities:** `users`, `organizations`, `memberships`, `invitations`, `refresh_tokens`, `password_reset_tokens`, and `audit_events`.

`users` and authentication token tables are global identity data. `organizations` is the tenant root. `memberships`, `invitations`, and `audit_events` are tenant-scoped and require `organization_id`.

**Uniqueness approved by the user:**
- User IDs are unique by primary key.
- Normalized user email addresses are unique.
- Organization names are unique.
- Organization domains are unique.

**Recommended additional constraints:**
- A user has at most one membership, enforced by a unique index on `memberships.user_id`.
- An active user cannot belong to a second organization by application validation plus that unique index.
- `(organization_id, user_id)` is unique on memberships.
- `(organization_id, email)` is unique for pending invitations, and expired or accepted records are retained.
- Invitation and token rows contain a unique hashed token value.
- Refresh-token families belong to exactly one user; each replacement row and family are constrained consistently.
- Password-reset tokens are unique and have a used timestamp or expiry check.
- Audit events use an append-only trigger and have no update or delete API; database protection rejects updates and deletes.

**Checks to agree on:** Migrations apply on a fresh database; database constraints and tenant isolation are tested with the intended runtime role.

**Done when:** Approved by the user; the table set, UUID keys, shared-tenant model, Alembic versioning, database roles, RLS, uniqueness, indexes, and deletion policy are recorded.

**Approval gate:** Review the data model and migration approach before implementation.

## Step 3: Authentication and Sessions

**Goal:** Allow users to register, sign in, refresh and revoke sessions, and reset passwords.

Discuss endpoint contracts, token lifetimes, refresh rotation and reuse detection, cookie settings, reset delivery, rate limits, and error responses. Registration creates only a user account; joining an organization requires an invitation, except for the directly assigned first admin. The approved design uses an access token in memory and an HttpOnly, SameSite=Strict refresh cookie.

**Checks to agree on:** Registration, login, refresh, logout, and password reset work; invalid, expired, reused, and revoked tokens are rejected; secrets are not logged.

**Approval gate:** Approved. Authentication and session decisions are now recorded.

**Done when:** Registration, login, refresh, logout, password reset, token revocation, enumeration protection, rate limiting, and RFC 9457 errors are approved.

## Step 4: Organizations and Invitations

**Goal:** Let platform staff create organizations and let invited users join them.

Plan organization creation, direct first-admin assignment, invitation issuance and acceptance for other members, and the organization's read and update endpoints. Resolve the pre-membership and RLS flow explicitly before implementing it.

**Checks to agree on:** Only platform staff can create organizations; invitation acceptance follows the agreed identity rules; organization access is scoped correctly.

**Approval gate:** Approved. Organization creation, organization settings, invitations, and invitation acceptance are recorded.

## Step 5: Memberships and Permissions

**Goal:** Manage membership and consistently enforce the M1 permission policy.

Plan member listing, role and active-state changes, and admin grants or revocations of `can_archive`. Define the principal, central policy checks, and any safeguards for administrator changes. The existing permission matrix in [AGENTS.md](../../AGENTS.md) is the baseline.

**Endpoint-action mapping:**
- `POST /orgs`: `platform.org.create`
- `GET /orgs/me`: `org.read`
- `PATCH /orgs/me`: `org.update`
- `GET /orgs/me/members`: `members.view`
- `PATCH /orgs/me/members/{user_id}`: `members.manage` for role/active state; `archive` for `can_archive`
- `POST /orgs/me/invitations`: `invitations.manage`
- `POST /invitations/accept`: authenticated account plus matching invitation email; no organization role action
- `GET /audit-events`: `audit.read`

Authentication endpoints remain outside the organization policy: `register`, `login`, `refresh`, `logout`, password-reset request/confirm.

**Permission test cases:**
- Admin permits allowed Admin actions and denies no-Admin-only actions.
- Compliance Officer permits reads and audit; permits archive only with `can_archive=true`; denies organization update and member/invitation management.
- Read-only permits reads and audit; denies all mutations.
- Inactive membership denies every organization action with `403`.
- Cross-organization or missing member/invitation/organization IDs return `404`.
- Every protected route declares one named action and the route coverage test rejects undeclared actions.

**Checks to agree on:** Every M1 endpoint has appropriate authorization tests; inactive memberships cannot exercise organization permissions; cross-organization resource lookups do not reveal records.

**Approval gate:** Approved. The endpoint-action mapping, role matrix, inactive-membership behavior, and cross-tenant response rules are recorded.

## Step 6: Audit Log

**Goal:** Record security-relevant changes in an append-only audit log.

Agree on events, actor information, metadata, read access, and database protections. State changes and their audit events must be committed in the same transaction. The application role must not update or delete audit history.

**Proposed audit scope:**
- Authentication: registration, login, refresh reuse, logout, password-reset request/confirm, and security-wide session revocation.
- Platform and organization: organization created, organization name changed.
- Invitations: invitation issued, resent, cancelled, expired, and accepted.
- Membership: member invited/accepted, role changed, active status changed, membership removed or deactivated, and `can_archive` granted or revoked.
- Audit log reads may be recorded as a read event if operational audit policy requires it; M1 should not record every ordinary read by default.

**Required event fields:** `organization_id`, `actor_type`, `actor_id`, `action`, `resource_type`, `resource_id`, `occurred_at`, and JSON `metadata`. Metadata should contain only approved change details, such as old/new role or before/after values; it must not contain passwords, raw tokens, reset links, or document content.

**Transaction rule:** The state change and audit event are written in the same database transaction. If either insert fails, the transaction rolls back.

**Protection rule:** The database rejects `UPDATE` and `DELETE`; ordinary application roles have insert/select access only.

**Checks to agree on:** Required actions produce tenant-scoped audit events; failed transactions do not leave partial audit records; database-level update and delete attempts are rejected.

**Scope approved:** M1 audits authentication and security events, organization changes, invitation lifecycle changes, and membership/permission changes. Metadata excludes secrets and document content.

**Global security events:** Platform staff remain global identities, and events without a tenant association are stored in a separate append-only `security_events` table. Tenant `audit_events` remain organization-scoped and are the only events exposed through `GET /audit-events`. The application role may insert `security_events` but may not read, update, or delete them.

**Recommended audit reads:** Admin, Compliance Officer, and Read-only roles may use `GET /audit-events` under `audit.read`. Platform staff may create organizations but receive no audit permission unless they also have an active organization membership.

**Recommended append-only protection:** The application DB role has `INSERT` and `SELECT` only on `audit_events`. It has no `UPDATE` or `DELETE` grant. A database trigger rejects update and delete attempts even if a future endpoint or migration accidentally tries to bypass application checks. Migration and platform owner roles may retain maintenance capabilities where operationally required, but ordinary application roles cannot alter audit history.

**Approval gate:** Approved. Event scope, required fields, transaction behavior, append-only protection, audit reads, filters, and cursor pagination are recorded.

## Step 7: Isolation and Release Checks

**Goal:** Verify M1 as a complete workflow and meet the milestone exit criteria.

Review integration, permission, and cross-tenant tests, including RLS tests using the real application role. Run the agreed backend quality checks and CI gates. Review unresolved risks and any deferred work together.

**Test order:** Run migration and constraint checks, direct-SQL RLS isolation tests, repository isolation tests, permission tests, M1 integration tests, and finally the backend/CI quality gates.

**Done when:** Approved by the user. The isolation suite and permission tests pass in CI, the agreed acceptance checks pass, and M1 closes.

## Decision Log

| Decision | Outcome |
|---|---|
| Organization membership | A user belongs to one organization in M1. Registration still creates a user account without automatically joining an organization. |
| Platform staff | Trusted operators grant platform staff access through a CLI, with no public API for granting it. Add a Makefile target for the command. The target is a placeholder until the CLI is implemented. |
| First admin | The first admin must already have a registered account and is assigned directly to the new organization, without an invitation. |
| Organization creation | Platform staff create organizations with `name`, `domain`, and the existing `first_admin_email`. The first admin is assigned immediately as an admin membership in the same transaction. |
| Invitations | Invitations expire after 7 days and require the recipient to register before acceptance. Acceptance requires the logged-in email to match the invitation, creates the membership and marks the invitation accepted in one transaction, and rejects expired, used, cancelled, or existing-membership cases. Resend replaces the pending hashed token and restarts the expiry; cancel marks the invitation cancelled and preserves the record for audit history. |
| Organization updates | Every active role can read its own organization. Admins alone can update the organization name; the domain is immutable in M1. Name conflicts return `409`, and the state change plus audit event commit together. |
| Member and invitation management | Every active role can view organization members. Admins alone can issue, resend, or cancel invitations and manage membership role/active state. Invitation and membership changes require an Idempotency-Key where duplicate submission could repeat a business effect. Reusing the key with identical payload returns the stored result; reusing it with different payload returns `409`. An Admin cannot demote or deactivate the last active Admin; such a change returns `409`. Membership role, active status, and `can_archive` are updated together by one atomic `PATCH /orgs/me/members/{user_id}` request. |
| Archive permission | `can_archive` is a separate permission, not implied by the Compliance Officer role. Admins can archive and grant or revoke archive permission; Compliance Officers can archive only when `can_archive=true`; Read-only users cannot archive. |
| Policy actions | M1 uses named actions in one policy module: `org.read`, `org.update`, `members.view`, `members.manage`, `invitations.manage`, `archive`, `audit.read`, and `platform.org.create`. Every M1 endpoint declares and checks its required action. |
| Authorization errors | Unauthenticated requests return `401`. Cross-organization IDs and missing tenant resources return `404`. A valid in-organization resource with insufficient permission returns `403`. An inactive membership returns `403`; object-specific routes perform the tenant-scoped lookup before the policy check. |
| Audit access | Admin, Compliance Officer, and Read-only roles may read organization audit events through `audit.read`. The application role has only `INSERT` and `SELECT` on `audit_events`; update/delete are blocked by grants and a trigger. |
| Global security events | Authentication and security events without an organization are stored in a separate global `security_events` table. The application role has insert-only access; a trigger rejects update and delete. The table is not exposed through the tenant audit endpoint. |
| Audit filters | M1 supports `resource_type`, `resource_id`, `actor_id`, `action`, `from`, and `to` query filters. Results remain scoped by RLS and the organization's tenant context. |
| List pagination | M1 list endpoints use one shared opaque cursor-paginator contract: `limit` plus optional `cursor`, with `items` and `next_cursor` in the response. Audit events use newest-first `(occurred_at DESC, id DESC)` ordering. Member lists use `(last_name ASC, first_name ASC, id ASC)` ordering, with normalized name fields and ID tie-breaker. |
| Role-action matrix | Admin: `org.read`, `org.update`, `members.view`, `members.manage`, `invitations.manage`, `archive`, and `audit.read`. Compliance Officer: `org.read`, `members.view`, `archive` only with `can_archive=true`, and `audit.read`. Read-only: `org.read`, `members.view`, and `audit.read`. Platform staff alone may use `platform.org.create`. |
| Primary keys | M1 tenant and global data tables use UUID primary keys. The database generates them with `gen_random_uuid()`. |
| Tenant database model | One shared Postgres database contains all organizations. Tenant tables have a required `organization_id`; repository queries, RLS, and composite foreign keys provide layered isolation. |
| RLS context | Before tenant context is known, the API sets transaction-local `app.user_id` from the validated JWT and may read only that user's membership through a SELECT-only policy. It then sets transaction-local `app.org_id` from that membership. The org value never comes from request data; missing context fails closed for tenant tables. |
| RLS table split | RLS is enabled and forced on `organizations`, `memberships`, `invitations`, and `audit_events`. `users`, `refresh_tokens`, `password_reset_tokens`, and `security_events` remain outside RLS and are protected by narrow role grants and user/token-scoped application queries. |
| Database versioning | Alembic is required for every database change, including tables, indexes, constraints, RLS policies, roles/grants, and triggers. Application startup does not create or modify database schema or security objects. |
| Database roles | M1 uses separate migration and application roles. The application role is granted normal business-table access but cannot alter schema or erase audit history. An audit role is used for audit insert and select access. Pre-authentication access is kept narrow and handled separately only when it cannot safely use normal tenant context. |
| M1 tables | The first migration includes `users`, `organizations`, `memberships`, `invitations`, `refresh_tokens`, `password_reset_tokens`, and `audit_events`. |
| M1 uniqueness | User first name and last name are not globally unique; they may be combined only as a display constraint, not a lookup constraint. The database enforces unique user ID, unique normalized email, unique organization name, and unique organization domain. |
| User-membership relationship | Each user has at most one membership. This is modeled as one-to-one and enforced by a unique constraint on `memberships.user_id`; the organization relationship remains one-to-many. |
| Registration | Registration creates only a user account with email, password, first name, and last name. Organization creation and membership assignment are separate controlled operations. |
| Session tokens | Access tokens are short-lived JWTs, valid for 15 minutes and kept in memory. Refresh tokens are random 32-byte values, valid for 30 days, stored only as SHA-256 hashes, sent by HttpOnly/SameSite=Strict cookies, and rotated on every refresh. Reuse revokes the token family and increments the session version. |
| Logout | Regular logout revokes only the current refresh-token family. Password reset or a security-wide reset revokes every refresh-token family and increments the user's session version, invalidating existing access tokens. |
| Password reset | A successful password-reset confirmation immediately increments `sv`, revokes every refresh-token family, marks the reset token used, and invalidates existing access tokens. |
| Auth abuse protection | Login and registration use Redis rate limits. Responses to registration, login, and password-reset requests use generic outcomes that do not reveal whether an email is registered. |
| Auth rate-limit outage | Login, registration, and password-reset requests fail closed with `503` when Redis is unavailable; authentication requests are never processed without their configured rate limit. |
| Auth errors | M1 uses RFC 9457 Problem Details. Login uses a generic `401 invalid_credentials`; invalid/expired access or refresh tokens use `401` types; refresh reuse revokes the family; reset-token failures use `400`; rate limiting uses `429` with `Retry-After`. |

## Release Status

M1 is complete. Release verification includes a single Alembic migration head, Docker Compose validation, Ruff lint and format checks, strict mypy analysis, and the backend test suite. Do not start M2 implementation until the M1 commit is reviewed and merged.

## Development Email

Docker Compose runs MailHog with its web inbox at `http://localhost:8025` and SMTP at `localhost:1025`. The API uses `SMTP_HOST`, `SMTP_PORT`, `EMAIL_FROM`, and `CLIENT_BASE_URL`; Compose configures the API to connect to MailHog. Invitation and password-reset links place the token in the URL fragment. The client must implement `/invitations/accept` and `/password-reset/confirm` and submit that token to the API; those pages are not yet implemented. The SMTP adapter is development-only and refuses to send in production.

SMTP is sent inside the database transaction so a delivery error rolls back token changes. SMTP and database commit are not atomic: a message can be delivered before a subsequent database commit fails. Password-reset delivery errors are logged without message content and still return the generic response.