# ClearProof System Design

Status: M0 in progress. Section 14 decisions are approved. Decisions and rationale live in [AGENTS.md](../../AGENTS.md) and the ADRs in `docs/adr/`. This document describes how the parts fit together and why the flows are shaped the way they are.

---

## 1. Goals and non-goals

**Goals**
- Reliable multi-tenant vendor compliance workflow with human final decisions.
- Document ingestion that never blocks the user and never loses a document.
- AI output that is evidence-backed, validated, and reviewable.
- Tenant isolation enforced at several layers, not one.

**Non-goals (MVP)**
- OCR for scanned documents.
- Supplier self-service portal.
- Autonomous agents that write approvals or audit records.
- Multi-region deployment, SSO federation, mobile clients.

## 2. Quality attributes

| Attribute | Target | How it is met |
|---|---|---|
| Tenant isolation | Zero cross-org reads or writes | Scoped repositories, Postgres RLS, isolation test suite |
| Durability | No accepted upload is lost | Store bytes and DB rows in one commit, transactional outbox |
| Responsiveness | API under 500 ms, excluding uploads and AI | Async API, no AI or parsing in request path |
| Recoverability | Worker crash resumes at last completed step | Celery `acks_late`, LangGraph Postgres checkpoints |
| Idempotency | Retries never duplicate business records | Idempotency keys, unique constraints, step keys |
| Auditability | Every state change has an audit event | Same-transaction audit writes, DB-enforced append-only |
| Observability | Any AI call traceable to cost and latency | LangSmith traces, OTel metrics, `UsageRecord` rows |

## 3. Context diagram

```mermaid
flowchart LR
    Staff[Platform staff] --> SPA
    Admin[Org admin] --> SPA
    Officer[Compliance officer] --> SPA
    ReadOnly[Read-only user] --> SPA
    SPA[React SPA] -->|HTTPS /api/v1| API[ClearProof API]
    API --> OpenAI[OpenAI API]
    API --> Email[Email provider]
    Worker[ClearProof worker] --> OpenAI
    Worker --> Email
    API --> LangSmith[LangSmith]
    Worker --> LangSmith
    API --> OTel[OTel collector]
    Worker --> OTel
```

## 4. Container view

```mermaid
flowchart TB
    SPA[web: React SPA]
    API[api: FastAPI]
    BEAT[beat: outbox relay and scheduled jobs]
    WORKER[worker: Celery workers and LangGraph]
    FLOWER[flower]
    PG[(PostgreSQL with pgvector)]
    MQ[(RabbitMQ)]
    REDIS[(Redis)]
    OBJ[(Object storage: local volume dev, S3-compatible prod)]
    OTEL[OTel collector]

    SPA --> API
    API --> PG
    API --> REDIS
    API --> OBJ
    BEAT --> PG
    BEAT --> MQ
    MQ --> WORKER
    WORKER --> PG
    WORKER --> OBJ
    WORKER --> REDIS
    FLOWER --> MQ
    API --> OTEL
    WORKER --> OTEL
```

Containers and responsibilities:

| Container | Responsibility | Scaling |
|---|---|---|
| `api` | Auth, REST endpoints, validation, synchronous writes, upload intake | Horizontal, stateless |
| `beat` | Publishes pending outbox rows to RabbitMQ, runs daily expiry scan and cleanup | Single active instance (leader lock in Postgres) |
| `worker` | Runs document workflows, classification, extraction, assessment, embeddings | Horizontal per queue |
| `flower` | Celery monitoring | Single instance, dev and ops only |
| `postgres` | System of record, checkpoints, outbox, vectors | Vertical first, read replicas later |
| `rabbitmq` | Durable task delivery with acks and dead-lettering | Cluster later |
| `redis` | Cache, rate-limit counters, short-lived data | Single instance is acceptable, not a source of truth |

Queues:

| Queue | Work | Concurrency control |
|---|---|---|
| `ingest` | Parse, page count, scanned detection, chunking | Worker pool sized to CPU |
| `ai` | Classification, extraction, assessment, Q&A calls | Per-org concurrency cap and rate limit |
| `default` | Email, cleanup, expiry notifications | Low priority |

