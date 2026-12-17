"""
backend/routing — SPEC-001 policy-based multi-tier routing control plane.

Modules
-------
registry.py        Upstream provider registry (reads env/config, drops unconfigured entries)
policy_engine.py   Pure decision function: request features -> (tier, candidate chain, reason)
circuit_breaker.py Per-provider closed/open/half-open breaker
health.py          Background vLLM queue-depth scraper + health snapshot
auth.py            API-key authentication/authorisation for tier override and /v1
executor.py        Prime-then-stream failover executor
"""
