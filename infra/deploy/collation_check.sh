#!/usr/bin/env bash
# Reindex the app database when its collation version no longer matches the
# libc of the running db image. Called by update.sh after `docker compose up -d
# db` and before the backend starts. Idempotent: does nothing when the stored
# version already matches (every run after the first, and on fresh installs).
#
# Why: the db image moved from postgres:16-alpine (musl) to
# pgvector/pgvector:pg16 (glibc). Same data format, but text btree indexes
# (users.email unique, sessions, processed_emails PK, ...) built under musl
# ordering are unreliable under glibc. musl-built databases have a NULL
# datcollversion, which IS DISTINCT FROM catches.
#
# On a mismatch: stop the backend (nothing writes during the reindex), take a
# backup with backup.sh, REINDEX DATABASE, then REFRESH COLLATION VERSION.
# Any failure exits non-zero and the backend stays stopped, so it never serves
# from suspect indexes. Fix the cause and re-run update.sh (or this script).
#
# Credentials come from the sourced .env (POSTGRES_USER, POSTGRES_DB) and are
# never printed.
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DEPLOY_DIR"
# shellcheck disable=SC1091
set -a; source .env; set +a

log() { echo "collation_check: $*"; }

# psql in the db container, always connected to the app database (pg_database
# is a shared catalog, and ALTER DATABASE can name any database from any
# connection). The target database name is passed as psql variable "db"; SQL
# arrives on stdin so :"db" / :'db' are quoted safely.
# Usage: psql_db TARGET_DB <<< 'SQL'
psql_db() {
    local target="$1"; shift
    docker compose exec -T db psql -X -q -tA -v ON_ERROR_STOP=1 \
        -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v "db=$target" "$@"
}

# Wait for the database to accept connections (up to 120 s).
ready=0
for _ in $(seq 1 60); do
    if docker compose exec -T db pg_isready -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"; then
        ready=1
        break
    fi
    sleep 2
done
if [ "$ready" -ne 1 ]; then
    log "database not ready after 120 s; aborting" >&2
    exit 1
fi

# True when the stored collation version differs from the running libc's.
mismatch_sql='SELECT datcollversion IS DISTINCT FROM pg_database_collation_actual_version(oid)
              FROM pg_database WHERE datname = :'"'"'db'"'"';'

# Why the catalog UPDATE: musl (postgres:16-alpine) reports no collation
# version, so databases created there have datcollversion NULL. Postgres
# refuses ALTER DATABASE ... REFRESH COLLATION VERSION when going NULL -> value
# ("invalid collation version change"), so the check would stay "t" forever.
# Seeding the column directly (superuser only; POSTGRES_USER is the image's
# superuser) first makes the REFRESH a valid no-change. Idempotent: the WHERE
# only matches NULL rows.
fix_version() {
    psql_db "$1" <<< "UPDATE pg_database SET datcollversion = pg_database_collation_actual_version(oid)
                      WHERE datname = :'db' AND datcollversion IS NULL;
                      ALTER DATABASE :\"db\" REFRESH COLLATION VERSION;"
}

mismatch="$(psql_db "$POSTGRES_DB" <<< "$mismatch_sql")"

if [ "$mismatch" = "t" ]; then
    log "collation version mismatch on the app database; reindexing"

    # Nothing may write during the reindex. Stays stopped if anything below
    # fails; the following `up -d` in update.sh is only reached on success.
    docker compose stop backend

    log "taking a backup first"
    "$DEPLOY_DIR/backup.sh"

    log "REINDEX DATABASE (can take a while on large data, quick on small)"
    psql_db "$POSTGRES_DB" <<< 'REINDEX DATABASE :"db";'
    fix_version "$POSTGRES_DB"

    # Verify; fail loudly rather than start the backend on a bad state.
    if [ "$(psql_db "$POSTGRES_DB" <<< "$mismatch_sql")" != "f" ]; then
        log "collation version still mismatched after refresh; aborting" >&2
        exit 1
    fi
    log "reindex complete and collation version refreshed"
elif [ "$mismatch" != "f" ]; then
    log "unexpected result from collation check: '$mismatch'; aborting" >&2
    exit 1
fi

# template1 and postgres hold no application indexes (template1 only has
# catalog indexes on C-collated name columns), so no REINDEX is needed: just
# record the version, same as above, so they report no mismatch. template0 is
# not connectable and holds nothing; left alone.
for sys_db in template1 postgres; do
    if [ "$(psql_db "$sys_db" <<< "$mismatch_sql")" = "t" ]; then
        log "recording collation version of $sys_db"
        fix_version "$sys_db"
        if [ "$(psql_db "$sys_db" <<< "$mismatch_sql")" != "f" ]; then
            log "$sys_db still mismatched after refresh; aborting" >&2
            exit 1
        fi
    fi
done
