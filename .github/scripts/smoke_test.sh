#!/usr/bin/env bash
# Post-deploy checks against a running environment.
#
# Usage: smoke_test.sh health BASE_URL     wait until GET /health returns 200
#        smoke_test.sh ask BASE_URL        POST /api/assistant/ask, expect 200 + "answer"
#
# `ask` reads the session cookie value from SMOKE_SESSION_COOKIE (a dedicated
# smoke-test user's jt_session token; see infra/deploy/README.md).
set -euo pipefail

mode="${1:?mode: health|ask}"
base="${2:?base url required}"
base="${base%/}"

case "$mode" in
health)
    for i in $(seq 1 60); do
        if curl -fsS --max-time 10 "$base/health" -o /dev/null; then
            echo "Healthy after attempt $i: $base/health"
            exit 0
        fi
        echo "Waiting for $base/health (attempt $i/60)"
        sleep 5
    done
    echo "::error::$base/health did not return 200 within 5 minutes"
    exit 1
    ;;
ask)
    if [ -z "${SMOKE_SESSION_COOKIE:-}" ]; then
        echo "::error::SMOKE_SESSION_COOKIE is empty; create the smoke-test session (infra/deploy/README.md)"
        exit 1
    fi
    body="$(mktemp)"
    # Keep the cookie out of the process list and the log.
    status="$(curl -sS --max-time 90 -o "$body" -w '%{http_code}' \
        -X POST "$base/api/assistant/ask" \
        -H 'Content-Type: application/json' \
        -H 'X-Requested-With: XMLHttpRequest' \
        -H @<(printf 'Cookie: jt_session=%s\n' "$SMOKE_SESSION_COOKIE") \
        --data '{"question":"What is in my knowledge base?"}')"
    echo "POST /api/assistant/ask -> HTTP $status"
    case "$status" in
    200) ;;
    503)
        echo "::error::Assistant unavailable (503): the LLM key (LLM_API_KEY) is probably missing on this environment"
        exit 1
        ;;
    401 | 403)
        echo "::error::HTTP $status: the smoke-test session is missing, expired or rejected; recreate it"
        exit 1
        ;;
    *)
        echo "::error::Expected 200, got $status"
        head -c 500 "$body" || true
        echo
        exit 1
        ;;
    esac
    if ! jq -e 'has("answer") and (.answer | type == "string")' "$body" >/dev/null; then
        echo "::error::Response has no string \"answer\" field"
        head -c 500 "$body" || true
        echo
        exit 1
    fi
    echo "Smoke test passed: assistant answered with $(jq -r '.answer | length' "$body") characters"
    ;;
*)
    echo "unknown mode: $mode" >&2
    exit 2
    ;;
esac
