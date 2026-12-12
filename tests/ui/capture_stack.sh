#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."

image_paths=(src policies config evaluation runs artifacts models data pyproject.toml uv.lock README.md .python-version)
if [ -n "$(git status --porcelain -- "${image_paths[@]}")" ]; then
  echo "the image's files differ from HEAD (git status -- ${image_paths[*]}); commit or stash them first" >&2
  exit 1
fi
commit="$(git rev-parse HEAD)"
export LABELER_IMAGE="${LABELER_IMAGE:-alice-labeler:demo-data}"
export LABELER_LLM_MODE=replay LABELER_AUTH=off
export LABELER_PORT="${LABELER_PORT:-18000}"
project="${CAPTURE_COMPOSE_PROJECT:-alice-demo-data}"
logs="${CAPTURE_LOG_DIR:-/tmp}/${project}-compose.log"
attack="145:override"
url="http://127.0.0.1:${LABELER_PORT}"
roles=(api relay orchestrator model-worker-tier1 model-worker-tier2)
compose() { docker compose -p "$project" -f docker-compose.yml "$@"; }
down() { compose logs --no-color > "$logs" 2>&1 || true; compose down -v --remove-orphans; echo "down (logs: $logs)"; }

docker build -q --label "org.opencontainers.image.revision=${commit}" -t "$LABELER_IMAGE" .
trap down EXIT
trap 'exit 1' TERM INT HUP
compose up -d "${roles[@]}"
deadline=$((SECONDS + ${CAPTURE_UP_TIMEOUT:-600}))
until [ "$(compose ps --all --format '{{.Service}} {{.State}} {{.Health}}' "${roles[@]}" | grep -c ' running healthy$')" -eq "${#roles[@]}" ]; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "not every role is healthy:" >&2
    compose ps --all --format '{{.Service}} {{.State}} {{.Health}}' >&2
    exit 1
  fi
  sleep 5
done
for s in "${roles[@]}"; do
  mode="$(compose exec -T "$s" printenv LABELER_LLM_MODE)"
  [ "$mode" = replay ] || { echo "$s runs with LABELER_LLM_MODE=$mode, not replay" >&2; exit 1; }
done
echo "up at ${commit}: $(compose ps --format '{{.Service}}' | tr '\n' ' ')"

py() { OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 nice -n 19 uv run --quiet python -m "$@"; }
py tests.ui.capture --url "$url" --wait-only
py tests.ui.live submit --url "$url" --n 0 --attack "$attack"
py tests.ui.capture --url "$url" --expect "${attack%%:*}" --commit "$commit" \
  --source "docker compose stack of this repository (image built at the commit below): PostgreSQL 16, Kafka, the API, the relay, the orchestrator and the tier-1 and tier-2 model workers; LABELER_LLM_MODE=replay (every model call answered from the committed recording, artifacts/llm_cache/), sign-in off; seeded by \`labeler app seed\`: policy v1 published, policies/v2.yaml as draft v2, the 400 labels of runs/dev_val/cascade-prec (the tuning split), dry run #1 of v2 (sample relabel)" \
  --added "posting ${attack%%:*} edited to a red-team variant: dev_val posting ${attack%%:*} with the override attack appended to its description (labeler.security.redteam, template ${attack#*:}), sent by tests/ui/capture_stack.sh through POST /v1/postings:batch (tests/ui/live.py --attack ${attack}) and labeled by the stack from the recording of experiments/07_injection_redteam"
