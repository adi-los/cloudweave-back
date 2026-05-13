"""
/api/helm/repos — global Helm repository management (persisted to DB)
"""
from __future__ import annotations

import logging
from typing import List

from fastapi import APIRouter, HTTPException, Query

import services.helm_chart_versions_store as cv_store
import services.helm_repo_store as repo_store
from models.helm_repo import HelmRepoRequest, HelmRepoResponse
from services.helm_service import helm_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/helm/repos", tags=["Helm Repos"])


@router.get("", response_model=List[HelmRepoResponse])
async def list_repos():
    return repo_store.list_repos()


@router.post("", response_model=HelmRepoResponse)
async def add_repo(req: HelmRepoRequest):
    result = repo_store.add_repo(req.name, req.url, req.username, req.password)
    # Sync helm CLI
    await helm_service.repo_add(req.name, req.url, req.username, req.password)
    # Sync versions from index.yaml into DB (best-effort)
    try:
        count = await cv_store.sync_repo_versions(result.id, req.url, req.username, req.password)
        logger.info("Synced %d versions for new repo %s", count, req.name)
    except Exception as exc:
        logger.warning("Version sync failed for %s: %s", req.name, exc)
    return result


@router.delete("/{name}")
async def delete_repo(name: str):
    deleted = repo_store.delete_repo(name)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Repo '{name}' not found")
    await helm_service.repo_remove(name)
    return {"success": True, "message": f"Repo '{name}' removed"}


@router.post("/{name}/update")
async def update_repo(name: str):
    """Update helm CLI index + re-sync all chart versions from index.yaml into DB."""
    row = repo_store.get_repo(name)
    if not row:
        raise HTTPException(status_code=404, detail=f"Repo '{name}' not found")
    # Update helm local cache
    await helm_service.repo_update(name)
    # Re-sync all versions from the registry index.yaml
    try:
        count = await cv_store.sync_repo_versions(
            row["id"], row["url"], row.get("username"), row.get("password")
        )
        return {"success": True, "message": f"Repo '{name}' updated — {count} chart versions synced"}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Helm updated but index.yaml sync failed: {exc}")


@router.post("/sync-all")
async def sync_all_repos():
    """
    Sync every configured repo: update helm CLI cache + fetch index.yaml → upsert all
    chart versions into DB. Frontend calls this once; backend does all the work.
    """
    repos = repo_store.list_repos()
    results = []
    for repo in repos:
        row = repo_store.get_repo(repo.name)
        if not row:
            continue
        try:
            await helm_service.repo_update(repo.name)
            count = await cv_store.sync_repo_versions(
                row["id"], row["url"], row.get("username"), row.get("password")
            )
            results.append({"repo": repo.name, "versions_synced": count, "ok": True})
        except Exception as exc:
            logger.warning("Sync failed for repo %s: %s", repo.name, exc)
            results.append({"repo": repo.name, "error": str(exc), "ok": False})
    return {"synced": results}


@router.get("/chart-versions")
async def get_chart_versions(chart: str = Query(..., min_length=1)):
    """
    Return all known versions for a chart name from the DB (populated by repo sync).
    Frontend calls this when opening the Upgrade modal.
    """
    return cv_store.get_chart_versions(chart)
