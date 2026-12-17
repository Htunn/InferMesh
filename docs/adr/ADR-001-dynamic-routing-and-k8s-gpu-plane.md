# ADR-001: Policy-Based Multi-Tier Routing and Kubernetes GPU Autoscaling in InferMesh

* **Status:** Accepted *(confirmed at the SPEC-001 Phase 3 gate, 2026-12-17)*
* **Date:** 2026-12-14
* **Proposed by:** Htunn
* **Approver:** — *(reviewer unavailable at the gate; accepted per the recommended option, no override — see SPEC-001 metadata)*
* **Spec:** [SPEC-001](../specs/SPEC-001-infermesh-v2.md)
* **Design Review:** [DR-002](../design-review/DESIGN-REVIEW-002-adr-001.md)
* **Evolves:** static `INFERENCE_PROVIDER` selection of v1.0. That mode is **kept** as `ROUTING_MODE=static` (rollback path); it is not removed.

## Context

In InferMesh v1.0 the provider is fixed per process by `INFERENCE_PROVIDER`. (The request-body `provider` field only changes the metric label; `get_backend()` still reads the env var — see SPEC-001 C-1.) Workloads are heterogeneous: short turns suit a quantized local/vLLM model, long-context and RAG turns need a larger context or a throughput-oriented GPU tier, and overflow or failure needs an elastic cloud fallback. Docker Compose provides no GPU node placement and no queue-aware autoscaling for multi-replica vLLM.

Constraints from the codebase: five wire formats must be normalised to one SSE format (four exist today: Ollama NDJSON, Gemini, vLLM/OpenAI SSE, OpenAI SDK; Claude is new); gunicorn runs 2 workers; Prometheus is used without multiprocess mode; there is no authentication.

## Decision

1. **Keep the Python/FastAPI gateway as the routing plane; add an in-process policy router.**
   New package `backend/routing/` with a deterministic policy engine, per-provider circuit breakers (`closed`, `open`, `half-open`) and a failover executor. All adapters stay in Python so stream normalisation is written once. No Go sidecar in v2.0 *(changed from draft — see Amendments)*.
2. **Prime-then-stream failover.** The executor obtains the first token from a candidate upstream before the HTTP response is created, so failover before the first token is invisible to clients and `X-Routed-Provider` / `X-TTFT-Ms` are accurate. After the first token there is no failover; stalls end the stream with a structured error frame.
3. **Add OpenAI-compatible `POST /v1/chat/completions`** next to `/api/chat`, behind API-key auth, so agent frameworks can use InferMesh as a model router. The React PWA continues to use `/api/chat` unchanged.
4. **Autoscale vLLM with KEDA on GPU-relevant metrics** (`vllm:num_requests_waiting`, KV-cache usage) through Prometheus **recording rules** (e.g. `infermesh:vllm_kv_cache_usage`), not CPU HPA. The recording rule isolates KEDA from vLLM's metric renames (`gpu_cache_usage_perc` → `kv_cache_usage_perc` in newer releases). vLLM image tags are pinned.
5. **Standard vLLM serving profiles:** `fp16`, `fp8`, `awq`, all with `--enable-prefix-caching` and `--enable-chunked-prefill`. `--kv-cache-dtype=fp8` belongs to the `fp8` profile only. The default Kubernetes profile uses a full GPU (a 10 GB MIG slice cannot hold an 8B FP8 model plus KV cache — SPEC-001 A-4).
6. **Circuit state is per worker process in v2.0.** Metrics use Prometheus multiprocess mode so scrapes are consistent.
7. **Cache status is sourced from vLLM**, not from the gateway's `PrefixCache` (which holds no KV state). The header is `UNKNOWN` when the upstream doesn't report it.

## Consequences

### Positive
* Failover across local GPU and cloud with no restart; per-request tier selection.
* Cost/latency matched to prompt size; GPU saturation converted into cloud shedding while KEDA scales out.
* One streaming normaliser; the PWA is untouched.
* One-setting rollback to v1.0 behaviour.

### Negative / trade-offs
* Response headers are delayed until first token (acceptable: nothing renders earlier).
* Per-worker circuit state: with 2 workers × N pods, each learns failures independently; worst case is a few extra failed attempts per worker per open interval before each trips. Revisit with Redis if `infermesh_failover_total` shows churn (supersede this ADR).
* Heuristic routing (`chars/4` token estimate, keyword list) will misroute some prompts; every decision carries a reason label so it can be tuned.
* New required work: Claude adapter, async Gemini, shared HTTP clients, API-key auth, test scaffolding (none exists today).
* Benchmarks and AC-12 require a GPU environment.

## Alternatives Considered
* **Go rewrite or Go sidecar router.** Deferred: five stream parsers would be rewritten and the gateway hot path is I/O-bound. Reconsider only if SPEC-001 G-3 (≤ 5 ms P99 overhead) is missed after fixing C-3/C-4 (sync Gemini loop, per-request clients).
* **Redis-backed shared circuit state now.** Rejected for v2.0: adds a stateful dependency for a marginal gain; PostgreSQL is a poor fit for sub-second state.
* **CPU-based HPA.** Rejected: GPU-bound inference keeps CPU low while queues grow.
* **Headers sent immediately, failover impossible** (the v1.0 pattern). Rejected: cannot report the serving upstream or fail over.
* **Single-worker gateway pods** to avoid per-worker state. Viable fallback (scale by pod count); not chosen because the gateway is I/O-bound and 2 workers use CPU requests better.
* **A cache-key lookup in the gateway (draft SDR step 3).** Rejected: it cannot observe KV state, duplicates vLLM's own prefix caching, and would make `X-Cache-Status` misleading.

## Confirmation
* Contract and unit tests for AC-1…AC-8, AC-16 (SPEC-001 T-002).
* Chaos run (AC-14) shows 0 failures among requests without a first token.
* `kube-linter`/`kubesec` pass on `deploy/k8s/`; KEDA scale-up observed (AC-12).
* Overhead benchmark with a stub upstream shows ≤ 5 ms P99 (G-3).

## Amendments from the author's draft (for the reviewer)
| Draft statement | Change | Reason |
| :--- | :--- | :--- |
| "Optional Go sidecar" in Decision 1 | Removed from Decision; kept as deferred alternative | Contradicted the "rewrite in Go deferred" alternative; unscoped. |
| "all 5 normalized SSE adapters" exist | 4 exist; Claude is new | `inference_backends.py` has ollama, gemini, vllm, openai. |
| Status Accepted | Proposed | Acceptance belongs to the Phase 3 gate. |
| "Supersedes" env-var selection | "Evolves"; static mode retained | Needed for rollback (US-7). |
| `vllm:gpu_cache_usage_perc` in the KEDA trigger | Recording rule over the pinned version's metric | Metric name changed across vLLM versions. |
| `nvidia.com/mig-1g.10gb` for an 8B FP8 model | Full GPU default | ~8–9 GB weights leave no KV headroom (estimate, A-4). |
| Gateway-side `SHA-256(system_prompt + chunks)` cache lookup | Removed; header sourced from vLLM | See Decision 7. |
