"""
Base provider interface for AI providers.
"""
from __future__ import annotations

from abc import ABC, abstractmethod


class BaseProvider(ABC):
    """Abstract base class that all AI providers must implement."""

    @abstractmethod
    async def generate(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict] = None,
    ) -> tuple[str, list[dict]]:
        """
        Generate a response from the AI model.

        Args:
            model: The model identifier to use.
            messages: A list of message dicts with 'role' and 'content' keys.
            tools: Optional list of tool definitions matching OpenAPI schema.

        Returns:
            A tuple of (text_content, tool_calls_list).
            If no tool calls are made, tool_calls_list is None or empty.
        """
        ...
