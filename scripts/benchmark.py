#!/usr/bin/env python3
"""
scripts/benchmark.py — SPEC-001 AC-13 (quantization/prefix-cache/overhead
benchmarks) and AC-14 (chaos failover run).

This harness talks to a running InferMesh gateway over HTTP; it does not
import backend code directly, so it can be run against Docker Compose or a
Kubernetes deployment. SEC-8: point --base-url at the nginx "/internal/api"
path (or directly at the gateway container/service) so these runs are not
throttled by the public `limit_req` zone.

Usage
-----
  python scripts/benchmark.py quantization --base-url http://localhost --profiles fp16,fp8,awq
  python scripts/benchmark.py prefix-cache --base-url http://localhost
  python scripts/benchmark.py overhead --base-url http://localhost --stub-delay-ms 50
  python scripts/benchmark.py chaos --base-url http://localhost --container infermesh-vllm-1
  python scripts/benchmark.py all --base-url http://localhost

Each mode writes benchmark-results/<mode>-<timestamp>.json and a matching
.md summary. Not executed in this session — see SPEC-001 §26 Implementation
Notes; AC-12/AC-13/AC-14 require a real GPU/Kubernetes environment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

RESULTS_DIR = Path(__file__).resolve().parent.parent / "benchmark-results"

# DF-15: prompt set and concurrency levels are fixed in the repo.
CONCURRENCY_LEVELS = (1, 8, 32)
WARMUP_SECONDS = 300  # 5-minute warm-up discarded (DF-15)
MAX_TOKENS = 256

PROMPTS = [
    "What is the capital of France?",
    "Summarise the plot of Romeo and Juliet in two sentences.",
    "Write a haiku about distributed systems.",
    "Explain, step by step, how TCP's three-way handshake works.",
    "List three benefits of prefix caching in LLM inference servers.",
]

# A small fixed Q&A set, scored by regex match — not a claim of general
# quality parity across quantization profiles (SDR-001 §6.1).
QA_SET = [
    ("What is 2 + 2?", re.compile(r"\b4\b")),
    ("What is the capital of Japan?", re.compile(r"Tokyo", re.IGNORECASE)),
    ("Reply with exactly the word: PONG", re.compile(r"PONG", re.IGNORECASE)),
]

SHARED_SYSTEM_PROMPT = (
    "You are InferMesh's benchmark assistant. Answer concisely, in English, "
    "using only the context provided below if any is given.\n\n"
    + "Context: " + ("lorem ipsum dolor sit amet " * 40)
)


# ---------------------------------------------------------------------------
# Low-level request helpers
# ---------------------------------------------------------------------------


@dataclass
class RequestResult:
    ttft_s: float | None
    total_s: float
    token_count: int
    error: str | None = None
    headers: dict[str, str] = field(default_factory=dict)


async def send_chat(
    client: httpx.AsyncClient,
    url: str,
    messages: list[dict],
    extra_headers: dict[str, str] | None = None,
) -> RequestResult:
    start = time.monotonic()
    ttft: float | None = None
    token_count = 0
    headers = {}
    try:
        async with client.stream(
            "POST", url, json={"messages": messages}, headers=extra_headers or {}
        ) as resp:
            headers = dict(resp.headers)
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    break
                if ttft is None:
                    ttft = time.monotonic() - start
                token_count += 1
    except Exception as exc:  # noqa: BLE001
        return RequestResult(ttft_s=ttft, total_s=time.monotonic() - start, token_count=token_count, error=str(exc))

    return RequestResult(ttft_s=ttft, total_s=time.monotonic() - start, token_count=token_count, headers=headers)


async def run_concurrency_level(
    client: httpx.AsyncClient, url: str, concurrency: int, n_requests: int
) -> list[RequestResult]:
    sem = asyncio.Semaphore(concurrency)
    prompts = [PROMPTS[i % len(PROMPTS)] for i in range(n_requests)]

    async def _one(prompt: str) -> RequestResult:
        async with sem:
            return await send_chat(client, url, [{"role": "user", "content": prompt}])

    return list(await asyncio.gather(*(_one(p) for p in prompts)))


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * (pct / 100)
    f, c = int(k), min(int(k) + 1, len(values) - 1)
    if f == c:
        return values[f]
    return values[f] + (values[c] - values[f]) * (k - f)


def summarize(results: list[RequestResult]) -> dict:
    ttfts = [r.ttft_s for r in results if r.ttft_s is not None]
    failed = [r for r in results if r.error is not None]
    tpots = []
    tokens_per_s = []
    for r in results:
        if r.ttft_s is not None and r.token_count > 1:
            tail_s = r.total_s - r.ttft_s
            tpots.append(tail_s / (r.token_count - 1) if tail_s > 0 else 0.0)
        if r.total_s > 0:
            tokens_per_s.append(r.token_count / r.total_s)
    return {
        "n": len(results),
        "failed": len(failed),
        "ttft_p50_s": _percentile(ttfts, 50),
        "ttft_p99_s": _percentile(ttfts, 99),
        "tpot_mean_s": statistics.mean(tpots) if tpots else None,
        "tokens_per_s_mean": statistics.mean(tokens_per_s) if tokens_per_s else None,
    }


# ---------------------------------------------------------------------------
# GPU VRAM sampling (best-effort; skipped if nvidia-smi is unavailable)
# ---------------------------------------------------------------------------


def gpu_info() -> dict:
    if not shutil.which("nvidia-smi"):
        return {"available": False}
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            text=True, timeout=5,
        ).strip()
        return {"available": True, "raw": out}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": str(exc)}


class VramSampler:
    """Background task sampling `nvidia-smi` memory.used every 0.5s."""

    def __init__(self, interval_s: float = 0.5):
        self.interval_s = interval_s
        self.peak_mb = 0.0
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                out = subprocess.check_output(
                    ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                    text=True, timeout=2,
                ).strip().splitlines()
                used = max(float(x) for x in out if x.strip())
                self.peak_mb = max(self.peak_mb, used)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass

    async def __aenter__(self) -> "VramSampler":
        if shutil.which("nvidia-smi"):
            self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, *exc) -> None:
        self._stop.set()
        if self._task:
            await self._task


# ---------------------------------------------------------------------------
# Benchmark modes
# ---------------------------------------------------------------------------


async def bench_quality(client: httpx.AsyncClient, url: str) -> dict:
    passed = 0
    details = []
    for prompt, pattern in QA_SET:
        full_text = await _collect_text(client, url, prompt)
        ok = bool(pattern.search(full_text))
        passed += int(ok)
        details.append({"prompt": prompt, "ok": ok, "response": full_text[:200]})
    return {"passed": passed, "total": len(QA_SET), "details": details}


async def _collect_text(client: httpx.AsyncClient, url: str, prompt: str) -> str:
    chunks = []
    async with client.stream("POST", url, json={"messages": [{"role": "user", "content": prompt}]}) as resp:
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload in ("[DONE]", ""):
                continue
            try:
                chunks.append(json.loads(payload))
            except json.JSONDecodeError:
                continue
    return "".join(c for c in chunks if isinstance(c, str))


async def cmd_quantization(args: argparse.Namespace) -> dict:
    url = f"{args.base_url}{args.path}"
    profiles = args.profiles.split(",")
    report = {"gpu": gpu_info(), "profiles": {}}
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        for profile in profiles:
            print(f"[quantization] profile={profile} — operator must have the gateway "
                  f"pointed at a vLLM instance running this profile before continuing.", file=sys.stderr)
            async with VramSampler() as sampler:
                by_concurrency = {}
                for c in CONCURRENCY_LEVELS:
                    results = await run_concurrency_level(client, url, c, n_requests=max(c, 10))
                    by_concurrency[c] = summarize(results)
                quality = await bench_quality(client, url)
            report["profiles"][profile] = {
                "by_concurrency": by_concurrency,
                "peak_vram_mb": sampler.peak_mb,
                "quality": quality,
            }
    return report


async def cmd_prefix_cache(args: argparse.Namespace) -> dict:
    url = f"{args.base_url}{args.path}"
    question = "Summarise the context above in one sentence."
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        cold = await send_chat(client, url, [
            {"role": "system", "content": SHARED_SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ])
        warm = await send_chat(client, url, [
            {"role": "system", "content": SHARED_SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ])
    reduction = None
    if cold.ttft_s and warm.ttft_s:
        reduction = 1 - (warm.ttft_s / cold.ttft_s)
    return {
        "cold_ttft_s": cold.ttft_s,
        "warm_ttft_s": warm.ttft_s,
        "ttft_reduction_pct": round(reduction * 100, 1) if reduction is not None else None,
        "cache_status_header_warm": warm.headers.get("x-cache-status"),
    }


async def cmd_overhead(args: argparse.Namespace) -> dict:
    """G-3: gateway overhead with a stub upstream of fixed first-byte delay.

    Requires the gateway to be pointed at a stub upstream (e.g. VLLM_BASE_URL
    pointing at a server that always waits --stub-delay-ms before its first
    SSE token); this script only measures and subtracts the configured delay.
    """
    url = f"{args.base_url}{args.path}"
    stub_delay_s = args.stub_delay_ms / 1000.0
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        by_concurrency = {}
        for c in CONCURRENCY_LEVELS:
            results = await run_concurrency_level(client, url, c, n_requests=max(c, 10))
            overhead_s = [r.ttft_s - stub_delay_s for r in results if r.ttft_s is not None]
            by_concurrency[c] = {
                "overhead_p50_s": _percentile(overhead_s, 50),
                "overhead_p99_s": _percentile(overhead_s, 99),
            }
    return {"stub_delay_s": stub_delay_s, "by_concurrency": by_concurrency}


async def cmd_chaos(args: argparse.Namespace) -> dict:
    """AC-14: kill the vLLM container mid-load; classify outcomes."""
    url = f"{args.base_url}{args.path}"
    stop_event = asyncio.Event()
    outcomes: list[RequestResult] = []

    async def _load_loop(client: httpx.AsyncClient) -> None:
        sem = asyncio.Semaphore(args.chaos_concurrency)

        async def _one() -> None:
            async with sem:
                outcomes.append(await send_chat(client, url, [{"role": "user", "content": PROMPTS[0]}]))

        tasks = []
        while not stop_event.is_set():
            tasks.append(asyncio.create_task(_one()))
            await asyncio.sleep(0.05)
        await asyncio.gather(*tasks)

    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        load_task = asyncio.create_task(_load_loop(client))
        await asyncio.sleep(args.warmup_s)
        print(f"[chaos] killing container {args.container!r} ...", file=sys.stderr)
        subprocess.run(["docker", "kill", args.container], check=False)
        await asyncio.sleep(args.post_kill_s)
        stop_event.set()
        await load_task

    no_first_token_failed = [r for r in outcomes if r.ttft_s is None and r.error is not None]
    cut_mid_stream = [r for r in outcomes if r.ttft_s is not None and r.error is not None]
    return {
        "total_requests": len(outcomes),
        "no_first_token_failed": len(no_first_token_failed),  # target: 0 (AC-14, NG-6)
        "cut_mid_stream_after_first_token": len(cut_mid_stream),  # expected > 0 — not a failure
        "no_first_token_failed_details": [r.error for r in no_first_token_failed[:5]],
    }


# ---------------------------------------------------------------------------
# Report writing
# ---------------------------------------------------------------------------


def _git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def write_report(mode: str, args: argparse.Namespace, data: dict) -> None:
    RESULTS_DIR.mkdir(exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = RESULTS_DIR / f"{mode}-{timestamp}"

    envelope = {
        "mode": mode,
        "commit": _git_sha(),
        "arguments": vars(args),
        "generated_at": timestamp,
        "data": data,
    }
    (stem.with_suffix(".json")).write_text(json.dumps(envelope, indent=2, default=str))

    md = [f"# InferMesh benchmark — {mode}", "", f"- Commit: `{envelope['commit']}`", f"- Generated: {timestamp}", ""]
    md.append("```json")
    md.append(json.dumps(data, indent=2, default=str))
    md.append("```")
    (stem.with_suffix(".md")).write_text("\n".join(md))

    print(f"Wrote {stem}.json and {stem}.md")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://localhost", help="Gateway base URL")
    parser.add_argument("--path", default="/internal/api/chat", help="SEC-8: internal, rate-limit-exempt path")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_quant = sub.add_parser("quantization", help="AC-13: FP16/FP8/AWQ comparison")
    p_quant.add_argument("--profiles", default="fp16,fp8,awq")

    sub.add_parser("prefix-cache", help="AC-13: cold vs warm shared prefix")

    p_over = sub.add_parser("overhead", help="G-3: gateway overhead vs a stub upstream")
    p_over.add_argument("--stub-delay-ms", type=float, default=50.0)

    p_chaos = sub.add_parser("chaos", help="AC-14: kill vLLM mid-load")
    p_chaos.add_argument("--container", required=True, help="Docker container name/ID to kill")
    p_chaos.add_argument("--chaos-concurrency", type=int, default=8)
    p_chaos.add_argument("--warmup-s", type=float, default=5.0)
    p_chaos.add_argument("--post-kill-s", type=float, default=10.0)

    sub.add_parser("all", help="Run quantization, prefix-cache and overhead (not chaos)")

    return parser


async def main_async(args: argparse.Namespace) -> None:
    if args.mode == "quantization":
        write_report("quantization", args, await cmd_quantization(args))
    elif args.mode == "prefix-cache":
        write_report("prefix-cache", args, await cmd_prefix_cache(args))
    elif args.mode == "overhead":
        write_report("overhead", args, await cmd_overhead(args))
    elif args.mode == "chaos":
        write_report("chaos", args, await cmd_chaos(args))
    elif args.mode == "all":
        write_report("quantization", args, await cmd_quantization(args))
        write_report("prefix-cache", args, await cmd_prefix_cache(args))
        args.stub_delay_ms = getattr(args, "stub_delay_ms", 50.0)
        write_report("overhead", args, await cmd_overhead(args))


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
