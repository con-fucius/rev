#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
test -f .env || { echo 'Copy .env.example (demo) or .env.services.example (existing services) to .env and fill its inputs.' >&2; exit 1; }
export LOCAL_UID="$(id -u)" LOCAL_GID="$(id -g)"
compose=(docker compose --env-file .env -f deploy/local/compose.yaml)
mode=demo
build=(app doris-mcp)
services=(app gateway doris-mcp)
if test "${1:-}" = --existing-services; then
  mode=services
  compose+=(-f deploy/local/services.yaml)
  build=(app)
  services=(app gateway)
elif test "$#" != 0; then
  echo 'Usage: bash deploy/local/start.sh [--existing-services]' >&2; exit 1
fi
export REVENUE_LOCAL_STATE="../../.local/$mode"
mkdir -p ".local/$mode" .local/trust .local/approved-content
"${compose[@]}" build "${build[@]}"
"${compose[@]}" run --rm --no-deps prepare
"${compose[@]}" stop "${services[@]}"
"${compose[@]}" up --detach --wait --wait-timeout 360
"${compose[@]}" run --rm --no-deps status
echo "Stop with ${compose[*]} stop; keep volumes and .local/$mode for saved work."
