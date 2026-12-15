# Deploying JobTracker to one server

The production stack is three containers on one small Linux server:

| Container | Image | Role |
|---|---|---|
| `web` | `ghcr.io/<owner>/jobtracker-web` | Caddy: HTTPS, the compiled frontend, proxies `/api` |
| `backend` | `ghcr.io/<owner>/jobtracker-backend` | FastAPI, migrations at startup, scheduler |
| `db` | `pgvector/pgvector:pg16` | Data (with the pgvector extension); not reachable from outside the server |

Measured on a test run: about 145 MB of memory in total, so a 1 GB instance
has ample room. Only ports 80 and 443 are public.

How updates flow: a push to `main` → CI → `.github/workflows/deploy.yml`
builds both images and pushes them to GitHub Container Registry → the
server's `update.sh` (cron, every 5 minutes) pulls the repository and images
and restarts only what changed. The server needs no GitHub credentials and
GitHub needs no access to the server.

## 1. Launch the server (AWS EC2)

1. **Stay on the free plan.** When creating the account, choose the
   **Free plan**, not the paid plan. Since mid-2025, new AWS accounts get
   sign-up credits (about $100–200, valid for 6 months) and a free-plan
   account is never charged beyond them. Usage just draws down the credits.
   When the credits or the 6 months run out, AWS asks you to upgrade; until
   you do, nothing is billed (and the account is eventually closed). Check
   the current terms on the sign-up page; they change.
   Accounts created before July 2025 have the older 12-month free tier
   instead, which covers one `t2.micro`/`t3.micro` and 30 GB of disk.
2. **Billing safety anyway:** Billing and Cost Management → Budgets → create
   a *zero spend* budget with an email alert. Billing → Credits shows what is
   left.
3. EC2 → **Launch instance**:
   - **Name:** `jobtracker`
   - **Image:** Ubuntu Server 24.04 LTS, 64-bit (x86)
   - **Instance type:** `t3.micro`, or whichever type the console marks
     *Free tier eligible* (x86 only; the images are not built for ARM)
   - **Key pair:** create one and save the `.pem` file somewhere safe
   - **Network:** allow SSH **from My IP only**, allow HTTPS and HTTP from the
     internet (HTTP is needed for certificate issuance and the redirect)
   - **Storage:** 20 GiB gp3 (stay at or under 30 GiB)
4. Note the instance's **public IPv4 address**.

What it uses: instance about $7.50, public IPv4 $3.60 and 20 GiB disk
$1.60, so about $13 a month of credits, or roughly $80 over the 6 months.

## 2. Set up the server

From PowerShell on your PC (OpenSSH is built into Windows):

```powershell
ssh -i path\to\key.pem ubuntu@PUBLIC_IP
```

Then on the server:

```bash
sudo git clone https://github.com/mahadev-sagi/JobTracker.git /opt/jobtracker
sudo bash /opt/jobtracker/infra/deploy/bootstrap.sh
```

This installs Docker, adds 2 GB of swap, turns on automatic security updates,
creates `/opt/jobtracker/infra/deploy/.env` with a generated database
password and encryption key, and installs the cron jobs.

## 3. Configure

```bash
sudo nano /opt/jobtracker/infra/deploy/.env
```

Fill in at least:

- `DOMAIN`: `yourname.duckdns.org`
- `ACME_EMAIL`: your email, for certificate problems
- `DUCKDNS_SUBDOMAIN` (just `yourname`) and `DUCKDNS_TOKEN` (shown at the
  top of duckdns.org once you sign in)
- `ADMIN_EMAILS`: your Google address
- `LLM_API_KEY`: needed for email classification only

Then point the name at the server and start:

```bash
sudo /opt/jobtracker/infra/deploy/duckdns.sh
cd /opt/jobtracker/infra/deploy && sudo docker compose up -d
sudo docker compose logs -f     # Ctrl+C to stop following
```

Within a minute Caddy obtains a certificate and `https://DOMAIN` loads. On a
new database the backend applies the schema and runs the first scrape
(a minute or two).

Until the Google settings are filled in (README, "Google setup"), the sign-in
page says sign-in is not configured. That is expected.

## Images

Images are rebuilt whenever `main` passes CI and are public, inheriting the
repository's visibility, so the server pulls them without credentials. If a
pull ever fails with "unauthorized", check GitHub → your profile →
**Packages** → each package → Package settings → visibility. The images hold
no secrets; those live only in the server's `.env`.

## Day to day

| Task | Command (in `/opt/jobtracker/infra/deploy`) |
|---|---|
| Status | `sudo docker compose ps` |
| Logs | `sudo docker compose logs -f backend` |
| Update now | `sudo ./update.sh` |
| Back up now | `sudo ./backup.sh` |
| Restart | `sudo docker compose restart` |
| Apply `.env` changes | `sudo docker compose up -d` |

Script logs: `/var/log/jobtracker-{update,backup,duckdns}.log`.

