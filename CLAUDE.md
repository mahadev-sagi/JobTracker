# JobTracker: notes for Claude

FastAPI + asyncpg backend (`backend/`), React + Vite frontend (`frontend/`),
PostgreSQL. Overview and API table: `README.md`. Deployment:
`infra/deploy/README.md`.

## Rules

- **The RAG plan lives in `docs/rag-plan.md`.** Work one phase at a time.
  When a phase's "Done when…" criteria pass, tick its checkbox
  (`- [ ]` → `- [x]`) in the same commit.
- **Never deploy to production manually.** Deploys happen only through GitHub
  Actions. Do not SSH to servers, run `infra/deploy/*.sh`, push images or call
  AWS to change infrastructure.
- **Never read or print `.env` files or secrets.** That covers `.env`,
  `.env.*`, `infra/deploy/.env` and `backend/secrets/`. New settings go into
  `backend/src/core/config.py` with a safe default. Tell the user which
  variable to add to `.env.example` and `.env`.
- Every query on user data filters on `user_id` in SQL (multi-user app).
- Commits: no Claude attribution or co-author trailers.

## Commands (run from the repo root, Git Bash)

All commands were verified on Windows on 2026-12-14, except the docker
commands. Docker Desktop was not running then.

### Backend setup (once per machine)

```bash
python3.11 -m venv backend/.venv
backend/.venv/Scripts/python.exe -m pip install -r backend/requirements.txt ruff
```

**In a git worktree** (subagents), `backend/.venv` does not exist. Reuse the
main checkout's venv instead of creating one:

```bash
PY="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")/backend/.venv/Scripts/python.exe"
```

If a phase adds a dependency to `backend/requirements.txt`, install it into
that venv with `"$PY" -m pip install -r backend/requirements.txt`.

### Backend tests and lint

```bash
cd backend && .venv/Scripts/python.exe -m pytest tests -q      # in a worktree: "$PY" -m pytest tests -q
cd backend && .venv/Scripts/python.exe -m ruff check src tests scripts
```

Without `TEST_DATABASE_URL`, the DB-backed tests (API, email processing, and
every RAG test that touches Postgres) are **skipped**. Run them against the
disposable pgvector test database:

```bash
docker compose --profile test up -d testdb
export TEST_DATABASE_URL=postgresql://jobtracker:jobtracker_test@127.0.0.1:5434/jobtracker_test
cd backend && .venv/Scripts/python.exe -m pytest tests -q
```

`testdb` is a throwaway (tmpfs) and the test suite wipes its schema on every
run. Use `127.0.0.1`, not `localhost`: on Windows the IPv6 attempt adds about
2 s per connection.

**Parallel agents:** the suite wipes the schema of whatever database it
points at, so two agents must never share one. Each agent creates its own
database on `testdb`, named after its phase or role, and points
`TEST_DATABASE_URL` at it:

```bash
docker compose exec -T testdb createdb -U jobtracker jobtracker_test_p3   # once; ignore "already exists"
export TEST_DATABASE_URL=postgresql://jobtracker:jobtracker_test@127.0.0.1:5434/jobtracker_test_p3
```

**In a worktree**, `docker compose` derives a different project name and fails
on the existing `jobtracker-testdb` container name. Use the container directly
instead: `docker start jobtracker-testdb` and
`docker exec jobtracker-testdb createdb -U jobtracker jobtracker_test_p3`.

### Frontend

```bash
cd frontend && npm.cmd ci              # when node_modules is missing or stale
cd frontend && npm.cmd run lint
cd frontend && npm.cmd run build       # tsc type-check + vite build
cd frontend && npm.cmd run test        # only after Phase 7 adds Vitest
```

There are no frontend tests yet. Lint and build are the checks for now.

### Local stack

```bash
docker compose up -d --build           # db + backend (:8000) + frontend (:5173)
docker compose ps
docker compose logs -f backend
docker compose down                    # never `down -v`: it deletes the pgdata volume
```

The dev `db` service is still `postgres:16-alpine`. Phase 0 switches it to
`pgvector/pgvector:pg16`. Until then pgvector exists only in `testdb`.

### Database migrations

Migrations are SQL files in `backend/src/db/migrations/NNN_name.sql`, applied
in filename order by `src/db/migrate.py` at backend startup and recorded in
`schema_migrations`. There is no separate migrate command:

```bash
docker compose restart backend         # applies pending migrations
docker compose logs backend | grep -i "Applied migrations"
```

The test suite applies all migrations to `testdb` itself. Never edit a
migration that has already been applied. Add a new file instead.
