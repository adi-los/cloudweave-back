"""
Local / Custom LLM provider implementation.
Compatible with OpenAI Chat Completions API format (e.g. Procia, Ollama).

For models that don't support native function calling, tools are injected
into the system prompt and responses are parsed for TOOL_CALL blocks (ReAct pattern).
"""
from __future__ import annotations

import json
import logging
import re
import uuid

import httpx

from app.ai.providers.base import BaseProvider
from core.config import settings

logger = logging.getLogger(__name__)

# Injected into the system prompt when tools are available
_TOOL_PROMPT_TEMPLATE = """
You have access to the following tools to query live infrastructure data:

{tools_json}

STRICT RULES — follow without exception:
1. You NEVER know cluster IDs in advance. ALWAYS call get_clusters first before any other tool. No exceptions.
2. After get_clusters returns, copy the exact "id" value from the result. Never guess or invent IDs.
3. If the user asks about multiple clusters, call the required tool once per cluster using each cluster's real "id".
4. To call a tool, respond ONLY with this exact format on a single line (nothing else):
   TOOL_CALL: {{"name": "<tool_name>", "arguments": {{...}}}}
5. One tool call per response. Wait for the result before the next call.
6. Only after ALL tool calls are done, write your final answer using only the real data from tool results.
7. NEVER hallucinate node names, IPs, memory, or any resource values. Only use what the tools returned.
"""


def _build_tool_system_block(tools: list[dict]) -> str:
    simplified = [
        {
            "name": t["function"]["name"],
            "description": t["function"]["description"],
            "parameters": t["function"].get("parameters", {}),
        }
        for t in tools
        if "function" in t
    ]
    return _TOOL_PROMPT_TEMPLATE.format(tools_json=json.dumps(simplified, indent=2))


def _normalize_messages(messages: list[dict]) -> list[dict]:
    """
    Convert OpenAI-style tool messages to plain user messages so local models
    that don't understand role=tool can still process the result.

    - role=assistant with tool_calls → keep content only (strip tool_calls key)
    - role=tool → convert to role=user with "Tool result: <content>"
    """
    normalized = []
    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            normalized.append({
                "role": "user",
                "content": f"[Tool result for '{msg.get('name', 'unknown')}']: {msg.get('content', '')}",
            })
        elif role == "assistant" and "tool_calls" in msg:
            # Keep only the content part; drop tool_calls metadata
            normalized.append({"role": "assistant", "content": msg.get("content") or ""})
        else:
            normalized.append(msg)
    return normalized


def _inject_tool_instructions(messages: list[dict], tools: list[dict]) -> list[dict]:
    """Prepend tool instructions to the system message (or insert one)."""
    tool_block = _build_tool_system_block(tools)
    patched = list(messages)
    for i, msg in enumerate(patched):
        if msg.get("role") == "system":
            patched[i] = {**msg, "content": tool_block + "\n\n" + msg["content"]}
            return patched
    patched.insert(0, {"role": "system", "content": tool_block})
    return patched


def _extract_json_objects(text: str) -> list[str]:
    """Extract all top-level JSON objects from text using brace counting."""
    results = []
    i = 0
    while i < len(text):
        if text[i] == "{":
            depth = 0
            start = i
            for j in range(i, len(text)):
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                if depth == 0:
                    results.append(text[start:j + 1])
                    i = j + 1
                    break
            else:
                break
        else:
            i += 1
    return results


def _parse_tool_calls(text: str) -> list[dict]:
    """
    Detect all TOOL_CALL blocks in the model's response.
    Returns a list of normalized tool_call dicts.
    """
    tool_calls = []
    for match in re.finditer(r"TOOL_CALL:\s*", text):
        remainder = text[match.end():]
        candidates = _extract_json_objects(remainder)
        if not candidates:
            continue
        try:
            data = json.loads(candidates[0])
            name = data.get("name")
            if not name:
                continue
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(data.get("arguments", {})),
                },
            })
        except json.JSONDecodeError:
            logger.warning("Failed to parse TOOL_CALL JSON: %s", candidates[0])
    return tool_calls


class LocalProvider(BaseProvider):
    """
    Sends requests to a local or custom LLM endpoint that follows
    the OpenAI chat completions spec.

    Uses ReAct-style prompt injection: tools are described in the system
    prompt and the model signals tool use via TOOL_CALL blocks.
    Native tool schema is attempted once; if rejected (400/404) we skip it
    for all subsequent turns in the same session.
    """

    def __init__(self):
        # Once we confirm native tools are unsupported, skip the attempt entirely
        self._native_tools_supported: bool | None = None

    async def _call(self, messages: list[dict], model: str, with_tools_payload: list[dict] | None = None) -> tuple[str, list[dict]]:
        """Single HTTP round-trip. Returns (content, tool_calls)."""
        url = f"{settings.local_llm_url.rstrip('/')}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if settings.local_llm_api_key:
            headers["X-API-Key"] = settings.local_llm_api_key

        payload: dict = {"model": model, "messages": messages}
        if with_tools_payload:
            payload["tools"] = with_tools_payload

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()

        data = resp.json()
        message = data["choices"][0]["message"]
        content = message.get("content") or ""
        tool_calls = message.get("tool_calls") or []
        return content, tool_calls

    async def generate(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
    ) -> tuple[str, list[dict]]:
        if not settings.local_llm_url:
            raise ValueError("LOCAL_LLM_URL is not configured.")

        # ── No tools needed: plain call ────────────────────────────────────────
        if not tools:
            return await self._call(messages, model)

        # ── Try native function calling (once, unless already known unsupported) ─
        if self._native_tools_supported is not False:
            try:
                content, tool_calls = await self._call(messages, model, tools)
                if tool_calls:
                    self._native_tools_supported = True
                    logger.debug("Local LLM: native tool calling confirmed.")
                    return content, tool_calls
                # Model accepted the schema but didn't emit tool calls → ReAct
                self._native_tools_supported = False
            except Exception as exc:
                # 400/404 means native tools unsupported — skip forever
                logger.debug("Local LLM: native tools rejected (%s), switching to ReAct.", exc)
                self._native_tools_supported = False

        # ── ReAct prompt injection ─────────────────────────────────────────────
        react_messages = _inject_tool_instructions(_normalize_messages(messages), tools)
        content, _ = await self._call(react_messages, model)

        tool_calls = _parse_tool_calls(content)
        if tool_calls:
            # Strip all TOOL_CALL: {...} blocks from visible content
            clean = content
            for tc in tool_calls:
                func = tc["function"]
                args = json.loads(func["arguments"])
                # Remove the TOOL_CALL line containing this tool name
                clean = re.sub(
                    r"TOOL_CALL:\s*\{[^}]*\"" + re.escape(func["name"]) + r"\"[^}]*\}[^}]*\}",
                    "", clean
                )
            clean = clean.strip()
            return clean, tool_calls

        return content, []
