# AURORA: Retail Competitor Intelligence (Agentic Reference Implementation)

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688.svg)](https://fastapi.tiangolo.com)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/Status-Demo%20on%20synthetic%20data-orange.svg)](docs/CAPABILITY_MATRIX.md)

**Project page:** <https://sadiqgpasha89.github.io/Retail-Comp-Intel-Agentic-Solution/>

AURORA resolves which competitor products correspond to a retailer's own products, computes promotion-adjusted comparable prices, detects changes, and turns them into **recommendations that a human reviews and approves**. Rules and arithmetic are deterministic code; ML ranks candidates and spots anomalies; A language model, when configured, only gives a second opinion on one matching step.

> **Read this first.** This is a reference implementation running on **synthetic demo data** with **rule-based** agents (an optional Gemini second opinion on one step is off without a key and has not been tried against the live service). It does not scrape or contact competitors, it does not change prices anywhere, and its token authentication has not been tried against a real identity provider. It is not production-ready. [`docs/CAPABILITY_MATRIX.md`](docs/CAPABILITY_MATRIX.md) lists every feature as implemented, partial, simulated or missing, with code and test references.

![System context](diagrams/rendered/01-system-context.svg)

---

## What it does today

| Area | Status |
|---|---|
| Four-tier resolution: rules → classical ML → agents → human review | Working end to end on demo data. Tier 2 uses a deterministic heuristic scorer, Tier 3 rule-based agents, with an optional model second opinion on the match type |
| Governed recommendation lifecycle (propose, review, approve/reject, dry-run, measure) with policy gates and role checks | **Implemented and tested** |
| Hash-chained audit log; append-only observations and evidence; "as of" history | **Implemented and tested** |
| Source registry with a compliance gate (permission never assumed; never-permitted actions) | **Implemented and tested** for the import path |
| CSV/JSON listing import with reject/quarantine and retained evidence | **Implemented and tested** |
| Promotion-adjusted effective price (Decimal, itemised, conditions explicit) | Prices every catalog, analysis and recommendation result. Cross-currency needs an FX table that an administrator supplies |
| Availability states (unknown ≠ out of stock), phantom-inventory hypothesis, price signals, assortment gaps | Availability, price and stock change signals and phantom-inventory hypotheses drive the analysis and approval policy and show in the API and dashboard (history comes from imported or collected observations). Assortment gaps remain a library |
| Eight explicit match classes with a hard-conflict guard and stored match decisions | **Implemented and tested** on `/intelligence/analyze`; fact extraction is rule-based |
| Scheduled and on-demand collection from a partner feed; product master import | **Implemented and tested** against test feeds; not proven with a real partner |
| OIDC token authentication, role checks on every API route, separate data per tenant | **Implemented and tested** with locally signed tokens; not tried against a real identity provider. The dashboard has no login screen |
| Alerts, reports, natural-language assistant | **Missing** |
| GCP / AWS deployment | Terraform scaffolds, **never applied or validated** |

### Measured results (not claims)

| Check | Result |
|---|---|
| Test suites, Python 3.10 to 3.13 (`scripts/ci.sh`) | **619 passed**, 2 skipped (one needs a live model key). Line and branch coverage 92% |
| Golden benchmark, live pipeline, 8 synthetic cases, compared by match class | **5 / 8 (62.5%)**. Misses: `ZEN-TV-65-OLED` (expected `DIRECT_SUBSTITUTE`, got `PRIVATE_LABEL_EQUIVALENT`), `NOV-CHAIR-ERGOPRO` (score below 0.40) and `ACT-RUN-AERO10` (sent to review). The scorer is a heuristic and is not calibrated |

An earlier version of this repository reported 100% benchmark accuracy by scoring scripted answers, and displayed hard-coded latency and quality figures as live telemetry. Both were removed; metrics now report only what is measured.

---

## Architecture

### Four-tier decision flow

![Four-tier decision flow](diagrams/rendered/03-four-tier-decision-flow.svg)

1. **Deterministic:** valid GTIN checksum matches (τ = 1.0), brand/category gates, honeypot quarantine.
2. **Classical ML:** bi-encoder retrieval and cross-encoder scoring. τ ≥ 0.92 auto-commits, 0.65 to 0.92 goes to agents, 0.40 to 0.65 goes to human review, below 0.40 means no equivalent. Below 0.65 the agents cannot accept a match. They can only report phantom stock or a contradictory listing for review. The thresholds are universal defaults, not calibrated per category.
3. **Agentic arbitration:** Supervisor, Matcher, Promo, Strategy and Reflection agents in a Plan, Execute, Reflect, Report loop within a step budget. Competitor-intent labels are hypotheses, not findings.
4. **Human review:** borderline, contradictory or low-confidence cases enter a review queue; decisions feed a concept-drift test.

### Governed layer

![Recommendation lifecycle](diagrams/rendered/08-recommendation-state-machine.svg)

- **Approval is a decision record, not an action.** It runs policy checks (known cost, margin floor, price bounds, MAP when known, maximum change, currency, region, stock) on a context the server builds from the catalogue.
- **Execution is a dry run by default.** A real write needs `WRITES_ENABLED=true`, a configured integration and an approved recommendation. No integration ships, so `dry_run=false` is refused.
- **Financial impact is only estimated when the inputs exist** (volume, cost, elasticity bounds); otherwise the recommendation lists what is missing. Inputs are supplied per SKU with `PUT /api/v1/economics/{sku}`, and estimates are labelled as modelled.

More diagrams (components, data workflow, agent sequence, class and ER models, compliance flow, deployment, trust boundaries): [`diagrams/`](diagrams/README.md).

---

## Quick start

```bash
git clone https://github.com/sadiqgpasha89/Retail-Comp-Intel-Agentic-Solution.git
cd Retail-Comp-Intel-Agentic-Solution
make install            # .venv with the locked development profile
AUTH_MODE=demo make run # http://localhost:8000, no login, this computer only; records in data/runtime.sqlite3
```

Without `AUTH_MODE=demo` the server needs `OIDC_ISSUER`, `OIDC_AUDIENCE` and `OIDC_JWKS_URL`, and refuses to start without them (see [Authentication](docs/TSD.md#9-security-considerations)). Docker (`make docker-build && make docker-up`) needs these three values.

Copy `.env.example` to `.env` to change settings. Leave `GEMINI_API_KEY` blank for rule-based agents. With a key, set `GEMINI_MODEL` too; see [the model step](docs/TSD.md#5-legacy-pipeline-notes).

### Try the governed workflow

In demo mode (every request acts as the `demo-user` administrator):

```bash
curl -s localhost:8000/api/v1/recommendations | jq '.top_actions[0] | {workflow_id, action_type, recommended_price}'
ID=<workflow_id from above>
curl -X POST localhost:8000/api/v1/recommendations/$ID/review  -H 'Content-Type: application/json' -d '{}'
curl -X POST localhost:8000/api/v1/recommendations/$ID/approve -H 'Content-Type: application/json' -d '{}'
curl -X POST localhost:8000/api/v1/recommendations/$ID/execute -H 'Content-Type: application/json' -d '{"idempotency_key":"run-0001"}'   # dry run
curl -s localhost:8000/api/v1/audit/verify
```

With an identity provider, add `-H "Authorization: Bearer $TOKEN"` to each call. Identity, tenant and role come only from the token.

### Tests and evaluation

```bash
make install            # once: .venv with requirements/dev.lock
make ci                 # the pull request gate, exactly as CI runs it
make test               # every test suite
make test-domain        # governed-layer tests
make test-unit | make test-integration | make test-edge | make test-perf
make test-load          # heavier load test, not part of the gate
make eval               # scores the live pipeline on the golden set and lists misses
```

**Supported versions:** Python 3.10, 3.11, 3.12 and 3.13. Dependency versions are pinned with hashes in `requirements/`:

| Lock file | Install profile |
|---|---|
| `runtime.lock` | The application (the container image uses it) |
| `dev.lock` | Application, tests, lint and lock tools |
| `gcp.lock` | Application and Google Cloud libraries |
| `ann.lock` | Application and `hnswlib` (needs a C++ compiler) |
| `all.lock` | The shared resolution that keeps the four profiles on the same versions |

The gate (`scripts/ci.sh`) checks that the locks match `pyproject.toml`, runs lint and format checks, the unit, HTTP integration, edge-case and performance suites, and the coverage minimums (matching 90%, governance 90%, security 95%, policy 90%, total 88%, lines and branches). Results go to `reports/`, which CI publishes for each Python version.

**Updating dependencies:** edit `pyproject.toml` (and `requirements.txt`, which mirrors the runtime list), run `make lock`, and open a pull request. To move to newer versions, run `make lock-upgrade` in a pull request of its own, at least monthly and for each security advisory that affects a pin. CI must pass on every version before the merge. GitHub Actions are pinned to commits; Dependabot proposes their updates.

---

## API overview

All routes are under `/api/v1`. Full table in [`docs/FSD.md`](docs/FSD.md#6-api-summary).

| Group | Routes |
|---|---|
| Intelligence | `POST /intelligence/analyze`, `GET /intelligence/stream` (SSE) |
| Recommendations | `GET /recommendations`, `GET /recommendations/workflow`, `POST /recommendations/{id}/review\|approve\|reject\|execute\|outcome`, `POST /recommendations/orchestrate` |
| Governance | `GET /audit`, `GET /audit/verify`, `GET/PUT /sources`, `POST /imports`, `GET /observations/history` |
| Review queue | `GET /hitl/queue`, `POST /hitl/decision` |
| Quality | `GET /metrics` (measured values only), `GET /drift`, `POST /pipelines/run-eval` |
| Demo data | `POST /pipelines/generate-dataset`, `/run-ingest`, `/run-full-lifecycle`; `GET /catalog/*`, `GET /graph/subgraph`, chaos routes |

**Breaking change in 1.2.0:** `POST /recommendations/approve` was removed. It returned success without checking anything or dispatching anywhere. Use the lifecycle routes.

---

## Documentation

| Document | Purpose |
|---|---|
| [`docs/CAPABILITY_MATRIX.md`](docs/CAPABILITY_MATRIX.md) | Plan requirement → code → tests → status, backlog, test evidence |
| [`docs/BRD.md`](docs/BRD.md) | Business requirements, scope, risks |
| [`docs/FSD.md`](docs/FSD.md) | Functional requirements, API, acceptance scenario status |
| [`docs/TSD.md`](docs/TSD.md) | Technical design, algorithms, configuration, security, deployment |
| [`docs/SADR.md`](docs/SADR.md) | Architecture decision records (replaces the old `ARCHITECTURE.md`) |
| [`docs/DATA_DICTIONARY.md`](docs/DATA_DICTIONARY.md) | Entities and fields, including the governed layer |
| [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) | Using the dashboard and the approval workflow |
| [`diagrams/`](diagrams/README.md) | Mermaid sources and rendered SVGs |

## Repository layout

```
src/retail_intel/   api, agents, datascience, data_engineering, hitl, llmops, mlops, metrics, domain (governed layer)
src/frontend/       dashboard (templates + static JS/CSS)
data/               synthetic fixtures and the golden benchmark
deploy/             gcp and aws terraform scaffolds (unvalidated)
docker/  configs/  scripts/  tests/  docs/  diagrams/
```

## Configuration highlights

| Variable | Default | Meaning |
|---|---|---|
| `OBSERVATION_DB_PATH` | `:memory:` | Database file for durable records shared by workers (TSD section 3.1). Required in production |
| `WRITES_ENABLED` | `false` | Downstream writes; also needs an integration (none ships) |
| `MIN_GROSS_MARGIN_PCT` / `MAX_PRICE_CHANGE_PCT` | 10 / 30 | Approval policy limits |
| `ECONOMICS_MAX_AGE_DAYS` | 90 | Sales and cost periods older than this are not used |
| `EXECUTION_MODE` | `open_stack` | `gcp` selects cloud provider code that is not exercised by tests |

## Known gaps and roadmap

The prioritised backlog (auth, persisted source registry, a proven real source, alerts, reports, trained matching models and a larger labelled benchmark, deployment validation) is in [`docs/CAPABILITY_MATRIX.md`](docs/CAPABILITY_MATRIX.md#backlog-prioritised). Compliance boundary: the project must never bypass authentication, paywalls, CAPTCHAs or rate limits, and never place orders.

## License

Apache 2.0, see [LICENSE](LICENSE).
