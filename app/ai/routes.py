"""
FastAPI router for AI chat endpoints.
Prefix: /api/ai
"""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, status

from api.deps import get_current_user
from app.ai import ai_service
from app.ai.schemas import (
    ChatRequest,
    ChatResponse,
    ConversationCreate,
    ConversationDetail,
    ConversationOut,
    ConversationUpdate,
)
from core.config import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ai", tags=["AI Chat"])

_STATIC_MODELS: dict[str, list[str]] = {
    "openai": ["gpt-4o", "gpt-4-turbo", "gpt-4", "gpt-3.5-turbo"],
    "claude": ["claude-sonnet-4-6", "claude-opus-4-6", "claude-3-5-sonnet-20241022", "claude-3-haiku-20240307"],
    "local": ["Qwen/Qwen2.5-VL-7B-Instruct"],
}


@router.get("/models", summary="List available models per provider")
async def list_models():
    """Return models grouped by provider. Local models are fetched live from the LLM endpoint."""
    result = dict(_STATIC_MODELS)

    if settings.local_llm_url:
        try:
            url = f"{settings.local_llm_url.rstrip('/')}/models"
            headers: dict[str, str] = {}
            if settings.local_llm_api_key:
                headers["X-API-Key"] = settings.local_llm_api_key
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                model_ids = [m["id"] for m in data.get("data", [])]
                if model_ids:
                    result["local"] = model_ids
        except Exception as exc:
            logger.warning("Could not fetch local models: %s", exc)

    return result


# ── Chat ───────────────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse, summary="Send a chat message")
async def chat(
    body: ChatRequest,
    current_user = Depends(get_current_user),
):
    user_id: str = current_user.id
    try:
        result = await ai_service.chat(
            provider_name=body.provider,
            model=body.model,
            messages=[m.model_dump() for m in body.messages],
            user_id=user_id,
            conversation_id=body.conversation_id,
        )
        return ChatResponse(**result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("AI chat error: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"AI provider error: {exc}")


# ── Conversations ──────────────────────────────────────────────────────────────

@router.get("/conversations", response_model=list[ConversationOut], summary="List conversations")
async def list_conversations(current_user = Depends(get_current_user)):
    return ai_service.list_conversations(current_user.id)


@router.post("/conversations", response_model=ConversationOut, status_code=status.HTTP_201_CREATED, summary="Create conversation")
async def create_conversation(
    body: ConversationCreate,
    current_user = Depends(get_current_user),
):
    return ai_service.create_conversation(
        user_id=current_user.id,
        title=body.title,
        provider=body.provider,
        model=body.model,
    )


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail, summary="Get conversation with messages")
async def get_conversation(
    conversation_id: str,
    current_user = Depends(get_current_user),
):
    conv = ai_service.get_conversation(conversation_id, current_user.id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


@router.patch("/conversations/{conversation_id}", summary="Rename conversation")
async def rename_conversation(
    conversation_id: str,
    body: ConversationUpdate,
    current_user = Depends(get_current_user),
):
    ok = ai_service.rename_conversation(conversation_id, current_user.id, body.title)
    if not ok:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"detail": "renamed"}


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete conversation")
async def delete_conversation(
    conversation_id: str,
    current_user = Depends(get_current_user),
):
    ok = ai_service.delete_conversation(conversation_id, current_user.id)
    if not ok:
        raise HTTPException(status_code=404, detail="Conversation not found")
