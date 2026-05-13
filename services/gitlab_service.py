"""
GitLab API service — async HTTP client wrapping the GitLab REST API v4.

URL and token are loaded from env vars GITLAB_URL / GITLAB_TOKEN (see core/config.py).
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from core.config import settings

# ── CI/CD + Dockerfile templates ──────────────────────────────────────────────

_PYTHON_CI = """\
stages:
  - test
  - build

variables:
  PIP_CACHE_DIR: "$CI_PROJECT_DIR/.pip-cache"

default:
  cache:
    key: "$CI_PROJECT_ID"
    paths:
      - .pip-cache/

test:
  stage: test
  image: python:3.11-slim
  before_script:
    - pip install -r requirements.txt
  script:
    - python -m pytest tests/ -v --tb=short
  allow_failure: true

lint:
  stage: test
  image: python:3.11-slim
  before_script:
    - pip install ruff
  script:
    - ruff check .
  allow_failure: true

build:
  stage: build
  image:
    name: gcr.io/kaniko-project/executor:v1.14.0-debug
    entrypoint: [""]
  script:
    - mkdir -p /kaniko/.docker
    - echo "{\\"auths\\":{\\"$CI_REGISTRY\\":{\\"auth\\":\\"$(printf "%s:%s" "${CI_REGISTRY_USER}" "${CI_REGISTRY_PASSWORD}" | base64 | tr -d '\\n')\\"}}}" > /kaniko/.docker/config.json
    - /kaniko/executor
      --context "${CI_PROJECT_DIR}"
      --dockerfile "${CI_PROJECT_DIR}/Dockerfile"
      --destination "${CI_REGISTRY_IMAGE}:${CI_COMMIT_SHORT_SHA}"
      --destination "${CI_REGISTRY_IMAGE}:latest"
  only:
    - main
    - develop
"""

_PYTHON_DOCKERFILE = """\
FROM python:3.11-slim AS base

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \\
    gcc \\
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
"""

_NEXTJS_CI = """\
stages:
  - test
  - build

default:
  cache:
    key:
      files:
        - package-lock.json
    paths:
      - node_modules/
    policy: pull-push

typecheck:
  stage: test
  image: node:20-alpine
  before_script:
    - npm ci
  script:
    - npm run type-check
  allow_failure: true

lint:
  stage: test
  image: node:20-alpine
  before_script:
    - npm ci
  script:
    - npm run lint
  allow_failure: true

build:
  stage: build
  image:
    name: gcr.io/kaniko-project/executor:v1.14.0-debug
    entrypoint: [""]
  script:
    - mkdir -p /kaniko/.docker
    - echo "{\\"auths\\":{\\"$CI_REGISTRY\\":{\\"auth\\":\\"$(printf "%s:%s" "${CI_REGISTRY_USER}" "${CI_REGISTRY_PASSWORD}" | base64 | tr -d '\\n')\\"}}}" > /kaniko/.docker/config.json
    - /kaniko/executor
      --context "${CI_PROJECT_DIR}"
      --dockerfile "${CI_PROJECT_DIR}/Dockerfile"
      --destination "${CI_REGISTRY_IMAGE}:${CI_COMMIT_SHORT_SHA}"
      --destination "${CI_REGISTRY_IMAGE}:latest"
      --build-arg NEXT_PUBLIC_APP_VERSION=${CI_COMMIT_SHORT_SHA}
  only:
    - main
    - develop
"""

_NEXTJS_DOCKERFILE = """\
# ── deps ──────────────────────────────────────────────────────────────────────
FROM node:20-alpine AS deps
WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm ci

# ── builder ───────────────────────────────────────────────────────────────────
FROM node:20-alpine AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

ARG NEXT_PUBLIC_APP_VERSION=dev
ENV NEXT_PUBLIC_APP_VERSION=$NEXT_PUBLIC_APP_VERSION
ENV NEXT_TELEMETRY_DISABLED=1

RUN npm run build

# ── runner ────────────────────────────────────────────────────────────────────
FROM node:20-alpine AS runner
WORKDIR /app

ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1

RUN addgroup --system --gid 1001 nodejs && \\
    adduser --system --uid 1001 nextjs

COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs

EXPOSE 3000
ENV PORT=3000
ENV HOSTNAME="0.0.0.0"

