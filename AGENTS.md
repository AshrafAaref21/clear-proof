# AGENTS.md — ClearProof

Starting point for humans and AI coding agents. Status: **M0 in progress**. Backend scaffold, Docker Compose stack, and CI are in place. Next step: M1 (section 16).

---

## 1. Product summary

ClearProof is a multi-tenant B2B SaaS for vendor onboarding and compliance. Organizations define document requirements, upload vendor documents, and get AI-assisted classification, extraction, assessment, and Q&A. **AI is advisory. Humans make every compliance decision.**

Primary users: Organization Admin, Compliance Officer, Read-only User (see the product brief).

---

## 2. Interpretation of requirements

- **Tenant isolation is the top priority.** Every query for tenant data is scoped by `organization_id`. Possessing a record ID is never authorization.
- **Two kinds of async work:** (a) document processing, which is long, retryable, and multi-step, and (b) user-facing requests, which must stay fast. Only (a) goes to workers.
- **Derived state, not stored state.** Vendor compliance status is computed from requirements, document versions, and the latest human decision. It is never a free-form field.
- **Versioning is append-only.** Replacing a document creates a new `DocumentVersion`. Old versions and decisions stay intact.
- **Audit log is append-only.** Ordinary users and the app DB role cannot update or delete it.
- **Untrusted input.** Uploaded document text is data, never instructions. Model output is validated against Pydantic schemas before it is stored or used.

---

## 3. Assumptions (to confirm)

| # | Assumption | Impact if wrong |
|---|---|---|
| A1 | Python 3.12+ (3.13 preferred if all deps support it). | Tooling choices. |
| A2 | Single deployable backend API plus separate worker process(es), same codebase. | Deployment layout. |
| A3 | PostgreSQL is the only primary datastore. RabbitMQ is the Celery broker. Redis is a cache and rate-limit store only, never a source of truth. | Adding a second DB. |
| A4 | Files are stored behind a `StorageBackend` interface. Local disk for dev, S3-compatible for prod. | Storage layer. |
| A5 | Only PDF and DOCX are supported. Scanned PDFs are detected (no usable text layer) and marked unsupported. | OCR scope. |
| A6 | OpenAI is the LLM and embedding provider, used through an adapter. Model is configurable per task. | Vendor lock-in. |
| A7 | Email (invites, password reset) goes through a provider adapter. Console/log backend in dev. | Auth flows. |
| A8 | Demo client is a React + Vite SPA. | Frontend work. |

---

## 4. Technology stack

Versions are pinned at scaffold time to the latest stable releases. Do not hardcode versions in this file.

**Backend**
- **Python** with **uv** for environments and lockfile.
- **FastAPI** for the REST API, with versioned routes under `/api/v1`.
- **Pydantic v2** and **pydantic-settings** for schemas and configuration.
- **SQLAlchemy 2.x** (typed `Mapped[]` models, async engine with **asyncpg**).
- **Alembic** for migrations. Every schema change ships with a migration.
- **LangGraph** for document-processing and assessment workflows, with a Postgres checkpointer for durable state and `interrupt()` for human review.
- **LangChain provider integrations** only where they reduce code (chat models and structured output). Business logic does not depend on LangChain types.
- **Celery** with **RabbitMQ** broker (quorum queues, publisher confirms, dead-letter exchange), plus **Flower** for monitoring.
- **Redis** for caching (dashboard aggregates, permission lookups), rate-limit counters, and short-lived data only.
- **pgvector** in the same Postgres for RAG chunks and embeddings.
- **OpenAI** API: chat models with structured outputs, and embeddings. API key comes from environment config.
- **LangSmith** for LLM and LangGraph traces. **OpenTelemetry** SDK for HTTP, DB, and Celery traces and metrics, exported to an OTel collector.
- **pypdf / pdfplumber** for PDF text. **python-docx** for DOCX.
- Auth: **argon2-cffi** (Argon2id) for password hashing. **PyJWT** for access tokens.
- Logging: **structlog** with JSON output. Redact document content.
- Tests: **pytest**, **pytest-asyncio**, **httpx** test client, **testcontainers** for real Postgres and Redis.
- Quality: **ruff** (lint and format), **mypy** or **pyright** in strict mode for `app/`.

