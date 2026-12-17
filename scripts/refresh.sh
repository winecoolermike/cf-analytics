#!/usr/bin/env bash
# Weekly/on-demand refresh. Reads the Cloudflare token from the environment; never prints it.
# Usage: bash /workspace/cf-analytics/scripts/refresh.sh [--no-git]
set -euo pipefail
cd "$(dirname "$0")/.."
git pull --rebase --autostash origin main >/dev/null 2>&1 || true
exec python3 scripts/refresh.py "$@"
