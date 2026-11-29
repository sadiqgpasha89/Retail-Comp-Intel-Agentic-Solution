# Technical Specification Document (TSD)

**Product:** AURORA, retail competitor intelligence
**Audience:** engineers building, running and extending the system.
**Companions:** [FSD](FSD.md) (what), [SADR](SADR.md) (why), [CAPABILITY_MATRIX](CAPABILITY_MATRIX.md) (status), [DATA_DICTIONARY](DATA_DICTIONARY.md) (fields), [diagrams](../diagrams/README.md).

---

## 1. Technology stack

| Layer | Choice | Notes |
|---|---|---|
| Language | Python ≥ 3.10 (Docker image uses 3.12) | `pyproject.toml` |
| API | FastAPI, Uvicorn | Versioned routes under `/api/v1`; SSE for agent streaming |
| Models / validation | Pydantic v2, pydantic-settings | Typed domain objects and settings |
| Numerics | `decimal.Decimal` (money), NumPy, SciPy, scikit-learn | Isolation Forest, Wasserstein, PSI |
| Graph | NetworkX | In-process |
| Storage | SQLite (stdlib `sqlite3`) | Observations, evidence, recommendations, audit |
| Logging | structlog | Correlation ID middleware |
| Frontend | Jinja template, vanilla JS, Three.js | `src/frontend` |
| Optional | `hnswlib` (ANN), Google Cloud client libraries (`gcp` extra) | Not required to run |
| Packaging | setuptools, `src/` layout, package `retail_intel` | Version 1.2.0 |

Supported: Python 3.10 to 3.13. `pyproject.toml` states the allowed ranges; `requirements/*.lock` pin the installed versions with hashes (README, Tests and evaluation).

## 2. Repository layout

```
src/retail_intel/
  api/              FastAPI app, DI (get_app_state), middleware, routes/
  core/             settings (config.py), logging
  data_engineering/ normalization, ingestion simulation, feature store, stream broker, dataset generator
  datascience/      tier1_rules, tier2_ml (bi/cross encoder, anomaly), recommendation_engine (legacy)
  agents/           supervisor, matcher, promo, strategy, reflection, tools/, graph/
  hitl/             human review queue
  llmops/           golden_eval, guardrails, prompts
  mlops/            drift_radar, registry, validation
  metrics/          five-plane metrics engine (measured values only)
  domain/           governed layer: units, match_classes, pricing, availability,
                    observations, signals, sources, safety, store, audit, recommendations
src/frontend/       templates + static assets
data/               synthetic fixtures + golden benchmark set
configs/            category_weights.yaml (currently not loaded by code, B-14)
deploy/{gcp,aws}/   terraform + scripts (unvalidated)
docker/             Dockerfile, docker-compose.yml
diagrams/           src/*.mmd, rendered/*.svg, legacy/*.png, render.sh
docs/               BRD, FSD, TSD, SADR, CAPABILITY_MATRIX, DATA_DICTIONARY, USER_GUIDE, GitHub Pages site
tests/              unit (incl. unit/domain), integration, edge_case, performance
scripts/            run_golden_eval.py
```

## 3. Runtime architecture

![Components](../diagrams/rendered/02-architecture-components.svg)

### 3.1 Application state

`ApplicationState` (in `api/main.py`) is created in the FastAPI lifespan and stored per tenant in `app.state.tenants`; routes reach the caller's state through `get_app_state(request)`. It holds the catalogues, the resolution services, the metrics engine and the governed layer:

| Attribute | Type | Purpose |
|---|---|---|
| `observations` | `ObservationStore` | SQLite store (path from `OBSERVATION_DB_PATH`, default `:memory:`), with schema version, transactions and backup |
| `audit_log` | `AuditLog(sink=observations)` | Hash-chained events persisted in the same database |
| `source_registry`, `hitl_queue` | `SourceRegistry`, `HITLReviewQueue` | Records in the same database |
| `workflow` | `RecommendationWorkflow` | Lifecycle + `PolicyEngine` configured from settings; `integration=None` |

**State classes.** With a database file:

| Class | Content | Across workers | After a restart |
|---|---|---|---|
| Durable, shared | Observations, evidence, audit events, sources, review queue, recommendations, catalogs | Same | Kept |
| Cache, rebuilt from the catalog | Normalised records, GTIN index, vector index, knowledge graph | Rebuilt on the next request after a catalog change | Rebuilt |
| Ephemeral, per process | Metrics, drift statistics (including review feedback), fault simulations, ingestion counters, tool history, stream broker | Differ | Lost |
| Files | Raw ingestion payloads in `LOCAL_STORAGE_DIR` | Shared on one machine | Kept; not part of the database backup |