**Frontend (demo client)**
- React + TypeScript + Vite. Lightweight UI library. Calls the versioned REST API only.

**Infrastructure**
- Docker and Docker Compose: `api`, `worker`, `beat` (if needed), `flower`, `postgres` (with pgvector), `rabbitmq` (management UI enabled in dev only), `redis`, `otel-collector`, `web`.
- Health endpoints for liveness and readiness.

---

## 5. High-level architecture

```mermaid
flowchart LR
    Client[React demo client] -->|REST /api/v1| API[FastAPI API]
    API --> PG[(PostgreSQL + pgvector)]
    API -->|enqueue task| MQ[(RabbitMQ broker)]
    API --> Cache[(Redis cache)]
    API --> Store[(Document storage)]
    MQ --> Worker[Celery worker]
    Worker --> LG[LangGraph workflows]
    LG --> PG
    LG -->|checkpoints| PG
    LG --> Store
    LG --> LLM[LLM provider adapter]
    LG --> Embed[Embedding adapter]
    Flower[Flower] --> MQ
```

### Module layout (planned)

```
clear_proof/
  AGENTS.md
  backend/
    app/
      api/            # FastAPI routers, dependencies, request/response schemas
      core/           # config, security, logging, errors
      db/             # engine, session, base models, migrations glue
      models/         # SQLAlchemy ORM models
      schemas/        # Pydantic DTOs (API contracts)
      repositories/   # data access, always org-scoped
      services/       # business logic (vendors, requirements, reviews, audit)
      documents/      # upload validation, parsing, storage, dedupe
      workflows/      # LangGraph graphs and nodes
      ai/             # provider adapters, prompts, output schemas, cost tracking
      rag/            # chunking, embeddings, retrieval
      tasks/          # Celery tasks (thin wrappers around workflows)
      observability/  # structlog, OpenTelemetry, LangSmith setup
      integrations/   # email, storage backends
    migrations/       # Alembic
    tests/
      unit/
      integration/
      isolation/      # cross-tenant tests (must pass always)
      evals/          # AI evaluation dataset and runner
    pyproject.toml
  frontend/
  docker/
  docs/
    architecture/     # diagrams
    adr/              # Architecture Decision Records
  docker-compose.yml
```

Dependency rule: `api` → `services` → `repositories`/`documents`/`workflows` → `models`. `workflows` and `ai` never import from `api`. Business rules stay out of routers.

---

## 6. Domain model (initial)

```mermaid
erDiagram
    ORGANIZATION ||--o{ MEMBERSHIP : has
    USER ||--o{ MEMBERSHIP : has
    ORGANIZATION ||--o{ VENDOR : owns
    ORGANIZATION ||--o{ REQUIREMENT : defines
    VENDOR ||--o{ DOCUMENT : submits
    DOCUMENT ||--o{ DOCUMENT_VERSION : versions
    DOCUMENT_VERSION ||--o{ EXTRACTION : yields
    DOCUMENT_VERSION ||--o{ CHUNK : split_into
    DOCUMENT_VERSION ||--o{ FINDING : evaluated_in
    REQUIREMENT ||--o{ FINDING : evaluates
    REQUIREMENT ||--o{ VENDOR_REQUIREMENT : assigned_as
    VENDOR ||--o{ VENDOR_REQUIREMENT : requires
    VENDOR ||--o{ REVIEW_DECISION : receives
    DOCUMENT_VERSION ||--o{ REVIEW_DECISION : scoped_to
    WORKFLOW_RUN ||--o{ WORKFLOW_STEP : contains
    ORGANIZATION ||--o{ AUDIT_EVENT : records
```

