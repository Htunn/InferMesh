# InferMesh v2.0

**Policy-based multi-tier LLM inference gateway, RAG platform, and Kubernetes GPU serving control plane.**

InferMesh sits between client applications (web UIs, internal services, and OpenAI-compatible agent frameworks) and heterogeneous LLM upstreams — local models (`ollama`), self-hosted GPU serving (`vllm`), and cloud APIs (`gemini`, `claude`, `openai`). Instead of pinning every request to one static provider, InferMesh routes per request by policy, fails over transparently before the first token, sheds saturated GPU queues to the cloud, enforces API-key and spend controls, and exports multiprocess Prometheus telemetry.

> **Version:** `2.0.0` · **Status:** Release-hardened; live GPU/K8s autoscaling and benchmark runs are documented under [Benchmarking & Verification](#benchmarking--verification).

---

## Documentation Index

| Document | Purpose |
| :--- | :--- |
| [deploy/k8s/README.md](deploy/k8s/README.md) | Kubernetes manifest apply order and prerequisites |
| [DUAL_CLAUDE_API_SUPPORT.md](DUAL_CLAUDE_API_SUPPORT.md) | Native Anthropic Messages API and OpenAI-compatible Claude proxy configuration |
| [CHANGELOG.md](CHANGELOG.md) | Release history (Keep a Changelog) |
| [SECURITY.md](SECURITY.md) | Security policy and reporting |

---

## Use Cases

InferMesh is designed for teams running **mixed local, GPU, and cloud LLM workloads** who need deterministic routing, resilience, and observability behind a single API contract.

| Use Case | Who Benefits | How InferMesh Solves It |
| :--- | :--- | :--- |
| **Cost-aware tier routing** | Platform operators, chat users | Short prompts (`< 512` est. tokens, no reasoning keywords) route to `fast-local` (`vllm-small` → `ollama` → `gemini`); RAG and long-context requests (`> 4,096` tokens) route to `gpu-throughput` (`vllm-large` → `gemini` → `claude`). |
| **Transparent pre-TTFT failover** | End users, SREs | If a primary upstream refuses connections, times out, returns `429`/`502`/`503`/`504`, or breaches `X-Max-TTFT-Ms` before the first token, InferMesh switches to the next healthy upstream with HTTP `200` and zero client-visible error. |
| **GPU saturation shedding & autoscaling** | Platform operators | The gateway scrapes vLLM `/metrics` every 2 s and sheds traffic to cloud when `vllm:num_requests_waiting > 16` (`reason="queue_shed"`). In Kubernetes, KEDA scales `vllm-small` between 1 and 4 replicas on queue depth and KV-cache usage. |
| **OpenAI-compatible agent router** | Agent & backend developers | External orchestrators point any OpenAI SDK client at `POST /v1/chat/completions` with a Bearer API key, optionally pinning a tier via `model: "infermesh/fast-local"` / `"infermesh/gpu-throughput"` / `"infermesh/cloud-reasoning"`. |
| **Grounded enterprise RAG** | Internal knowledge-base users | Document ingestion (`.md`, `.txt`, `.pdf`) chunks and embeds into PostgreSQL + pgvector (HNSW). Queries route through the same policy executor (`is_rag=true`) with byte-stable prompts for prefix caching and optional degraded chat fallback (`X-RAG-Status: degraded`) if the DB is unreachable. |
| **Data residency & spend guardrails** | Security & FinOps teams | `ALLOW_CLOUD_FALLBACK=false` strips all cloud upstreams from every chain. `CLOUD_TIER_DAILY_CEILING` caps daily cloud requests, and `cloud-reasoning` requires an authenticated API key. |
| **Safe production rollouts** | Release engineers | `ROUTING_MODE=static` reverts the entire gateway to v1.0 static `INFERENCE_PROVIDER` behaviour on restart with no data migration. |
| **Quantization & chaos benchmarking** | ML infra engineers | `scripts/benchmark.py` measures TTFT P50/P99, TPOT, tokens/s, peak VRAM across FP16/FP8/AWQ at concurrency 1/8/32, cold vs. warm prefix cache, gateway overhead, and mid-load vLLM kills. |

---

## Component Diagram

```mermaid
flowchart LR
    subgraph Clients["Clients"]
        PWA["React 19 PWA (Chat & RAG UI)"]
        AGENT["Agent Frameworks / OpenAI SDK"]
    end

    PWA --> NGX
    AGENT --> NGX

    NGX["Nginx 1.27\nTLS, limit_req, /api/, /v1/,\n/internal/api/, deny /metrics,\nproxy_buffering off"] --> GW

    subgraph GW["InferMesh Gateway (FastAPI + Gunicorn, 4 workers)"]
        AUTH["Auth & Rate Limiter\nAPI_KEY_HASHES, per-IP/per-key\nsliding window, Pydantic strict"]
        POL["Policy Engine\nfast-local / gpu-throughput /\ncloud-reasoning"]
        CB["Circuit Breakers\nclosed / open / half-open\n(per worker)"]
        EXEC["Failover Executor\nprime first token, TTFT budget,\n15s inter-token stall guard"]
        ADP["Normalized Adapters\nollama / vllm / openai /\ngemini / claude"]
        RAGSVC["RAG Pipeline\nLocalEmbedder (all-MiniLM-L6-v2)\n+ prompt builder"]
        OBS["Multiprocess Metrics\ninfermesh_* + response headers"]
    end

    AUTH --> POL --> EXEC
    CB --> EXEC
    EXEC --> ADP
    RAGSVC --> EXEC
    EXEC --> OBS
    GW --> PG[("PostgreSQL 16\n+ pgvector (HNSW)")]

    ADP --> VLLM["vLLM Workers (GPU)\nFP8 / AWQ / FP16\nprefix caching + chunked prefill"]
    ADP --> OLL["Ollama (Local)"]
    ADP --> CLOUD["Cloud Upstreams\nGemini / Claude / OpenAI"]

    GW -. "2s /metrics scrape" .-> VLLM
    PROM["Prometheus"] --> GW
    PROM --> VLLM
    PROM --> GRAF["Grafana\nRouting Dashboard"]
    KEDA["KEDA ScaledObject\n(1–4 replicas)"] --> PROM
    KEDA --> VLLM
```

### Component Responsibilities

| Component | Technology | Responsibility |
| :--- | :--- | :--- |
| **React PWA** | React 19, Vite, Tailwind CSS v4, Workbox | Streaming Chat & RAG UI with offline shell (`NetworkOnly` for `/api/*`) |
| **Edge Proxy** | Nginx 1.27-alpine | Rate limiting (`20 r/m` burst `5`), security headers, `/api/` & `/v1/` streaming proxy, `/internal/api/` benchmark path, blocks `/metrics` & `/api/metrics` |
| **Gateway** | Python 3.12, FastAPI, Gunicorn (4 Uvicorn workers) | Strict validation, Bearer API-key auth, per-IP/per-key rate limiting, cloud daily ceiling, CORS header exposure |
| **Routing Plane** | `backend/routing/` | Pure policy engine, provider registry, circuit breakers, vLLM queue-depth scraper, prime-then-stream failover executor |
| **Adapters** | `backend/routers/inference_backends.py` | Pooled async `httpx` / `AsyncOpenAI` clients normalizing Ollama NDJSON, Gemini SSE, vLLM/OpenAI SSE, and Anthropic Messages SSE |
| **RAG Storage** | PostgreSQL 16 + `pgvector` (HNSW, 384-dim) | Deduplicated document storage (SHA-256) and cosine similarity retrieval |
| **GPU Plane** | vLLM (`v0.9.2` pinned) + KEDA | GPU-placed serving (`nvidia.com/gpu: 1`) with prefix caching, chunked prefill, and queue/KV-cache autoscaling |
| **Observability** | Prometheus (`multiprocess_mode`) + Grafana | Multiprocess routing metrics, recording rules, alerts, and pre-provisioned Routing dashboard row |

---

## Sequence Diagrams

### 1. Policy Routing & Prime-Then-Stream Failover

The executor obtains the **first token** before sending HTTP headers so failover before TTFT is invisible to clients and `X-Routed-Provider` / `X-TTFT-Ms` always reflect the serving upstream.

```mermaid
sequenceDiagram
    participant C as Client
    participant N as Nginx 1.27
    participant G as Gateway (Policy + Executor)
    participant V as vLLM (primary)
    participant X as Cloud Fallback (Gemini/Claude)

    C->>N: POST /api/chat (+ X-Inference-Tier, X-Max-TTFT-Ms)
    N->>G: Forward (proxy_buffering off)
    G->>G: Validate payload, check API key & rate limit
    G->>G: Policy decision -> tier, chain, reason
    G->>G: Filter open circuits & queue_depth > 16 (queue_shed)
    G->>V: Open stream (timeout = min(X-Max-TTFT-Ms, tier default))
    V--xG: ConnectError / 429 / 5xx / TTFT budget exceeded
    G->>G: Record breaker failure & infermesh_failover_total
    G->>X: Open stream (next candidate in chain)
    X-->>G: First token received
    G->>G: Record success, TTFT histogram & decision metric
    G-->>N: HTTP 200 + X-Routed-Provider: gemini, X-TTFT-Ms, X-Cache-Status, X-Request-ID
    N-->>C: Stream primed first token immediately
    loop Remaining tokens (15s inter-token timeout)
        X-->>G: Token chunk
        G-->>N: data: "tok"\n\n
        N-->>C: Live SSE frame
    end
    G-->>N: data: [DONE]\n\n
    N-->>C: Stream complete
```

### 2. Mid-Stream Stall Handling (No Unsafe Replay)

Once at least one token has been delivered to the client, InferMesh does **not** splice output from a second model.

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway Executor
    participant U as Upstream

    U-->>G: First token
    G-->>C: HTTP 200 + routing headers + first token
    Note over G,U: Upstream stalls > 15s or drops mid-stream
    G->>G: Record circuit breaker failure
    G-->>C: data: {"error": "upstream_stalled"}\n\n
    G-->>C: data: [DONE]\n\n
```

### 3. OpenAI-Compatible Agent Routing (`POST /v1/chat/completions`)

```mermaid
sequenceDiagram
    participant A as Agent / OpenAI SDK
    participant N as Nginx 1.27
    participant G as Gateway (/v1)
    participant E as Policy + Executor
    participant U as Selected Upstream

    A->>N: POST /v1/chat/completions\nAuthorization: Bearer <key>\n{"model":"infermesh/cloud-reasoning","stream":true}
    N->>G: Forward /v1/
    G->>G: Constant-time SHA-256 API-key check
    alt Missing or invalid API key
        G-->>A: 401 {"error":{"type":"authentication_error","code":"invalid_api_key"}}
    else Valid API key
        G->>G: Check per-key rate limit & strict schema (extra="forbid")
        G->>G: Map "infermesh/<tier>" alias -> X-Inference-Tier
        G->>E: dispatch(messages, tier, max_ttft_ms)
        E->>U: Prime first token (with failover)
        U-->>E: Tokens
        E-->>G: RouteMeta + token stream
        G-->>A: 200 + X-Routed-Provider + chat.completion.chunk SSE ... data: [DONE]
    end
```

### 4. RAG Ingestion & Query Pipeline (with Degraded Fallback)

```mermaid
sequenceDiagram
    actor User
    participant N as Nginx
    participant G as Gateway (RAG)
    participant EMB as LocalEmbedder (384-dim)
    participant PG as PostgreSQL + pgvector
    participant E as Policy Executor (is_rag=true)

    rect rgb(240, 245, 255)
        Note over User,PG: Ingestion (POST /api/rag/ingest)
        User->>N: Upload .md / .txt / .pdf
        N->>G: multipart/form-data
        G->>G: Extract text & SHA-256 hash
        G->>PG: Upsert document (skip if unchanged)
        G->>G: Heading-aware chunking (<= 400 tokens, 50 overlap)
        G->>EMB: Embed chunks (thread-pool executor, batch 32)
        EMB-->>G: 384-dim normalized vectors
        G->>PG: Insert chunks & commit
        G-->>User: {"status":"ok","chunks_created":N}
    end

    rect rgb(245, 255, 245)
        Note over User,E: Query (POST /api/rag/query)
        User->>N: POST /api/rag/query {"question":"...","top_k":5}
        N->>G: Forward
        G->>EMB: embed_one(question)
        EMB-->>G: query_vector[384]
        G->>PG: HNSW cosine search (similarity >= min_similarity)
        alt PostgreSQL unreachable & RAG_DB_DOWN_BEHAVIOR=degrade
            G->>E: dispatch(messages, is_rag=false)
            E-->>G: Plain chat stream
            G-->>User: SSE + X-RAG-Status: degraded + sources: [] + [DONE]
        else PostgreSQL unreachable & RAG_DB_DOWN_BEHAVIOR=503
            G-->>User: 503 RAG retrieval is unavailable
        else Chunks retrieved
            G->>G: Build prompt (system prompt first for byte-stable prefix)
            G->>E: dispatch(messages, is_rag=true -> gpu-throughput)
            E-->>G: RouteMeta + streamed tokens
            G-->>User: SSE tokens + X-RAG-Status: ok + X-Routed-Provider + sources + [DONE]
        end
    end
```

### 5. Dual Claude API Integration

```mermaid
sequenceDiagram
    participant G as ClaudeBackend
    participant A as Native Anthropic (/v1/messages)
    participant O as OpenAI-Compatible Proxy (/chat/completions)

    alt CLAUDE_API_TYPE=anthropic or URL contains "anthropic.com"
        G->>A: POST /v1/messages\nx-api-key + Authorization: Bearer + anthropic-version: 2023-06-01
        A-->>G: SSE content_block_delta (text_delta) ... message_stop
    else CLAUDE_API_TYPE=openai or other custom URL
        G->>O: POST /chat/completions\nx-api-key
        O-->>G: SSE choices[0].delta.content ... [DONE]
    end
```

---

## Routing Policy & API Contract

### Routing Rules (`ROUTING_MODE=policy`, first match wins)

| Order | Condition | Target Tier | `reason` Label |
| :---: | :--- | :--- | :--- |
| 1 | `X-Inference-Tier` != `auto` (and caller is authorized for `cloud-reasoning`) | Requested tier | `explicit_tier` |
| 2 | `is_rag` (`POST /api/rag/query`) or estimated tokens `> 4,096` | `gpu-throughput` | `rag` / `long_context` |
| 3 | Estimated tokens `< 512` and no reasoning keyword match | `fast-local` | `short_prompt` |
| 4 | Otherwise (`512`–`4,096` tokens, or short prompt with reasoning keyword) | `gpu-throughput` | `default` |

- Token estimate (`DF-3`): `ceil(total_chars / 4)` across messages (zero tokenizer dependency).
- Reasoning keywords (`DF-4`): case-insensitive match on last user message, configurable via `REASONING_KEYWORDS` (default: `step by step,prove,plan`).
- Default TTFT budgets (`DF-5`): `fast-local` `2 s`, `gpu-throughput` `5 s`, `cloud-reasoning` `10 s`.
- Circuit breaker (`DF-6`): opens on 5 consecutive failures **or** >= 50% failure rate across >= 10 samples in a 30 s window; stays open 30 s, then admits 1 half-open probe.
- Queue shedding (`DF-9`): vLLM `/metrics` scraped every 2 s (stale after 10 s); skips vLLM and emits `reason="queue_shed"` when `vllm:num_requests_waiting > 16`.

### Tier Candidate Chains (unconfigured upstreams dropped at startup)

| Tier | Ordered Fallback Chain |
| :--- | :--- |
| `fast-local` | `vllm-small` → `ollama` → `gemini` |
| `gpu-throughput` | `vllm-large` (if configured, else `vllm-small`) → `gemini` → `claude` |
| `cloud-reasoning` | `claude` → `gemini` → `openai` |

### Endpoints

| Method | Path | Auth | Purpose |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/chat` | Optional Bearer (required for `cloud-reasoning` & body `provider` override) | Normalized SSE chat streaming |
| `POST` | `/api/rag/ingest` | — | Upload `.md`, `.txt`, or `.pdf` into pgvector |
| `POST` | `/api/rag/query` | — | Grounded RAG streaming (routed as `is_rag=true`) |
| `GET` | `/api/rag/documents` | — | List ingested documents |
| `DELETE` | `/api/rag/documents/{id}` | — | Delete document and cascaded chunks |
| `POST` | `/v1/chat/completions` | Required Bearer (`401` if missing/invalid) | OpenAI-compatible router (`stream: true` or `false`; `model: "infermesh/<tier>"`) |
| `GET` | `/health`, `/api/health` | — | Liveness/readiness JSON probe |
| `GET` | `/metrics`, `/api/metrics` | Internal network only (`403` at Nginx) | Prometheus multiprocess metrics |

### Request & Response Headers

| Direction | Header | Values / Meaning |
| :--- | :--- | :--- |
| Request | `X-Inference-Tier` | `auto` (default), `fast-local`, `gpu-throughput`, `cloud-reasoning` (`403` if unauthorized, `422` if invalid) |
| Request | `X-Max-TTFT-Ms` | Integer `50`–`60000` capping primary upstream wait before failover (`422` if out of range) |
| Request | `Authorization` | `Bearer <api-key>` (required on `/v1/*`; unlocks `cloud-reasoning` and `provider` override on `/api/chat`) |
| Response | `X-Routed-Provider` | Registry name of the upstream that served the first token |
| Response | `X-TTFT-Ms` | Gateway-measured ms from request start to first upstream token |
| Response | `X-Cache-Status` | `HIT` / `MISS` / `UNKNOWN` (currently `UNKNOWN` until vLLM cache attribution is wired) |
| Response | `X-Request-ID` | Full 32-char UUID4 hex |
| Response | `X-RAG-Status` | `ok` or `degraded` (RAG endpoint only) |

### Error Codes

| Status | Meaning |
| :---: | :--- |
| `401` | Missing or invalid Bearer key on `/v1/*` |
| `403` | Unauthorized `cloud-reasoning` tier request on `/api/chat` |
| `422` | Strict Pydantic validation error (`extra="forbid"`), > 100 messages, > 100,000 chars, invalid role/header/model |
| `429` | Gateway rate limit exceeded or daily `CLOUD_TIER_DAILY_CEILING` reached |
| `502` | Non-retryable upstream HTTP error (`400`/`404`) before first token |
| `503` | `no_upstream_available` (all candidates open/failed), `/v1/*` in `static` mode, or RAG DB down with `503` policy |
| SSE | `data: {"error":"upstream_stalled"}` followed by `data: [DONE]` after first token |

---

## Deployment & Quick Start

### 1. Docker Compose (recommended for single-host deployments)

```bash
cp .env.example .env
# Edit .env: set POSTGRES_PASSWORD, GRAFANA_PASSWORD, API_KEY_HASHES, and provider keys
# Set ROUTING_MODE=policy to enable multi-tier routing, failover, and /v1/chat/completions

docker compose up -d --build
```

Optional profiles:

```bash
# Add Prometheus + Grafana (http://localhost:3000, password from GRAFANA_PASSWORD)
docker compose --profile monitoring up -d

# Add local GPU vLLM serving (Linux + NVIDIA GPU required)
docker compose --profile vllm up -d
```

Rollback to v1.0 static behaviour (`INFERENCE_PROVIDER` only, no routing headers or breakers):

```bash
ROUTING_MODE=static docker compose up -d backend
```

### 2. Kubernetes (with GPU autoscaling via KEDA)

See [deploy/k8s/README.md](deploy/k8s/README.md) for prerequisites and apply order:

```bash
kubectl apply -f deploy/k8s/00-namespaces.yaml
# Copy deploy/k8s/01-secrets.example.yaml -> secrets.yaml (gitignored) and populate values
kubectl apply -f secrets.yaml
kubectl apply -f deploy/k8s/02-gateway-configmap.yaml
kubectl apply -f deploy/k8s/03-pgvector-statefulset.yaml
kubectl apply -f deploy/k8s/04-gateway-deployment.yaml
kubectl apply -f deploy/k8s/05-frontend-deployment.yaml
kubectl apply -f deploy/k8s/06-vllm-deployment.yaml
kubectl apply -f deploy/k8s/07-keda-scaledobject.yaml
kubectl apply -f deploy/k8s/08-prometheus-rules.yaml
kubectl apply -f deploy/k8s/09-networkpolicies.yaml
```

> **Note:** Kubernetes manifests are validated for YAML syntax; live GPU autoscaling (`AC-12`) requires a cluster with NVIDIA device plugin/GPU Operator, KEDA >= 2.x, and Prometheus.

### 3. Local Development

```bash
# Backend
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
uvicorn main:app --reload --port 8000

# Frontend
cd frontend
npm install
npm run dev   # http://localhost:5173
```

---

## Configuration Reference

See [.env.example](.env.example) for the complete template. Key variables:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `ROUTING_MODE` | `static` | `static` (v1.0 rollback mode) or `policy` (multi-tier routing, failover, `/v1/*`) |
| `INFERENCE_PROVIDER` | `ollama` | Active backend when `ROUTING_MODE=static` (`ollama`, `gemini`, `vllm`, `openai`, `claude`) |
| `API_KEY_HASHES` | — | Comma-separated SHA-256 hex digests of valid Bearer API keys (preferred) |
| `API_KEYS` | — | Dev convenience: plaintext keys hashed in memory at startup |
| `RATE_LIMIT_PER_IP_PER_MIN` | `60` | Gateway per-IP sliding-window limit (`0` disables) |
| `RATE_LIMIT_PER_KEY_PER_MIN` | `120` | Gateway per-key sliding-window limit (`0` disables) |
| `ALLOW_CLOUD_FALLBACK` | `true` | Set `false` to strip all cloud upstreams from every chain (data residency) |
| `CLOUD_TIER_DAILY_CEILING` | `0` | Daily cap on cloud-served requests (`0` = unlimited) |
| `REASONING_KEYWORDS` | `step by step,prove,plan` | Comma-separated keywords promoting short prompts to `gpu-throughput` |
| `RAG_DB_DOWN_BEHAVIOR` | `degrade` | `degrade` (plain chat + `X-RAG-Status: degraded`) or `503` |
| `OLLAMA_BASE_URL` | `http://host.docker.internal:11434` | Local Ollama URL; set explicitly to `""` to disable `ollama` (e.g. K8s) |
| `OLLAMA_MODEL` | `gemma4:e4b` | Ollama model tag |
| `GOOGLE_API_KEY` / `GEMINI_MODEL` | `—` / `gemini-2.5-flash` | Gemini credentials & model (sent via `x-goog-api-key` header) |
| `OPENAI_API_KEY` / `OPENAI_MODEL` | `—` / `gpt-4o-mini` | OpenAI credentials & model |
| `CLAUDE_API_KEY` / `ANTHROPIC_API_KEY` | — | Claude credentials (`CLAUDE_MODEL` is required in policy mode — no default) |
| `CLAUDE_BASE_URL` / `CLAUDE_API_TYPE` | `https://api.anthropic.com` / auto | Supports native Anthropic and OpenAI-compatible proxies |
| `CLAUDE_TLS_VERIFY` | `true` | Keep `true` in production; `false` only for trusted internal CAs |
| `VLLM_BASE_URL` / `VLLM_MODEL` | `http://vllm:8000` / `meta-llama/Llama-3.1-8B-Instruct` | Primary `vllm-small` upstream |
| `VLLM_LARGE_BASE_URL` / `VLLM_LARGE_MODEL` | — | Optional `vllm-large` upstream preferred by `gpu-throughput` |
| `VLLM_API_KEY` | `EMPTY` | Must be non-`EMPTY` in Kubernetes |
| `VLLM_QUANTIZATION` / `VLLM_KV_CACHE_DTYPE` | `fp8` / `fp8` | Set `VLLM_KV_CACHE_DTYPE=auto` for `awq` / `fp16` |
| `DATABASE_URL` | — | `postgresql+asyncpg://...` for RAG (disabled if unset) |
| `EMBEDDER_PROVIDER` | `local` | `local` (`all-MiniLM-L6-v2`, 384-dim, CPU thread-pool) |
| `FRONTEND_ORIGIN` | `http://localhost:5173` | Exact CORS allowed origin |
| `POSTGRES_PASSWORD` / `GRAFANA_PASSWORD` | Required (no default) | Database and Grafana credentials |

---

## Observability & Metrics

Prometheus metrics run in **multiprocess mode** (`PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus-multiproc`, cleaned at startup by [docker-entrypoint.sh](backend/docker-entrypoint.sh)) so scrapes stay consistent across all 4 Gunicorn workers.

| Metric | Type | Labels | Notes |
| :--- | :--- | :--- | :--- |
| `infermesh_route_decisions_total` | Counter | `tier`, `provider`, `reason` | Incremented at first token |
| `infermesh_circuit_state` | Gauge | `provider` | `0` closed, `1` half-open, `2` open (`multiprocess_mode="max"`) |
| `infermesh_ttft_seconds` | Histogram | `provider` | Buckets `0.05`–`10 s` |
| `infermesh_upstream_queue_depth` | Gauge | `provider` | Populated from 2 s vLLM `/metrics` scrape |
| `infermesh_failover_total` | Counter | `from_provider`, `to_provider`, `cause` | `cause` ∈ `connect`, `timeout`, `http_429`, `http_5xx`, `ttft_budget`, `circuit_open`, `queue_shed`, `misconfigured` |
| `inference_*`, `prefix_cache_*`, `rag_*` | Various | — | Legacy v1.0 metrics retained for dashboard compatibility |

Pre-configured recording rules and alerts live in [monitoring/recording_rules.yml](monitoring/recording_rules.yml) and [deploy/k8s/08-prometheus-rules.yaml](deploy/k8s/08-prometheus-rules.yaml). The recording rule `infermesh:vllm_kv_cache_usage` isolates KEDA and alerts from vLLM's metric rename (`gpu_cache_usage_perc` → `kv_cache_usage_perc`).

---

## Security Controls

Key controls enforced by the gateway, Nginx proxy, and Kubernetes manifests:

- **Auth & Tier Isolation (`SEC-1`, `SEC-2`):** constant-time SHA-256 API-key validation; anonymous callers cannot use `cloud-reasoning` or body `provider` override; `/v1/*` requires `Authorization: Bearer`.
- **Input Hardening (`SEC-3`):** strict Pydantic models (`extra="forbid"`), role allowlist, `<= 100` messages, `<= 100,000` chars, bounded `X-Max-TTFT-Ms` (`50`–`60000`).
- **Secret & Content Hygiene (`SEC-4`, `SEC-5`, `SEC-6`):** structured logs record metadata only (`request_id`, `tier`, `provider`, `reason`, `status`, `ttft_ms`, `key_id`) — never prompts, completions, or keys. Gemini API key travels in `x-goog-api-key`, `httpx`/`httpcore` loggers are locked to `WARNING`, and client errors use fixed codes.
- **Network & Exposure (`SEC-7`, `SEC-10`):** `/metrics` and `/api/metrics` return `403` at Nginx; Kubernetes includes default-deny + explicit NetworkPolicies, non-root containers, dropped capabilities, and required `VLLM_API_KEY`.
- **Rate Limits & Spend Caps (`SEC-8`, `SEC-9`, `SEC-12`):** Nginx `limit_req` + gateway sliding-window per-IP/per-key limiter, `CLOUD_TIER_DAILY_CEILING`, and `ALLOW_CLOUD_FALLBACK=false` residency switch.
- **Pinned Artifacts (`SEC-11`):** all Docker Compose and Kubernetes images use pinned version tags (no `:latest`); `GRAFANA_PASSWORD` and `POSTGRES_PASSWORD` have no default fallbacks.

---

## Benchmarking & Verification

### Automated Test Suite

```bash
pytest tests/ -v
```

Covers policy routing (`AC-1`–`AC-3`, `DF-4`, `OQ-3`), circuit breakers (`AC-7`, `DF-6`), prime-then-stream failover & stalls (`AC-4`–`AC-6`, `AC-11`), auth & rate limiting (`SEC-1`, `SEC-2`, `SEC-8`), registry configuration (`DF-8`, `DF-11`), Claude/vLLM adapters, Gemini header & log-canary checks (`AC-10`, `SEC-5`), `/v1/chat/completions` (`AC-15`, `OQ-4`), and static rollback (`AC-16`).

### GPU Quantization & Chaos Harness (`AC-13`, `AC-14`)

[scripts/benchmark.py](scripts/benchmark.py) benchmarks FP16/FP8/AWQ profiles at concurrency 1, 8, and 32, cold vs. warm prefix caching, gateway overhead against a stub upstream (`G-3`), and mid-load vLLM failover kills (separating pre-TTFT requests from in-flight streams).

```bash
python3 scripts/benchmark.py --help
```

Results are written to `benchmark-results/` (gitignored).

---

## Project Structure

```text
InferMesh/
├── backend/
│   ├── main.py                      # FastAPI app, lifespan, CORS, health/metrics, httpx WARNING
│   ├── config.toml                  # Provider & runtime defaults
│   ├── Dockerfile                   # python:3.12-slim, non-root, gunicorn 4 workers
│   ├── docker-entrypoint.sh         # Cleans PROMETHEUS_MULTIPROC_DIR at start
│   ├── routing/                     # Multi-tier routing & failover control plane
│   │   ├── registry.py              # Env-driven upstream registry & tier chains (DF-8)
│   │   ├── policy_engine.py         # Pure decide() routing rules
│   │   ├── circuit_breaker.py       # closed/open/half-open breaker (DF-6)
│   │   ├── health.py                # 2s vLLM /metrics queue & KV scraper (DF-9)
│   │   ├── executor.py              # Prime-then-stream failover & 15s stall guard
│   │   ├── dispatch.py              # Shared entry point for /api/chat, /api/rag/query, /v1
│   │   ├── auth.py                  # Constant-time SHA-256 Bearer key store
│   │   ├── rate_limit.py            # Per-IP / per-key sliding-window limiter (SEC-8)
│   │   └── context.py               # Per-worker RoutingContext & CloudCeiling (SEC-9)
│   ├── routers/
│   │   ├── inference.py             # POST /api/chat (static & policy modes)
│   │   ├── inference_backends.py    # Pooled adapters: ollama, gemini, vllm, openai, claude
│   │   ├── openai_compat.py         # POST /v1/chat/completions
│   │   ├── rag.py                   # /api/rag/ingest|query|documents
│   │   ├── metrics.py               # Multiprocess Prometheus collectors
│   │   ├── batch_processor.py       # Optional request batching
│   │   └── prefix_cache.py          # App-level prefix statistics (static mode)
│   ├── rag/                         # embedder, loader, chunker, vector_store, prompt_builder
│   └── db/                          # Async SQLAlchemy + pgvector HNSW models
├── frontend/
│   ├── src/                         # React 19 + TypeScript PWA (Chat & RAG UI)
│   ├── nginx.conf                   # /api/, /v1/, /internal/api/, deny /metrics, SSE tuning
│   └── Dockerfile                   # node:22 build -> nginx:1.27-alpine
├── deploy/k8s/                      # Namespaces, Secrets example, ConfigMap, StatefulSet,
│                                    # Gateway/Frontend/vLLM, KEDA, PrometheusRules, NetworkPolicies
├── monitoring/                      # prometheus.yml, recording_rules.yml, Grafana dashboard
├── scripts/                         # benchmark.py, deploy.sh, backup.sh, restore.sh, e2e-test.sh
├── tests/                           # 67 pytest unit & integration tests
├── docker-compose.yml               # Core, --profile vllm, --profile monitoring
├── CHANGELOG.md                     # Release history
└── .env.example                     # Full v2.0 environment template
```

---

## Contributing

1. Fork and create a feature branch off `main`.
2. Run the test suite (`pytest tests/ -v`) and frontend build (`cd frontend && npm run build`).
3. Follow [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `test:`, `chore:`).

---

## License

MIT © 2026 [Htunn](https://github.com/Htunn) — see [LICENSE](LICENSE).
