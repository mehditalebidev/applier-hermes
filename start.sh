#!/usr/bin/env bash
# Run this copy only. Background network activity requires --scheduler.
set -euo pipefail
cd -- "$(dirname -- "$0")"
case "${1:-}" in
  --scheduler) export JT_NO_SCHEDULER=0 ;;
  '') export JT_NO_SCHEDULER=1 ;;
  *) printf 'Usage: %s [--scheduler]\n' "$0" >&2; exit 2 ;;
esac
# Always use this checkout's environment; ignore an inherited uv project.
if [[ ! -x .venv/bin/jt ]]; then
  printf 'Project environment missing. Run uv sync --frozen in this folder first.\n' >&2; exit 1
fi
exec .venv/bin/jt serve
