"""
Prometheus metrics for inference monitoring.
Tracks throughput, latency, cache performance, and errors.

SPEC-001 C-8: when PROMETHEUS_MULTIPROC_DIR is set (gunicorn multi-worker),
metrics are collected through a multiprocess registry so counters/gauges are
consistent across workers (a repeated scrape never decreases a counter, AC-9).
The `infermesh_circuit_state` gauge uses multiprocess mode "max" so any
worker's `open` state is visible regardless of which worker is scraped.
"""
import os
import time
from functools import wraps
from typing import Any, Callable

from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)


# Request metrics
inference_requests_total = Counter(
    "inference_requests_total",
    "Total number of inference requests",
    ["backend", "status"],
)

inference_tokens_total = Counter(
    "inference_tokens_total",
    "Total number of tokens generated",
    ["backend"],
)

inference_latency_seconds = Histogram(
    "inference_latency_seconds",
    "Time to first token (TTFT) in seconds",
    ["backend"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

inference_throughput_tokens_per_second = Histogram(
    "inference_throughput_tokens_per_second",
    "Tokens per second during generation",
    ["backend"],
    buckets=(1, 5, 10, 25, 50, 100, 200),
)

# Cache metrics
prefix_cache_hits_total = Counter(
    "prefix_cache_hits_total",
    "Number of prefix cache hits",
)

prefix_cache_misses_total = Counter(
    "prefix_cache_misses_total",
    "Number of prefix cache misses",
)

prefix_cache_size = Gauge(
    "prefix_cache_size",
    "Current number of entries in prefix cache",
)

# Batch metrics
batch_size = Histogram(
    "batch_size",
    "Number of requests processed per batch",
    buckets=(1, 2, 4, 8, 16, 32),
)

batch_wait_time_seconds = Histogram(
    "batch_wait_time_seconds",
    "Time requests wait in queue before batching",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5),
)

# Queue metrics
queue_length = Gauge(
    "queue_length",
    "Current number of requests in batch queue",
)

# RAG metrics
rag_retrieval_latency_seconds = Histogram(
    "rag_retrieval_latency_seconds",
    "Time to retrieve documents from vector store",
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0),
)

rag_documents_retrieved_total = Counter(
    "rag_documents_retrieved_total",
    "Total number of documents retrieved",
)

# ---------------------------------------------------------------------------
# SPEC-001 routing metrics (§10.6)
# ---------------------------------------------------------------------------

infermesh_route_decisions_total = Counter(
    "infermesh_route_decisions_total",
    "Routing decisions, incremented once per request at first token",
    ["tier", "provider", "reason"],
)

infermesh_circuit_state = Gauge(
    "infermesh_circuit_state",
    "Circuit breaker state per provider: 0 closed, 1 half-open, 2 open",
    ["provider"],
    multiprocess_mode="max",
)

infermesh_ttft_seconds = Histogram(
    "infermesh_ttft_seconds",
    "Gateway-measured time to first token, by serving provider",
    ["provider"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

infermesh_upstream_queue_depth = Gauge(
    "infermesh_upstream_queue_depth",
    "vLLM num_requests_waiting as scraped by the health background task",
    ["provider"],
)

infermesh_failover_total = Counter(
    "infermesh_failover_total",
    "Failover attempts between upstreams",
    ["from_provider", "to_provider", "cause"],
)


def track_inference(backend: str):
    """Decorator to track inference request metrics."""
    def decorator(func: Callable) -> Callable:  # type: ignore[type-arg]
        @wraps(func)
        async def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
            start = time.time()
            token_count = 0
            first_token_time = None

            try:
                async for token in func(*args, **kwargs):
                    if first_token_time is None:
                        first_token_time = time.time()
                        ttft = first_token_time - start
                        inference_latency_seconds.labels(backend=backend).observe(ttft)
                    
                    token_count += 1
                    yield token

                # Success
                inference_requests_total.labels(backend=backend, status="success").inc()
                inference_tokens_total.labels(backend=backend).inc(token_count)

                # Calculate throughput
                duration = time.time() - start
                if duration > 0:
                    tps = token_count / duration
                    inference_throughput_tokens_per_second.labels(backend=backend).observe(tps)

            except Exception as e:
                inference_requests_total.labels(backend=backend, status="error").inc()
                raise e

        return wrapper
    return decorator


def get_metrics() -> bytes:
    """
    Generate Prometheus metrics in text format.

    When PROMETHEUS_MULTIPROC_DIR is set, aggregates per-worker metric files
    written by gunicorn's multiple processes (C-8) instead of reading the
    in-process REGISTRY, which would only reflect the serving worker.
    """
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry)
    return generate_latest(REGISTRY)


def update_cache_metrics(cache_stats: dict[str, Any]):
    """Update prefix cache metrics from cache stats."""
    prefix_cache_size.set(cache_stats["size"])
    
    # Note: hits/misses are cumulative, so we only update the gauge
    # The actual increment happens in the cache get() method


def update_batch_metrics(batch_len: int, wait_time: float):
    """Update batch processing metrics."""
    batch_size.observe(batch_len)
    batch_wait_time_seconds.observe(wait_time)


def update_queue_metrics(queue_len: int):
    """Update queue length gauge."""
    queue_length.set(queue_len)


# ---------------------------------------------------------------------------
# SPEC-001 routing metric helpers
# ---------------------------------------------------------------------------

_CIRCUIT_GAUGE_VALUE = {"closed": 0, "half_open": 1, "open": 2}


def set_circuit_state_gauge(provider: str, state_value: str) -> None:
    """Called from the circuit breaker's on_state_change callback."""
    infermesh_circuit_state.labels(provider=provider).set(_CIRCUIT_GAUGE_VALUE.get(state_value, 0))


def record_route_decision(tier: str, provider: str, reason: str) -> None:
    infermesh_route_decisions_total.labels(tier=tier, provider=provider, reason=reason).inc()


def observe_ttft(provider: str, seconds: float) -> None:
    infermesh_ttft_seconds.labels(provider=provider).observe(seconds)


def record_failover(from_provider: str, to_provider: str, cause: str) -> None:
    infermesh_failover_total.labels(
        from_provider=from_provider, to_provider=to_provider, cause=cause
    ).inc()


def set_queue_depth(provider: str, depth: float) -> None:
    infermesh_upstream_queue_depth.labels(provider=provider).set(depth)