With `:memory:` everything is ephemeral and only one worker is valid. The application cannot detect the worker count, so do not combine `:memory:` with `--workers` above 1. `APP_ENV=production` refuses to start without a database file.

SQLite is shared by processes on one machine. Several machines or instances are not supported, and network file systems are unsafe for it. A write waits up to 30 seconds for the lock and blocks its worker while it waits.

**Startup and migration.** A file database is checked (`PRAGMA quick_check`) and upgraded to the current schema version. A newer schema or a damaged file stops the startup. A new database receives the demo catalog; an existing one keeps its catalog.

**Backup and recovery.** `python scripts/backup_db.py <dir>` writes a consistent copy of each tenant database, also while the application runs. To restore, stop all workers, replace each database file with its copy, move the old `-wal` and `-shm` files next to it elsewhere, and start again.

### 3.2 Request paths

- **Analysis:** `/intelligence/analyze` normalises the competitor payload, runs Tier 1; if unresolved, Tier 2 retrieval and scoring; from 0.65, Tier 3 agents; below 0.65 no match is accepted; borderline, contradictory, warning and low-confidence results are queued for review (routing table in FSD). Each completed analysis is recorded in the metrics engine with its duration.
- **Recommendations:** the legacy `RecommendationEngine` produces `MerchandisingAction`s; the API registers each as a governed `Recommendation` and returns it with a `workflow_id`. Lifecycle calls go through `RecommendationWorkflow`.
- **Import:** `POST /imports` checks the compliance gate, stores the raw body as evidence, parses rows, appends observations, writes an audit event.

## 4. Domain layer design

The domain layer has no dependency on FastAPI or on the ML/agent code; it needs only Pydantic and the standard library. It can be tested alone (`make test-domain`).

### 4.1 Money and units
- All prices are `Decimal`; results are quantised with `money()` (2 dp, half-up) only at the edge.
- `units.py` converts to a base unit per dimension (mass, volume, length, count). `same_quantity` compares with a tolerance; `per_unit_price` refuses to divide by zero or mix dimensions (`UnitError`).
- Currency conversion needs an explicit `FxRates`; a missing pair raises `FxError`. Nothing silently assumes parity.

### 4.2 Effective price
`compute_effective_price(list_price, currency, offers, quantity, pack_size, shipping_fee, free_shipping_threshold, include_shipping, tax_treatment, tax_rate, basis, assume_conditions, at)` returns an `EffectivePrice` with the final amount, an ordered `breakdown` and `assumptions`.

Algorithm:
1. Start from `list_price × quantity`.
2. Evaluate each offer in order. Skip it, recording a reason, if it is outside its `valid_from`/`valid_to` window at `at`, carries a shopper condition not in `assume_conditions`, or fails a basket condition (quantity or spend threshold, tested against the running subtotal).
3. Apply percent-off, amount-off or free-unit (buy N get M free) savings, each capped at the running total; access-step conditions (code, clip) are applied and listed.
4. Add shipping unless waived by the free-shipping threshold; apply tax according to `TaxTreatment`.
5. Return per-unit economics via the unit library when a pack size is given.

A comparison is only like-for-like if both sides use the same `basis`, tax treatment and assumed conditions; the result carries them so a caller can check.

### 4.3 Matching model
`MatchClass` has eight values. `detect_hard_conflicts` compares extracted facts (pack size, model, capacity, generation, bundle indicators, brand) and returns typed conflicts. `guard_auto_match(proposed, conflicts)` returns `NEEDS_REVIEW` instead of exact/variant/substitute when any conflict exists, and instead of private-label equivalent when any conflict *other than brand* exists. `resolve_by_identifier` implements the deterministic tier (valid GTIN, else trusted manufacturer/model key) and defers when conflicts exist.

> `/intelligence/analyze` calls `listing_conflicts` and `guard_auto_match` in `_finalize`, the single exit of the analysis, and stores the `MatchDecision` with the source records.

### 4.4 Observations, provenance, immutability
### Canonical price and availability

`domain/listing_price.py` is the only pricing path of the live system. `quote_listing(record, fx, request)` returns a `PriceQuote`: the effective price per listing and per item in USD, the `compute_effective_price` breakdown in the listing currency, the FX rate used, flags, and `gap` when there is no comparable price (no FX rate, tax-inclusive price without a rate, unknown requested shipping). The old `final_effective_price` field is ignored; `on_page_coupon` and `cart_discount` are converted to offers by `legacy_offers`.

