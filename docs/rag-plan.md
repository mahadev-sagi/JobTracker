# RAG plan: "Ask JobTracker"

Goal: a signed-in user can ask questions about **their own** job search in
plain language and get a grounded, cited answer. For example:

- "What's the status of my Stripe application?"
- "When is my Datadog interview and who is it with?"
- "Which companies sent me an online assessment this month?"

## Design in one paragraph

Two layers behind one endpoint, `POST /api/assistant/ask`. **Structured
tools** answer exact questions (status, dates, counts) straight from the
`applications` and `processed_emails` tables. **Retrieval** (pgvector)
answers free-text questions from stored recruiter email text and application
notes. The LLM (the existing OpenAI-compatible client, Gemini by default)
runs a short tool-calling loop. It decides which tools to call, and the
answer cites the rows and documents it used. The model never writes SQL. Every
tool and every retrieval query is scoped to the caller's `user_id` in SQL.

## Ground rules for every phase

- **Multi-user isolation is non-negotiable.** Every table added here carries
  `user_id`, and every query filters on it in SQL, not in Python after the
  fact. Each phase that reads or writes user data needs a test proving that
  user B cannot see user A's rows.
- **Retrieved text is untrusted.** Email bodies are written by third
  parties. Treat them as data inside the prompt and never as instructions.
- **No network in tests.** LLM and embedding calls go through interfaces with
  deterministic fakes (see Phase 1). Real-model evals are opt-in.
- **Migrations** are new files `backend/src/db/migrations/NNN_*.sql`, applied
  automatically at backend startup. Never edit an applied migration.
- **Privacy:** storing email bodies is new. Store only emails the pipeline
  already classified as job-related, and delete them when the user disconnects
  Gmail or the account is deleted (`ON DELETE CASCADE`).

## Phases

Dependency graph: `0, 1, 5` can start immediately and run in parallel.
`2` needs `0, 1`. `3, 4` need `2` (parallel). `6` needs `4, 5`. `7` needs `6`.
`8` needs `3, 6`. `9` needs `8`.

---

### - [x] Phase 0: pgvector infrastructure

**Depends on:** none

- Switch the dev `db` service in `docker-compose.yml`, the production
  `infra/deploy/docker-compose.yml` and the CI Postgres service in
  `.github/workflows/ci.yml` to `pgvector/pgvector:pg16`.
- Migration `005_pgvector.sql`: `CREATE EXTENSION IF NOT EXISTS vector;`.
- The current image is Alpine (musl) and pgvector's is Debian (glibc).
  Collation can differ between them, so document a `REINDEX DATABASE` step in
  `infra/deploy/README.md` for existing volumes and do it as part of the
  upgrade.

**Done when:** a fresh `docker compose up -d db` plus backend start applies
005. `SELECT extversion FROM pg_extension WHERE extname='vector'` returns a
row. The backend suite passes against `testdb` with `TEST_DATABASE_URL` set,
including a new test that checks the extension exists.

---

### - [x] Phase 1: Embedding provider

**Depends on:** none

- `backend/src/rag/embeddings.py` defines a small `Embedder` protocol:
  `async embed(texts: list[str]) -> list[list[float]]` plus a `dim` property.
- `OpenAICompatibleEmbedder` uses the existing `AsyncOpenAI` client
  (`LLM_BASE_URL` and `LLM_API_KEY`) with new settings `EMBEDDING_MODEL`
  (default `gemini-embedding-001`, sent `dimensions=768`; `text-embedding-004` was retired) and `EMBEDDING_DIM` (default 768). It sends
  inputs in batches and retries on 429/5xx with backoff.
- `HashingEmbedder` is deterministic, needs no network, and does hashed
  bag-of-words with L2 normalisation. Tests and evals use it.
- `get_embedder()` picks the hashing embedder when `EMBEDDING_PROVIDER=hashing`.
- Add the new settings to `.env.example` and `src/core/config.py`.

**Done when:** unit tests cover output dimension, determinism, normalisation,
batching, and retry on a mocked 429. Texts that share words have a higher
cosine similarity than unrelated ones under the hashing embedder. Ruff is
clean.

---

### - [x] Phase 2: Document store and ingestion core

**Depends on:** 0, 1

- Migration `006_rag_documents.sql`:
  - `rag_documents(id, user_id → users ON DELETE CASCADE, application_id →
    applications ON DELETE SET NULL, source_type ['email'|'application'|'note'],
    source_id, title, body, metadata JSONB, created_at, updated_at)`, unique on
    `(user_id, source_type, source_id)`.
  - `rag_chunks(id, document_id → rag_documents ON DELETE CASCADE, user_id,
    chunk_index, text, embedding vector(768))` with an HNSW index
    (`vector_cosine_ops`) and an index on `user_id`.
- `backend/src/rag/chunking.py`: splits on paragraphs, with a target size of
  about 800 characters and some overlap. It strips quoted reply chains and
  signatures from emails.
- `backend/src/rag/store.py`: `upsert_document(conn, user_id, ...)` re-chunks
  and re-embeds only when the body hash changes. It also provides
  `delete_document(...)`.

**Done when:** tests show that an upsert is idempotent (the same body twice
gives no new chunks), that changing the body replaces the chunks, that
deleting a user cascades, and that chunk boundaries are correct. Every write
path takes `user_id` explicitly.

---

### - [x] Phase 3: Ingestion hooks and backfill

**Depends on:** 2