**Backups** run nightly at 03:30 UTC to `/var/backups/jobtracker` and keep
the last 14. They live on the same disk as the database, so also keep a copy
elsewhere: set `BACKUP_S3_URI`, or now and then run
`scp -i key.pem ubuntu@PUBLIC_IP:/var/backups/jobtracker/* .` from your PC.
**Also save a copy of `TOKEN_ENCRYPTION_KEY`** from `.env`. Without it, a
restored database's Gmail connections cannot be read and every user must
reconnect.

**Restore** a backup into a fresh stack:

```bash
sudo docker compose exec -T db pg_restore -U jobtracker -d jobtracker --clean --if-exists --no-owner < /var/backups/jobtracker/FILE.dump
sudo docker compose restart backend
```

**Upgrading an existing volume to the pgvector image.** The database image
changed from `postgres:16-alpine` (musl) to `pgvector/pgvector:pg16` (Debian,
glibc). Same Postgres major version, so the data directory is compatible, but
the two libcs can sort text differently, which silently invalidates text
indexes.

**This is now automatic.** `update.sh` starts `db` first and runs
`collation_check.sh` before the backend is (re)started. It compares the
database's stored collation version with the running libc's. On a mismatch
(musl-built databases have a NULL version) it stops the backend, takes a
`backup.sh` backup, runs `REINDEX DATABASE` and `ALTER DATABASE ... REFRESH
COLLATION VERSION`, then lets the normal `up -d` continue. It does nothing
once the versions match, so later runs and fresh installs are unaffected. If
the backup or reindex fails the script exits non-zero and the backend stays
stopped; fix the cause and re-run `./update.sh`. Expect the backend to be down
for the backup plus reindex, seconds to a minute or so on a small database,
during the first deploy that includes the new image. `template1`/`postgres`
only get a version refresh (no application indexes).

Manual fallback (same steps, run on the server):

```bash
sudo ./backup.sh                                   # take a backup first
sudo docker compose pull db && sudo docker compose up -d db
sudo docker compose exec db psql -U jobtracker -d jobtracker -c 'REINDEX DATABASE jobtracker;'
# musl reports no collation version (NULL); Postgres refuses to REFRESH from
# NULL, so seed the catalog value first (superuser), then refresh:
sudo docker compose exec db psql -U jobtracker -d jobtracker -c "UPDATE pg_database SET datcollversion = pg_database_collation_actual_version(oid) WHERE datname = 'jobtracker' AND datcollversion IS NULL;"
sudo docker compose exec db psql -U jobtracker -d jobtracker -c 'ALTER DATABASE jobtracker REFRESH COLLATION VERSION;'
sudo docker compose restart backend                # applies migration 005
```

Fresh installs need none of this.

**Roll back** a bad release: set `IMAGE_TAG` in `.env` to an earlier
commit's full SHA (every image is also tagged by commit), then
`sudo docker compose up -d`. Set it back to `latest` to resume updates.

## CI/CD (GitHub Actions, AWS OIDC, SSM)

Workflows in `.github/workflows/`:

| Workflow | Trigger | What it does |
|---|---|---|
| `ci.yml` | pull requests to `main`, pushes to `main`/`dev` | ruff; backend tests against a `pgvector/pgvector:pg16` service; the RAG eval (hit rate in the job summary); frontend `npm ci`, lint, test, build. Superseded PR runs are cancelled. |
| `deploy.yml` | after green CI on `main` (or manual run on `main`) | builds and pushes images tagged with the commit SHA, then `deploy-staging` -> `smoke-staging` -> `deploy-production`. |

**Deploy mechanism: SSM `send-command`.** GitHub assumes an IAM role via OIDC
(no access keys) and asks AWS Systems Manager to run
`flock /run/jobtracker-update.lock ./update.sh <full-sha>` on the instance.
This needs no inbound SSH and no open ports. `update.sh <sha>` pins
`IMAGE_TAG=<sha>` in the server's `.env`, pulls that exact image pair, and
recreates changed containers. The backend applies migrations at startup,
including 005 (`CREATE EXTENSION IF NOT EXISTS vector`), which needs the
`pgvector/pgvector:pg16` db image from `docker-compose.yml`. After the deploy
the staging job waits for `/health`, confirms the extension with `\dx vector`,
and `smoke-staging` calls `POST /api/assistant/ask` and requires HTTP 200
with an `answer` field. Production runs only after both pass, and only after
a required reviewer approves the `production` environment.

Until `AWS_STAGING_ROLE_ARN` exists as a repository variable, the deploy jobs
are skipped with a notice and the run stays green (images are still built).

### Cron on the server (important)

The cron job that runs `update.sh` every 5 minutes pulls whatever is newest,
which bypasses the approval gate. Before adopting this workflow, on **every
host that the workflow deploys to** (production especially):

1. Remove the update line from `/etc/cron.d/jobtracker` (the one running
   `update.sh`; keep the duckdns and backup lines). Do the same in
   `bootstrap.sh` for new servers if you want that permanently (not changed
   here).
