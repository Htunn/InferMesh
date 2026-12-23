"""
backend/routing/health.py — vLLM queue-depth scraper (SPEC-001 §10.3, DF-9).

Scrapes each configured vLLM upstream's /metrics every 2 s and caches
`vllm:num_requests_waiting` and a KV-cache usage gauge. If the cached value is
older than 10 s it is treated as stale ("queue unknown", not shed on queue
alone — §10.3).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

import httpx

from .registry import ProviderRegistry

logger = logging.getLogger(__name__)

SCRAPE_INTERVAL_SECONDS = 2.0
STALE_AFTER_SECONDS = 10.0
QUEUE_SHED_THRESHOLD = 16  # DF-9

# vllm:gpu_cache_usage_perc (older) renamed to vllm:kv_cache_usage_perc (newer V1) — A-1.
_WAITING_RE = re.compile(r"^vllm:num_requests_waiting(?:\{[^}]*\})?\s+([0-9.eE+-]+)", re.MULTILINE)
_KV_USAGE_RE = re.compile(
    r"^vllm:(?:gpu_cache_usage_perc|kv_cache_usage_perc)(?:\{[^}]*\})?\s+([0-9.eE+-]+)",
    re.MULTILINE,
)


class HealthState:
    """Thread-unsafe but single-event-loop-safe cache of per-upstream health."""

    def __init__(self) -> None:
        self._queue_depth: dict[str, float] = {}
        self._kv_usage: dict[str, float] = {}
        self._last_scrape: dict[str, float] = {}

    def update(self, name: str, queue_depth: float | None, kv_usage: float | None) -> None:
        now = time.monotonic()
        self._last_scrape[name] = now
        if queue_depth is not None:
            self._queue_depth[name] = queue_depth
        if kv_usage is not None:
            self._kv_usage[name] = kv_usage

    def is_stale(self, name: str) -> bool:
        last = self._last_scrape.get(name)
        return last is None or (time.monotonic() - last) > STALE_AFTER_SECONDS

    def queue_depth(self, name: str) -> float | None:
        if self.is_stale(name):
            return None
        return self._queue_depth.get(name)

    def kv_usage(self, name: str) -> float | None:
        if self.is_stale(name):
            return None
        return self._kv_usage.get(name)


async def _scrape_once(client: httpx.AsyncClient, name: str, base_url: str, state: HealthState) -> None:
    try:
        resp = await client.get(f"{base_url}/metrics", timeout=httpx.Timeout(connect=2.0, read=3.0, write=2.0, pool=2.0))
        resp.raise_for_status()
        text = resp.text
    except Exception:  # noqa: BLE001 — a scrape failure just leaves the value stale
        logger.debug("Health scrape failed for %s", name, exc_info=True)
        return

    waiting_match = _WAITING_RE.search(text)
    kv_match = _KV_USAGE_RE.search(text)
    queue_depth = float(waiting_match.group(1)) if waiting_match else None
    kv_usage = float(kv_match.group(1)) if kv_match else None
    state.update(name, queue_depth, kv_usage)
    if queue_depth is not None:
        from routers import metrics as metrics_mod

        metrics_mod.set_queue_depth(name, queue_depth)


async def run_health_scraper(
    registry: ProviderRegistry,
    state: HealthState,
    client: httpx.AsyncClient,
    stop_event: asyncio.Event,
) -> None:
    """Background task: scrape every configured vLLM upstream every 2 s."""
    vllm_upstreams = {
        name: cfg.base_url
        for name, cfg in registry.upstreams.items()
        if cfg.kind == "vllm" and cfg.base_url
    }
    if not vllm_upstreams:
        logger.info("Health scraper: no vLLM upstreams configured, nothing to scrape")
        return

    while not stop_event.is_set():
        await asyncio.gather(
            *(_scrape_once(client, name, url, state) for name, url in vllm_upstreams.items())
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SCRAPE_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
