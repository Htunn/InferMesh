# DR-002: Design Review — ADR-001 Policy-Based Routing and Kubernetes GPU Plane

| Field | Value |
| :--- | :--- |
| **ID** | DR-002 |
| **Subject** | [ADR-001](../adr/ADR-001-dynamic-routing-and-k8s-gpu-plane.md) |
| **Parent** | DR-001 (Epic) |
| **Status** | Registered |
| **Registered** | 2026-12-14 |
| **Presenter** | — *(not assigned)* |
| **Reviewers** | — *(not assigned)* |
| **Review date / outcome** | — *(pending review or Management exemption)* |
| **Ticket** | — *(none provided)* |
| **Rating** | — *(not assigned)* |

## Why this decision needs review
It is costly to reverse in two places: the prime-then-stream response contract (clients and benchmarks depend on it) and the choice to keep circuit state in-process. The KEDA/GPU choices are reversible by manifest change.

## Points to examine
1. Delayed response headers (first-token time) versus sending headers immediately.
2. In-process per-worker circuit state versus Redis now; criteria for superseding the ADR (`infermesh_failover_total` churn).
3. Deferring Go; the trigger to revisit is a missed G-3 after fixing the sync Gemini loop and per-request clients.
4. Metric-name stability through Prometheus recording rules against a pinned vLLM version.
5. Full-GPU default versus MIG slices.
6. Retaining `ROUTING_MODE=static` as the rollback path for at least one release.

## Outcome
*(blank until recorded)*