Key rules:
- Every tenant table has a non-null `organization_id`, indexed, with a composite FK or unique key that includes it where relevant.
- `Document` is the logical slot (vendor + type). `DocumentVersion` holds the file, SHA-256, size, page count, uploader, and processing status.
- `ReviewDecision` is append-only. It points to a specific `document_version_id` and records decision, reviewer, timestamp, and comment. A new version does not inherit an older approval.
- `Extraction` stores each value with `source_version_id`, `page`, `excerpt`, `confidence`, and state (`found`, `not_found`, `uncertain`). Missing values are stored as missing, never invented.
- `Finding` has a state: `satisfied`, `gap`, `insufficient_evidence`, `unable_to_determine`. It links to evidence rows.
- `WorkflowRun` and `WorkflowStep` track progress, attempts, errors, and retry counts. Each step has a unique idempotency key.
- `AuditEvent` has actor type (user / system / ai), actor id, action, resource type and id, org id, timestamp, and JSON metadata. It is never updated or deleted.
- `UsageRecord` stores model, provider, input and output tokens, duration, and estimated cost per AI call.

Vendor status is computed by a pure function over required assignments, current document versions, findings, and latest decisions. Priority: Rejected > Action Required > Under Review > Approved > Draft.

---

## 7. API design (initial)

- Base: `/api/v1`. Auth: `Authorization: Bearer <access token>`.
- Auth: `POST /auth/register` (creates a user account only; joining an org requires an invitation), `POST /auth/login`, `POST /auth/refresh`, `POST /auth/logout`, `POST /auth/password-reset/request`, `POST /auth/password-reset/confirm`.
- Orgs and members: `POST /orgs` (platform staff only), `GET /orgs/me`, `PATCH /orgs/me`, `POST /orgs/me/invitations`, `POST /invitations/accept`, `GET /orgs/me/members`, `PATCH /orgs/me/members/{user_id}` (role, active flag).
- Vendors: `POST /vendors`, `GET /vendors?q=&status=&page=`, `GET /vendors/{id}`, `PATCH /vendors/{id}`, `POST /vendors/{id}/archive`, `GET /vendors/{id}/activity`.
- Requirements: `GET /requirements`, `POST /requirements`, `PATCH /requirements/{id}`, `POST /vendors/{id}/assignments`.
- Documents: `POST /vendors/{id}/documents` (multipart, returns `202`), `POST /documents/{id}/versions` (replacement), `GET /documents/{id}`, `GET /documents/{id}/versions`, `GET /document-versions/{id}/download`, `POST /document-versions/{id}/retry`, `POST /document-versions/{id}/archive`.
- Extraction and findings: `GET /document-versions/{id}/extractions`, `PATCH /extractions/{id}` (human correction, records audit), `GET /document-versions/{id}/findings`, `PATCH /findings/{id}` (accept or reject, with comment).
- Classification override: `POST /document-versions/{id}/classification` (human confirms or corrects type).
- Reviews: `POST /vendors/{id}/reviews` with `approved | changes_requested | rejected`, `document_version_ids`, and comment. Idempotency-Key header required.
- Q&A: `POST /vendors/{id}/questions` returns an answer with citations (document version id, page, excerpt) and an explicit `insufficient_evidence` flag.
- Dashboard: `GET /dashboard/summary`, `GET /dashboard/expiring-documents?days=30`.
- Audit: `GET /audit-events?resource_type=&resource_id=` (read-only, no write endpoints).
- Errors: RFC 9457 problem-details format.
- Pagination: cursor-based for lists.
- Mutations accept an `Idempotency-Key` header where a duplicate would cause business effects (uploads, reviews, retries).

Permissions matrix (enforced server-side in a single policy module):