- `GET /api/v1/catalog/competitor` returns `effective_price`, `price` and `availability` for each listing.
- `POST /api/v1/intelligence/analyze` accepts `quantity`, `assume_conditions` and `include_shipping`, and stores the price and availability as audit evidence.
- `GET /api/v1/catalog/competitor/{id}/signals` returns price and availability history, changes and hypotheses.
- `GET`/`PUT /api/v1/fx-rates` reads or supplies the rate table (administrator).
- A price recommendation needs a purchasable competitor offer, a comparable price and no open signals. Approval re-reads these facts and blocks a changed price.

- `Observation` = kind (`price`, `availability`, `promotion`), listing id, region, currency, observed time, kind-specific `values`, `Provenance`, quality flags.
- `observation_id = "obs_" + kind[:3] + "_" + sha256(canonical_json([kind, source_id, listing_id, region, payload_hash, values]))[:20]`. The same payload yields the same id, so `append_observation` returns `False` for a duplicate rather than inserting.
- Tables `evidence`, `observation` and `audit_event` carry `BEFORE UPDATE` and `BEFORE DELETE` triggers that raise, so the application cannot mutate history through the normal connection.
- `history(as_of=T)` filters on `retrieved_at <= T`: a late-arriving or corrected row never changes what a past query returns.
- Naive datetimes raise `ValueError`; everything is stored as UTC ISO-8601 with microseconds.

### 4.5 Audit chain
Each `AuditEvent` stores `prev_hash` and `hash = sha256(canonical_json(event fields incl. prev_hash))`. `AuditLog.record` takes a lock, reads the sink's last hash, appends. `verify()` recomputes every hash and link from `GENESIS_HASH`. This detects edits, removals and reordering. It does not stop a privileged operator who rebuilds the whole chain; export hashes to an external system for stronger guarantees.

### 4.6 Recommendation workflow
See diagram 08 and FR-32…40. Implementation notes:
- All transitions run under one `RLock` and go through `_move`, which checks the allowed source states, expiry, appends a `DecisionRecord`, writes an audit event and persists the JSON body to the `recommendation` table.
- `approve` calls `PolicyEngine.check` with a `SkuContext` built **server-side** from the catalogue (`cost_of_goods`, `inventory_units`, optional `map_price`), never from client input.
- `execute(dry_run=True)` records a `dry_run` audit event and does not cache against the key. A real execute needs `writes_enabled` and an integration implementing `WriteIntegration.apply(rec, idempotency_key)`; the result is cached per key so a replay returns it without a second call.

