#!/usr/bin/env bash
# Stop hook: block Claude from finishing while backend or frontend checks fail.
#
# Exit 0  -> checks passed (or skipped to avoid a loop); Claude may stop.
# Exit 2  -> checks failed; stderr is fed back to Claude so it keeps working.

set -u

input="$(cat)"

# A previous Stop hook already sent Claude back to work. Let it stop this time
# so a failure it cannot fix does not loop forever.
if printf '%s' "$input" | grep -Eq '"stop_hook_active"[[:space:]]*:[[:space:]]*true'; then
    exit 0
fi

root="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
cd "$root" || exit 0

failures=""

# Backend: the local venv, or the main checkout's venv when in a worktree.
common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
py=""
for candidate in \
    "$root/backend/.venv/Scripts/python.exe" \
    "$root/backend/.venv/bin/python" \
    "${common:+$(dirname "$common")/backend/.venv/Scripts/python.exe}" \
    "${common:+$(dirname "$common")/backend/.venv/bin/python}"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
        py="$candidate"
        break
    fi
done

if [ -z "$py" ]; then
    failures+=$'\n=== backend: no virtualenv found; see "Backend setup" in CLAUDE.md ===\n'
else
    if ! out="$(cd backend && "$py" -m pytest tests -q -x 2>&1)"; then
        failures+=$'\n=== backend tests failed ===\n'"$(printf '%s' "$out" | tail -n 60)"$'\n'
    fi
    if ! out="$(cd backend && "$py" -m ruff check src tests scripts 2>&1)"; then
        failures+=$'\n=== backend ruff failed ===\n'"$(printf '%s' "$out" | tail -n 40)"$'\n'
    fi
fi

# Frontend: lint, type-check + build, and tests once a "test" script exists.
npm_cmd="npm"
command -v npm.cmd >/dev/null 2>&1 && npm_cmd="npm.cmd"
if [ -d frontend/node_modules ]; then
    for script in lint build test; do
        if [ "$script" = test ] && ! grep -q '"test"[[:space:]]*:' frontend/package.json; then
            continue
        fi
        if ! out="$(cd frontend && "$npm_cmd" run "$script" 2>&1)"; then
            failures+=$'\n=== frontend '"$script"$' failed ===\n'"$(printf '%s' "$out" | tail -n 40)"$'\n'
        fi
    done
else
    failures+=$'\n=== frontend: node_modules missing; run `cd frontend && npm.cmd ci` ===\n'
fi

if [ -n "$failures" ]; then
    printf 'Verification failed. Fix these before finishing:%s' "$failures" >&2
    exit 2
fi
exit 0