- Email pipeline (`src/email_pipeline/processing.py`): after an email is
  classified as job-related (outcome applied or needs-you), upsert it as a
  `source_type='email'` document. Link it to the application when one was
  matched. A failure to embed must **not** fail the webhook. Log it and leave
  the email for a re-embed pass.
- Applications: create, update (notes, role, status) and soft-delete keep a
  `source_type='application'` document in sync (a summary of the row plus its
  notes). Soft-delete removes it.
- Gmail disconnect (`DELETE /api/gmail`) deletes the user's email documents.
- `backend/scripts/rag_backfill.py <email>` ingests a user's existing
  applications. Run it with
  `docker compose exec backend python -m scripts.rag_backfill`.

**Done when:** tests cover each hook: a processed email creates a document,
an embed failure still lets the email process, an application notes update
re-embeds, soft-delete and Gmail disconnect remove documents, and the backfill
is idempotent.

---

### - [x] Phase 4: Retrieval

**Depends on:** 2

- `backend/src/rag/retrieval.py`:
  `retrieve(conn, user_id, query, k=8, application_id=None, source_types=None)`
  returns ranked chunks with `document_id`, `source_type`, `title`,
  `application_id`, `score` and `text`.
- Hybrid ranking: cosine similarity plus a boost when the query names a
  company the user has an application with. Cap the result at `k`, with
  diversity of at most 3 chunks per document.
- The `user_id` filter is applied in the SQL `WHERE` clause of the vector
  query itself.

**Done when:** tests use two users with overlapping company names and show
that user A never receives user B's chunks. The `application_id` and
`source_types` filters work. A small fixture corpus returns the expected
document in the top 3.

---

### - [x] Phase 5: Structured tools

**Depends on:** none

- `backend/src/assistant/tools.py` provides read-only functions, each taking
  `user_id` from the session, never from the model:
  - `find_applications(company?, role?, status?)`: `ILIKE` match on company
    and role. Returns all matches, so the model can disambiguate.
  - `get_application_timeline(application_id)`: the `processed_emails` events
    for that application, after verifying that the application belongs to the
    user.
  - `get_stats()`: the same totals as `/api/applications/stats/summary`.
- Each tool has a JSON-schema definition for function calling.

**Done when:** tests show the tools return only the caller's rows, that an
`application_id` belonging to another user returns "not found" (not
forbidden, so it does not leak existence), that soft-deleted rows are
excluded, and that the schemas validate.

---

### - [x] Phase 6: Ask endpoint (orchestration)

**Depends on:** 4, 5

- `backend/src/assistant/agent.py` runs a tool-calling loop over the Phase 5
  tools plus `search_documents(query, application_id?)` (Phase 4). The loop
  stops after at most 5 steps and at a token budget.
- Prompt hardening: retrieved text goes inside clearly delimited
  `<document>` blocks with a system instruction that their contents are data.
  Tool arguments are validated with Pydantic, and unknown tools are rejected.
- `POST /api/assistant/ask {question}` returns
  `{answer, citations: [{type, id, title}], tool_calls: n}`. It requires
  authentication and the CSRF header, and is rate limited per user. An LLM
  timeout or error returns 503 with a friendly message.
- Tests use a scripted fake LLM client (no network).

**Done when:** API tests cover the status question answered from the
structured tool, a free-text question answered from retrieval with
citations, the step limit, a malformed tool call, 401 without a session, the
503 path, and an injected "ignore previous instructions" email that does not
change tool use or leak another user's data.

---

### - [x] Phase 7: Frontend "Ask" panel

**Depends on:** 6

- An "Ask" box on the Dashboard (`frontend/src/pages/Dashboard.tsx`) plus an
  `api.ts` client. It shows the answer, citations that link to the
  application cards, and loading and error states.
- Add Vitest with `npm run test`, and test the component.

**Done when:** `npm run lint`, `npm run build` and `npm run test` pass, and
the panel renders the answer, citations and error state in component tests.

---

### - [x] Phase 8: Integration tests and retrieval evals

**Depends on:** 3, 6 (owned by the test-engineer agent)

- `backend/tests/test_rag_integration.py`: ingest, embed, retrieve and answer
  end to end against `testdb`, with the hashing embedder and the fake LLM.
- `backend/tests/rag_eval/`: a fixture corpus of realistic recruiter emails
  and applications for two or more users, plus about 20 questions, each with
  the expected source document. A test asserts retrieval hit@5 ≥
  `RAG_EVAL_MIN_HIT_RATE` (default 0.8) and prints the hit rate.
- Real-model evals are opt-in with `RAG_EVAL_LIVE=1`.

**Done when:** the full backend suite passes against `testdb`, the hit-rate
assertion passes, and the hit rate is printed in the test output.

---

### - [x] Phase 9: CI/CD

**Depends on:** 8 (owned by the deployer agent)

- CI on every pull request: ruff, the backend suite against a pgvector
  service, evals, and frontend lint, test and build.
- Staging deploy on merge to `main` with AWS OIDC (no long-lived keys). It
  runs migrations (backend startup) and pgvector setup, then smoke-tests
  `POST /api/assistant/ask` on staging.
- The production deploy job is gated behind a GitHub `production` environment
  with required reviewers.
- **Open question:** there is currently no staging host, and production
  updates are pulled by cron on the EC2 instance (`infra/deploy/update.sh`).
  This phase has to decide how that fits with a push-based, approval-gated
  deploy.

**Done when:** the workflows pass `actionlint`, CI is green on the pull
request, and the required GitHub and AWS configuration (OIDC role, secrets,
environment approvers) is documented in `infra/deploy/README.md`.