| Action | Admin | Compliance Officer | Read-only |
|---|---|---|---|
| Org settings, members, roles | Yes | No | No |
| Vendors create/update | Yes | Yes | No |
| Archive vendors and documents | Yes | Only if granted `can_archive` by an Admin | No |
| Requirements edit | Yes | No | No |
| Upload and replace documents | Yes | Yes | No |
| Correct extractions, classify | Yes | Yes | No |
| Submit review decisions | Yes | Yes | No |
| View everything in org | Yes | Yes | Yes |
| Audit history (read) | Yes | Yes | Yes |
| Modify audit history | No | No | No |

Organizations are created by platform staff, outside this matrix. Grants and revocations of `can_archive` are audited.

---

## 8. Document processing workflow (LangGraph)

Triggered when a `DocumentVersion` is uploaded. Each node is idempotent and writes its result in a transaction keyed by `(version_id, step)`.

```mermaid
flowchart TD
    A[validate_and_store] --> B[parse_text]
    B -->|no text layer or >50 pages| X[mark_unsupported]
    B --> C[classify]
    C -->|low confidence| H1[[interrupt: confirm type]]
    C --> D[extract_fields]
    H1 --> D
    D --> E[chunk_and_embed]
    E --> F[assess_requirements]
    F --> G[persist_findings]
    G --> Z[status: ready_for_review]
```

Notes:
- **Upload path** (synchronous, fast): validate MIME type, extension, size (25 MB), and magic bytes. Stream to storage while computing SHA-256. Insert version and `WorkflowRun` in one transaction. Return `202`. Enqueue Celery task after commit (transactional outbox pattern preferred over enqueue-inside-transaction).
- **Duplicate detection:** same SHA-256 for the same vendor returns a warning and links to the existing version. It does not create a new record without user confirmation.
- **Page limit:** check page count in `parse_text`. Over 50 pages means `unsupported`.
- **Human interrupts:** LangGraph `interrupt()` pauses the run. Resuming happens through an API call after the officer acts. The graph state lives in Postgres, so a worker restart does not lose progress.
- **Status values:** `uploaded`, `pending_processing`, `processing`, `ready_for_review`, `processing_failed`, `archived`. Plus `unsupported` as a sub-reason on failure.

---

## 9. AI workflow design

**Model use per task** (each has its own prompt, output schema, and eval set):
1. **Classification:** returns `{type, confidence (0–1), rationale, evidence_pages}`. Confidence below a threshold (default 0.8, configurable) requires human confirmation. The system never auto-confirms.
2. **Extraction:** returns a fixed schema per document type. Every value includes `page`, `excerpt`, and `state` (`found | not_found | uncertain`). Post-validation checks that each excerpt actually appears in the source text. Values that fail this check become `uncertain`.
3. **Assessment:** input is the requirement conditions and the extracted values with evidence. Output is one finding per condition with a state from the four-value enum. Deterministic checks run before the LLM where possible: expiry date vs. today, coverage vs. minimum, vendor name match. The LLM handles fuzzy cases and explanation. Code computes expiry and thresholds; the model does not.
4. **Q&A (RAG):** retrieves chunks only from the requesting user's org and the target vendor. Tenant filter is applied inside the retrieval query, not after. Answers must cite chunks. Low retrieval score produces an explicit "insufficient evidence" response.

**Tool policy:** AI agents get narrow, typed tools only, such as `get_vendor_summary`, `search_vendor_documents`, `get_requirements`, and `submit_assessment_draft`. Tools receive `org_id` and `vendor_id` from the server-side context, never from the model. No tool can approve, reject, delete, or write to audit tables.

**Prompt-injection defense:** document text is wrapped in delimited, labeled blocks. System prompts say the content is data. Output is parsed with strict Pydantic models. Unknown fields or invalid enums cause retry, then `processing_failed`.

**Observability:** every LLM call logs provider, model, prompt version, latency, token counts, estimated cost, and status to `UsageRecord`. Prompts are versioned constants. Traces: LangSmith for LLM and LangGraph runs. OpenTelemetry for HTTP, DB, and Celery spans and metrics.

