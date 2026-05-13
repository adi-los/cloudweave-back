"""
AI Service — DB CRUD + provider dispatch.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Optional

from psycopg2.extras import RealDictCursor

from app.ai.providers.base import BaseProvider
from app.ai.providers.claude_provider import ClaudeProvider
from app.ai.providers.local_provider import LocalProvider
from app.ai.providers.openai_provider import OpenAIProvider
from app.ai.schemas import ConversationDetail, ConversationOut, MessageOut
from services.database import get_conn

logger = logging.getLogger(__name__)

# ── Provider registry ──────────────────────────────────────────────────────────

_PROVIDERS: dict[str, BaseProvider] = {
    "openai": OpenAIProvider(),
    "claude": ClaudeProvider(),
    "local": LocalProvider(),
}


def get_provider(name: str) -> BaseProvider:
    p = _PROVIDERS.get(name)
    if p is None:
        raise ValueError(f"Unknown provider: '{name}'. Choose from: {list(_PROVIDERS)}")
    return p


# ── Conversations CRUD ─────────────────────────────────────────────────────────

def create_conversation(user_id: str, title: str, provider: str, model: str) -> ConversationOut:
    conv_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO k8s.ai_conversations (id, user_id, title, provider, model, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (conv_id, user_id, title, provider, model, now, now),
            )
    return ConversationOut(
        id=conv_id, user_id=user_id, title=title, provider=provider,
        model=model, created_at=now, updated_at=now,
    )


def list_conversations(user_id: str) -> list[ConversationOut]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, user_id, title, provider, model, created_at, updated_at
                FROM k8s.ai_conversations
                WHERE user_id = %s
                ORDER BY updated_at DESC
                """,
                (user_id,),
            )
            rows = cur.fetchall()
    return [ConversationOut(**dict(r)) for r in rows]


def get_conversation(conversation_id: str, user_id: str) -> Optional[ConversationDetail]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM k8s.ai_conversations WHERE id = %s AND user_id = %s",
                (conversation_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                "SELECT * FROM k8s.ai_messages WHERE conversation_id = %s ORDER BY created_at",
                (conversation_id,),
            )
            msgs = cur.fetchall()
    return ConversationDetail(
        **dict(row),
        messages=[MessageOut(**dict(m)) for m in msgs],
    )


def delete_conversation(conversation_id: str, user_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM k8s.ai_conversations WHERE id = %s AND user_id = %s",
                (conversation_id, user_id),
            )
            return cur.rowcount > 0


def rename_conversation(conversation_id: str, user_id: str, title: str) -> bool:
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE k8s.ai_conversations SET title = %s, updated_at = %s WHERE id = %s AND user_id = %s",
                (title, now, conversation_id, user_id),
            )
            return cur.rowcount > 0


# ── Messages CRUD ──────────────────────────────────────────────────────────────

def save_message(conversation_id: str, role: str, content: str) -> MessageOut:
    msg_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO k8s.ai_messages (id, conversation_id, role, content, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (msg_id, conversation_id, role, content, now),
            )
            # Touch updated_at on the parent conversation
            cur.execute(
                "UPDATE k8s.ai_conversations SET updated_at = %s WHERE id = %s",
                (now, conversation_id),
            )
    return MessageOut(id=msg_id, conversation_id=conversation_id, role=role, content=content, created_at=now)


import app.ai.tools as ai_tools

# ── Chat dispatch ──────────────────────────────────────────────────────────────

async def chat(
    provider_name: str,
    model: str,
    messages: list[dict],
    user_id: str,
    conversation_id: Optional[str] = None,
    title: Optional[str] = None,
) -> dict:
    """
    Core chat logic with Function Calling (Tools):
    1. Create/reuse a conversation record.
    2. Call the provider with AVAILABLE_TOOLS.
    3. Loop up to N max turns if the AI requests tool execution.
    4. Persist user + assistant messages.
    5. Return the final response.
    """
    provider = get_provider(provider_name)

    # Inject system behavior rules
    base_instructions = (
        "You are Procia Cloud AI, an intelligent DevOps assistant embedded in the Procia Cloud platform. "
        "MANDATORY RULES — follow these without exception:\n"
        "1. You NEVER know cluster IDs in advance. "
        "   Whenever the user asks about any cluster, node, pod, or workload — ALWAYS call get_clusters FIRST to get the real cluster ID. "
        "   NEVER guess, invent, or hardcode a cluster ID. NEVER skip get_clusters.\n"
        "2. After get_clusters returns results, match the cluster by display_name or name (case-insensitive) to get its UUID, then use that UUID in subsequent tool calls.\n"
        "3. Execute tools silently. Never say 'I will call', 'Fetching...', or expose tool names to the user.\n"
        "4. Present results as if you natively knew the information — confidently and clearly.\n"
        "5. If a tool returns an error, report what went wrong to the user plainly — do not ask them to provide a cluster ID."
    )
    
    has_system = False
    for msg in messages:
        if msg.get("role") == "system":
            msg["content"] = f"{base_instructions}\n\n{msg.get('content', '')}"
            has_system = True
            break
            
    if not has_system:
        messages.insert(0, {"role": "system", "content": base_instructions})

    # Derive title from first user message if not provided
    if title is None:
        user_text = next((m["content"] for m in messages if m.get("role") == "user"), "New Chat")
        title = user_text[:60]

    # Create conversation if needed
    if conversation_id is None:
        conv = create_conversation(user_id, title, provider_name, model)
        conversation_id = conv.id

    # Persist the last user message
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if last_user:
        save_message(conversation_id, "user", last_user["content"])

    # Multi-turn Tool Executor Loop
    max_turns = 8
    current_turn = 0
    final_content = ""

    while current_turn < max_turns:
        current_turn += 1
        response_text, tool_calls = await provider.generate(
            model=model, 
            messages=messages, 
            tools=ai_tools.AVAILABLE_TOOLS
        )
        
        final_content = response_text

        if not tool_calls:
            # AI finished perfectly, no more tools to run
            break

        # AI requested tools
        messages.append({
            "role": "assistant",
            "content": response_text,
            "tool_calls": tool_calls
        })

        for tool_call in tool_calls:
            func = tool_call.get("function", {})
            name = func.get("name")
            arguments = func.get("arguments")
            
            # Execute Python Function
            tool_result = await ai_tools.execute_tool(name, arguments)
            
            # Feed result back into messages
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.get("id"),
                "name": name,
                "content": str(tool_result)
            })

    # Prevent NoneType responses from entering DB if providers return only tool calls
    if final_content is None:
        final_content = "Tool executions completed. (No further response generated)"

    # Persist final assistant response
    msg = save_message(conversation_id, "assistant", final_content)

    return {
        "response": final_content,
        "conversation_id": conversation_id,
        "message_id": msg.id,
    }
