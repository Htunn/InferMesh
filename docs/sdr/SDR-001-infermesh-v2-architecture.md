# SDR-001: InferMesh v2.0 System Design

* **Type:** System Design Record *(as requested; note that the spec-driven workflow otherwise uses "SDR" for Security Decision Records — see SPEC-001 OQ-10, confirmed)*
* **Status:** Accepted *(confirmed at the SPEC-001 Phase 3 gate, 2026-12-17)*
* **Date:** 2026-12-14
* **Spec:** [SPEC-001](../specs/SPEC-001-infermesh-v2.md) · **ADR:** [ADR-001](../adr/ADR-001-dynamic-routing-and-k8s-gpu-plane.md)

## 1. End-to-End Request and Failover Flow

1. **Ingress (Nginx 1.27).** Terminates HTTP/TLS, applies `limit_req`, keeps `proxy_buffering off`, forwards `X-Request-ID` (generated if absent), `X-Inference-Tier`, `X-Max-TTFT-Ms`, `Authorization`. Public ingress must not route `/metrics` or `/api/metrics`.
2. **Gateway validation.** Pydantic strict models, header allowlists, API-key check (SEC-1…SEC-3). Rejects before any upstream is contacted.
3. **Context enrichment (RAG only).** `POST /api/rag/query`: `LocalEmbedder` (`all-MiniLM-L6-v2`, 384-dim) embeds the query, then a pgvector HNSW cosine search returns top-k chunks. The prompt is assembled with the system prompt first and the retrieved chunks next so the shared prefix is byte-stable (maximises vLLM prefix-cache reuse). The embedding runs in the gateway process; its latency (the draft's "~5 ms") is to be measured, not assumed, and CPU-bound embedding must run off the event loop (`run_in_executor`) so it does not add to the G-3 overhead.
4. **Policy decision.** Inputs: token estimate, RAG flag, reasoning keywords, tier header, caller privilege, health snapshot (circuit state, in-flight, vLLM queue depth). Output: tier, ordered candidate chain, reason.
5. **Prime-then-stream executor** (SPEC-001 §10.2): try each candidate in order until one yields a first token within its TTFT budget. Connect errors, read timeouts, 429/502/503/504 and budget breaches trip that candidate's breaker and move on — all before any byte is sent to the client.
6. **Response start.** Headers `X-Routed-Provider`, `X-TTFT-Ms`, `X-Cache-Status`, `X-Request-ID` are set; `StreamingResponse` yields the buffered first token and continues.
7. **Normalisation.** Upstream frames (Ollama NDJSON, vLLM/OpenAI SSE, Gemini SSE candidates, Anthropic `content_block_delta`) become `data: "<token>"\n\n` on `/api/*`, or `chat.completion.chunk` frames on `/v1/*`; always terminated by `data: [DONE]`.
8. **After first token.** A 15 s inter-token timeout (DF-7) applies; stall/drop → `data: {"error":"upstream_stalled"}` + `[DONE]`; client disconnect cancels the upstream call.

```mermaid
sequenceDiagram
  participant C as Client
  participant N as Nginx
  participant G as Gateway
  participant V as vLLM
  participant X as Cloud fallback
  C->>N: POST /api/chat (+tier, +budget)
  N->>G: forward
  G->>G: validate, decide, pick chain
  G->>V: stream request
  V--xG: ConnectError / 503 / TTFT budget
  G->>G: breaker(vllm) failure
  G->>X: stream request
  X-->>G: first token
  G-->>N: 200 + X-Routed-Provider: gemini + first token
  N-->>C: SSE stream
  X-->>G: tokens... [DONE]
```

## 2. Kubernetes Topology (`deploy/k8s/`)

| Namespace | Component | Detail |
| :--- | :--- | :--- |
| `infermesh-system` | `infermesh-frontend` | Nginx + PWA, 2 replicas, CPU nodes |
| `infermesh-system` | `infermesh-gateway` | FastAPI, 2 replicas, PDB `minAvailable: 1`, `PROMETHEUS_MULTIPROC_DIR` on emptyDir |
| `infermesh-system` | `pgvector` | StatefulSet, PostgreSQL 16, PVC, HNSW index on `chunks.embedding` |
| `infermesh-gpu` | `vllm-small` | Deployment, pinned image, `nvidia.com/gpu: 1` (OQ-7), `nodeSelector: accelerator=nvidia-gpu`, GPU toleration, model cache PVC, readiness on `/health` |
| `infermesh-gpu` | `ScaledObject` | KEDA Prometheus triggers, min 1 / max 4 |
| `monitoring` | Prometheus rules | Recording rules for vLLM metric names; alerts (SPEC-001 §13) |

NetworkPolicies: ingress → frontend only; frontend → gateway; gateway → vLLM, Postgres, DNS, named cloud egress; Prometheus → gateway and vLLM `/metrics`. All pods non-root with dropped capabilities (SEC-10).

## 3. Failure Modes and Mitigations

| Failure mode | Detection | Mitigation |
| :--- | :--- | :--- |
| vLLM OOM / KV-cache saturation | KV usage > 0.90, 503, waiting > 16 | KEDA scales out; router sheds new traffic to cloud fallback until it drains (reason `queue_shed`). |
| vLLM pod killed | connect error / stalled stream | New requests fail over; in-flight streams end with `upstream_stalled`. |
| Upstream stall mid-response | 15 s inter-token timeout | Structured error frame + `[DONE]`. |
| TTFT budget exceeded | `X-Max-TTFT-Ms` or tier default | Cancel the attempt, next candidate (reason `ttft_budget`). |
| pgvector unavailable | pool/health check | Degrade to plain chat with `X-RAG-Status: degraded` (OQ-5). |
| Prometheus unavailable | KEDA errors | KEDA holds current replicas; gateway uses its own scrape of vLLM `/metrics` (does not depend on Prometheus). |
| Gateway worker crash | gunicorn restart | Breaker state resets to `closed`; first failures re-trip it. |
| Cloud key invalid | repeated 401/403 | Upstream marked `misconfigured`, skipped, alert. |
| GPU capacity unavailable for scale-up | pending pods | Cloud shed continues; cost alert. |

## 4. Observability

Metrics (SPEC-001 §10.6): `infermesh_route_decisions_total{tier,provider,reason}`, `infermesh_circuit_state{provider}`, `infermesh_ttft_seconds_bucket{provider}`, `infermesh_failover_total`, `infermesh_upstream_queue_depth`. Existing `inference_*` and `prefix_cache_*` metrics are retained. Logs are structured, content-free, one line per request. Dashboards: add a Routing row to `inference-dashboard.json`.

## 5. Security Design Notes (see SPEC-001 SEC-1…SEC-12)

* No credential in URLs: move the Gemini key from `?key=` to `x-goog-api-key`; silence `httpx` INFO logs.
* Fixed client-facing error codes; no `str(exception)` to clients.
* `/metrics` not publicly routed.
* Auth model: static API keys (OQ-1). Anonymous callers cannot choose cloud tiers or providers.
* Cloud ceiling and `ALLOW_CLOUD_FALLBACK` switch bound spend and data egress.

## 6. Verification and Benchmark Suite (`scripts/benchmark.py`)

Run against the gateway (using an internal path/key that bypasses the public nginx rate limit, SEC-8) at concurrency 1, 8, 32 with a fixed prompt set (DF-15):

1. **Quantization:** vLLM FP16 vs FP8 vs AWQ — TTFT P50/P99, TPOT (inter-token latency), tokens/s, peak VRAM (`nvidia-smi` sampling), plus GPU model and vLLM version in the report header. Quality: a small fixed Q&A set scored by exact/regex match; no claim of general quality parity.
2. **Prefix cache:** cold vs warm shared RAG system prompt; report TTFT reduction as measured.
3. **Chaos failover:** kill vLLM mid-load; report (a) requests without a first token → completed via fallback, failover added latency (target < 200 ms), (b) in-flight streams cut by the kill → ended with the error frame. "Zero failed requests" applies to (a) only (NG-6).
4. **Gateway overhead:** stub upstream with fixed first-byte delay; report P99 added time (G-3).

Outputs: JSON + Markdown report with commit SHA, GPU, image tags, and arguments.

## 7. Known Gaps Carried Forward
* No tests exist today; T-002 creates the harness.
* Per-worker circuit state (ADR-001).
* Cost model not quantified (SPEC-001 §15).
