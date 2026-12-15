#!/usr/bin/env bash
# Bring the server up to date with the repository and the newest images.
# Run by cron every 5 minutes (see bootstrap.sh); safe to run by hand.
#
# Pull-based on purpose: the server needs no inbound SSH from GitHub and holds
# no deploy credentials. A push to main builds images; within minutes this
# picks them up. `docker compose up -d` only recreates containers whose image
# or configuration actually changed, so an idle run does nothing.
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$DEPLOY_DIR/../.." && pwd)"
cd "$DEPLOY_DIR"

# shellcheck disable=SC1091
set -a; source .env; set +a
BRANCH="${DEPLOY_BRANCH:-main}"

# Optional argument: the image tag (a full commit SHA) to deploy. The GitHub
# Actions deploy jobs pass it via SSM so each environment runs exactly the
# images CI built. It is written to .env so that it sticks: later runs without
# an argument (cron, `docker compose up -d`) keep that tag instead of moving
# to `latest`. Run with no argument and IMAGE_TAG=latest for the old behaviour.
if [ $# -gt 0 ]; then
    if ! [[ "$1" =~ ^[0-9a-f]{40}$ ]]; then
        echo "update.sh: image tag must be a full 40-character commit SHA" >&2
        exit 2
    fi
    if grep -q '^IMAGE_TAG=' .env; then
        sed -i "s|^IMAGE_TAG=.*|IMAGE_TAG=$1|" .env
    else
        printf '\nIMAGE_TAG=%s\n' "$1" >> .env
    fi
    export IMAGE_TAG="$1"
fi

caddy_before="$(sha256sum Caddyfile)"
git -C "$REPO_DIR" fetch -q origin "$BRANCH"
git -C "$REPO_DIR" checkout -q "$BRANCH"
git -C "$REPO_DIR" merge -q --ff-only "origin/$BRANCH"

docker compose pull -q

# Database first, and its collation check before the backend (re)starts. See
# collation_check.sh: after the postgres:16-alpine -> pgvector/pgvector:pg16
# image change it backs up, stops the backend, reindexes and refreshes the
# collation version. It exits non-zero on any failure, which aborts this
# script (set -e) with the backend left stopped.
docker compose up -d db
bash "$DEPLOY_DIR/collation_check.sh"

docker compose up -d --remove-orphans

# A changed Caddyfile is a bind mount, so the container is not recreated;
# tell Caddy to re-read it.
if [ "$caddy_before" != "$(sha256sum Caddyfile)" ]; then
    docker compose exec -T web caddy reload --config /etc/caddy/Caddyfile
fi

# Old image layers otherwise fill a small disk within weeks.
docker image prune -f >/dev/null
