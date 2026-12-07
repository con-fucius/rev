#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
test -f .env || { echo 'Copy .env.example to .env and set the model key first.' >&2; exit 1; }
export LOCAL_UID="$(id -u)" LOCAL_GID="$(id -g)"
mkdir -p .local/demo .local/trust
compose=(docker compose --env-file .env -f deploy/local/compose.yaml)
"${compose[@]}" build app doris-mcp
"${compose[@]}" run --rm --no-deps prepare
"${compose[@]}" stop app gateway doris-mcp
"${compose[@]}" up --detach --wait --wait-timeout 360
"${compose[@]}" run --rm --no-deps status
echo 'Stop with docker compose -f deploy/local/compose.yaml stop; keep volumes and .local/demo for saved work.'
