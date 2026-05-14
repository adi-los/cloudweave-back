"""
Procia Cloud — FastAPI entry point.

Run:
    uvicorn main:app --reload --host 0.0.0.0 --port 8000

Or via the helper:
    python main.py
"""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.kubernetes_api import api_router
from core.config import settings

# ── Logging ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)


# ── Lifespan (startup / shutdown) ──────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("Starting %s v%s", settings.app_name, settings.app_version)

    # Initialise PostgreSQL pool + ensure schema exists (crashes if unreachable)
    from services.database import init_db
    logger.info("Connecting to database: %s", settings.database_url)
    init_db(settings.database_url)

    # Seed default admin user (no-op if already exists)
    from services.user_store import seed_admin
    seed_admin()

    # Warm up cluster store
    from services.cluster_store import get_store
    store = get_store()
    clusters = store.list()
    logger.info("Cluster store ready — %d cluster(s) in database", len(clusters))

    # Start background alert scheduler
    from alerts.scheduler import start_scheduler
    start_scheduler()

    # Start Proxmox infrastructure sync (stores live data to infra.* tables every 30s)
    from services.proxmox_sync import start_sync_scheduler, sync_all
    start_sync_scheduler()
    import asyncio
    asyncio.ensure_future(sync_all())   # immediate first sync on startup

    # Start XKS cluster status sync (polls Talos/K8s APIs every 60s)
    from app.xks.sync import start_sync_scheduler as xks_start, sync_all as xks_sync_all
    xks_start()
    asyncio.ensure_future(xks_sync_all())  # immediate first sync on startup

    yield

    # Shutdown
    from alerts.scheduler import stop_scheduler
    stop_scheduler()
    from services.proxmox_sync import stop_sync_scheduler
    stop_sync_scheduler()
    from app.xks.sync import stop_sync_scheduler as xks_stop
    xks_stop()
    logger.info("Shutting down %s", settings.app_name)


# ── App factory ────────────────────────────────────────────────────────────────

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="""
## Procia Cloud — Kubernetes Management API

A full-featured Kubernetes management backend built with FastAPI.

### Supported cluster access methods
| Method | Description |
|---|---|
| `kubeconfig_path` | Path to a kubeconfig file on disk |
| `kubeconfig_content` | Raw kubeconfig YAML text (embedded) |
| `service_account` | Bearer token + API server URL |
| `in_cluster` | Auto-detected when running inside a Pod |
| `ssh_proxy` | SSH tunnel to reach an isolated API server |

### Key capabilities
- **Cluster registry** — add / remove / health-check multiple clusters
- **Full resource CRUD** — Pods, Nodes, Deployments, Services, ConfigMaps, Secrets, PVCs, StorageClasses, StatefulSets, DaemonSets, Jobs, CronJobs
- **Helm** — install, upgrade, rollback, uninstall, values editor
- **Metrics** — Kubernetes Metrics Server + optional Prometheus integration
- **Logs** — HTTP fetch or real-time WebSocket streaming
- **Terminal** — interactive `kubectl exec` over WebSocket
- **Scenarios** — one-shot connectivity tests without saving credentials
""",
    openapi_url="/api/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# ── CORS ───────────────────────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=".*",       # Reflects the requesting origin, bypassing the '*' wildcard restriction
    allow_credentials=True,
    allow_methods=["GET", "HEAD", "PUT", "PATCH", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# ── Request timing middleware ──────────────────────────────────────────────────

_CONNECTIVITY_SIGNALS = (
    "connection refused", "unreachable", "timed out", "timeout",
    "maxretryerror", "no route to host", "configexception",
    "no active context", "no cluster", "invalid kube", "unable to connect",
    "name or service not known",
)

# Manual CORS headers for JSONResponse bypasses (used in catch_and_time)
def get_cors_headers(origin: str = "*") -> dict:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET,HEAD,PUT,PATCH,POST,DELETE,OPTIONS",
        "Access-Control-Allow-Headers": "*",
        "Access-Control-Allow-Credentials": "true",
    }

@app.middleware("http")
async def catch_and_time(request: Request, call_next):
    t0 = time.monotonic()
    try:
        response = await call_next(request)
    except Exception as exc:
        exc_msg = str(exc)
        origin = request.headers.get("Origin", "*")
        headers = get_cors_headers(origin)
        if any(s in exc_msg.lower() for s in _CONNECTIVITY_SIGNALS):
            logger.warning("Cluster connectivity error on %s: %s", request.url.path, exc)
            return JSONResponse(status_code=503, content={"detail": exc_msg}, headers=headers)
        logger.error("Unhandled exception on %s: %s", request.url.path, exc, exc_info=True)
        return JSONResponse(status_code=500, content={"detail": exc_msg}, headers=headers)
    ms = round((time.monotonic() - t0) * 1000, 2)
    response.headers["X-Process-Time-Ms"] = str(ms)
    return response

# ── Global exception handlers ──────────────────────────────────────────────────

@app.exception_handler(KeyError)
async def key_error_handler(request: Request, exc: KeyError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(RuntimeError)
async def runtime_error_handler(request: Request, exc: RuntimeError):
    logger.error("RuntimeError: %s", exc)
    return JSONResponse(status_code=500, content={"detail": str(exc)})



# ── Routes ─────────────────────────────────────────────────────────────────────

app.include_router(api_router)

from app.ai.routes import router as ai_router  # noqa: E402
app.include_router(ai_router)

from app.ipam.routes import router as ipam_router  # noqa: E402
app.include_router(ipam_router)

from app.pce.routes import router as pce_router  # noqa: E402
app.include_router(pce_router)

from app.xks.routes import router as xks_router  # noqa: E402
app.include_router(xks_router)


@app.get("/", tags=["Health"], summary="Root health check")
async def root():
    return {
        "name": settings.app_name,
        "version": settings.app_version,
        "status": "ok",
        "docs": "/docs",
    }


@app.get("/health", tags=["Health"], summary="Liveness probe")
async def health():
    from services.cluster_store import get_store
    store = get_store()
    return {
        "status": "ok",
        "clusters_registered": len(store.list()),
    }


# ── Dev runner ─────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_level="debug" if settings.debug else "info",
    )
