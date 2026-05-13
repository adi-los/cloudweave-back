"""
alerts/slack.py — Send formatted alert messages to a Slack Incoming Webhook.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

import httpx

logger = logging.getLogger(__name__)

# ── Severity colour map (Slack side-bar colours) ──────────────────────────────

_COLOURS = {
    "critical": "#E53E3E",   # red
    "warning":  "#DD6B20",   # orange
    "info":     "#3182CE",   # blue
}

# ── Low-level sender ──────────────────────────────────────────────────────────

async def send_raw(webhook_url: str, payload: Dict[str, Any]) -> bool:
    """POST a JSON payload to the Slack webhook. Returns True on success."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(webhook_url, json=payload)
            if resp.status_code != 200:
                logger.warning("Slack webhook returned %s: %s", resp.status_code, resp.text)
                return False
        return True
    except Exception as exc:
        logger.error("Failed to reach Slack webhook: %s", exc)
        return False


# ── Formatted alert builder ───────────────────────────────────────────────────

def _build_payload(
    *,
    severity: str,        # critical | warning | info
    title: str,
    cluster: str,
    fields: List[tuple[str, str]],  # [(label, value), ...]
    footer: str = "Procia Cloud Alerting",
) -> Dict[str, Any]:
    """Build a Slack Block Kit payload with a coloured attachment."""
    colour = _COLOURS.get(severity, _COLOURS["info"])
    emoji  = "🚨" if severity == "critical" else ("⚠️" if severity == "warning" else "ℹ️")

    field_blocks = [
        {
            "type": "mrkdwn",
            "text": f"*{label}*\n{value}",
        }
        for label, value in fields
    ]

    # Split fields into rows of 2
    field_rows: List[Dict] = []
    for i in range(0, len(field_blocks), 2):
        field_rows.append({
            "type": "section",
            "fields": field_blocks[i : i + 2],
        })

    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"{emoji} {title}", "emoji": True},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*Cluster:* `{cluster}`"},
        },
        *field_rows,
        {"type": "divider"},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"_{footer}_"}],
        },
    ]

    return {
        "attachments": [
            {
                "color":  colour,
                "blocks": blocks,
            }
        ]
    }


async def send_alert(
    webhook_url: str,
    *,
    severity: str,
    title: str,
    cluster: str,
    fields: List[tuple[str, str]],
) -> bool:
    payload = _build_payload(severity=severity, title=title, cluster=cluster, fields=fields)
    return await send_raw(webhook_url, payload)
