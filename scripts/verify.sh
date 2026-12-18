#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

with_real_smoke=0
for arg in "$@"; do
  case "$arg" in
    --real-smoke) with_real_smoke=1 ;;
    *)
      echo "usage: scripts/verify.sh [--real-smoke]" >&2
      exit 2
      ;;
  esac
done

uv run ruff check .
uv run python -m mypy src tests
uv run python -m coverage run --branch -m pytest -q
uv run python -m coverage report

if [ "$with_real_smoke" -eq 1 ]; then
  uv run python scripts/interop_smoke.py
fi