### 4.7 Sources and import
- `ComplianceGate.assert_allowed(source, action)`: never-permitted actions → error; demo type → allowed; otherwise requires `permitted` with `basis`, not revoked, action in `allowed_actions`.
- `TokenBucket(per_minute, burst)` and `retry_with_backoff(fn, attempts, base_delay, max_delay)` (exponential, capped, no jitter) are provided for adapters.
- `import_listings` required columns: `competitor_sku`, `title`, `price`, `currency`. Optional: `list_price`, `shipping_fee`, `pack_size`, `delivery_days`, `availability`, `observed_at`, `gtin`, `brand`, `category`, `region`, `url`, `description`, `offers` (JSON), `tax_treatment`, `tax_rate`, `free_shipping_threshold`. `competitor_sku` must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` after surrounding spaces are removed (the agent tools accept no other identifier). Each row is rejected with a reason on missing/invalid values; suspicious text sets `SUSPICIOUS_CONTENT` + `QUARANTINED`; bad GTIN checksums set `UNVERIFIED_GTIN`.

### 4.8 Signals
Pure functions over `Observation` lists: price change detection, robust z-score outliers (median/MAD, threshold 3.5), volatility, discount depth, promotion frequency, price gap/index/weighted index, assortment gaps, coverage, new/delisted sets. `hypothesize_price_move` returns labelled hypotheses with alternatives; confidence is capped at 0.6 and a single-source sharp move is first labelled a possible data artefact.

## 5. Legacy pipeline notes

These components predate the domain layer and are **demo-grade**:

| Component | Reality |
|---|---|
| Bi-encoder / feature store | Hash-seeded deterministic embeddings (`hashlib`) in an in-process index; not a trained model |
| Cross-encoder | Weighted heuristic (token Jaccard plus attribute features) |
| Agents / LLM | Rule-based agents. Optional Gemini second opinion in the matcher (`agents/llm_arbiter.py`), tested with a fake provider |
| `RecommendationEngine` | Rules over synthetic catalogues; no money figure without supplied inputs |
| Knowledge graph | NetworkX; edges lack stored evidence |
| Stream broker | In-process queue with retry and DLQ |

No cost, volume, elasticity or MAP is assumed. `domain/economics.py` decides the unit cost (a supplied cost from a period that ended at most `ECONOMICS_MAX_AGE_DAYS` ago, else the catalog cost, else none) and the margin floor for the strategy agent, the recommendation engine and the approval policy. Estimates need a supplied record from `PUT /api/v1/economics/{sku}`; otherwise the result is `InsufficientInputs`.

### The model step

Only the matcher calls a model, and only for a score from the escalation threshold upward. The promotion, strategy and reflection agents are rules.

- **Prompt:** `PromptRegistry.MATCHER_ARBITER_PROMPT`, version `MATCHER_PROMPT_VERSION`. Listing text is wrapped as untrusted data, at most 3000 characters per listing. Cost and inventory fields are not sent.
- **Response:** `MatcherProposal` (`verdict`, `confidence`, `reasoning`), no other keys.
- **Authority:** the model can confirm the rule-based match type, or make it `DIRECT_SUBSTITUTE` or `CONTRADICTORY_LISTING`. Confidence is the lower of the score and the model value. Thresholds, the hard-conflict guard and human review apply afterwards.
- **Fallback:** the rule result, with `llm.status` = `skipped_below_threshold`, `skipped_rule_contradiction`, `blocked_suspicious_content`, `budget_exhausted`, `timeout`, `provider_error`, `malformed_output` or `unsupported_proposal`.
- **Reporting:** each analysis returns `answer_source` (`model` or `rules`) and, for the agent tier, `llm`. The match decision records the model and prompt version. Metrics count used answers and fallbacks. `/stream` and `/orchestrate` also run the matcher, with their fixed score, so they can call the model.
- **Limits:** the call budget is in memory. A timed-out request can continue in its thread until the client timeout. Token use and cost are not measured. The scan for hostile text is a heuristic.

### Collection

`scripts/run_worker.py` (`make worker`) queues scheduled runs and processes due runs for each tenant. The API only queues runs. Both use the same database file, on one machine.

- **Run states:** `QUEUED`, `RUNNING`, `WAITING` (backoff or rate limit), `SUCCEEDED`, `DEAD_LETTER`, `CANCELLED`. A source has at most one active run. A worker holds a lease; another worker takes over an expired one, and the old worker can no longer write.
- **Retry:** network errors, time limits, HTTP 429 and 5xx wait `COLLECTION_BACKOFF_SECONDS` times 1, 2, 4 (or `Retry-After` if longer) and resume at the failed page. After `COLLECTION_MAX_ATTEMPTS`, or at once for other errors, the run is dead-lettered. `POST /collection/runs/{id}/retry` starts a new run.
- **Permission:** the compliance gate runs when a run is queued, before each request and before each page is saved. The rate limit of the source is a 60-second window shared by workers.
- **Schedule:** `schedule_cron` has five fields in UTC. Missed times give one run.
- **Adapter:** `PARTNER_FEED` sources only. `GET <url>?limit=&cursor=&updated_since=` with a bearer token returns `{"schema_version": "1", "listings": [...], "next_cursor", "watermark"}`. Listing fields are those of the file import. HTTPS, a host in `FEED_ALLOWED_HOSTS` with public addresses, no redirects, 5 MB per page. The watermark moves only after a complete run.
- **To analysis:** usable observations from a run or a file import update the competitor catalog that `/analyze` reads. Quarantined rows and listing IDs of another competitor are left out (the latter are reported). A listing without a comparable price, such as one in a currency with no FX rate, stays in the catalog without a price and is reported as `listings_not_comparable`.
- **Product master:** `POST /catalog/internal/import` (admin) validates all rows, reports created, updated, unchanged and removed products, and changes nothing unless `dry_run` is `false`.
- **Limits:** a listing that leaves a feed stays in the catalog. The dataset pipelines replace the whole catalog. The address check does not pin the connection to the checked address. A slow feed can hold a run up to the time limit of each read. Shipping fees and offers are stored but not part of the compared price. Run records have no cleanup.

## 6. Observability and metrics

- Correlation ID header on every response.
- `MetricsEngine` aggregates per-process counters; P99 latency is computed from the last ≤5000 observed durations; plane fields with no measurement are `None` and are omitted from the JSON (`response_model_exclude_none=True`). It does not report offline model scores (recall@k, PR-AUC, RAG scores) because it cannot measure them.
- `DriftRadar`: PSI over price distribution against a reference list, Wasserstein across mean embedding vectors (only when embeddings are passed), Page-Hinkley over reviewer feedback.
- The frontend hides a metric whose field is absent and shows `n/a` for an unmeasured embedding distance.

## 7. Configuration reference

All settings come from environment variables or `.env` (see `.env.example`).

| Variable | Default | Meaning |
|---|---|---|
| `EXECUTION_MODE` | `open_stack` | `open_stack` or `gcp` (GCP provider paths are not exercised by tests) |
| `AUTO_COMMIT_THRESHOLD` / `AGENTIC_ESCALATION_THRESHOLD` / `REJECT_THRESHOLD` | 0.92 / 0.65 / 0.40 | Tier-2 split; universal, uncalibrated |
| `PSI_WARNING_THRESHOLD` / `PSI_CRITICAL_THRESHOLD` | 0.10 / 0.25 | Conventional PSI bands |
| `WASSERSTEIN_DRIFT_THRESHOLD`, `PAGE_HINKLEY_THRESHOLD` | 0.18, 50 | |
| `AUTH_MODE` | `oidc` | `oidc`, or `demo` (no login, this computer only, refused with `APP_ENV=production`) |
| `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_JWKS_URL` | empty | Required in `oidc` mode; startup fails without them; the JWKS URL must use HTTPS |
| `OIDC_TENANT_CLAIM`, `OIDC_ROLES_CLAIM` | `tenant_id`, `roles` | Claims that carry the tenant and the roles (list or space-separated string) |
| `OIDC_ROLE_MAP` | `{}` | JSON map from provider values to roles. When set, unmapped values grant nothing |
| `TENANT_ID` | `demo` | Default tenant, and the only tenant in demo mode |
| `ADDITIONAL_TENANT_IDS` | empty | More tenants. IDs use a-z, 0-9, `_`, `-`. Each tenant has separate state and its own database file |
| `OBSERVATION_DB_PATH` | `:memory:` | Database file for durable, shared records. Required with `APP_ENV=production`. Docker sets `/app/runtime/observations.sqlite3`; `make run` uses `./data/runtime.sqlite3` |
| `WRITES_ENABLED` | `false` | Necessary but not sufficient for downstream writes |
| `MIN_GROSS_MARGIN_PCT` | 10 | Policy floor, percent of price |
| `MAX_PRICE_CHANGE_PCT` | 30 | Policy bound on one proposed change |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | empty | No key: no model calls. A key without a model name stops the startup |
| `LLM_TIMEOUT_SECONDS`, `LLM_MAX_ATTEMPTS`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_MAX_CALLS_PER_HOUR` | 10, 2, 512, 100 | Bounds per attempt, per analysis, per answer, and per tenant and process |
| `ALLOWED_ORIGINS` | localhost | CORS allow-list |
| `TOOL_ALLOWED_DOMAINS` | `example` | Domains allowed in listing URLs and tool destinations |

