"""
Pydantic schemas for the AI chat module.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel


# ── Chat ───────────────────────────────────────────────────────────────────────

class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str


class ChatRequest(BaseModel):
    provider: Literal["openai", "claude", "local"] = "local"
    model: str
    messages: list[ChatMessage]
    conversation_id: Optional[str] = None  # If set, saves to existing conversation


class ChatResponse(BaseModel):
    response: str
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None


# ── Conversations ──────────────────────────────────────────────────────────────

class ConversationCreate(BaseModel):
    title: str = "New Chat"
    provider: Literal["openai", "claude", "local"] = "local"
    model: str


class ConversationUpdate(BaseModel):
    title: str


class ConversationOut(BaseModel):
    id: str
    user_id: str
    title: str
    provider: str
    model: str
    created_at: datetime
    updated_at: datetime


class MessageOut(BaseModel):
    id: str
    conversation_id: str
    role: str
    content: str
    created_at: datetime


class ConversationDetail(ConversationOut):
    messages: list[MessageOut] = []
