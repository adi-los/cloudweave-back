"""
Claude (Anthropic) provider implementation.
"""
from __future__ import annotations

import httpx

from app.ai.providers.base import BaseProvider
from core.config import settings


class ClaudeProvider(BaseProvider):
    """Sends requests to the Anthropic Messages API."""

    async def generate(self, model: str, messages: list[dict], tools: list[dict] = None) -> tuple[str, list[dict]]:
        if not settings.claude_api_key:
            raise ValueError("CLAUDE_API_KEY is not configured.")

        url = f"{settings.claude_base_url.rstrip('/')}/v1/messages"
        headers = {
            "x-api-key": settings.claude_api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

        # Anthropic needs system messages separated from the messages list
        system_prompt = ""
        chat_messages = []
        for msg in messages:
            if msg["role"] == "system":
                system_prompt = msg["content"]
            else:
                chat_messages.append(msg)

        payload: dict = {
            "model": model,
            "max_tokens": 4096,
            "messages": chat_messages,
        }
        if system_prompt:
            payload["system"] = system_prompt

        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            # Tool calling not fully mapped for Claude natively yet
            return data["content"][0]["text"], []