2. Until the first workflow deploy, `IMAGE_TAG` in `.env` may be `latest`.
   After one, it holds the deployed SHA, so even a leftover cron run only
   re-applies that SHA (plus repo config such as the Caddyfile) and never moves
   to newer images. Removing the line is still the right fix.

Roll back by re-running the workflow on an older commit, or manually set
`IMAGE_TAG` as described under "Roll back" above.

### One-time setup checklist

1. **Staging instance.** Launch a second EC2 instance (same recipe as
   section 1, Ubuntu 24.04, `t3.micro` or larger; 1 GB is enough) and run
   section 2 and 3 on it with its own `.env` and domain (for example a second
   DuckDNS name; set `LLM_API_KEY` or the smoke test returns 503). Tag
   both instances so you can tell them apart.
2. **SSM on both instances.** Attach an instance profile with the managed
   policy `AmazonSSMManagedInstanceCore`. The SSM agent is preinstalled on
   Ubuntu AMIs from AWS. The instance must reach the SSM endpoints (outbound
   HTTPS is enough). Confirm it shows under Systems Manager -> Fleet Manager.
3. **OIDC provider** (once per AWS account): IAM -> Identity providers -> add
   OpenID Connect, provider URL `https://token.actions.githubusercontent.com`,
   audience `sts.amazonaws.com`.
4. **Two IAM roles**, `jobtracker-gha-staging` and `jobtracker-gha-production`.
   Trust policy for staging (production is identical with
   `environment:production`, and its own role):

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": {"Federated": "arn:aws:iam::ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com"},
       "Action": "sts:AssumeRoleWithWebIdentity",
       "Condition": {
         "StringEquals": {
           "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
           "token.actions.githubusercontent.com:sub": "repo:mahadev-sagi/JobTracker:environment:staging"
         }
       }
     }]
   }
   ```

   The `sub` must name this repository and exactly one environment, so a
   workflow on another repo, branch or environment cannot assume the role.
   Permissions policy (least privilege), per role, with that role's instance:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": "ssm:SendCommand",
        "Resource": [
          "arn:aws:ssm:REGION::document/AWS-RunShellScript",
          "arn:aws:ec2:REGION:ACCOUNT_ID:instance/INSTANCE_ID"]},
       {"Effect": "Allow",
        "Action": ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations"],
        "Resource": "*"}
     ]
   }
   ```
5. **Repository variables** (Settings -> Secrets and variables -> Actions ->
   Variables):
   - `AWS_STAGING_ROLE_ARN`, `AWS_PROD_ROLE_ARN`: must be **repository-level**
     (job conditions cannot read environment variables).
   - `AWS_REGION`, `STAGING_INSTANCE_ID`, `STAGING_URL` (for example
     `https://staging.example.duckdns.org`), `PROD_INSTANCE_ID`, `PROD_URL`.
     These may be repository-level or set on the matching environment.
6. **Environments** (Settings -> Environments):
   - `staging`: optionally restrict deployment branches to `main`. Secret
     `STAGING_SMOKE_SESSION_COOKIE`.
   - `production`: **Required reviewers** (add yourself and anyone else who
     may approve; tick "Prevent self-review" if there is a second person),
     deployment branches limited to `main`. Optional secret
     `PROD_SMOKE_SESSION_COOKIE` (production then also runs the assistant
     smoke test; without it only `/health` is checked).
   Required reviewers are not enforced on private repos of free plans;
   check that the approval prompt really appears on the first run.
7. **Smoke-test session** (once per environment, on that server). Sessions are
   stored as a SHA-256 hash, so create a user and a session row, then store
   the raw token as the secret. Use a throwaway user (the question reads
   only that user's data):

   ```bash
   cd /opt/jobtracker/infra/deploy
   TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
   HASH=$(printf %s "$TOKEN" | sha256sum | cut -d' ' -f1)
   sudo docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<SQL
   INSERT INTO users (google_sub, email, name)
     VALUES ('smoke-test', 'smoke-test@invalid.example', 'Smoke test')
     ON CONFLICT (google_sub) DO NOTHING;
   INSERT INTO sessions (token_hash, user_id, expires_at)
     SELECT '$HASH', id, NOW() + INTERVAL '365 days'
     FROM users WHERE google_sub = 'smoke-test';
   SQL
   echo "$TOKEN"   # paste into the environment secret, then clear your terminal
   ```

   The cookie name is `jt_session`; the smoke script sends it together with
   `X-Requested-With: XMLHttpRequest`. The backend deletes expired sessions
   opportunistically, so renew the row and secret before the year is up. If
   the `users` table requires other columns, check
   `backend/src/db/migrations/`.
8. **Server changes:** remove the cron update line (above). The repo change
   to `update.sh` (optional SHA argument) reaches each server on its next
   `git pull` or cron run; to bootstrap the very first workflow deploy,
   run `sudo git -C /opt/jobtracker pull --ff-only` once on each server.
9. **First run:** merge to `main`, watch `Build images`. Staging deploys and
   smokes automatically, then production waits for approval.