**Evaluation:** `tests/evals/` holds a labeled dataset of synthetic PDFs and DOCX files (no real customer data). The runner reports classification accuracy, extraction precision and recall per field, and finding-state accuracy. Results are stored per prompt and model version.

---

## 10. Security and tenant isolation

- **Authentication:** short-lived access tokens (about 15 min). Refresh tokens are random, stored hashed (SHA-256) in DB, rotated on each use, and revoked on logout or reuse detection. Logout revokes the refresh token. Access tokens are checked against a session version on sensitive routes.
- **Passwords:** Argon2id. Reset tokens are single-use, hashed, and expire within 30 minutes.
- **Authorization:** a `Principal` dependency loads the user and active membership for the org from the token. Repositories take `org_id` as a required argument. No repository method exists without it.
- **Object lookup:** `WHERE id = :id AND organization_id = :org_id`. A miss returns `404`, not `403`, so IDs are not revealed.
- **Database defense in depth:** Postgres Row-Level Security on tenant tables, keyed by `current_setting('app.org_id')` set per transaction. Enabled on tenant tables alongside app-level scoping. The isolation suite verifies both layers.
- **Audit protection:** the app DB role has `INSERT` and `SELECT` on `audit_events` only. A trigger rejects `UPDATE` and `DELETE`.
- **Documents:** stored outside the web root with randomized keys. Downloads go through an authorized endpoint and are never served directly. Optional encryption at rest via storage backend.
- **Secrets:** environment variables in dev. Secret manager in prod. Never in logs or Git. `.env.example` only.
- **Logging:** log IDs, sizes, statuses, and durations. Never log document text, extracted values, or prompts.
- **Web hardening:** strict CORS allow-list, security headers, rate limiting on auth and upload endpoints, request size limits at the proxy.
- **Dependency and secret scanning** in CI.

---

## 11. Failure handling and reliability

| Failure | Handling |
|---|---|
| LLM timeout or 429 or 5xx | Retry with exponential backoff and jitter, max 3 attempts. Record each attempt in `WorkflowStep`. |
| Invalid model output | One repair retry with a stricter prompt. Then `processing_failed` with a reason. |
| Parse error (corrupt file) | No retry. Mark `processing_failed` with reason `unreadable`. |
| Scanned / no text layer | Mark `unsupported`. No retry. |
| Worker crash mid-run | Celery `acks_late` plus `reject_on_worker_lost`. LangGraph checkpoint resumes at the last completed step. |
| Duplicate task delivery | Each step checks its idempotency key before doing side effects. Writes use unique constraints. |
| Duplicate user action (double click) | `Idempotency-Key` header stored with response. Same key returns the stored response. |
| Automatic retries exhausted | Status stays `processing_failed`. User can trigger manual retry, which creates a new `WorkflowRun` for the same version. |
| RabbitMQ unavailable at enqueue | Outbox row remains `pending`. A beat job re-enqueues it. |
| Redis unavailable | Fall back to the database. Requests are never blocked by the cache. |

Transactions: state changes (version status, decision, audit event) are written in the same DB transaction. Audit writes never happen outside the transaction that changes the state.

---

## 12. Performance and scalability

Targets (from brief): ordinary API calls under 500 ms excluding uploads and AI. Upload ack without waiting for AI. Typical 20-page document under two minutes.

Design choices:
- Uploads stream to storage. They do not load the file into memory.
- API is async. Blocking parsing and AI calls run only in workers.
- Separate Celery queues: `ingest` (parse and classify), `ai` (LLM calls, rate-limited), `default` (emails, cleanup). Lets AI throughput be tuned without starving uploads.
- Indexes on `(organization_id, vendor_id)`, `(organization_id, status)`, and `(organization_id, expires_on)`.
- Dashboard counts use aggregate queries, cached in Redis with a short TTL and invalidated on writes.

