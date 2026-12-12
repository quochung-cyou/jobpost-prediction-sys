# Policy labeling for job postings

A service that labels job postings against a written, versioned fraud policy. Every label
(`VIOLATING`, `NEEDS_REVIEW` or `ALLOWED`) comes with the policy sections that apply, verbatim quotes
from the posting, a rationale, a confidence and the policy version. A CPU classifier scores every
posting, Claude Haiku 5.5 reads every posting against the policy, Claude Opus 5.5 re-reads the hard ones,
and code checks every quote and applies the policy's rule.

| document | what it holds |
|---|---|
| [DESIGN.md](DESIGN.md) | the problem, how a posting is labeled, and Part A: the production design |
| [RESULTS.md](RESULTS.md) | Part B: the system as built, the evaluation (metrics, cost, latency, errors), the policy-change demo |

On the 400-posting evaluation set the system catches 97 of 100 frauds and removes no legitimate posting,
at $5.45 of model calls per 1,000 postings and 15 s p95 per posting.

## Run it

Needs Docker. No credentials: every model call is answered from a committed recording, so it runs
offline and costs nothing.

```bash
cp .env.example .env
docker compose up --build
```

Open http://localhost:8000 and sign in (Keycloak, realm `docket`):

| user | password | can |
|---|---|---|
| `ana` | `ana-docket-demo` | work the review queue, open cases, run dry runs |
| `paul` | `paul-docket-demo` | also edit and publish policy versions |

On first start the stack migrates the database, publishes policy v1, imports v2 as a draft, loads 400
labeled postings so the queue has real cases, and starts the dry run that publishing v2 needs. Grafana
is on http://localhost:3000.

### Label a posting

```bash
TOKEN=$(curl -s localhost:8080/realms/docket/protocol/openid-connect/token -d grant_type=client_credentials \
  -d client_id=marketplace -d client_secret=marketplace-dev-secret | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
curl -s -X POST localhost:8000/v1/postings -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d @examples/postings/fee-scam.json
curl -s localhost:8000/v1/postings/demo-2 -H "Authorization: Bearer $TOKEN"
```

`demo-2` (a starter kit paid by gift card) comes back `VIOLATING` with its sections and quotes;
`examples/postings/backend-engineer.json` (`demo-1`) comes back `ALLOWED`. The recording only covers
the dataset's postings and these two examples. To label anything else, use live mode (below).

### The policy-change demo

Policy v2 (`policies/v2.yaml`) adds §6, work-from-home task bait. Sign in as `paul`, open
**Policies → v2**: the diff against v1, the finished dry run (which labels would change), then
**Publish**, which makes v2 active and re-labels the recent postings the change can affect. No code
mentions §6. From the command line:

```bash
docker compose exec api labeler app gate v2      # what publishing still needs
docker compose exec api labeler app publish v2   # publish and start the re-label
```

### Live mode (Amazon Bedrock)

In `.env` set `LABELER_LLM_MODE=live` and your own `LABELER_BOUNDARY_KEY`, then give the containers AWS
credentials with access to Claude Haiku 5.5 and Opus 5.5 in `us-west-2`, either exported in the shell or
from `~/.aws`:

```bash
docker compose -f docker-compose.yml -f docker-compose.aws.yml up --build
```

## Run the evaluation

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/). This replays the recorded cascade on the
evaluation set and compares it with the committed run:

```bash
uv sync
LABELER_LLM_MODE=replay uv run labeler evaluate run --engine labeler.pipeline:build_cascade \
  --split fixed_eval --run-name my-replay --reason "replay check"
uv run labeler evaluate compare runs/fixed_eval/cascade-prec runs/fixed_eval/my-replay
```

Runs on the evaluation set need `--reason` and are logged in `runs/fixed_eval/LEDGER.md`; use
`--split dev_val` for the tuning split. Every run is a folder under `runs/<split>/<name>/`. The HTTP API is described at
http://localhost:8000/docs (OpenAPI).

## Tests

```bash
docker run -d --rm --name labeler-test-pg -e POSTGRES_USER=docket -e POSTGRES_PASSWORD=docket-dev \
  -p 127.0.0.1:55432:5432 postgres:16-alpine -c max_connections=300
export LABELER_TEST_DATABASE_URL=postgresql://docket:docket-dev@localhost:55432/docket
uv run pytest
```

Database tests skip without `LABELER_TEST_DATABASE_URL`; Kafka, warehouse and browser tests skip unless
their services are configured (see each test file).

## Data and layout

The data is EMSCAD (17,880 postings, 866 fraudulent, CC0), committed under `data/splits/`:
the brief's 400 evaluation postings, a 400-posting tuning split, and 17,080 training postings.
`uv run labeler data check` verifies them.

```
policies/          versioned policies (YAML): the text the models read, the decision rule, keyword hints
src/labeler/
  prefilter/       tier 0: TF-IDF, LightGBM and the stacked risk score
  agent/           the labeling agent: prompt, structured output, quote checks
  pipeline.py      the cascade and its routing rules
  app/             API, queue, re-labels, dry runs, policy store (PostgreSQL)
  app/jobs/        model calls as jobs over Kafka
  evaluate.py      evaluation runner and scoring
web/               the analyst UI (React), built into src/labeler/ui/static
models/            trained tier-0 models
runs/              every evaluation run
artifacts/llm_cache/  the recorded model answers for replay
experiments/       measured inputs of the cost model
docs/              figures and diagrams used by DESIGN.md and RESULTS.md
deploy/            Keycloak, PostgreSQL, ClickHouse, Grafana and Vercel deployment
```
