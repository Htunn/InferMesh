# Tasks: SPEC-001 — InferMesh v2.0

Derived from [SPEC-001 §24](./SPEC-001-infermesh-v2.md) after the Phase 3 gate passed (2026-12-17). Each task cites the Acceptance Criteria / Security Requirements it satisfies. `[P]` marks tasks that are parallel-safe once their dependency is done.

- [x] T-001 [contract] backend-engineer — request/response schemas, header validation, error bodies (AC-1, AC-3, AC-8, AC-15, SEC-3)
- [x] T-002 [test] backend-engineer — pytest scaffolding; tests for policy, breaker, executor, headers, log canary (AC-1…AC-10, AC-16, SEC-5, SEC-6) — after T-001
- [x] T-003 [P] backend-engineer — policy engine and registry (AC-1, AC-2, AC-3, AC-11) — after T-002
- [x] T-004 [P] backend-engineer — circuit breaker + multiprocess metrics (AC-7, AC-9) — after T-002
- [x] T-005 [P] backend-engineer — shared async clients, async Gemini, Claude adapter, key-in-header (C-3, C-4, C-10, SEC-5) — after T-002
- [x] T-006 backend-engineer — failover executor, stall handling, header priming (AC-4, AC-5, AC-6, AC-8) — after T-003, T-004, T-005
- [x] T-007 backend-engineer — route RAG through the executor; degraded mode (AC-2, AC-17) — after T-006
- [x] T-008 [P] backend-engineer — `/v1/chat/completions` (AC-15, SEC-2) — after T-006
- [x] T-009 [P] frontend-engineer — only nginx/CORS header allow/expose changes and no UX change (AC-8, NG-7) — after T-001
- [x] T-010 [P] platform-engineer — K8s manifests, NetworkPolicies, KEDA, recording rules (AC-12, SEC-10, SEC-11, ADR-001) — after T-001
- [x] T-011 [P] platform-engineer — Prometheus alerts, Grafana routing row, `/metrics` restriction (AC-9, SEC-7) — after T-004
- [x] T-012 platform-engineer — `scripts/benchmark.py` incl. chaos run (AC-13, AC-14) — after T-006
- [x] T-013 [P] backend-engineer — auth, rate limits, cloud ceiling, `ALLOW_CLOUD_FALLBACK` (SEC-1, SEC-8, SEC-9, SEC-12) — after T-001
- [x] T-014 backend-engineer — `ROUTING_MODE` static/policy switch and regression test (AC-16) — after T-006

## Coverage

Every AC-1…AC-17 and SEC-1…SEC-12 is referenced above (AC-10 also covered by the CI canary test in T-002). T-010/T-011/T-012 produce manifests, rules and a benchmark script as code/config; AC-12/AC-13/AC-14 still require a run against a real GPU/Kubernetes cluster to produce evidence (see SPEC-001 §26 Implementation Notes).

## Verification evidence (2026-12-17)

- `pytest tests/` — 61 passed (policy engine, circuit breaker, executor failover/stall/queue-shed, auth, registry, backend adapters incl. Claude/vLLM SSE parsing, log canary, integration headers for AC-1/AC-3/AC-16, `/v1` AC-15/OQ-4).
- `docker compose config` and all `deploy/k8s/*.yaml` — parsed without error.
- `pyflakes` — clean on all touched/added files.
