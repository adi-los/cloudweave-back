"""
/api/gitlab — GitLab integration endpoints.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from services.gitlab_service import gitlab_service

router = APIRouter(prefix="/gitlab", tags=["GitLab"])


# ── Request models ─────────────────────────────────────────────────────────────

class CreateProjectRequest(BaseModel):
    name: str
    description: str = ""
    visibility: str = "private"
    namespace_id: Optional[int] = None
    type: str = "python"  # python | nextjs


class UpdateProjectRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    visibility: Optional[str] = None
    default_branch: Optional[str] = None


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/status", summary="GitLab instance health and version")
async def get_status() -> Dict[str, Any]:
    try:
        return await gitlab_service.get_status()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/namespaces", summary="List GitLab namespaces (groups + personal)")
async def list_namespaces() -> List[Dict[str, Any]]:
    try:
        return await gitlab_service.list_namespaces()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/projects", summary="List all accessible GitLab projects")
async def list_projects(
    search: Optional[str] = Query(None, description="Filter by name"),
) -> List[Dict[str, Any]]:
    try:
        return await gitlab_service.list_projects(search=search)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post(
    "/projects",
    status_code=status.HTTP_201_CREATED,
    summary="Create a GitLab project and push CI/CD + Dockerfile templates",
)
async def create_project(req: CreateProjectRequest) -> Dict[str, Any]:
    try:
        return await gitlab_service.create_project(
            name=req.name,
            description=req.description,
            visibility=req.visibility,
            namespace_id=req.namespace_id,
            project_type=req.type,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/projects/{project_id}", summary="Get GitLab project details")
async def get_project(project_id: int) -> Dict[str, Any]:
    try:
        return await gitlab_service.get_project(project_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.put("/projects/{project_id}", summary="Update a GitLab project")
async def update_project(project_id: int, req: UpdateProjectRequest) -> Dict[str, Any]:
    try:
        return await gitlab_service.update_project(
            project_id,
            name=req.name,
            description=req.description,
            visibility=req.visibility,
            default_branch=req.default_branch,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.delete("/projects/{project_id}", summary="Delete a GitLab project")
async def delete_project(project_id: int) -> dict:
    try:
        await gitlab_service.delete_project(project_id)
        return {"deleted": True}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/projects/{project_id}/tags", summary="List tags (versions) for a project")
async def get_project_tags(project_id: int, per_page: int = Query(20, ge=1, le=100)) -> List[Dict[str, Any]]:
    try:
        return await gitlab_service.get_project_tags(project_id, per_page=per_page)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/projects/{project_id}/pipelines", summary="List pipelines for a project")
async def get_project_pipelines(
    project_id: int,
    per_page: int = Query(30, ge=1, le=100),
) -> List[Dict[str, Any]]:
    try:
        return await gitlab_service.get_project_pipelines(project_id, per_page=per_page)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/pipelines", summary="All recent pipelines across all projects")
async def list_all_pipelines() -> List[Dict[str, Any]]:
    try:
        return await gitlab_service.list_all_pipelines()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/runners", summary="List GitLab runners")
async def list_runners() -> List[Dict[str, Any]]:
    try:
        return await gitlab_service.list_runners()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/templates/{project_type}", summary="Get CI/CD and Dockerfile templates for a project type")
async def get_template(project_type: str) -> Dict[str, str]:
    tpl = gitlab_service.get_template(project_type)
    if not tpl.get("ci"):
        raise HTTPException(status_code=404, detail=f"No template for type '{project_type}'")
    return tpl
