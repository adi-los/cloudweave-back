"""
services/session_service.py — Real session tracking.

Records every login with IP, User-Agent, and async IP geolocation.
Supports per-session revocation via the jti (JWT ID) claim.
"""
from __future__ import annotations

import logging
import re
from typing import List

import httpx
from psycopg2.extras import RealDictCursor

from services.database import get_conn

logger = logging.getLogger(__name__)


# ── User-Agent parser ─────────────────────────────────────────────────────────

def _parse_ua(ua: str) -> tuple[str, str, str]:
    """Returns (device_type, browser, os). Pure-Python, no extra deps."""
    if not ua:
        return "desktop", "Unknown", "Unknown"

    u = ua.lower()

    # ── Device type
    if re.search(r"iphone|ipod|(android.*mobile)|windows phone|blackberry|silk", u):
        device = "mobile"
    elif re.search(r"ipad|(android(?!.*mobile))|tablet", u):
        device = "tablet"
    else:
        device = "desktop"

    # ── OS
    if "windows nt" in u:
        nt_map = {"10.0": "11/10", "6.3": "8.1", "6.2": "8", "6.1": "7", "6.0": "Vista", "5.1": "XP"}
        m = re.search(r"windows nt ([\d.]+)", u)
        ver = nt_map.get(m.group(1), m.group(1)) if m else ""
        os_ = f"Windows {ver}".strip()
    elif "iphone os" in u or "cpu os" in u:
        m = re.search(r"(?:iphone os|cpu os) ([\d_]+)", u)
        os_ = "iOS " + m.group(1).replace("_", ".") if m else "iOS"
    elif "mac os x" in u:
        m = re.search(r"mac os x ([\d_.]+)", u)
        os_ = "macOS " + m.group(1).replace("_", ".") if m else "macOS"
    elif "android" in u:
        m = re.search(r"android ([\d.]+)", u)
        os_ = "Android " + m.group(1) if m else "Android"
    elif "linux" in u:
        os_ = "Linux"
    elif "cros" in u:
        os_ = "ChromeOS"
    else:
        os_ = "Unknown"

    # ── Browser (order matters: Edge > Chrome > Firefox > Safari > Opera)
    if re.search(r"edg/|edghtml/|edge/", u):
        m = re.search(r"edg(?:e|html)?/([\d]+)", u)
        browser = f"Edge {m.group(1)}" if m else "Edge"
    elif "opr/" in u or "opera" in u:
        m = re.search(r"opr/([\d]+)", u)
        browser = f"Opera {m.group(1)}" if m else "Opera"
    elif "chrome/" in u and "chromium" not in u:
        m = re.search(r"chrome/([\d]+)", u)
        browser = f"Chrome {m.group(1)}" if m else "Chrome"
    elif "firefox/" in u:
        m = re.search(r"firefox/([\d]+)", u)
        browser = f"Firefox {m.group(1)}" if m else "Firefox"
    elif "safari/" in u:
        m = re.search(r"version/([\d]+)", u)
        browser = f"Safari {m.group(1)}" if m else "Safari"
    elif "curl" in u:
        browser = "cURL"
    elif "python" in u or "httpx" in u:
        browser = "Script"
    else:
        browser = "Unknown"

    return device, browser, os_


# ── IP helpers ────────────────────────────────────────────────────────────────

_LOCAL_IPS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "unknown"}


async def _geolocate(ip: str) -> tuple[str, str, str]:
    """Returns (city, country, country_code) via ip-api.com (free tier)."""
    if not ip or ip in _LOCAL_IPS:
        return "Local", "Local", "LC"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(
                f"http://ip-api.com/json/{ip}",
                params={"fields": "status,country,countryCode,city"},
            )
            data = r.json()
            if data.get("status") == "success":
                return (
                    data.get("city", "") or "",
                    data.get("country", "") or "",
                    data.get("countryCode", "") or "",
                )
    except Exception as exc:
        logger.debug("Geolocation failed for %s: %s", ip, exc)
    return "", "", ""


# ── Session CRUD ──────────────────────────────────────────────────────────────

async def create_session(
    user_id: str,
    jti: str,
    ip_address: str,
    user_agent: str,
) -> dict:
    """Record a new session. Geolocates IP asynchronously."""
    device_type, browser, os_ = _parse_ua(user_agent)
    city, country, country_code = await _geolocate(ip_address)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                INSERT INTO k8s.user_sessions
                    (user_id, jti, ip_address, user_agent,
                     device_type, browser, os, city, country, country_code)
                VALUES
                    (%(user_id)s, %(jti)s, %(ip_address)s, %(user_agent)s,
                     %(device_type)s, %(browser)s, %(os)s, %(city)s, %(country)s, %(country_code)s)
                RETURNING *
            """, {
                "user_id": user_id, "jti": jti,
                "ip_address": ip_address, "user_agent": user_agent,
                "device_type": device_type, "browser": browser, "os": os_,
                "city": city, "country": country, "country_code": country_code,
            })
            return dict(cur.fetchone())


def list_sessions(user_id: str) -> List[dict]:
    """Return all non-revoked sessions for a user, newest first."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT * FROM k8s.user_sessions
                WHERE user_id = %s AND revoked_at IS NULL
                ORDER BY last_active_at DESC
            """, (user_id,))
            return [dict(r) for r in cur.fetchall()]


def touch_session(jti: str) -> None:
    """Update last_active_at for the given session (called on every authed request)."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE k8s.user_sessions SET last_active_at = NOW() WHERE jti = %s AND revoked_at IS NULL",
                    (jti,),
                )
    except Exception as exc:
        logger.debug("touch_session failed: %s", exc)


def is_revoked(jti: str) -> bool:
    """Return True if this token has been explicitly revoked."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM k8s.user_sessions WHERE jti = %s AND revoked_at IS NOT NULL LIMIT 1",
                    (jti,),
                )
                return cur.fetchone() is not None
    except Exception:
        return False


def revoke_session(session_id: str, user_id: str) -> bool:
    """Mark a specific session as revoked. Returns True if found."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE k8s.user_sessions
                SET revoked_at = NOW()
                WHERE id = %s AND user_id = %s AND revoked_at IS NULL
                RETURNING id
            """, (session_id, user_id))
            return cur.fetchone() is not None


def revoke_all_except(user_id: str, current_jti: str) -> int:
    """Revoke all sessions except the current one. Returns count revoked."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE k8s.user_sessions
                SET revoked_at = NOW()
                WHERE user_id = %s AND jti != %s AND revoked_at IS NULL
                RETURNING id
            """, (user_id, current_jti))
            return len(cur.fetchall())
