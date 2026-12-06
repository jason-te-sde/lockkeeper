#!/usr/bin/env bash
# Clone the committed checkout into a fresh directory, install from the lockfiles, run the
# tests and build the web app. Usage: scripts/clean_clone.sh [source-repo]  (default: this checkout)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${1:-$ROOT}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/lockkeeper-clean-clone.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

git clone --quiet "$SRC" "$WORK/lockkeeper"
cd "$WORK/lockkeeper"

echo "clean_clone: python"
uv sync --locked
# The test run must not use a database or keys, whatever the caller's environment holds.
env -u LOCKKEEPER_TEST_DSN -u DO_MODEL_ACCESS_KEY uv run pytest -q -m "not integration and not live"

echo "clean_clone: web"
(cd web && npm ci && npm run build)

echo "clean_clone: ok"