Each queue has a dead-letter exchange. Messages that exhaust retries land there for inspection and manual replay.

## 5. Backend module design

Layering rule: `api` depends on `services`. `services` depends on `repositories`, `documents`, `workflows`, and `ai`. Nothing below `api` imports from `api`.

| Module | Owns | Must not |
|---|---|---|
| `api` | Routing, DTO validation, `Principal` dependency, error mapping | Contain business rules or raw queries |
| `services` | Business rules: vendor status, review rules, upload rules, audit writes | Know about HTTP |
| `repositories` | Org-scoped queries, unique-constraint handling | Accept a query without `org_id` |
| `documents` | MIME and magic-byte checks, streaming hash, parsing, page count | Call LLMs |
| `workflows` | LangGraph graphs, node functions, checkpointer setup | Import FastAPI |
| `ai` | Provider adapters, prompts (versioned), output schemas, usage recording | Write to decision or audit tables |
| `rag` | Chunking, embedding, tenant-filtered retrieval | Return chunks outside the requested vendor |
| `tasks` | Celery entry points that call `workflows` with `org_id` and `version_id` | Hold business logic |
| `policy` | Single permission matrix, `can(principal, action, resource)` | Be bypassed by ad hoc role checks |
| `observability` | structlog, OTel, LangSmith setup, redaction filters | Log document text |

## 6. Key flows

### 6.1 Upload (synchronous part)

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant S as Object storage
    participant D as Postgres
    C->>A: POST vendors/id/documents with Idempotency-Key
    A->>A: Authenticate, policy check, size and MIME checks
    A->>S: Stream bytes, compute SHA-256
    A->>D: Transaction: insert document_version uploaded, workflow_run, outbox row, audit event, then commit
    A-->>C: 202 Accepted with version id
    Note over A,D: Duplicate SHA-256 for same vendor returns 409 with existing version link unless confirmed
```

Rules:
- The file is written to a temporary key first. It moves to its final key only after the DB commit succeeds, so orphaned bytes are cleaned up by `beat`.
- Storage keys are random (UUID-based) and include the org prefix. The original filename is stored as metadata only.
- Idempotency-Key stores the response for 24 hours. A repeated key returns the stored response without creating a second version.

### 6.2 Outbox relay

```mermaid
sequenceDiagram
    participant B as beat relay
    participant D as Postgres
    participant M as RabbitMQ
    loop every second
        B->>D: SELECT pending outbox rows FOR UPDATE SKIP LOCKED LIMIT n
        B->>M: Publish with persistent delivery and publisher confirm
        M-->>B: Confirm
        B->>D: Mark row sent
    end
```

- Rows that fail to publish stay `pending` with a retry count and backoff.
- The consumer treats duplicate messages as normal. Idempotency is enforced by the step keys below, not by the relay.

### 6.3 Document processing workflow

The graph is defined in AGENTS.md section 8. Runtime behavior:

- Each node runs in its own DB transaction. The transaction writes the node's result, the `workflow_step` row with its step key, and an audit event if the node changes business state.
- Step key format: `{version_id}:{node_name}:{input_hash}`. A unique constraint on it means a re-run after a crash finds the completed step and skips it.
- The LangGraph checkpointer stores graph state in Postgres after each node. A restarted worker resumes from the last checkpoint.
- When classification confidence is low, the graph calls `interrupt()`. The run stays parked in Postgres with no worker occupied. An officer's API call resumes it with `Command(resume=...)`.
- `ingest` nodes and `ai` nodes go to different queues so a slow LLM never delays parsing of other uploads.

Document status transitions:

```mermaid
stateDiagram-v2
    [*] --> uploaded: version row committed
    uploaded --> pending_processing: outbox published
    pending_processing --> processing: worker starts run
    processing --> ready_for_review: all nodes complete
    processing --> unsupported: no text layer or over 50 pages
    processing --> processing_failed: retries exhausted or unreadable
    processing_failed --> pending_processing: manual retry creates new run
    processing --> awaiting_confirmation: low classification confidence
    awaiting_confirmation --> processing: officer confirms type
    ready_for_review --> archived
    unsupported --> archived