CMD ["node", "server.js"]
"""

TEMPLATES: Dict[str, Dict[str, str]] = {
    "python": {"ci": _PYTHON_CI, "dockerfile": _PYTHON_DOCKERFILE},
    "nextjs": {"ci": _NEXTJS_CI, "dockerfile": _NEXTJS_DOCKERFILE},
}


# ── Service ────────────────────────────────────────────────────────────────────

class GitLabService:
    """Thin async wrapper around the GitLab REST API v4."""

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"{settings.gitlab_url}/api/v4",
            headers={"PRIVATE-TOKEN": settings.gitlab_token},
            timeout=30.0,
            verify=False,  # allow self-signed / private CA certs
        )

    # ── Status ────────────────────────────────────────────────────────────────

    async def get_status(self) -> Dict[str, Any]:
        """Return GitLab instance health and version info."""
        async with self._client() as client:
            # Use /version as health indicator — if it responds the instance is up
            version_data: Dict[str, Any] = {}
            healthy = False
            try:
                vr = await client.get("/version")
                if vr.status_code == 200:
                    version_data = vr.json()
                    healthy = True
            except Exception:
                pass

            # Count runners: try /runners/all (admin), fall back to /runners
            runners_count = 0
            try:
                rr = await client.get("/runners/all", params={"per_page": 100})
                if rr.status_code == 200:
                    runners_count = len(rr.json())
                else:
                    rr2 = await client.get("/runners", params={"per_page": 100})
                    if rr2.status_code == 200:
                        runners_count = len(rr2.json())
            except Exception:
                pass

            # Count projects via x-total header (lightweight — only fetches 1 item)
            projects_count = 0
            try:
                pr = await client.get("/projects", params={"per_page": 1})
                projects_count = int(pr.headers.get("x-total", "0"))
            except Exception:
                pass

            return {
                "healthy": healthy,
                "version": version_data.get("version", "unknown"),
                "revision": version_data.get("revision", "unknown"),
                "url": settings.gitlab_url,
                "runners_count": runners_count,
                "projects_count": projects_count,
            }

    # ── Projects ──────────────────────────────────────────────────────────────

    async def list_projects(
        self, search: Optional[str] = None, per_page: int = 50
    ) -> List[Dict[str, Any]]:
        async with self._client() as client:
            params: Dict[str, Any] = {
                "per_page": per_page,
                "order_by": "last_activity_at",
                "sort": "desc",
            }
            if search:
                params["search"] = search

            resp = await client.get("/projects", params=params)
            resp.raise_for_status()
            projects = resp.json()

            # Attach last pipeline info for each project concurrently
            async def attach_pipeline(proj: Dict[str, Any]) -> Dict[str, Any]:
                try:
                    pr = await client.get(
                        f"/projects/{proj['id']}/pipelines",
                        params={"per_page": 1, "order_by": "id", "sort": "desc"},
                    )
                    if pr.status_code == 200:
                        plist = pr.json()
                        proj["last_pipeline"] = plist[0] if plist else None
                    else:
                        proj["last_pipeline"] = None
                except Exception:
                    proj["last_pipeline"] = None
                return proj

            enriched = await asyncio.gather(*[attach_pipeline(p) for p in projects])
            return list(enriched)

    async def get_project(self, project_id: int) -> Dict[str, Any]:
        async with self._client() as client:
            resp = await client.get(f"/projects/{project_id}", params={"statistics": True})
            resp.raise_for_status()
            return resp.json()

    async def list_namespaces(self) -> List[Dict[str, Any]]:
        async with self._client() as client:
            resp = await client.get("/namespaces", params={"per_page": 100})
            resp.raise_for_status()
            return resp.json()

    async def create_project(
        self,
        name: str,
        description: str,
        visibility: str,
        namespace_id: Optional[int],
        project_type: str,
    ) -> Dict[str, Any]:
        async with self._client() as client:
            body: Dict[str, Any] = {
                "name": name,
                "description": description,
                "visibility": visibility,
                "initialize_with_readme": True,
                "topics": [project_type],
            }
            if namespace_id:
                body["namespace_id"] = namespace_id

            resp = await client.post("/projects", json=body)
            resp.raise_for_status()
            project = resp.json()

            # Push CI/CD and Dockerfile templates if available
            tpl = TEMPLATES.get(project_type)
            if tpl:
                pid = project["id"]
                # Poll until the default branch exists (repo fully initialised)
                branch = await self._wait_for_branch(
                    client, pid, project.get("default_branch") or "main"
                )
                try:
                    await self._push_file(
                        client, pid, ".gitlab-ci.yml", tpl["ci"],
                        "ci: add CI/CD pipeline template", branch,
                    )
                    await self._push_file(
                        client, pid, "Dockerfile", tpl["dockerfile"],
                        "chore: add Dockerfile template", branch,
                    )
                    project["templates_pushed"] = True
                except Exception as exc:
                    # Project was created successfully; template push is non-fatal
                    project["templates_pushed"] = False
                    project["templates_error"] = str(exc)

            return project

    async def _wait_for_branch(
        self,
        client: httpx.AsyncClient,
        project_id: int,
        branch: str,
        max_wait: int = 15,
    ) -> str:
        """Poll until the branch exists in the repo (repo initialisation may take a few seconds)."""
        for _ in range(max_wait):
            try:
                r = await client.get(f"/projects/{project_id}/repository/branches/{branch}")
                if r.status_code == 200:
                    return branch
            except Exception:
                pass
            await asyncio.sleep(1)
        # Return whatever branch name we have — push may still work
        return branch

    async def _push_file(
        self,
        client: httpx.AsyncClient,
        project_id: int,
        file_path: str,
        content: str,
        message: str,
        branch: str = "main",
    ) -> None:
        encoded = quote(file_path, safe="")
        body = {
            "branch": branch,
            "content": content,
            "commit_message": message,
            "encoding": "text",
        }
        r = await client.post(f"/projects/{project_id}/repository/files/{encoded}", json=body)
        if 200 <= r.status_code < 300:
            return
        if r.status_code in (400, 422):
            # File already exists — update instead
            r2 = await client.put(f"/projects/{project_id}/repository/files/{encoded}", json=body)
            if 200 <= r2.status_code < 300:
                return
            raise RuntimeError(f"push_file PUT {file_path} failed: {r2.status_code} {r2.text}")
        raise RuntimeError(f"push_file POST {file_path} failed: {r.status_code} {r.text}")

    # ── Pipelines ─────────────────────────────────────────────────────────────

    async def get_project_pipelines(
        self, project_id: int, per_page: int = 30
    ) -> List[Dict[str, Any]]:
        async with self._client() as client:
            resp = await client.get(
                f"/projects/{project_id}/pipelines",
                params={"per_page": per_page, "order_by": "id", "sort": "desc"},
            )
            resp.raise_for_status()
            pipelines = resp.json()

            # Enrich each pipeline with its commit message (concurrent)
            async def enrich(p: Dict[str, Any]) -> Dict[str, Any]:
                try:
                    cr = await client.get(
                        f"/projects/{project_id}/repository/commits/{p['sha']}"
                    )
                    if cr.status_code == 200:
                        c = cr.json()
                        p["commit_title"] = c.get("title", "")
                        p["commit_author_name"] = c.get("author_name", "")
                except Exception:
                    p.setdefault("commit_title", "")
                    p.setdefault("commit_author_name", "")
                return p

            enriched = await asyncio.gather(*[enrich(p) for p in pipelines])
            return list(enriched)

    async def list_all_pipelines(self, per_page: int = 40) -> List[Dict[str, Any]]:
        """Fetch recent pipelines across all accessible projects."""
        projects = await self.list_projects(per_page=20)
        results: List[Dict[str, Any]] = []

        async def fetch_for_project(proj: Dict[str, Any]) -> None:
            try:
                async with self._client() as client:
                    resp = await client.get(
                        f"/projects/{proj['id']}/pipelines",
                        params={"per_page": 5, "order_by": "id", "sort": "desc"},
                    )
                    if resp.status_code == 200:
                        for p in resp.json():
                            p["project_name"] = proj["name"]
                            p["project_namespace"] = proj.get("namespace", {}).get("path", "")
                            p["project_id"] = proj["id"]
                            results.append(p)
            except Exception:
                pass

        await asyncio.gather(*[fetch_for_project(p) for p in projects])
        results.sort(key=lambda x: x.get("id", 0), reverse=True)
        return results[:per_page]

    # ── Project mutations ─────────────────────────────────────────────────────

    async def update_project(
        self,
        project_id: int,
        name: Optional[str] = None,
        description: Optional[str] = None,
        visibility: Optional[str] = None,
        default_branch: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if visibility is not None:
            body["visibility"] = visibility
        if default_branch is not None:
            body["default_branch"] = default_branch
        async with self._client() as client:
            resp = await client.put(f"/projects/{project_id}", json=body)
            resp.raise_for_status()
            return resp.json()

    async def delete_project(self, project_id: int) -> None:
        async with self._client() as client:
            resp = await client.delete(f"/projects/{project_id}")
            resp.raise_for_status()

    # ── Tags (versions) ───────────────────────────────────────────────────────

    async def get_project_tags(self, project_id: int, per_page: int = 20) -> List[Dict[str, Any]]:
        async with self._client() as client:
            resp = await client.get(
                f"/projects/{project_id}/repository/tags",
                params={"per_page": per_page, "order_by": "version", "sort": "desc"},
            )
            if resp.status_code == 404:
                return []  # empty repo / no tags yet
            resp.raise_for_status()
            return resp.json()

    # ── Runners ───────────────────────────────────────────────────────────────

    async def list_runners(self) -> List[Dict[str, Any]]:
        async with self._client() as client:
            # /runners/all requires admin; fall back to /runners for regular tokens
            resp = await client.get("/runners/all", params={"per_page": 100, "status": "online"})
            if resp.status_code in (403, 404):
                resp = await client.get("/runners", params={"per_page": 100})
            resp.raise_for_status()
            return resp.json()

    # ── Templates ─────────────────────────────────────────────────────────────

    def get_template(self, project_type: str) -> Dict[str, str]:
        return TEMPLATES.get(project_type, {"ci": "", "dockerfile": ""})


gitlab_service = GitLabService()