## 8. Build, run, test

```bash
make install          # .venv with the locked development profile
AUTH_MODE=demo make run   # http://localhost:8000, this computer only
make ci               # the pull request gate
make test             # every test suite
make test-domain      # governed-layer tests (pydantic only)
make eval             # live golden-benchmark run, lists misses
make diagrams         # re-render diagrams/src/*.mmd (needs mmdc)
make docker-build && make docker-up
```

### Test strategy

| Suite | Scope | Where verified |
|---|---|---|
| `tests/unit/domain` | Pricing, units, matching guard, availability, signals, store, audit, policy, workflow, sources, safety | CI |
| `tests/unit/test_governed_api_handlers.py` | Route handlers called directly: role checks, policy blocks, dry-run, import, evidence | CI |
| `tests/unit` (other) | Normalisation, rules, routing, drift, feature store, HITL, metrics | CI |
| `tests/integration` | HTTP through `TestClient` and a real server process: status codes, auth guards, streaming, lifecycle, persistence | CI |
| `tests/edge_case`, `tests/performance` | Edge matrix; generous latency and throughput bounds on demo data | CI; benchmark numbers published |

All suites need the packages of `requirements/dev.lock`. `make ci` runs the pull request gate; `.github/workflows/ci.yml` runs it on Python 3.10 to 3.13, checks each install profile and builds the container image. `tests/load` runs only with `RUN_LOAD=1`.

