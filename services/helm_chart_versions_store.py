"""
helm_chart_versions_store — fetch index.yaml from a Helm registry (Nexus/Harbor/Chartmuseum)
and sync all chart versions into the DB table k8s.helm_chart_versions.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx
import yaml
from psycopg2.extras import RealDictCursor, execute_values

from services.database import get_conn

logger = logging.getLogger(__name__)


async def sync_repo_versions(
    repo_id: str,
    url: str,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> int:
    """
    Fetch {url}/index.yaml, parse all chart entries, and upsert them into the DB.
    Returns the number of versions synced.
    """
    index_url = url.rstrip("/") + "/index.yaml"
    auth = (username, password) if username and password else None

    try:
        async with httpx.AsyncClient(timeout=30.0, verify=False) as client:
            resp = await client.get(index_url, auth=auth)
            resp.raise_for_status()
            index: Dict[str, Any] = yaml.safe_load(resp.text)
    except Exception as exc:
        logger.error("Failed to fetch index.yaml from %s: %s", index_url, exc)
        raise RuntimeError(f"Could not fetch index.yaml from {index_url}: {exc}") from exc

    entries = index.get("entries", {})
    rows = []
    for chart_name, versions in entries.items():
        for v in versions or []:
            rows.append((
                repo_id,
                chart_name,
                str(v.get("version") or ""),
                str(v.get("appVersion") or ""),
                str(v.get("description") or ""),
            ))

    if not rows:
        return 0

    with get_conn() as conn:
        with conn.cursor() as cur:
            # Replace all versions for this repo with the fresh data
            cur.execute(
                "DELETE FROM k8s.helm_chart_versions WHERE repo_id = %s", (repo_id,)
            )
            execute_values(
                cur,
                """
                INSERT INTO k8s.helm_chart_versions
                    (repo_id, chart_name, chart_version, app_version, description)
                VALUES %s
                ON CONFLICT (repo_id, chart_name, chart_version) DO UPDATE
                    SET app_version = EXCLUDED.app_version,
                        description = EXCLUDED.description,
                        synced_at   = NOW()
                """,
                rows,
            )
        conn.commit()

    logger.info("Synced %d chart versions from repo %s", len(rows), repo_id)
    return len(rows)


def get_chart_versions(chart_name: str) -> List[Dict[str, Any]]:
    """
    Return all known versions for a chart name across all synced repos,
    ordered newest-first (by insertion order / synced_at).
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT  v.chart_version,
                        v.app_version,
                        v.description,
                        r.name  AS repo_name,
                        v.synced_at
                FROM    k8s.helm_chart_versions v
                JOIN    k8s.helm_repos r ON r.id = v.repo_id
                WHERE   v.chart_name = %s
                ORDER BY v.id DESC
                """,
                (chart_name,),
            )
            return [dict(row) for row in cur.fetchall()]


def list_chart_names() -> List[str]:
    """Return distinct chart names across all synced repos."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT chart_name FROM k8s.helm_chart_versions ORDER BY chart_name"
            )
            return [row[0] for row in cur.fetchall()]
