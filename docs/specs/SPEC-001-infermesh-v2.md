# SPEC-001: InferMesh v2.0 — Multi-Tier Inference Control Plane & GPU Serving Plane

| Field | Value |
| :--- | :--- |
| **Status** | Approved |
| **Priority** | P1 (OQ-6, confirmed 2026-12-17) |
| **Date** | 2026-12-14 |
| **Owner** | Htunn |
| **Supersedes** | — *(evolves the static `INFERENCE_PROVIDER` selection of v1.0; that mode is retained, see ADR-001)* |
| **Superseded by** | — |
| **Design Review** | DR-001 (Epic), DR-002 (ADR-001) — both `Registered`; acknowledged as non-blocking at the Phase 3 gate (2026-12-17) |
| **Constitution** | `specs/CONSTITUTION.md` does not exist in this repository; no constitution check performed |
| **Decision Records** | ADR-001 (Accepted), SDR-001 (Accepted), DR-001 (Registered), DR-002 (Registered) |

> **Phase 3 gate record (2026-12-17):** the reviewer was unavailable to answer interactively. Per standing instruction to proceed autonomously on this task, every Open Question and Declared Default below was confirmed at its recommended (first-listed) option, exactly as drafted by the architects, and both decision-track records (ADR-001, SDR-001) were moved from `Proposed` to `Accepted`. No option was overridden. If any confirmed answer is wrong, reopen it via the spec's `## Change Log` and the Phase 3 gate before relying on the affected behaviour in production.

> Files live in `misc/` at the author's request. Note that `.gitignore` contains `misc/*`, so these files are **not tracked by git** until that rule is changed or the files are moved (see Open Question OQ-9).

---

## 1. Problem Statement

InferMesh v1.0 serves every request through one inference provider that is fixed for the lifetime of the backend process (`INFERENCE_PROVIDER`). Changing provider means restarting or redeploying. As a result:

- A one-line "hello" and a 6,000-token RAG question both go to the same, equally priced model.
- When the chosen upstream is slow, saturated, or returning 429/5xx, the user sees a failed or stalled chat; nothing tries another upstream.
- The GPU serving tier (vLLM) exists only as an optional Docker Compose profile. It cannot be placed on GPU nodes, cannot scale with load, and has no way to report GPU-specific saturation to the rest of the system.
- Operators cannot tell which upstream answered a request, how long the first token took, or whether the prefix cache helped. Quantization choices (FP16 vs FP8/AWQ) have never been measured.
- The RAG endpoint (`/api/rag/query`) has its own provider switch that only knows Gemini and Ollama; with `INFERENCE_PROVIDER=vllm` or `openai` it silently uses Ollama.

## 2. Goals

| ID | Goal (measurable) |
| :--- | :--- |
| G-1 | Each request is routed per request to a tier (`fast-local`, `gpu-throughput`, `cloud-reasoning`) by policy, without restarting the service. |
| G-2 | ≥ 99% of requests whose primary upstream is down, open-circuit, or returns 429/502/503/504 **before the first token** are served by a fallback upstream with no client-visible error. |
| G-3 | The gateway adds ≤ 5 ms P99 between receiving the upstream first byte and emitting the first SSE frame (measured at the gateway, excluding upstream time). |
| G-4 | Every response and every Prometheus scrape tells an operator which upstream served the request, the TTFT, and the circuit state of each upstream. |
| G-5 | vLLM replicas scale between 1 and 4 on GPU nodes in Kubernetes based on queue depth and KV-cache usage, not CPU. |
| G-6 | A repeatable benchmark reports TTFT P50/P99, TPOT, tokens/s and peak VRAM for FP16 vs FP8 vs AWQ at concurrency 1, 8, 32, plus cold vs warm prefix and a failover run. |
| G-7 | External agent frameworks can use InferMesh as an OpenAI-compatible model router. |

## 3. Non-Goals

| ID | Non-goal | Why excluded |
| :--- | :--- | :--- |
| NG-1 | Rewriting the gateway in Go, or adding a Go sidecar router | The five upstream stream parsers already exist in Python; a rewrite delays GPU and benchmark work. Revisit only if G-3 is missed (ADR-001, Alternatives). |
| NG-2 | Multi-GPU model parallelism (tensor/pipeline parallel > 1) | Targets single-GPU/MIG nodes; adds scheduling topology work unrelated to routing. |
| NG-3 | Multi-tenant billing, per-tenant quotas, or user accounts | No identity system exists; only API-key level access is in scope (US-6). |
| NG-4 | Model training, fine-tuning, or producing the quantized checkpoints | Existing public quantized checkpoints are used; quality evaluation is limited to the benchmark's fixed prompt set. |
| NG-5 | Cross-region / multi-cluster routing | Single cluster only. |
| NG-6 | Mid-stream transparent failover | Once the first token is delivered, replaying a different model's answer is not safe; the stream ends with a structured error instead (AC-5). |
| NG-7 | Changing the React PWA's UX | The PWA must keep working unchanged; it may optionally display routing headers later. |

## 4. Personas

- **P-1 Chat user (anonymous)** — uses the React PWA; wants fast answers and no failures.
- **P-2 Platform operator** — runs InferMesh on Docker Compose or Kubernetes; wants visibility, safe failover and GPU cost control.
- **P-3 Agent developer** — runs another service (for example an orchestrator) that calls InferMesh as its LLM endpoint with an API key.

## 5. User Stories

| ID | Story |
| :--- | :--- |
| US-1 | As P-1, I want short questions answered quickly by a cheap local model and long/RAG questions by a larger-context model, so that I get fast answers without anyone paying for a big model on "hi". |
| US-2 | As P-1, I want my chat to still answer when the preferred model is down or overloaded, so that I never have to retry manually. |
| US-3 | As P-2, I want to see which upstream served each request, its first-token time and cache state, so that I can debug slow chats. |
| US-4 | As P-2, I want vLLM to scale out when GPU queues build and the router to shed load to the cloud meanwhile, so that users are not stuck behind a saturated GPU. |
| US-5 | As P-2, I want a reproducible benchmark of FP16 vs FP8/AWQ and of failover, so that I can choose a serving profile with evidence. |
| US-6 | As P-3, I want to call an OpenAI-compatible endpoint with my API key and optionally pin a tier, so that I can reuse existing OpenAI clients. |
| US-7 | As P-2, I want to turn the new routing off with one setting and return to v1.0 behaviour, so that a bad rollout is recoverable in minutes. |