Likely bottlenecks as the product grows:
1. LLM provider rate limits and cost. Mitigation: per-org concurrency caps, model routing (small model for classification), caching by document hash plus prompt version.
2. Postgres write load from workflow checkpoints. Mitigation: checkpoint pruning, partitioning `audit_events` by month.
3. Vector search as chunk counts grow. Mitigation: HNSW index, or move to a dedicated vector store behind the RAG adapter.
4. File storage. Mitigation: S3-compatible backend already behind the interface.

---

## 13. Testing strategy

- **Unit:** pure functions such as vendor status derivation, expiry logic, coverage comparison, and permission policy. Fast, no I/O.
- **Integration:** real Postgres and Redis via testcontainers. Repositories, migrations, Celery tasks with eager or real broker, LangGraph graphs with a fake LLM.
- **Isolation suite** (`tests/isolation/`): for every tenant-scoped endpoint, org B gets `404` for org A's IDs. Runs in CI and blocks merges.
- **Permission matrix tests:** every role against every endpoint, derived from the matrix in section 7.
- **Workflow recovery tests:** kill the worker mid-graph, restart, assert completion without duplicate records. Inject provider failures and check retry counts.
- **AI evals:** scheduled and on prompt or model change. Not in every PR, but a smoke subset runs in CI with recorded fixtures.
- **Contract tests:** OpenAPI snapshot compared in CI to catch unintended API changes.
- **Performance:** Locust or k6 scripts for API latency and upload throughput. Results in `docs/performance/`.

---

## 14. Deployment approach

- Local: `docker compose up` starts Postgres (pgvector), RabbitMQ, Redis, OTel collector, API, worker, Flower, and the web client. Migrations run in a one-off `migrate` service before the API starts.
- Images: multi-stage builds with `uv` and a non-root user. Pinned base images.
- CI (GitHub Actions): lint, type-check, unit and integration tests, isolation tests, OpenAPI diff, image build, dependency scan.
- Production target (suggested, confirm before M10): one Linux VM running Docker Compose behind a TLS reverse proxy for the MVP demo. Later, a managed container platform (Azure Container Apps or AWS ECS). Managed Postgres with pgvector, managed RabbitMQ, managed Redis, S3-compatible storage. Secrets from a secret manager.
- Rollout: migrations are backward-compatible (expand then contract) so the API and workers can deploy independently.

---

## 15. Architecture decisions (summary, to be expanded in `docs/adr/`)

| ADR | Decision | Main alternative | Trade-off accepted |
|---|---|---|---|
| 001 | FastAPI + SQLAlchemy 2 async + Pydantic v2 | Django + DRF | Less built-in admin; more manual wiring; good async and typing |
| 002 | PostgreSQL + pgvector as single primary store | Separate vector DB | One more extension to operate; simpler transactions and tenancy |
| 003 | Celery + RabbitMQ for jobs | arq, Dramatiq, Temporal | Celery is heavier; RabbitMQ gives durable quorum queues, acks, and dead-lettering; Flower for visibility |
| 004 | LangGraph for workflow orchestration with Postgres checkpoints | Hand-written state machine | Extra dependency; gains durable state and human interrupts |
| 005 | Derived vendor status | Editable status field | More computation at read time; no drift between data and status |
| 006 | Append-only versions and decisions | In-place updates | More rows; full traceability required by brief |
| 007 | Deterministic checks before LLM for thresholds and dates | LLM for everything | Less flexible for novel rules; far more reliable |
| 008 | uv for dependency management | Poetry, pip-tools | Newer tool; fast and lockfile-based |
| 009 | Redis for cache and rate limits only, not as broker | Redis as broker | Two infra services to run; broker durability and dead-lettering come from RabbitMQ |
| 010 | OpenAI behind a provider adapter, LangSmith and OpenTelemetry | Multi-provider from day one | Single vendor for MVP; adapter limits lock-in |
| 011 | Platform staff create orgs; admins invite users | Self-serve org signup | Controlled onboarding for an MVP; self-serve can be added later |

---

## 16. Milestones

