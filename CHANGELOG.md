# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.0] - 2026-12-23

### Added
- Policy-based multi-tier routing control plane (`backend/routing/`) behind `ROUTING_MODE=static|policy` (defaults to `static` for safe rollback to v1.0 behaviour).
- Tier routing (`fast-local`, `gpu-throughput`, `cloud-reasoning`) with configurable `REASONING_KEYWORDS` (DF-4), token estimation, and RAG/long-context rules.
- Per-provider circuit breaker (`closed` / `open` / `half_open`), vLLM queue-depth health scraper, and prime-then-stream failover executor with TTFT budgets, inter-token stall handling (`upstream_stalled`), and queue shedding (`queue_shed`).
- OpenAI-compatible `POST /v1/chat/completions` endpoint with Bearer API-key authentication, `infermesh/<tier>` model aliases, strict schema validation, streaming (`chat.completion.chunk`), and non-streaming aggregation (`stream: false`).
- Dual Claude API support (native Anthropic Messages API and OpenAI-compatible endpoints) with auto-detection and `CLAUDE_API_TYPE` override.
- Static API-key authentication (`API_KEY_HASHES` / `API_KEYS`), gateway-side sliding-window per-IP/per-key rate limiting (`RATE_LIMIT_PER_IP_PER_MIN`, `RATE_LIMIT_PER_KEY_PER_MIN`), daily cloud-tier ceiling (`CLOUD_TIER_DAILY_CEILING`), and `ALLOW_CLOUD_FALLBACK` residency switch.
- Multiprocess Prometheus metrics (`infermesh_route_decisions_total`, `infermesh_circuit_state`, `infermesh_ttft_seconds`, `infermesh_upstream_queue_depth`, `infermesh_failover_total`), recording rules, alerts, and Grafana Routing dashboard row.
- Kubernetes manifests (`deploy/k8s/`) for namespaces, secrets template, gateway/frontend/pgvector/vLLM Deployments, KEDA `ScaledObject`, NetworkPolicies, and Prometheus rules.
- Automated pytest suite (`tests/`) and quantization/failover benchmark harness (`scripts/benchmark.py`).
- Nginx `/v1/` proxy block for OpenAI-compatible clients and `/internal/api/` benchmark path.

### Changed
- `GeminiBackend` rewritten on pooled async `httpx` SSE; `OpenAIBackend` reuses cached `AsyncOpenAI` clients sharing the pooled HTTP client; `ClaudeBackend` shares pooled clients cleanly closed on shutdown.
- `/api/rag/query` routes through the shared policy executor in `policy` mode and supports degraded plain-chat fallback with `X-RAG-Status: degraded` when PostgreSQL is unreachable.
- `X-Request-ID` upgraded to full 32-char UUID4 hex; CORS allows/exposes routing headers (`X-Routed-Provider`, `X-TTFT-Ms`, `X-Cache-Status`, `X-Request-ID`, `X-RAG-Status`).
- Docker Compose and Kubernetes container images pinned (no `:latest`).

### Fixed
- Corrupted `[claude]` / `[openai]` section in `backend/config.toml` that broke TOML parsing.
- `tier` field in structured request logs (`backend/routers/inference.py`) now logs `meta.tier` instead of `meta.reason`, with `status=200`.
- `CloudCeiling` no longer increments daily cloud usage on local/non-cloud requests.
- `OLLAMA_BASE_URL=""` (e.g. Kubernetes ConfigMap) now disables the `ollama` upstream instead of registering an empty base URL.
- `infermesh_upstream_queue_depth` and `infermesh_failover_total` (`circuit_open` / `queue_shed`) metrics are now emitted by the health scraper and executor.
- `vllm-small` pod `securityContext` sets `fsGroup: 1000` for PVC write access as non-root.
- `/v1/chat/completions` validates message `role`, rejects empty `messages`, forwards `X-Max-TTFT-Ms`, logs SEC-4 fields, and emits `data: {"error": "upstream_stalled"}` on mid-stream stall.
- `_query_policy` maps `InvalidTierError`/`TierNotPermittedError`/`CloudCeilingExceeded`/`UpstreamError`/`NoUpstreamAvailable` to proper HTTP status codes and includes routing headers in degraded mode.

### Security
- Gemini API key moved from `?key=` query parameter to the `x-goog-api-key` header in both `GeminiBackend` and static RAG fallback; `httpx`/`httpcore` loggers silenced to `WARNING`.
- Removed default `admin` fallback for `GRAFANA_PASSWORD` in `docker-compose.yml`.
- Blocked public access to `/metrics` and `/api/metrics` in `frontend/nginx.conf`.
- Added strict `extra="forbid"` payload validation, message count/size limits, and constant-time API-key comparison.

## [1.0.0] - 2026-06-01
- Initial hybrid inference release with RAG, multi-provider support, monitoring, and React PWA.

[2.0.0]: https://github.com/Htunn/hybrid-inference-app/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/Htunn/hybrid-inference-app/releases/tag/v1.0.0
