#!/usr/bin/env bash
# The pull request gate. CI runs exactly this script, so a local run reproduces it.
# Needs the packages of requirements/dev.lock. Writes results to reports/.
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python}"
export UV="${UV:-$PYTHON -m uv}"
export PYTHONPATH="$PWD/src"
export COVERAGE_FILE="$PWD/reports/.coverage"
mkdir -p reports
rm -f reports/.coverage* reports/*.xml reports/benchmarks.json

step() { printf '\n== %s\n' "$1"; }

step "Lock files match pyproject.toml"
scripts/lock.sh --check

step "Lint and format"
"$PYTHON" -m ruff check src tests scripts
"$PYTHON" -m ruff format --check src tests scripts

suite() {  # suite <name> <directory> [pytest arguments]
    local name="$1" path="$2"
    shift 2
    step "Tests: $name"
    "$PYTHON" -m pytest "$path" --junitxml="reports/$name.xml" "$@"
}

suite unit tests/unit --cov --cov-report=
suite integration tests/integration --cov --cov-append --cov-report=
suite edge tests/edge_case --cov --cov-append --cov-report=
# Without coverage, which would distort the timings.
BENCHMARK_OUTPUT="$PWD/reports/benchmarks.json" suite performance tests/performance --timeout=60

step "Coverage"
"$PYTHON" -m coverage xml -q -o reports/coverage.xml
gate() {  # gate <label> <minimum percent> <file patterns>
    step "Coverage of $1 (minimum $2%)"
    "$PYTHON" -m coverage report --include="$3" --fail-under="$2" | tee "reports/coverage-$1.txt"
}
gate matching 90 "*/datascience/tier1_rules/*,*/datascience/tier2_ml/*,*/domain/match_classes.py,*/agents/matcher_agent.py,*/agents/llm_arbiter.py,*/agents/reflection.py,*/api/routes/intelligence.py"
gate governance 90 "*/domain/recommendations.py,*/domain/audit.py,*/domain/sources.py,*/domain/store.py,*/api/routes/governance.py,*/api/routes/recommendations.py,*/hitl/review_queue.py"
gate security 95 "*/api/auth.py,*/domain/safety.py,*/agents/boundary.py,*/agents/tools/*"
gate policy 90 "*/domain/recommendations.py,*/domain/economics.py,*/domain/pricing.py,*/domain/listing_price.py,*/domain/listing_signals.py,*/domain/availability.py"
gate total 88 "*/retail_intel/*"

step "Golden benchmark (reported, not a gate)"
golden=0
"$PYTHON" scripts/run_golden_eval.py >reports/golden-eval.txt 2>&1 || golden=$?
# Exit status 2 means that some cases miss. Any other failure means that the evaluation did not run.
if [[ "$golden" != 0 && "$golden" != 2 ]]; then
    cat reports/golden-eval.txt
    exit "$golden"
fi
grep -E "Accuracy|MISS" reports/golden-eval.txt

step "All checks passed"