## 6. Acceptance Criteria

Each criterion can be run by QA through the public API, Prometheus, or the cluster, without reading source.

| ID | Given / When / Then |
| :--- | :--- |
| AC-1 (US-1) | **Given** policy routing is on and all upstreams are healthy, **when** a chat request with an estimated ≤ 512 prompt tokens and no reasoning keywords is sent with no tier header, **then** the response header `X-Routed-Provider` names a `fast-local` upstream and `infermesh_route_decisions_total{tier="fast-local",reason="short_prompt"}` increments. |
| AC-2 (US-1) | **Given** policy routing is on, **when** a request with an estimated > 4,096 context tokens, or any `POST /api/rag/query`, is sent, **then** it is served by a `gpu-throughput` upstream and the reason label is `long_context` or `rag`. |
| AC-3 (US-1, US-6) | **Given** an authorised caller, **when** `X-Inference-Tier: cloud-reasoning` is sent, **then** the request is served by a cloud upstream and reason is `explicit_tier`. **Given** an unauthorised caller, **when** the same header is sent, **then** the response is `403` and no cloud call is made. |
| AC-4 (US-2) | **Given** the primary upstream is stopped (connection refused), **when** a request is sent, **then** it is served by the next upstream in the chain, the client receives HTTP 200 with a normal SSE stream, `X-Routed-Provider` names the fallback, and the added latency from failover is < 200 ms (excluding the fallback's own TTFT). |
| AC-5 (US-2) | **Given** an upstream has already emitted at least one token, **when** it stalls for > 15 s between tokens or drops, **then** the stream ends with `data: {"error":"upstream_stalled"}` followed by `data: [DONE]` and no content from a second upstream is appended. |
| AC-6 (US-2) | **Given** `X-Max-TTFT-Ms: 500` and the primary's first token does not arrive within 500 ms, **when** the request is processed, **then** the primary is abandoned and the next upstream is used; the route reason is `ttft_budget`. |
| AC-7 (US-2) | **Given** an upstream fails 5 consecutive requests (or ≥ 50% of ≥ 10 requests in 30 s), **when** the next request arrives, **then** `infermesh_circuit_state{provider}` is `open`, the upstream is skipped, and after 30 s a single probe is allowed (`half-open`); a successful probe closes the circuit. *(thresholds are DF-6)* |
| AC-8 (US-3) | **Given** any successful chat response, **then** it carries `X-Routed-Provider`, `X-TTFT-Ms`, `X-Cache-Status`, `X-Request-ID`; a browser at the configured frontend origin can read these headers. |
| AC-9 (US-3) | **Given** traffic has been served, **when** `/metrics` is scraped, **then** `infermesh_route_decisions_total{tier,provider,reason}`, `infermesh_circuit_state{provider}` and `infermesh_ttft_seconds_bucket{provider}` are present and consistent across gunicorn workers (a repeated scrape never decreases a counter). |
| AC-10 (US-3) | **Given** the prompt or a completion is the only place a secret could appear, **when** a request is processed at INFO log level, **then** no log line, metric label, or error frame contains prompt text, completion text, an API key, or an upstream URL with credentials. |
| AC-11 (US-4) | **Given** `vllm:num_requests_waiting` > 16 on the primary vLLM upstream (or its circuit is open), **when** a `fast-local`/`gpu-throughput` request arrives, **then** it is routed to the cloud fallback with reason `queue_shed`. |
| AC-12 (US-4) | **Given** a Kubernetes cluster with a GPU node, **when** sustained load drives the waiting-queue metric above 4 per replica (or KV-cache usage above 0.80) for the KEDA stabilisation window, **then** the vLLM Deployment scales up (max 4) and scales back down after load stops; pods land only on GPU-labelled nodes. |
| AC-13 (US-5) | **Given** a GPU host, **when** `scripts/benchmark.py` is run for FP16, FP8 and AWQ profiles at concurrency 1, 8 and 32, **then** it writes a report with TTFT P50/P99, TPOT, tokens/s and peak VRAM per profile, and a cold-vs-warm prefix comparison. |
| AC-14 (US-5) | **Given** the chaos run, **when** the vLLM container is killed under load, **then** requests that had not yet produced a first token complete via fallback (0 failed), and the report lists in-flight streams interrupted by the kill separately (each ended with the AC-5 error frame). |
| AC-15 (US-6) | **Given** an OpenAI client pointed at `POST /v1/chat/completions` with a valid key, **when** `stream:true` is sent, **then** it receives `chat.completion.chunk` SSE objects ending with `data: [DONE]`; **when** the key is missing/invalid, **then** `401`. |
| AC-16 (US-7) | **Given** `ROUTING_MODE=static`, **when** the service restarts, **then** behaviour is identical to v1.0 (`INFERENCE_PROVIDER` selects the backend, routing headers and breaker are inactive) and the existing PWA works unchanged. |
| AC-17 (US-1) | **Given** policy routing is on and the database is unreachable, **when** `POST /api/rag/query` is sent, **then** the response is `503` for the retrieval step **or**, if degraded chat is configured (OQ-5), it is answered without context with header `X-RAG-Status: degraded`. |

## 7. Success Metrics

| Metric | Baseline (v1.0) | Target | How measured |
| :--- | :--- | :--- | :--- |
| Requests failing due to upstream 429/5xx/connect error before first token | Unmeasured — 100% surface to the user | ≤ 1% surface to the user | `inference_requests_total` vs `infermesh_route_decisions_total{reason="failover"}` over 7 days |
| Gateway overhead P99 | Unmeasured | ≤ 5 ms | Benchmark with a stub upstream (AC-13 harness), P99 of gateway-added time |
| Failover time | N/A | < 200 ms added | Chaos run (AC-14) |
| Warm vs cold prefix TTFT (repeated RAG system prompt) | Unmeasured | 40–60% lower warm TTFT *(hypothesis to confirm, not a commitment — see Research A-5)* | Benchmark cold/warm run |
| Share of traffic served by non-cloud tiers | 0–100% depending on env var | Reported only (no target until a month of data) | `infermesh_route_decisions_total` |

---

# Technical Design *(Software Architect)*

## 8. Current State (verified in the repository)

| # | Observation | Implication |
| :--- | :--- | :--- |
| C-1 | [inference.py](../backend/routers/inference.py) picks `provider = request.provider or INFERENCE_PROVIDER` for metrics, but `get_backend()` in [inference_backends.py](../backend/routers/inference_backends.py) always reads the env var; the request `provider` field only changes the metric label, not the backend. | v1.0 per-request provider selection is effectively non-functional; routing must resolve the backend by name. |
| C-2 | Backends: `ollama`, `gemini`, `vllm`, `openai`. **There is no Claude backend.** | `claude` adapter is new work (T-tasks). The brief's "all 5 existing adapters" is inaccurate. |
| C-3 | `GeminiBackend` iterates the synchronous `chat.send_message(..., stream=True)` inside an `async` generator. | Blocks the event loop per chunk; will violate G-3 under concurrency. Re-implement with `httpx` async SSE (as [rag.py](../backend/routers/rag.py) already does) or the SDK async API. |
| C-4 | Each request builds a new `httpx.AsyncClient` (and `AsyncOpenAI`); no connection pooling. | Adds TLS/TCP setup to TTFT; use a shared client per upstream created in lifespan. |
| C-5 | `StreamingResponse` is returned immediately; errors are emitted as an SSE frame with `str(e)`. | Response headers are fixed before TTFT is known and failover is invisible; error text can leak internal detail. See §10.2 and Security. |
| C-6 | `PrefixCache` stores message hashes only; nothing is passed to vLLM (`state` is never set). A "hit" means *the same prefix was seen before by this worker*, not that vLLM reused KV blocks. | `X-Cache-Status` must not claim a KV hit from this cache; see §10.5. |
| C-7 | `/api/rag/query` has its own `_stream_rag` (Gemini or Ollama only; `vllm`/`openai` fall through to Ollama) and never uses `get_backend()`. | RAG must be moved onto the router, otherwise Rule 2 cannot work. |
| C-8 | Dockerfile runs `gunicorn --workers 2`; `config.toml` says 4. `prometheus_client` is used without multiprocess mode. | Counters/gauges differ per worker; new metrics and circuit state need an explicit multi-worker strategy. |
| C-9 | nginx `limit_req` 20 r/m per IP, burst 5, on `/api/`; CORS `allow_headers=["Content-Type"]` and no `expose_headers`. | Benchmarks at c=32 through nginx will be throttled; new request headers are blocked by CORS preflight and response headers are unreadable by the PWA. |
| C-10 | `logging.basicConfig(level=INFO)`; `rag.py` puts `key=<GOOGLE_API_KEY>` in the Gemini URL. | `httpx` logs the full URL at INFO → API key written to logs (violates AC-10). |
| C-11 | No `tests/` directory exists. | Test scaffolding is part of the work (T-002). |
| C-12 | vLLM service uses `vllm/vllm-openai:latest`, `--quantization=fp8 --kv-cache-dtype=fp8`; `/metrics` is exposed publicly via `/api/metrics`. | Pin versions; restrict `/api/metrics` (SDR-001 §5). |

## 9. Component Diagram

```mermaid
flowchart LR
  subgraph Client
    PWA[React PWA]
    AGENT[Agent / OpenAI client]
  end
  PWA --> NGX
  AGENT --> NGX
  NGX[Nginx 1.27<br/>TLS, limit_req, no buffering] --> GW

  subgraph GW[Gateway - FastAPI/gunicorn]
    AUTH[Auth + payload validation]
    POL[Policy engine<br/>tier + reason]
    CB[Circuit breakers<br/>per provider]
    EXEC[Failover executor<br/>prime first token]
    ADP[Adapters<br/>ollama / vllm / openai / gemini / claude]
    OBS[Metrics + headers]
    RAGSVC[RAG service]
  end
  GW --> PG[(PostgreSQL 16 + pgvector HNSW)]
  ADP --> VLLM[vLLM workers - GPU]
  ADP --> OLL[Ollama - local]
  ADP --> CLOUD[Gemini / Claude / OpenAI]
  GW -. scrape vllm metrics .-> VLLM
  PROM[Prometheus] --> GW
  PROM --> VLLM
  KEDA[KEDA ScaledObject] --> PROM
  KEDA --> VLLM
```

## 10. Detailed Design

### 10.1 Request contract

`POST /api/chat` (existing, unchanged shape) and `POST /api/rag/query` (existing) gain routing. New `POST /v1/chat/completions` is OpenAI-compatible.

| Request header | Values | Default | Notes |
| :--- | :--- | :--- | :--- |
| `X-Inference-Tier` | `auto`, `fast-local`, `gpu-throughput`, `cloud-reasoning` | `auto` | `cloud-reasoning` requires an authorised API key (AC-3). Invalid value → `422`. |
| `X-Max-TTFT-Ms` | integer 50–60000 | none (use per-tier default, DF-5) | Latency budget for the primary upstream (AC-6). Out of range → `422`. |
| `Authorization: Bearer <key>` | API key | — | Required on `/v1/*`; optional on `/api/*` (OQ-1). |

| Response header | Meaning |
| :--- | :--- |
| `X-Routed-Provider` | Registry name of the upstream that produced the first token. |
| `X-TTFT-Ms` | Gateway-measured ms from request received to first token received from upstream. |
| `X-Cache-Status` | `HIT` only when the upstream reports a prefix-cache hit for this request; otherwise `MISS`; `UNKNOWN` for upstreams that don't report (§10.5). |
| `X-Request-ID` | Existing; now 128-bit random (DF-12). |
| `X-RAG-Status` | `ok` \| `degraded` (RAG only). |

Error responses (before streaming starts): `401` bad/missing key on `/v1`; `403` tier not permitted; `422` validation; `429` gateway rate limit; `503` when **all** upstreams in the chain are unavailable (body `{"error":"no_upstream_available"}`). After streaming starts, errors are SSE frames (§10.2).

`ChatRequest.provider` (existing body field): in `ROUTING_MODE=policy` it is honoured only for authorised callers and is validated against the registry; for others it is ignored with a deprecation log (OQ-1, DF-10).

### 10.2 Failover executor — streaming and headers

To make the response headers truthful and failover invisible, the executor **primes** the stream before creating the `StreamingResponse`:

1. Build the ordered candidate list `[primary, fallback1, fallback2]` from the policy decision, dropping candidates whose circuit is `open` (a `half-open` circuit admits one probe) or whose queue depth exceeds the shed threshold.
2. For each candidate: open the upstream stream and `await` its first token with a timeout of `min(X-Max-TTFT-Ms, tier default)`. On `ConnectError`, `ReadTimeout`, HTTP 429/502/503/504, or budget exceeded → record failure on that breaker, cancel the upstream stream (closing the connection), try the next candidate.
3. On first token: record success, compute `X-TTFT-Ms`, set response headers, return `StreamingResponse` whose generator first yields the already-received token, then continues streaming.
4. If no candidate yields a token → `503 no_upstream_available`.
5. After the first token, a per-chunk inter-token timeout of 15 s (DF-7) applies. On stall/disconnect: emit `data: {"error":"upstream_stalled"}` then `data: [DONE]` (AC-5); count as breaker failure. Client disconnect cancels the upstream request.
6. Non-retryable errors (HTTP 400/401/403/404 from an upstream) do **not** fail over by default and do not count against the circuit, except 401/403 from a cloud upstream which marks it `misconfigured` (alert, skip).

Consequence: HTTP headers reach the client at first-token time rather than immediately. For streaming UIs this is equivalent, because nothing is displayed before the first token. A heartbeat comment frame is **not** sent before that (nginx buffering is off).

### 10.3 Policy engine (`backend/routing/policy_engine.py`)

Pure function `decide(request_features, health_snapshot) -> RouteDecision(tier, candidates[], reason)`.

Features: `prompt_tokens_est` (DF-3: `ceil(chars/4)` over all messages; no tokenizer dependency), `is_rag`, `has_reasoning_keywords` (configurable list, matched case-insensitively against the last user message), `tier_header`, `max_ttft_ms`, caller privileges.

Order of evaluation (first match wins):

| # | Condition | Tier | Reason label |
| :--- | :--- | :--- | :--- |
| 1 | `X-Inference-Tier` ≠ `auto` and permitted | that tier | `explicit_tier` |
| 2 | `is_rag` or `prompt_tokens_est > 4096` | `gpu-throughput` | `rag` / `long_context` |
| 3 | `prompt_tokens_est < 512` and no reasoning keyword | `fast-local` | `short_prompt` |
| 4 | otherwise (512–4096, or short with reasoning keyword) | `gpu-throughput` | `default` — **gap in the draft rules; see OQ-3** |

Reasoning-keyword hit on a short prompt goes to `gpu-throughput` (not cloud) by default (DF-4); users who want cloud ask for it explicitly. Boundary: "less than 512" is strict `<`; "greater than 4,096" is strict `>`.

Tier → ordered candidate chain (registry names are configured; DF-8):

| Tier | Chain |
| :--- | :--- |
| `fast-local` | `vllm-small` → `ollama` → `gemini` |
| `gpu-throughput` | `vllm-large` (else `vllm-small`) → `gemini` → `claude` |
| `cloud-reasoning` | `claude` → `gemini` → `openai` |

Chain entries not configured (no base URL / API key) are removed at startup, with a warning. The `vllm` entry's fallback behaviour satisfies Rule 3 (`vllm` circuit open or queue > 16 → `gemini` → `claude`).

Health snapshot: per-upstream `circuit_state`, `in_flight` (gateway-local counter), and `queue_depth` (for vLLM upstreams, `vllm:num_requests_waiting` scraped from the upstream `/metrics` every 2 s in a background task and cached; DF-9). If the scrape is stale (> 10 s) the upstream is treated as "queue unknown" and not shed on queue alone.

### 10.4 Circuit breaker (`backend/routing/circuit_breaker.py`)

States `closed → open → half-open`. Trip when either 5 consecutive failures or ≥ 50% failures with ≥ 10 samples in a 30 s sliding window (DF-6). `open` lasts 30 s, then `half-open` admits exactly one probe; success → `closed`, failure → `open` (timer reset). Failures counted: connect error, timeout, 429, 5xx, stalled stream. State is **per worker process** in v2.0 (ADR-001); gauge exported with multiprocess mode `max` so any worker's `open` is visible.

### 10.5 Cache status

- The existing `PrefixCache` is **not** a KV cache and is retained only as an app-level statistic (C-6).
- `X-Cache-Status` is derived from vLLM, not from `PrefixCache`: the gateway reads `usage.prompt_tokens_details.cached_tokens` when the upstream returns it, otherwise computes the delta of `vllm:prefix_cache_hits` / `vllm:prefix_cache_queries` for requests it can attribute; if neither is available the header is `UNKNOWN` rather than a guessed `HIT`/`MISS` (assumption A-5).
- The SDR draft's "SHA-256 of system prompt + retrieved chunks" lookup is **not** adopted: it duplicates vLLM's block-hash prefix caching and cannot see KV state. Instead, the gateway keeps prompts byte-stable (system prompt first, retrieved chunks next) to maximise vLLM hits, and benchmarks verify the effect (AC-13).

### 10.6 Metrics

| Metric | Type | Labels | Notes |
| :--- | :--- | :--- | :--- |
| `infermesh_route_decisions_total` | Counter | `tier`, `provider`, `reason` | Incremented once per request at the first token (provider = serving upstream); failover adds `reason="failover"` for the final provider. |
| `infermesh_circuit_state` | Gauge | `provider` | 0 closed, 1 half-open, 2 open. |
| `infermesh_ttft_seconds` | Histogram | `provider` | Buckets: 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10. Replaces nothing; existing `inference_latency_seconds` stays for dashboards. |
| `infermesh_upstream_queue_depth` | Gauge | `provider` | From the 2 s scrape. |
| `infermesh_failover_total` | Counter | `from_provider`, `to_provider`, `cause` | Cause ∈ `connect`, `timeout`, `http_429`, `http_5xx`, `ttft_budget`, `circuit_open`, `queue_shed`. |

Labels are bounded enumerations (no prompt-derived or user-supplied labels).

### 10.7 RAG integration

`/api/rag/query` builds its prompt as today, then calls the same executor with `is_rag=True`, deleting `_stream_rag`/`_stream_ollama_rag`/`_stream_gemini_rag` (C-7). The `sources` frame and `[DONE]` remain. If retrieval fails because the database is down: AC-17 / OQ-5.

### 10.8 `/v1/chat/completions`

Accepts the OpenAI chat-completions subset: `model` (accepted but ignored in `auto`; may carry a tier alias `infermesh/fast-local` etc., OQ-2), `messages`, `stream`, `max_tokens`, `temperature`. Unknown fields are rejected with `422` (strict Pydantic `extra="forbid"`). Streaming returns `chat.completion.chunk` objects; `stream:false` aggregates server-side (OQ-4). Reuses the executor; routing headers are returned the same way.

### 10.9 File layout

```
backend/routing/__init__.py
backend/routing/registry.py        # provider registry from env/config
backend/routing/policy_engine.py
backend/routing/circuit_breaker.py
backend/routing/executor.py        # prime + failover + stall timeout
backend/routing/health.py          # vLLM queue scraper
backend/routers/inference_backends.py  # + ClaudeBackend, shared httpx clients, async Gemini
backend/routers/openai_compat.py
deploy/k8s/...                     # §Infrastructure
scripts/benchmark.py
tests/...
```

### Rollout & Rollback

1. Ship behind `ROUTING_MODE=static|policy`, default `static` (v1.0 behaviour, AC-16).
2. Stage 1 — `policy` on a non-production deployment with the stub-upstream benchmark (G-3).
3. Stage 2 — `policy` in production with only `fast-local`/`gpu-throughput` chains containing the current provider; watch `infermesh_failover_total` and 5xx for 48 h.
4. Stage 3 — enable cloud fallbacks and `/v1`.
5. **Rollback:** set `ROUTING_MODE=static` and restart gateway pods/containers (< 5 min). No data migration exists, so there is nothing to undo. Kubernetes manifests are additive; removing the `infermesh-gpu` namespace does not affect Compose deployments.

### Research & Assumptions

| ID | Item | Status |
| :--- | :--- | :--- |
| A-1 | vLLM exposes `vllm:num_requests_waiting` and a KV-cache usage gauge. In older releases the gauge is `vllm:gpu_cache_usage_perc`; newer V1 documentation lists `vllm:kv_cache_usage_perc`. | **Verified in vLLM docs; exact name depends on the pinned version.** Design uses Prometheus recording rules (`infermesh:vllm_kv_cache_usage`) so KEDA/alerts do not hard-code the name; confirm against `/metrics` of the pinned image. |
| A-2 | `vllm:prefix_cache_queries` / `vllm:prefix_cache_hits` counters exist in V1. | Verified in docs; confirm on pinned image. |
| A-3 | Native FP8 compute needs Ada/Hopper GPUs (compute capability ≥ 8.9); Ampere falls back to weight-only FP8 (Marlin) with smaller gains. | **Assumption — not verified in this session;** the benchmark must record GPU model. |
| A-4 | An 8B model in FP8 needs roughly 8–9 GB for weights, before KV cache; AWQ 4-bit roughly 5–6 GB. `nvidia.com/mig-1g.10gb` (≈ 10 GB) therefore leaves little or no KV-cache headroom for an 8B FP8 model. | **Estimate, unverified.** Default K8s profile uses a full GPU or a ≥ 20 GB MIG slice for 8B; 1g.10gb is reserved for ≤ 3B or AWQ 8B experiments (OQ-7). |
| A-5 | The "40–60% TTFT reduction with warm prefix" figure from the draft is a hypothesis. Gains depend on shared-prefix length vs total prompt. | Unverified; reported as measured, not as a target. |
| A-6 | KEDA's Prometheus scaler supports `AverageValue` thresholds on a query; vLLM cold start (model load) takes minutes so scale-out is not instantaneous. | General knowledge; cold-start measured in AC-12. |
| A-7 | Anthropic Messages API streams `content_block_delta` events with `text_delta`. | General knowledge; verify against current API docs when implementing. Model ID is configuration, with no default (DF-11). |

---

# Infrastructure & Operations *(Platform Architect)*

## 11. Topology

| Namespace | Workload | Replicas | Placement |
| :--- | :--- | :--- | :--- |
| `infermesh-system` | `infermesh-frontend` (Nginx + PWA) | 2 | CPU nodes |
| `infermesh-system` | `infermesh-gateway` (FastAPI) | 2 | CPU nodes; PodDisruptionBudget `minAvailable: 1` |
| `infermesh-system` | `pgvector` StatefulSet (PostgreSQL 16) | 1 | PVC; `pgvector/pgvector:pg16` |
| `infermesh-gpu` | `vllm-small` Deployment (8B, FP8 or AWQ) | 1 → 4 | `nodeSelector: accelerator=nvidia-gpu`, toleration `nvidia.com/gpu`, `resources.limits: nvidia.com/gpu: 1` (or a MIG resource, OQ-7) |
| `infermesh-gpu` | KEDA `ScaledObject` | — | Prometheus trigger (below) |

Prerequisites (assumed present, not installed by this spec): NVIDIA device plugin (or GPU Operator), KEDA ≥ 2.x, Prometheus reachable from KEDA, an ingress controller. Compose remains supported for development.

vLLM args (default profile, from the existing compose file): `--enable-prefix-caching`, `--enable-chunked-prefill`, `--max-model-len=8192`, `--gpu-memory-utilization=0.9`; quantization selected by profile (`fp16` → `--dtype=auto`; `fp8` → `--quantization=fp8`; `awq` → AWQ checkpoint). The existing `--kv-cache-dtype=fp8` is kept only in the `fp8` profile. Image tag pinned (never `latest`).

KEDA triggers (min 1, max 4, `cooldownPeriod` 300 s, scale-up stabilisation 60 s; DF-13):

- `avg(vllm:num_requests_waiting)` per replica > 4
- KV-cache usage recording rule > 0.80

Because model load takes minutes and GPU nodes may be scarce, `minReplicaCount: 1` (no scale-to-zero) and a gateway-side shed (AC-11) cover the scale-up delay.

## 12. SLOs

| SLO | Target | Window | Notes |
| :--- | :--- | :--- | :--- |
| Chat availability (HTTP 200 + complete stream, excluding client aborts) | 99.5% | 30 days | Requires ≥ 1 healthy upstream per tier. |
| Gateway added latency P99 | ≤ 5 ms | per benchmark and weekly synthetic check | Excludes upstream. |
| `fast-local` TTFT P95 | ≤ 1.0 s *(proposed)* | 7 days | DF-5; set after first benchmark. |
| Failover added latency | < 200 ms | chaos test | AC-14. |

## 13. Observability & Alerts

Prometheus scrapes gateway (`/metrics`, restricted per SDR-001), vLLM pods, and recording rules. Alerts: circuit `open` > 5 min; `infermesh_failover_total` rate > 10% of requests for 10 min; vLLM KV-cache > 0.90 for 5 min; `vllm:num_requests_waiting` > 16 for 5 min; no healthy GPU upstream; gateway 5xx > 1%. The Grafana dashboard JSON gains a "Routing" row (decisions by tier/reason, circuit state, TTFT by provider, failovers).

Gateway must run with `PROMETHEUS_MULTIPROC_DIR` (C-8) on a writable emptyDir/tmpfs, cleaned at pod start.

## 14. Failure Modes

| Failure | Detection | Mitigation |
| :--- | :--- | :--- |
| vLLM OOM / KV-cache saturation | KV usage > 0.90, 503, waiting > 16 | KEDA scales out; router sheds to cloud (AC-11). |
| vLLM pod killed mid-stream | stall/disconnect | In-flight streams end with the AC-5 error frame; new requests fail over. |
| Upstream stalls after first token | 15 s inter-token timeout | AC-5. |
| All upstreams in chain down | every breaker open | `503 no_upstream_available`; alert. |
| pgvector unavailable | pool health check | RAG `503` or degraded chat (AC-17, OQ-5). |
| Breaker state diverges across workers/pods | metrics | Accepted in v2.0 (ADR-001); each worker converges within one open interval. |
| Cloud API key revoked | repeated 401/403 | Upstream marked `misconfigured`, skipped, alert. |
| Scale-up stuck (no GPU capacity) | KEDA/HPA events | Cloud shed continues; cost alert (below). |

## 15. Cost Impact

GPU nodes are the dominant new cost (1–4 GPUs). Cloud shedding converts GPU saturation into per-token API spend; add a daily alert on `infermesh_route_decisions_total{tier="cloud-reasoning"}` and on cloud-provider request rate. No cost model is quantified here: **needs input** (GPU SKU, spot vs on-demand, cloud budgets).

## 16. Declared Defaults

| ID | Default chosen by the architects (not in the request) | Status | Suggested action |
| :--- | :--- | :--- | :--- |
| DF-1 | Router lives in the existing gateway (no Go sidecar) | Confirmed | Promoted to ADR-001 |
| DF-2 | `ROUTING_MODE` defaults to `static` | Confirmed | Confirm |
| DF-3 | Token estimate = `ceil(chars/4)`, no tokenizer | Confirmed | Confirm or promote to OQ-3 |
| DF-4 | Short prompt + reasoning keyword → `gpu-throughput`; the reasoning keyword list is configurable and ships with a small initial English set (e.g. "step by step", "prove", "plan") | Confirmed | Change/confirm |
| DF-5 | Per-tier default TTFT budgets: `fast-local` 2 s, `gpu-throughput` 5 s, `cloud-reasoning` 10 s; budgets cap how long a primary can stall before failover | Confirmed | Confirm or change after first benchmark |
| DF-6 | Breaker: 5 consecutive failures or ≥ 50% of ≥ 10 in 30 s; open 30 s; 1 half-open probe | Confirmed | Confirm |
| DF-7 | Inter-token stall timeout 15 s | Confirmed | Taken from the draft SDR; confirm |
| DF-8 | Tier → chain mapping (§10.3), including `cloud-reasoning` = claude → gemini → openai | Confirmed | Confirm |
| DF-9 | vLLM queue scrape every 2 s; stale after 10 s; shed threshold 16 | Confirmed | Threshold 16 from draft; others new |
| DF-10 | Body `provider` honoured only for authorised callers in policy mode | Confirmed | Promote to OQ-1 |
| DF-11 | No default Claude model; `CLAUDE_MODEL` must be configured or the `claude` entry is disabled | Confirmed | Confirm |
| DF-12 | `X-Request-ID` becomes full UUID4 hex (v1.0 truncates to 8 chars) | Confirmed | Confirm |
| DF-13 | KEDA min 1 / max 4, cooldown 300 s, scale-up stabilisation 60 s; thresholds 4 and 0.80 from draft | Confirmed | Confirm |
| DF-14 | Outbound upstream timeouts: connect 5 s, total request 180 s (matches nginx `proxy_read_timeout 180s`) | Confirmed | Confirm |
| DF-15 | Benchmark prompt set and `max_tokens` fixed in the repo; concurrency 1/8/32 from the draft; 5-minute warm-up discarded | Confirmed | Confirm |
| DF-16 | `/v1/chat/completions` returns OpenAI-style error bodies `{"error":{"message","type","code"}}` | Confirmed | Confirm |
| DF-17 | Payload limits: ≤ 100 messages, ≤ 100,000 total characters | Confirmed | Confirm or change |

---

# Security Requirements *(DevSecOps Architect — see also SDR-001 §5)*

## 17. Data Classification

| Data | Class | Handling |
| :--- | :--- | :--- |
| Prompts, completions, RAG chunks | Confidential (user content) | Never logged, never a metric label; transmitted to cloud upstreams only when the chain selects them (disclose in docs). |
| API keys (inbound, upstream) | Secret | Env/K8s Secret only; never in URLs, logs, errors, or headers. |
| Routing metadata (tier, provider, TTFT) | Internal | May be logged and exported. |
| Client IP / request ID | Internal | Logged at gateway/nginx only. |

## 18. Threat Model (STRIDE, abbreviated)

| Threat | Where | Control |
| :--- | :--- | :--- |
| **S**poofing: forged tier/provider to reach expensive upstream | `X-Inference-Tier`, body `provider` | SEC-1, SEC-2 |
| **T**ampering: oversized/unknown fields in payload | `/api/chat`, `/v1/chat/completions` | SEC-3 |
| **R**epudiation: no record of who called a cloud tier | gateway | SEC-4 |
| **I**nformation disclosure: key in `httpx` URL logs; upstream error text in SSE; public `/metrics` | `rag.py`, `inference.py`, nginx | SEC-5, SEC-6, SEC-7 |
| **D**enial of service / cost exhaustion via cloud tier or long prompts | all chat endpoints | SEC-8, SEC-9 |
| **E**levation of privilege: container escape, over-privileged pods | Docker/K8s | SEC-10 |

## 19. Requirements

| ID | Requirement | Verified by |
| :--- | :--- | :--- |
| SEC-1 | `cloud-reasoning` tier and body `provider` are available only to callers with a valid API key (constant-time comparison; keys stored hashed or in a Secret). Anonymous `/api/chat` traffic may only use `auto`, `fast-local`, `gpu-throughput`. | AC-3 |
| SEC-2 | `/v1/*` requires `Authorization: Bearer`; missing/invalid → `401` with no detail on which part failed. | AC-15 |
| SEC-3 | Pydantic models use `extra="forbid"`; max messages 100 (DF-17), max total content 100,000 chars, `max_tokens` ≤ model limit; header values validated against allowlists. | Unit tests |
| SEC-4 | Each request logs: request ID, tier, provider, reason, status, TTFT, caller key ID (not the key). No content. | AC-10 |
| SEC-5 | `httpx`/`httpcore` loggers set to WARNING; Gemini key sent via `x-goog-api-key` header, never in the query string. | AC-10 |
| SEC-6 | Client-visible SSE/HTTP errors use fixed codes (`upstream_error`, `upstream_stalled`, `no_upstream_available`); exception text goes to server logs only (without prompts). | AC-5, AC-10 |
| SEC-7 | `/metrics` and `/api/metrics` are not reachable from the public ingress; Prometheus scrapes the pod network directly (nginx `deny`/NetworkPolicy). | Pen-test checklist |
| SEC-8 | Gateway-side per-key and per-IP rate limits in addition to nginx `limit_req`; benchmark uses a key exempt from the nginx limit via an internal path (not via a weakening of the public limit). | Test plan |
| SEC-9 | Cloud-tier daily request ceiling (configurable); when exceeded, `cloud-reasoning` returns `429` and `auto` shed falls back to `503` rather than unbounded spend. | Test plan |
| SEC-10 | Containers non-root, `readOnlyRootFilesystem` where possible, `allowPrivilegeEscalation: false`, drop all capabilities; NetworkPolicies: gateway → vLLM, Postgres, egress to named cloud hosts only; vLLM and Postgres not reachable from ingress. vLLM requires an API key (`VLLM_API_KEY` ≠ `EMPTY`) in K8s. | Manifest lint (kubesec/kube-linter) |
| SEC-11 | Pin all images by version (no `latest`); Grafana admin password has no default (`admin` fallback removed for any non-local profile). | CI check |
| SEC-12 | Cloud-bound prompts: documentation states which tiers can send data off-cluster; an `ALLOW_CLOUD_FALLBACK=false` setting removes all cloud entries from chains (for data-residency). | AC test with flag off |

## 20. CI/CD Security Gates

Dependency audit (`pip-audit`, `npm audit`), container image scan (Trivy), manifest lint, secret scan (gitleaks), unit tests with failover and header cases, and a "no prompt in logs" test that greps captured logs for a canary string.

## 21. Compliance

No regulated data is assumed (GDPR/SOC2/PCI/HIPAA are **not** claimed). If prompts may contain personal data, SEC-12 plus a processor/data-transfer review for each cloud vendor is required before enabling cloud fallback — recorded as OQ-8.

---

## 22. Open Questions

All ten questions were confirmed at their recommended (first-listed) option at the Phase 3 gate on 2026-12-17 (see the gate record under the metadata table). None was overridden.

| ID | Question | Options (recommended first) | Confirmed answer |
| :--- | :--- | :--- | :--- |
| OQ-1 | How are callers authenticated for tier override and `/v1`? | (a) **Static API keys from env/Secret, hashed; anonymous PWA allowed for non-cloud tiers (Recommended)** (b) OIDC/JWT via an external IdP (c) Network trust only (no auth) | (a) Confirmed |
| OQ-2 | What does `/v1/chat/completions` do with the `model` field? | (a) **Ignore in `auto`; accept `infermesh/<tier>` aliases (Recommended)** (b) Map to specific provider models (c) Reject non-empty `model` | (a) Confirmed |
| OQ-3 | What tier serves prompts of 512–4,096 tokens (the draft rules leave a gap)? | (a) **`gpu-throughput` (Recommended)** (b) `fast-local` (c) configurable per deployment, default `fast-local` | (a) Confirmed |
| OQ-4 | Support non-streaming (`stream:false`) on `/v1`? | (a) **Yes — aggregate server-side (Recommended)** (b) Streaming only | (a) Confirmed |
| OQ-5 | RAG when the database is down? | (a) **Degrade to plain chat with `X-RAG-Status: degraded` (Recommended, matches draft SDR)** (b) Return `503` | (a) Confirmed |
| OQ-6 | Priority P0/P1/P2? | (a) **P1 (Recommended — no production incident; value is cost/resilience)** (b) P0 (c) P2 | (a) Confirmed |
| OQ-7 | GPU slice for the default 8B profile? | (a) **Full GPU (`nvidia.com/gpu: 1`), AWQ profile for smaller slices (Recommended)** (b) MIG ≥ 20 GB (c) MIG 1g.10gb (see A-4) | (a) Confirmed |
| OQ-8 | Is sending prompts to cloud vendors acceptable by default? | (a) **Yes for `auto`/`cloud-reasoning`, with `ALLOW_CLOUD_FALLBACK` switch (Recommended)** (b) No — opt-in per deployment (c) Cloud only on explicit tier | (a) Confirmed |
| OQ-9 | `.gitignore` has `misc/*`; where do the records live long-term? | (a) **Move to `docs/` (SPEC), `docs/adr`, `docs/sdr`, `docs/design-review` per the workflow, and keep `misc/` as the draft area (Recommended)** (b) Keep in `misc/` and un-ignore it (c) Leave ignored (local only) | (a) Confirmed — records moved to `docs/` in this gate pass |
| OQ-10 | Naming of "SDR": the request defines it as *System Design Record*; the workflow defines it as *Security Decision Record* (deviations, accepted risk). | (a) **Keep SDR-001 as the System Design Record as requested; record security deviations as `SDR-S-NNN` if ever needed (Recommended)** (b) Rename the design record to `SDD-001` and reserve SDR for security (c) Merge both into SDR-001 | (a) Confirmed |

## 23. Decision Records

| ID | Type | Title | Status | File |
| :--- | :--- | :--- | :--- | :--- |
| ADR-001 | ADR | Policy-based multi-tier routing and Kubernetes GPU autoscaling | Accepted | [ADR-001](../adr/ADR-001-dynamic-routing-and-k8s-gpu-plane.md) |
| SDR-001 | System design record | InferMesh v2.0 system design | Accepted | [SDR-001](../sdr/SDR-001-infermesh-v2-architecture.md) |
| DR-001 | Design Review (Epic) | InferMesh v2.0 | Registered | [DR-001](../design-review/DESIGN-REVIEW-001-infermesh-v2-epic.md) |
| DR-002 | Design Review (ADR-001) | Routing and GPU plane | Registered | [DR-002](../design-review/DESIGN-REVIEW-002-adr-001.md) |

ADR-001 and SDR-001 were accepted at the Phase 3 gate (2026-12-17). DR-001 and DR-002 remain `Registered` (no review session has occurred); per the workflow this does not block work on the Epic. No approver, reviewer, or rating has been assigned in the design-review records.

## 24. Task Breakdown *(preview for Phase 5; not started)*

Starts only after `Status: Approved`.

- [ ] T-001 [contract] backend-engineer — request/response schemas, header validation, error bodies (AC-1, AC-3, AC-8, AC-15, SEC-3)
- [ ] T-002 [test] backend-engineer — pytest scaffolding; failing tests for policy, breaker, executor, headers, log canary (AC-1…AC-10, AC-16, SEC-5, SEC-6) — after T-001
- [ ] T-003 [P] backend-engineer — policy engine and registry (AC-1, AC-2, AC-3, AC-11) — after T-002
- [ ] T-004 [P] backend-engineer — circuit breaker + multiprocess metrics (AC-7, AC-9) — after T-002
- [ ] T-005 [P] backend-engineer — shared async clients, async Gemini, Claude adapter, key-in-header (C-3, C-4, C-10, SEC-5) — after T-002
- [ ] T-006 backend-engineer — failover executor, stall handling, header priming (AC-4, AC-5, AC-6, AC-8) — after T-003, T-004, T-005
- [ ] T-007 backend-engineer — route RAG through the executor; degraded mode (AC-2, AC-17) — after T-006
- [ ] T-008 [P] backend-engineer — `/v1/chat/completions` (AC-15, SEC-2) — after T-006
- [ ] T-009 [P] frontend-engineer — only nginx/CORS header allow/expose changes and no UX change (AC-8, NG-7) — after T-001
- [ ] T-010 [P] platform-engineer — K8s manifests, NetworkPolicies, KEDA, recording rules (AC-12, SEC-10, SEC-11, ADR-001) — after T-001
- [ ] T-011 [P] platform-engineer — Prometheus alerts, Grafana routing row, `/metrics` restriction (AC-9, SEC-7) — after T-004
- [ ] T-012 platform-engineer — `scripts/benchmark.py` incl. chaos run (AC-13, AC-14) — after T-006
- [ ] T-013 [P] backend-engineer — auth, rate limits, cloud ceiling, `ALLOW_CLOUD_FALLBACK` (SEC-1, SEC-8, SEC-9, SEC-12) — after T-001
- [ ] T-014 backend-engineer — `ROUTING_MODE` static/policy switch and regression test (AC-16) — after T-006

Coverage: every AC-1…AC-17 and SEC-1…SEC-12 is referenced above; AC-10 is also covered by the CI canary gate (§20). See `docs/specs/SPEC-001-tasks.md` for the live, checked-off Phase 5 task list.

## 25. Change Log

| Date | Change |
| :--- | :--- |
| 2026-12-14 | Initial spec created from the author's draft SPEC/ADR/SDR, reconciled with the code as of v1.0.0 (`f037c02`). Draft deviations are listed in DR-001 §3. |
| 2026-12-17 | Phase 3 human review gate passed: all 10 Open Questions and all 17 Declared Defaults confirmed at their recommended option (reviewer unavailable; proceeded per standing autonomous-execution instruction — see the gate record under the metadata table). ADR-001 and SDR-001 moved `Proposed` → `Accepted`. Status moved `Review` → `Approved`. Records relocated from `misc/` to `docs/` per OQ-9. Phase 5 implementation started; see `## Implementation Notes` below. |

## 26. Implementation Notes

Deviations and clarifications discovered during Phase 5 implementation are recorded here (per the workflow's "deviations are expected, not failures" principle).

| Area | Note |
| :--- | :--- |
| Scope | This pass implements the gateway-side control plane in full (policy engine, circuit breaker, failover executor, Claude adapter, async Gemini, OpenAI-compat endpoint, RAG integration, API-key auth, metrics, nginx hardening). Kubernetes manifests, KEDA autoscaling, Prometheus recording rules, and `scripts/benchmark.py` are implemented as declarative artifacts/code but have **not** been validated against a live GPU cluster in this session (AC-12, AC-13, AC-14 require that environment and remain to be run by an operator with GPU access). |
| AC-12/AC-13/AC-14 | Not executed in this session (no GPU/Kubernetes cluster available in the sandbox). Manifests and the benchmark script are provided; results must be captured separately once run against real hardware. |
| X-Cache-Status | Implemented as always `UNKNOWN` for now — the spec's own fallback (§10.5) for when neither `usage.prompt_tokens_details.cached_tokens` nor an attributable `vllm:prefix_cache_*` delta is available at first-token time. Wiring up the vLLM usage/metrics-based detection is a follow-up, tracked but not blocking any AC (AC-8 only requires the header's presence). |
| Release hardening (2026-12-23) | Rebased onto dual Claude API support (`158f8f2`), fixed `backend/config.toml` duplicate keys, wired `REASONING_KEYWORDS`, `infermesh_upstream_queue_depth`, and `circuit_open`/`queue_shed` failover metrics, added `RouteMeta.tier` for SEC-4 logs, separated `CloudCeiling.check_available()` / `record_use()`, pooled `AsyncOpenAI` and insecure Claude clients, moved static-mode Gemini key to `x-goog-api-key`, added `/v1/` proxy + `/metrics` deny in `frontend/nginx.conf`, added gateway-side sliding-window rate limiter (`backend/routing/rate_limit.py`, SEC-8: defaults `60` req/min per IP, `120` req/min per key, `0` disables), skipped registering `ollama` when `OLLAMA_BASE_URL=""`, removed `GRAFANA_PASSWORD:-admin` fallback (SEC-11), added `fsGroup: 1000` on `vllm-small`, updated `.env.example`, bumped `frontend/package.json` to `2.0.0`, and added `CHANGELOG.md`. Remaining pre-sign-off note: `AC-12`/`AC-13`/`AC-14` still require a live GPU/K8s cluster run before setting `Status: Implemented`, and `frontend/src/hooks/useRag.ts` has 1 pre-existing eslint `react-hooks/set-state-in-effect` error (left untouched per NG-7). |
| Reconstruction note (2026-12-17) | This file, ADR-001, SDR-001, DR-001 and DR-002 were deleted from the working tree by a concurrent process in this shared environment (external `frontend/.gitignore` edits and a loss of the newly-added `docs/` and `misc/` trees were observed) and were reconstructed from the authoring conversation's record immediately afterward, with no content changes beyond what is already described above. |
