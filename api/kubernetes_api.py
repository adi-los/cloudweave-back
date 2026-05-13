"""
Master API router — registers all sub-routers under /api prefix.
"""
from __future__ import annotations

from fastapi import APIRouter

from api.routes import (
    access,
    alerts,
    auth,
    clusters,
    console,
    gitlab,
    vpp,
    helm,
    helm_repos,
    metrics,
    namespaces,
    nodes,
    notifications,
    pods,
    proxmox,
    resources,
    scenarios,
    user,
    workloads,
)

api_router = APIRouter(prefix="/api")

api_router.include_router(auth.router)
api_router.include_router(user.router)
api_router.include_router(clusters.router)
api_router.include_router(namespaces.router)
api_router.include_router(nodes.router)
api_router.include_router(pods.router)
api_router.include_router(workloads.router)
api_router.include_router(resources.router)
api_router.include_router(metrics.router)
api_router.include_router(helm.router)
api_router.include_router(helm_repos.router)
api_router.include_router(scenarios.router)
api_router.include_router(alerts.router)
api_router.include_router(notifications.router)
api_router.include_router(gitlab.router)
api_router.include_router(access.router)
api_router.include_router(proxmox.router)
api_router.include_router(console.router)
api_router.include_router(vpp.router)