```

### 6.4 Assessment and findings

- Deterministic checks run first in code: expiry date against today, coverage against the requirement minimum, legal-name match after normalization.
- The LLM is called only for fuzzy conditions and explanation. Its output must map each condition to one finding and reference only extraction IDs it was given.
- Findings are append-only per assessment run. A reassessment after a human correction creates a new run. Earlier findings remain visible.
- Human dispositions (accept or reject a finding) are separate rows. The effective view for a reviewer is the latest disposition on the latest run.

### 6.5 Human review and vendor status

```mermaid
sequenceDiagram
    participant O as Compliance officer
    participant A as API
    participant D as Postgres
    O->>A: POST vendors/id/reviews with Idempotency-Key, decision, version ids, comment
    A->>A: Policy check, verify version ids belong to org and vendor
    A->>D: Transaction: insert review_decision and audit event, then commit
    A->>A: Recompute vendor status (pure function)
    A-->>O: 201 with decision and new derived status
```

Vendor status derivation (pure function, unit-tested):

1. Gather required assignments for the vendor, and for each one the current (non-archived, latest) document version of the matching type.
2. Rejected: the latest review decision for the vendor is `rejected`.
3. Action Required: any requirement has no current version, a `processing_failed` or `unsupported` current version, a `gap` finding that is not human-rejected, or the latest decision is `changes_requested`.
4. Under Review: any current version is not yet `ready_for_review` or has no decision covering it.
5. Approved: the latest decision is `approved` and it lists every current required version. A newer version has no coverage, so it drops the vendor back to Under Review. That is how approval is not carried forward.
6. Draft: no documents submitted.

### 6.6 Document question answering (RAG)

```mermaid
sequenceDiagram
    participant U as User
    participant A as API
    participant E as Embedding adapter
    participant D as Postgres pgvector
    participant L as LLM adapter
    U->>A: POST vendors/id/questions
    A->>A: Policy check, vendor belongs to org
    A->>E: Embed question
    A->>D: Top-k chunks WHERE organization_id and vendor_id match, current versions only
    A->>A: Score threshold check
    alt below threshold
        A-->>U: insufficient_evidence true, no LLM call
    else enough evidence
        A->>L: Answer using delimited chunks, cite chunk ids
        A->>A: Validate citations exist in retrieved set
        A-->>U: Answer with citations and insufficient_evidence flag
    end
