"""Performance SLA & Throughput Benchmark Tests."""

import time

import numpy as np
import pytest

from retail_intel.data_engineering.feature_store.feature_store import FeatureStore
from retail_intel.data_engineering.normalization.normalization_pipeline import NormalizationPipeline
from retail_intel.datascience.tier2_ml.cross_encoder import CrossEncoderScorer


@pytest.mark.performance
def test_p99_retrieval_latency_sla(sample_internal_items, record_benchmark):
    normalizer = NormalizationPipeline()
    internal_records = [normalizer.normalize_internal_product(x) for x in sample_internal_items]

    feature_store = FeatureStore()
    feature_store.index_internal_catalog(internal_records)

    latencies = []
    test_rec = internal_records[0]

    # Benchmark 100 vector queries
    for _ in range(100):
        t0 = time.perf_counter()
        _ = feature_store.find_nearest_candidates(test_rec, top_k=3)
        latencies.append((time.perf_counter() - t0) * 1000)

    p99 = float(np.percentile(latencies, 99))
    p50 = float(np.percentile(latencies, 50))
    record_benchmark("vector_retrieval", unit="ms", p50=p50, p99=p99, samples=len(latencies))

    # Strict SLA Assertion: P99 < 30ms for vector retrieval
    assert p99 < 30.0, f"P99 retrieval latency {p99:.2f}ms exceeds 30ms SLA"
    assert p50 < 10.0, f"P50 retrieval latency {p50:.2f}ms exceeds 10ms SLA"


@pytest.mark.performance
def test_pipeline_throughput_benchmark(sample_internal_items, sample_competitor_items, record_benchmark):
    normalizer = NormalizationPipeline()
    internal_records = [normalizer.normalize_internal_product(x) for x in sample_internal_items]
    comp_records = [normalizer.normalize_competitor_payload(x) for x in sample_competitor_items]

    cross_encoder = CrossEncoderScorer()

    # Benchmark 500 candidate pair evaluations
    t0 = time.perf_counter()
    iterations = 500
    for i in range(iterations):
        c_rec = comp_records[i % len(comp_records)]
        i_rec = internal_records[i % len(internal_records)]
        _ = cross_encoder.score_pair(c_rec, i_rec, bi_encoder_similarity=0.85)

    elapsed = time.perf_counter() - t0
    throughput = iterations / max(0.001, elapsed)
    record_benchmark("cross_encoder_scoring", unit="pairs_per_second", throughput=throughput, samples=iterations)

    # Assert throughput > 200 pairs / second
    assert throughput > 200.0, f"Throughput {throughput:.1f} pairs/sec is below 200/sec benchmark"


@pytest.mark.performance
def test_analyze_request_latency(test_client, record_benchmark):
    """A smoke bound for one whole analysis request. It is generous, so that a shared runner does not fail it."""
    latencies = []
    for sku in ("APX-AURA-99", "ZEN-TV-65-OLED", "ACT-RUN-AERO10") * 10:
        t0 = time.perf_counter()
        response = test_client.post("/api/v1/intelligence/analyze", json={"competitor_sku": sku})
        latencies.append((time.perf_counter() - t0) * 1000)
        assert response.status_code == 200
    p50, p99 = (float(np.percentile(latencies, q)) for q in (50, 99))
    record_benchmark("analyze_request", unit="ms", p50=p50, p99=p99, samples=len(latencies))
    assert p99 < 1000.0, f"P99 analysis latency {p99:.0f}ms exceeds 1000ms"