| M | Scope | Exit criteria |
|---|---|---|
| M0 | Repo scaffold, uv project, Docker Compose (Postgres, RabbitMQ, Redis, OTel collector), CI skeleton, config, logging, health checks | `docker compose up` healthy; CI green |
| M1 | Auth, orgs, membership, roles, permission matrix, audit log (append-only) | Isolation suite and permission tests pass |
| M2 | Vendors, requirements, vendor assignments, derived status | CRUD tested; status function unit-tested |
| M3 | Upload, validation, storage, versioning, dedupe, download | 25 MiB limit enforced for PDF and DOCX; 50-page limit enforced for PDFs; versions traceable. DOCX page counting is deferred to M4 because page layout requires rendering. |
| M4 | Workflow runtime: Celery, LangGraph, checkpoints, retries, `processing_failed` and manual retry | Recovery tests pass (Acceptance Test 5); DOCX page-count enforcement and scanned-PDF detection run during parsing/rendering. |
| M5 | Classification and extraction with evidence and human correction | Acceptance Test 2 passes on fixtures |
| M6 | Requirement assessment, findings, human review, decisions | Acceptance Tests 3, 4, 7 pass |
| M7 | RAG Q&A with citations and tenant-filtered retrieval | Acceptance Test 6 passes |
| M8 | Dashboard, expiration views, demo React client | Core workflows usable in browser |
| M9 | AI eval dataset and runner, usage records, performance tests | Eval report and perf report committed |
| M10 | Docs: README, ADRs, diagrams, deployment guide, known limitations | Another engineer can run it from README alone |

---

## 17. Decisions (resolved)

| # | Topic | Decision |
|---|---|---|
| Q1 | Start order | Open questions resolved. Next step is M0 scaffold. |
| Q2 | Frontend | React + TypeScript + Vite SPA, calling `/api/v1` only. |
| Q3 | LLM provider | OpenAI behind a provider adapter. Model per task is configurable. |
| Q4 | Archive permissions | Compliance Officers may archive vendors and documents only when an Admin grants `can_archive` on their membership. |
| Q5 | Org creation | Platform staff create organizations. Admins invite users. Self-registration creates a user account only. |
| Q6 | Observability | LangSmith for LLM and LangGraph traces. OpenTelemetry for HTTP, DB, and Celery traces and metrics. |
| Q7 | RLS | Both: Postgres RLS on tenant tables and app-level org scoping, verified by the isolation suite. |
| Q8 | Deployment | Suggested: Docker Compose on one Linux VM behind a TLS reverse proxy for the MVP. Managed container platform later. |
| Q9 | Compliance thresholds | Suggested: per-requirement values, with optional org-wide defaults that a requirement can override. |
| Q10 | Messaging | RabbitMQ (quorum queues) as Celery broker. Redis for cache, rate limits, and short-lived data only. |

---

## 18. Conventions for AI coding agents working in this repo

- Read this file and the relevant ADR before changing architecture.
- Do not write code until the open questions that affect the task are answered. If unsure, ask.
- Never add a repository or query method without `organization_id`. Never trust IDs from the client without scoping.
- Never let AI-facing tools write to approval, decision, or audit tables.
- Every schema change includes an Alembic migration and a test.
- Every new endpoint needs permission tests and an isolation test.
- Keep business rules out of routers and out of prompts where code can decide.
- Do not log document text, extracted values, prompts, or secrets.
- Do not create markdown docs beyond this file, the README, and ADRs unless asked.
Commands (run from `backend/` unless noted):
- `uv sync` installs dependencies from `uv.lock`.
- `uv run pytest -q` runs tests.
- `uv run ruff check .` and `uv run ruff format --check .` lint and check formatting.
- `uv run mypy` runs strict type checks on `app/`.
- `docker compose up -d --build` (repo root) starts the stack. Readiness: `http://localhost:8000/api/v1/health/ready`.
- `docker compose down` stops the stack.
