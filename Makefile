.PHONY: help install install-gcp install-ann dev run test test-unit test-integration test-edge test-domain \
        test-perf test-load test-coverage ci lock lock-upgrade lint format seed-graph eval diagrams docker-build docker-up docker-down \
        docker-logs clean

PYTHON := .venv/bin/python
UVICORN := .venv/bin/uvicorn
PYTEST  := .venv/bin/pytest
PIP     := .venv/bin/pip

help: ## Show available make targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'

# ─── Installation ────────────────────────────────────────────────────────────

install: ## Create .venv with the locked development profile (Python 3.10 to 3.13)
	python3 -m venv .venv
	$(PIP) install --require-hashes -r requirements/dev.lock

install-gcp: ## Add the locked GCP cloud extras
	$(PIP) install --require-hashes -r requirements/gcp.lock

install-ann: ## Add the locked HNSW/hnswlib extra (needs a C++ compiler)
	$(PIP) install --require-hashes -r requirements/ann.lock

lock: ## Update the lock files after a change to pyproject.toml; pins stay
	UV="$(PYTHON) -m uv" scripts/lock.sh

lock-upgrade: ## Move every pin to the newest allowed version
	UV="$(PYTHON) -m uv" scripts/lock.sh --upgrade

# ─── Development ─────────────────────────────────────────────────────────────

dev: ## Run development server with hot-reload
	PYTHONPATH=src $(UVICORN) retail_intel.api.main:app \
		--host 0.0.0.0 --port 8000 --reload \
		--log-level debug

run: ## Run two workers that share one database file
	@mkdir -p data
	OBSERVATION_DB_PATH=$${OBSERVATION_DB_PATH:-./data/runtime.sqlite3} PYTHONPATH=src $(UVICORN) retail_intel.api.main:app \
		--host 0.0.0.0 --port 8000 --workers 2

worker: ## Run the collection worker against the same database as `make run`
	OBSERVATION_DB_PATH=$${OBSERVATION_DB_PATH:-./data/runtime.sqlite3} PYTHONPATH=src $(PYTHON) scripts/run_worker.py

# ─── Testing ─────────────────────────────────────────────────────────────────

ci: ## Run the pull request gate exactly as CI does
	PYTHON=$(PYTHON) scripts/ci.sh

test: ## Run every test suite
	$(PYTEST) tests/ -v --tb=short

test-unit: ## Run unit tests only
	$(PYTEST) tests/unit/ -v --tb=short

test-integration: ## Run integration tests only
	$(PYTEST) tests/integration/ -v --tb=short

test-edge: ## Run edge-case matrix tests
	$(PYTEST) tests/edge_case/ -v --tb=short

test-domain: ## Run the dependency-light domain-layer tests (pricing, matching, observations, policy)
	$(PYTEST) tests/unit/domain/ -v --tb=short

test-coverage: ## Run tests with coverage report
	$(PYTEST) tests/ -v --cov --cov-report=term-missing \
		--cov-report=html:htmlcov --tb=short

test-perf: ## Run performance smoke benchmarks (writes reports/benchmarks.json)
	$(PYTEST) tests/performance/ -v --tb=short

test-load: ## Run the heavier load test against a real server process
	RUN_LOAD=1 $(PYTEST) tests/load/ -v -s

# ─── Code Quality ────────────────────────────────────────────────────────────

lint: ## Check lint rules and formatting
	$(PYTHON) -m ruff check src/ tests/ scripts/
	$(PYTHON) -m ruff format --check src/ tests/ scripts/

format: ## Format code and sort imports
	$(PYTHON) -m ruff check --fix src/ tests/ scripts/
	$(PYTHON) -m ruff format src/ tests/ scripts/

# ─── Operational Scripts ─────────────────────────────────────────────────────

seed-graph: ## Seed and validate the Retail Knowledge Graph
	PYTHONPATH=src $(PYTHON) scripts/seed_knowledge_graph.py

eval: ## Run Golden Benchmark evaluation suite
	PYTHONPATH=src $(PYTHON) scripts/run_golden_eval.py

# ─── Diagrams ────────────────────────────────────────────────────────────────

diagrams: ## Re-render diagrams/src/*.mmd to diagrams/rendered/*.svg (needs Node + @mermaid-js/mermaid-cli)
	bash diagrams/render.sh

# ─── Docker ──────────────────────────────────────────────────────────────────

docker-build: ## Build the Docker image
	docker build -f docker/Dockerfile -t retail-intel-api:latest .

docker-up: ## Start full stack (API + Redis) via Docker Compose
	docker compose -f docker/docker-compose.yml up -d

docker-down: ## Stop and remove Docker Compose stack
	docker compose -f docker/docker-compose.yml down

docker-logs: ## Tail API container logs
	docker compose -f docker/docker-compose.yml logs -f retail-intel-api

# ─── Cleanup ─────────────────────────────────────────────────────────────────

clean: ## Remove caches, pyc files, and test artifacts
	find . -type f -name "*.pyc" -delete
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache htmlcov .coverage dist build