## 9. Security considerations

| Topic | Current state |
|---|---|
| Authentication | OIDC bearer tokens: signature from the provider JWKS (RS, PS and ES algorithms only), issuer, audience, expiry and subject. Applied to every `/api` router. `/health`, the dashboard page, static files and the OpenAPI pages (`/docs`) are public |
| Authorization | Role check per route (FSD section 2). The recommendation workflow also checks and audits approvals |
| Tenant isolation | One `ApplicationState` per tenant: catalogs, vector index, graph, review queue, metrics, observations, audit, sources, recommendations. Persisted tenants use separate SQLite files. All tenants share one process |
| Demo mode | No login. Requires a loopback client, a local `Host`, a local `Origin` if present, and no proxy headers. Do not put a proxy in front of it: a proxy that adds no forwarding header looks local |
| Dashboard in `oidc` mode | No login screen. Put it behind an identity-aware proxy that adds the `Authorization` header |
| Terraform | Sets `APP_ENV=production`, `AUTH_MODE=oidc` and the provider values. Cloud Run public invoker stays opt-in (`allow_public_access=false`) |
| Input handling | 5 MB import cap; row validation; injection scan on import and at the agent boundary (below) |
| Secrets | Environment variables only; no manager integration; no log redaction |
| Storage | SQLite file is unencrypted; use disk encryption |
| Tamper evidence | Hash chain plus append-only triggers; not tamper-proof |
| Dependencies | Not locked or scanned |

### Untrusted content and tools (threat model)

| Threat from catalog text or a model | Control | Residual risk |
|---|---|---|
| Instructions, role changes, prompt requests, tool-call markup, hidden HTML or Unicode | `agents/boundary.prepare` scans each string and key before an agent reads it. A flagged listing or product goes to human review, and no model sees it | The scan is a list of English patterns. New wording or another language can pass |
| Oversized content | Strings are cut to 4000 characters; mappings and lists to 100 entries and 5 levels; both are flagged | The API accepts large request bodies before this step |
| Malicious or unapproved URL | Only site-relative paths and `https` on `TOOL_ALLOWED_DOMAINS`, without credentials or another port. Others are removed and flagged | Listing URLs are not fetched. The feed adapter has its own host allow-list and address check |
| Unknown tool or bad arguments | Allow-list with strict schemas (`agents/tools/schemas.py`): no extra keys, no type coercion, ranges. A refused call runs nothing | |
| An agent using a tool it does not need | Each agent has its own tool set | The check trusts the agent name in application code |
| Model text that tries to act | The model has no tool access. Its answer has three fields and cannot strengthen a match. All tools only read or calculate | |
| Rewriting evidence | Agents get a cleaned copy. The stored source record is unchanged | Stored evidence and the catalog API still hold the hostile text; a UI must escape it |

## 10. Deployment

![Deployment](../diagrams/rendered/10-deployment-gcp.svg)

- **Local/Docker:** the validated path in design; `docker/Dockerfile` runs as a non-root user, sets `OBSERVATION_DB_PATH` under `/app/runtime`, and has a `/health` check. The image was not built in the build sandbox.
- **GCP:** `deploy/gcp/main.tf` provisions Artifact Registry and a Cloud Run service; `cloudbuild.yaml` builds and pushes. Pub/Sub, BigQuery, Spanner, GCS and Vertex AI are referenced only in settings.
- **AWS:** `deploy/aws/main.tf` provisions ECR and App Runner.
- Neither profile has been applied, load-tested or security-reviewed. Do not describe either as production-ready (BR-27).

## 11. Extension points

| To add | Implement | Wire into |
|---|---|---|
| A source adapter | A class like `PartnerFeedAdapter.fetch` returning pages | `collection/runs.py`, which applies the gate, rate limit, retries and storage |
| A write integration | Class with `apply(rec, idempotency_key)` | Pass as `integration=` when constructing `RecommendationWorkflow` and set `WRITES_ENABLED=true`; add idempotent downstream handling and limits first |
| A policy rule | Extend `PolicyEngine.check` and its tests | Automatically enforced at approval |
| Real storage | Implement the sink/store protocols over Postgres/BigQuery/object storage | `ApplicationState` construction |
| Authentication | FastAPI dependency that resolves identity and role | Replace `_actor()` in `routes/recommendations.py` |

## 12. Known limitations

See the [capability matrix](CAPABILITY_MATRIX.md). In short: demo data, rule-based agents and heuristic models; no proven live source, alerts or reports; deployment unvalidated.
