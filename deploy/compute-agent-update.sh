#!/usr/bin/env bash
# Compute agent update on a compute server:
#
# Fetches new commits and rebuilds the agent image ONLY if
# `compute_agent/` changed upstream. AICampus backend updates that
# don't touch the agent code thus have no effect (that is the
# norm, since the agent changes less often than the backend).
#
# Usage (from anywhere, automatically cd's into the repo root):
#   bash deploy/compute-agent-update.sh
#
# Prerequisites: repo via Git (sparse: compute_agent + deploy),
# see docs/installation.md §4.1. The GPU overlay is built automatically
# if the host registers the nvidia Docker runtime.
#
# Ignored local files (deploy/.env, data/) stay untouched.
set -euo pipefail
cd "$(dirname "$0")/.."

git fetch origin

if [ "$(git rev-parse HEAD:compute_agent 2>/dev/null)" = \
     "$(git rev-parse origin/main:compute_agent)" ]; then
  echo "compute_agent/ aktuell — nichts zu tun."
  exit 0
fi

echo "compute_agent/ geändert — Agent-Image wird aktualisiert …"
git reset --hard origin/main

EXTRA=""
if docker info --format '{{json .Runtimes}}' | grep -q '"nvidia"'; then
  EXTRA="-f deploy/compose.compute-only.gpu.yml"
fi
# shellcheck disable=SC2086
docker compose -f deploy/compose.compute-only.yml $EXTRA up -d --build
echo "Fertig."