```

- The tenant and vendor filters are in the SQL `WHERE` clause, not applied to results afterward.
- Only current, non-archived versions are indexed for retrieval. Superseded versions are excluded from answers by default.
- Citations that do not match a retrieved chunk are dropped, and the answer is marked with a warning.

### 6.7 Expiry tracking

- A daily `beat` job scans `(organization_id, expires_on)` indexed rows and writes expiry events to the audit trail once per threshold crossing (30 days, expired).
- The dashboard reads expiry counts from the same indexed query. Redis caches the aggregate for a short TTL.
- Email notifications are a later enhancement that consumes the same events.

## 7. Multi-tenancy and isolation design

Defense layers, outermost first:

1. **Authentication:** access token carries `user_id`. The `Principal` dependency loads the active membership. The org comes from the membership, never from a request body.
2. **Policy:** `policy.can(principal, action, resource)` is the only permission check. Routes declare the action. A test enumerates all routes and fails if one lacks a declared action.
3. **Repository scope:** every repository method requires `org_id`. Lookups use `WHERE id = :id AND organization_id = :org_id`. A miss returns 404.
4. **Postgres RLS:** tenant tables have `ENABLE` and `FORCE ROW LEVEL SECURITY`. Policies compare `organization_id` with `current_setting('app.org_id')`. Every transaction sets this with `SET LOCAL` as its first statement. `FORCE` makes RLS apply to the table owner too.
5. **Storage:** object keys are random and prefixed by org. Downloads are streamed through the API after a policy check.
6. **Retrieval:** vector queries filter by org and vendor in SQL.
7. **Workers:** each task receives `org_id` in its payload, sets `app.org_id`, and re-checks that the version belongs to that org before doing work.
8. **AI tools:** tools receive `org_id` and `vendor_id` from server context. The model cannot pass them.

Cross-tenant jobs (outbox relay, expiry scan) need care under RLS. Design choice: the relay reads only `id`, `org_id`, and the message payload through a narrow `system` role with `SELECT` on the outbox table. Per-org jobs such as expiry scan iterate over organizations and set `app.org_id` for each one.

Tests that prove this: the isolation suite (org B gets 404 for every org A ID on every tenant endpoint), a direct SQL test that connects as the app role without setting `app.org_id` and expects zero rows, and a retrieval test that seeds two orgs with identical text and checks no cross-org chunk is returned.

## 8. Data design highlights

Full model is in AGENTS.md section 6. Design points that shape the schema:

| Table | Key design |
|---|---|
| `document_versions` | Unique `(organization_id, id)`. Index `(organization_id, vendor_id, sha256)` for duplicate lookup. No unique constraint on hash, because duplicates warn but do not block without confirmation. |
| `review_decisions` | Append-only. Stores `version_ids` as a join table, not an array, so FKs enforce org scope. |
| `workflow_runs` / `workflow_steps` | Step unique on `step_key`. Run has `attempt` and `status`. |
| `outbox` | `status`, `attempts`, `next_attempt_at`, `payload`. Partial index on pending rows. |
| `idempotency_keys` | `(organization_id, user_id, key)` unique. Stores response status and body hash and body. Expires after 24 hours. |
| `audit_events` | Insert and select only for the app role. Trigger rejects `UPDATE` and `DELETE`. Partitioned by month once volume grows. |
| `usage_records` | Model, provider, tokens, latency, cost, workflow step link. |
| `chunks` | `embedding vector(N)` with dimension from the configured embedding model. HNSW index. Filter columns `organization_id`, `vendor_id`, `version_id`. |

Composite foreign keys include `organization_id` wherever a relation crosses tables, so a row in org A cannot reference a row in org B even through a bug.

Migrations: Alembic, expand then contract. Each migration is tested on an empty database and on a database with seed data.

## 9. AI design

- **Providers:** OpenAI for chat (structured outputs) and embeddings, behind an adapter that returns typed results and a usage record.
- **Model per task:** classification, extraction, assessment, and Q&A each have a configured model name and prompt version. Changing either is a config change plus an eval run.
- **Output validation:** Pydantic models with `extra="forbid"`. Invalid JSON or enum values trigger one repair attempt, then `processing_failed`.
- **Prompt injection:** document text is wrapped in labeled delimiters. The system prompt states it is data. Tool calls are validated against an allow-list.
- **Usage tracking:** every chat and embedding call writes a `usage_records` row (provider, model, input and output tokens, latency, estimated cost, workflow step). No budget enforcement. Results are cached by `(sha256, prompt_version, model)` to avoid repeat calls.
- **Evals:** dataset in `tests/evals/`. Metrics: classification accuracy, per-field extraction precision and recall, finding-state accuracy. Results stored per prompt and model version.

## 10. Failure modes

| Failure | Detection | Behavior | User-visible result |
|---|---|---|---|
| OpenAI timeout, 429, 5xx | Adapter exception | Exponential backoff with jitter, max 3 attempts, each recorded in `workflow_steps` | Status stays `processing` with a retry note |
| Invalid model output | Pydantic validation failure | One repair retry, then fail the node | `processing_failed` with reason |
| Corrupt file | Parser exception | No retry | `processing_failed`, reason `unreadable` |
| Scanned file | No text layer | No retry | `unsupported` |
| Worker crash mid-node | Celery `reject_on_worker_lost` | Message redelivered, step key prevents duplicate writes | Delayed, not failed |
| RabbitMQ down at publish | Publisher confirm timeout | Outbox row stays `pending`, relay retries | Delayed, upload still accepted |
| Postgres down | Health check fails | API returns 503 for writes, workers pause | Clear error, no partial state |
| Redis down | Connection error | Cache bypassed, rate limiter fails open for reads and closed for uploads | Slightly slower dashboard |
| Duplicate HTTP submit | Idempotency-Key | Stored response returned | None |
| Poison message | Retry count exceeded | Dead-letter exchange | Ops alert, manual replay |

## 11. Observability

- **Logs:** structlog JSON. Fields: `request_id`, `org_id`, `user_id`, `version_id`, `workflow_run_id`, `step`, `duration_ms`, `status`. A redaction processor removes any field named `text`, `excerpt`, `prompt`, or `content`.
- **Traces:** OTel spans for HTTP, SQL, Celery publish and execute, and RabbitMQ. LangSmith traces for every LangGraph run and LLM call, tagged with `org_id` hash and `version_id`. Tags never include document text.
- **Metrics:** queue depth per queue, task duration and failures, outbox pending count, dead-letter count, LLM latency and tokens per model, status transitions per minute.
- **Dashboards and alerts:** Flower for worker state. Alert on dead-letter growth, outbox age over five minutes, and processing failures over a threshold.

## 12. Deployment view

Local (`docker compose up`):

| Service | Image base | Depends on | Health |
|---|---|---|---|
| `postgres` | pgvector image, pinned | none | `pg_isready` |
| `rabbitmq` | management image, pinned | none | `rabbitmq-diagnostics ping` |
| `redis` | pinned | none | `redis-cli ping` |
| `otel-collector` | contrib image, pinned | none | HTTP health extension |
| `migrate` | app image | postgres | exits 0 |
| `api` | app image | migrate, postgres, rabbitmq, redis | `/health/ready` |
| `worker` | app image | migrate, rabbitmq, postgres | Celery ping |
| `beat` | app image | postgres, rabbitmq | heartbeat row in DB |
| `flower` | app image | rabbitmq | HTTP |
| `web` | Node build, static serve | api | HTTP |

Production suggestion (AGENTS.md Q8): one Linux VM running Compose behind a TLS reverse proxy for the MVP. Secrets from environment or a secret manager. Move to a managed container platform when load or availability needs grow. Managed Postgres with pgvector, managed RabbitMQ and Redis, S3-compatible storage.

## 13. Scaling path

| Bottleneck | First response | Later response |
|---|---|---|
| LLM rate limits and cost | Per-org concurrency caps, result cache | Model routing: smaller model for classification |
| Worker throughput | Add worker replicas per queue | Separate worker pools per task type |
| Postgres writes from checkpoints | Checkpoint pruning after `ready_for_review` | Partition checkpoints and audit by month |
| Vector search | HNSW index | Dedicated vector store behind the RAG adapter |
| Upload bandwidth | Streaming to storage | Direct-to-object-storage uploads with signed URLs |
| Single beat instance | Postgres advisory lock | Move scheduled jobs to a dedicated scheduler |

## 14. Open design points

Approved. Each recommendation below is the decision for M0 and M1.

1. **PDF parser:** pdfplumber (better layout, slower) or pypdf (faster, simpler). Recommendation: pypdf for text and page count, pdfplumber only when a table is needed.
2. **Duplicate upload behavior:** return `409` with the existing version id, or `201` with a warning flag. Recommendation: `409` with a `confirm_duplicate=true` retry option.
3. **Embedding model:** recommendation is `text-embedding-3-small` at 1536 dimensions. It is cheap and fits the pgvector HNSW limit of 2000 dimensions. `text-embedding-3-large` needs dimension reduction to stay under that limit. Verify the current model list at scaffold time. Changing the model later requires re-embedding.
4. **Access token storage in SPA:** memory plus refresh cookie (HttpOnly, SameSite=Strict) versus local storage. Recommendation: memory plus HttpOnly cookie for the refresh token.

## 15. Next steps

1. Done: section 14 points approved.
2. Write ADRs for any choice that departs from these recommendations (`docs/adr/`).
3. M0 scaffold: in progress, per AGENTS.md section 16.
