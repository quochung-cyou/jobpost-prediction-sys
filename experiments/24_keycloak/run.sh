#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
export LABELER_IMAGE="${LABELER_IMAGE:-alice-labeler:keycloak-auth}"
export LABELER_TRANSPORT=db
project="${E2E_COMPOSE_PROJECT:-alice-keycloak-auth}"
logs="${E2E_LOG_DIR:-/tmp}/${project}-compose.log"
compose() { docker compose -p "$project" -f docker-compose.yml -f experiments/24_keycloak/compose.e2e.yml "$@"; }
down() { compose logs --no-color keycloak api init > "$logs" 2>&1 || true; compose down -v --remove-orphans; }
trap down EXIT
compose build api keycloak
compose up -d postgres keycloak api
LABELER_E2E_API=http://localhost:8000 LABELER_E2E_KEYCLOAK=http://localhost:8080 \
OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
  nice -n 19 uv run --with playwright pytest -p no:cacheprovider -v tests/test_keycloak_e2e.py "$@"
