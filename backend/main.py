import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from db.base import init_db
from rag.embedder import get_embedder
from routers import inference
from routers import openai_compat
from routers import rag as rag_router
from routers.inference_backends import aclose_shared_client
from routers.metrics import get_metrics
from routing.context import build_routing_context
from routing.health import run_health_scraper

load_dotenv()

# ---------------------------------------------------------------------------
# Logging — structured to stdout so Docker / log aggregators can consume it
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# SEC-5: httpx/httpcore log full request URLs (including query strings) at
# INFO. Silence them so a misconfigured adapter can never leak an API key
# that ends up in a URL (AC-10).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Resolve config once at module level so it is available before lifespan
# ---------------------------------------------------------------------------
_INFERENCE_PROVIDER = os.getenv("INFERENCE_PROVIDER", "ollama")
_FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
_ROUTING_MODE = os.getenv("ROUTING_MODE", "static").lower()

# SPEC-001 AC-8: response headers the PWA/agent clients must be able to read.
_EXPOSE_HEADERS = [
    "X-Routed-Provider",
    "X-TTFT-Ms",
    "X-Cache-Status",
    "X-Request-ID",
    "X-RAG-Status",
]
_ALLOW_HEADERS = ["Content-Type", "X-Inference-Tier", "X-Max-TTFT-Ms", "Authorization"]


# ---------------------------------------------------------------------------
# Lifespan — startup validation, graceful shutdown
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[type-arg]
    logger.info("Starting InferMesh Proxy")
    logger.info("Routing mode       : %s", _ROUTING_MODE)
    logger.info("Inference provider : %s (used when ROUTING_MODE=static)", _INFERENCE_PROVIDER)
    logger.info("CORS allowed origin: %s", _FRONTEND_ORIGIN)

    # Validate provider-specific config (static mode only)
    if _ROUTING_MODE == "static":
        if _INFERENCE_PROVIDER == "gemini" and not os.getenv("GOOGLE_API_KEY"):
            logger.warning(
                "INFERENCE_PROVIDER=gemini but GOOGLE_API_KEY is not set — "
                "all /api/chat requests will return 500 until the key is added."
            )
        elif _INFERENCE_PROVIDER == "openai" and not os.getenv("OPENAI_API_KEY"):
            logger.warning("INFERENCE_PROVIDER=openai but OPENAI_API_KEY is not set")
        elif _INFERENCE_PROVIDER == "vllm":
            vllm_url = os.getenv("VLLM_BASE_URL", "http://localhost:8000")
            logger.info("vLLM backend URL: %s", vllm_url)
        elif _INFERENCE_PROVIDER == "claude":
            for var in ("CLAUDE_API_KEY", "CLAUDE_BASE_URL", "CLAUDE_MODEL"):
                if not os.getenv(var):
                    logger.warning("INFERENCE_PROVIDER=claude but %s is not set", var)

    # SPEC-001 routing context (registry, breakers, health, auth, cloud ceiling)
    # is built regardless of mode so `ROUTING_MODE=policy` can be toggled live
    # by restarting the process without further code changes (AC-16 rollback).
    routing_ctx = build_routing_context()
    app.state.routing = routing_ctx
    if routing_ctx.mode == "policy":
        routing_ctx.health_task = asyncio.create_task(
            run_health_scraper(
                routing_ctx.registry,
                routing_ctx.health,
                routing_ctx.health_client,
                routing_ctx.health_stop_event,
            )
        )

    # Initialize batch processor (optional, configurable)
    batch_enabled = os.getenv("BATCH_ENABLED", "false").lower() == "true"
    if batch_enabled:
        from routers.batch_processor import get_batch_processor
        processor = get_batch_processor()
        await processor.start()
        logger.info("Batch processor started (max_batch=%d)", processor.max_batch_size)
        app.state.batch_processor = processor
    else:
        logger.info("Batch processing disabled (set BATCH_ENABLED=true to enable)")
        app.state.batch_processor = None

    # RAG pipeline — initialise DB tables and load the embedding model once
    _db_enabled = os.getenv("DATABASE_URL") is not None
    app.state.rag_enabled = _db_enabled
    if _db_enabled:
        try:
            await init_db()
            app.state.embedder = get_embedder()
            logger.info("RAG pipeline ready (embedder: %s)", os.getenv("EMBEDDER_PROVIDER", "local"))
        except Exception:  # noqa: BLE001
            logger.exception(
                "RAG pipeline failed to initialise — /api/rag/* endpoints will return 503. "
                "Set DATABASE_URL to enable RAG."
            )
            app.state.embedder = None
    else:
        logger.info("DATABASE_URL not set — RAG pipeline disabled")
        app.state.embedder = None

    yield  # application runs here

    # Shutdown
    logger.info("Shutting down InferMesh Proxy")
    if app.state.batch_processor:
        await app.state.batch_processor.stop()
        logger.info("Batch processor stopped")
    if routing_ctx.health_task:
        routing_ctx.health_stop_event.set()
        routing_ctx.health_task.cancel()
    await routing_ctx.health_client.aclose()
    await aclose_shared_client()


# ---------------------------------------------------------------------------
# App — hide interactive docs in production to reduce attack surface
# ---------------------------------------------------------------------------
_is_production = _INFERENCE_PROVIDER in ("gemini", "openai", "vllm", "claude") or _ROUTING_MODE == "policy"

app = FastAPI(
    title="InferMesh Gateway",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None if _is_production else "/docs",
    redoc_url=None,
    openapi_url=None if _is_production else "/openapi.json",
)

# ---------------------------------------------------------------------------
# CORS — strict allowlist; never use wildcard in production
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=[_FRONTEND_ORIGIN],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=_ALLOW_HEADERS,
    expose_headers=_EXPOSE_HEADERS,
)

app.include_router(inference.router, prefix="/api")
app.include_router(rag_router.router, prefix="/api/rag")
app.include_router(openai_compat.router)


@app.get("/health")
async def health_root() -> dict:
    """Liveness probe for Docker health checks (internal, no /api prefix)."""
    from routers.prefix_cache import get_prefix_cache
    
    cache = get_prefix_cache()
    cache_stats = cache.stats()
    
    health_data = {
        "status": "ok",
        "provider": _INFERENCE_PROVIDER,
        "routing_mode": _ROUTING_MODE,
        "cache": {
            "size": cache_stats["size"],
            "hit_rate": round(cache_stats["hit_rate"], 3),
        },
    }
    
    if app.state.batch_processor:
        processor = app.state.batch_processor
        health_data["batch"] = {
            "enabled": True,
            "queue_length": len(processor.queue),
        }
    
    return health_data


@app.get("/api/health")
async def health_api() -> dict:
    """Health endpoint accessible through nginx proxy."""
    return await health_root()


@app.get("/metrics", response_class=PlainTextResponse)
async def metrics_root() -> str:
    """
    Prometheus metrics endpoint.

    Not reachable from the public ingress in production (SEC-7) — restrict at
    the reverse proxy / NetworkPolicy layer; Prometheus scrapes the pod
    network directly. See nginx.conf and deploy/k8s/*-networkpolicy.yaml.
    """
    return get_metrics().decode()


@app.get("/api/metrics", response_class=PlainTextResponse)
async def metrics_api() -> str:
    """Metrics endpoint accessible through nginx proxy."""
    return await metrics_root()
