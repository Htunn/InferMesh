# DR-001: Design Review — Epic: InferMesh v2.0 Control & GPU Serving Plane

| Field | Value |
| :--- | :--- |
| **ID** | DR-001 |
| **Subject** | Epic — [SPEC-001](../specs/SPEC-001-infermesh-v2.md) |
| **Status** | Registered |
| **Registered** | 2026-12-14 |
| **Presenter** | — *(not assigned)* |
| **Reviewers** | — *(not assigned)* |
| **Review date / outcome** | — *(pending; record when the session happens or when Management exempts it)* |
| **Ticket** | — *(none provided)* |
| **Rating** | — *(not assigned)* |

Work on an Epic may begin before its review; a `Registered` record does not block the Phase 3 gate.

## 1. Scope for the Session
Policy routing and failover, OpenAI-compatible endpoint, vLLM on Kubernetes with KEDA, benchmark harness, supporting security hardening.

## 2. Analysis Summary
The design direction is sound: it fits the existing FastAPI + Nginx streaming path and reuses existing adapters. The submitted draft needs reconciliation with the v1.0 code before approval; the findings below are reflected in SPEC-001, ADR-001 and SDR-001.

## 3. Findings (draft vs repository) — what changed and why

| # | Severity | Finding | Evidence | Resolution |
| :--- | :--- | :--- | :--- | :--- |
| F-1 | High | Response headers (`X-Routed-Provider`, `X-TTFT-Ms`) cannot be accurate or failover invisible if the response starts before first token | `inference.py` returns `StreamingResponse` immediately | Prime-then-stream executor (SPEC §10.2) |
| F-2 | High | Claude adapter does not exist; the draft assumes 5 | `inference_backends.py` factory lists 4 | New adapter task T-005 |
| F-3 | High | `GeminiBackend` iterates a synchronous stream in an async generator — blocks the event loop; threatens the ≤ 5 ms P99 goal | `inference_backends.py` Gemini `for chunk in response` | Async rewrite (T-005) |
| F-4 | High | RAG endpoint bypasses the backend layer and ignores `vllm`/`openai`; Rule 2 is unreachable | `rag.py` `_stream_rag` | Route RAG through executor (T-007) |
| F-5 | High | Gemini API key is placed in the request URL; `httpx` INFO logs print it | `rag.py` URL with `key=`, `logging.basicConfig(INFO)` | SEC-5 |
| F-6 | High | No authentication; a client-controlled tier header (and the existing `provider` field) could drive cloud spend | `ChatRequest.provider`, no auth middleware | SEC-1, SEC-9, OQ-1 |
| F-7 | Medium | "Zero failed requests" under chaos is impossible for in-flight streams | Streaming semantics | Reworded (AC-14, NG-6) |
| F-8 | Medium | `X-Cache-Status` from the gateway's `PrefixCache` is meaningless for KV reuse | `prefix_cache.py` stores hashes only; `state` never set | Header sourced from vLLM; `UNKNOWN` otherwise (§10.5) |
| F-9 | Medium | Per-request provider selection already "works" only for metric labels (`get_backend()` ignores it) | `inference.py` vs `get_backend()` | Registry-based resolution |
| F-10 | Medium | Routing rules leave 512–4,096 tokens undefined | Draft Rule 1/2 | OQ-3, default `gpu-throughput` |
| F-11 | Medium | `nvidia.com/mig-1g.10gb` cannot hold an 8B FP8 model with KV cache (estimate) | SPEC A-4 | Full GPU default; OQ-7 |
| F-12 | Medium | `vllm:gpu_cache_usage_perc` was renamed in newer vLLM; compose uses `vllm/vllm-openai:latest` | vLLM docs; `docker-compose.yml` | Pin image; recording rules |
| F-13 | Medium | Multi-worker gunicorn + `prometheus_client` without multiprocess mode → inconsistent metrics; breaker state per worker | Dockerfile 2 workers, `config.toml` 4 workers | Multiprocess dir; ADR accepts per-worker breaker |
| F-14 | Medium | nginx `limit_req` (20 r/m) throttles c=8/32 benchmarks; CORS blocks new request headers and hides response headers | `nginx.conf`, `main.py` CORS | SEC-8; CORS allow/expose (T-009) |
| F-15 | Medium | Client-visible error text is `str(exception)`; `/api/metrics` is public; Grafana default password `admin`; `latest` image tags | `inference.py`, `nginx.conf`, `docker-compose.yml` | SEC-6, SEC-7, SEC-11 |
| F-16 | Low | "Optional Go sidecar" contradicts "Go rewrite deferred" | Draft ADR | Removed from decision |
| F-17 | Low | Draft SDR's gateway-side SHA-256 prefix cache duplicates vLLM | Draft SDR §1.3 | Removed |
| F-18 | Low | No tests exist | repository | T-002 |
| F-19 | Low | "SDR" means System Design Record in the request but Security Decision Record in the workflow | — | OQ-10 |
| F-20 | Info | `misc/*` is in `.gitignore` | `.gitignore` | OQ-9 |

## 4. Questions for the Review Session
1. Is API-key auth (OQ-1) acceptable, and is the PWA allowed anonymous non-cloud access?
2. Is sending prompts to cloud vendors by default acceptable (OQ-8)?
3. Which GPU SKU is the target (affects FP8 vs AWQ, MIG options, cost)?
4. Are the thresholds (512 / 4,096 / 16 / 15 s / 4 / 0.80) final or provisional (DF-3…DF-13)?

## 5. Outcome
*(blank until recorded)*
