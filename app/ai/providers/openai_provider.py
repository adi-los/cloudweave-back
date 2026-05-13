"""
OpenAI provider implementation.
Uses the OpenAI Chat Completions API (compatible with any OpenAI-like endpoint).
"""
from __future__ import annotations

import httpx

from app.ai.providers.base import BaseProvider
from core.config import settings


class OpenAIProvider(BaseProvider):
    """Sends requests to the OpenAI Chat Completions API."""

    async def generate(self, model: str, messages: list[dict], tools: list[dict] = None) -> tuple[str, list[dict]]:
        if not settings.openai_api_key:
            raise ValueError("OPENAI_API_KEY is not configured.")

        url = f"{settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools

        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 400 and "tools" in payload:
                payload.pop("tools")
                resp = await client.post(url, headers=headers, json=payload)
                
            resp.raise_for_status()
            data = resp.json()
            message = data["choices"][0]["message"]
            content = message.get("content", "")
            tool_calls = message.get("tool_calls", [])
            return content, tool_calls
