from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
import uuid

_TEXT_BLOCK_TYPES = frozenset({"text", "output_text", "text_delta"})


def extract_text(value: Any) -> str:
    """Extract user-facing text from strings, message objects, dicts, or content-block lists.

    Ignores reasoning, tool-call, refusal, and other non-text metadata blocks.
    """
    if value is None:
        return ""

    if isinstance(value, str):
        return value

    # LangChain messages and message chunks expose a normalized `.text` string property
    if not isinstance(value, Mapping):
        text = getattr(value, "text", None)
        if isinstance(text, str):
            return text
        if hasattr(value, "content"):
            return extract_text(value.content)

    # Dictionary-based content blocks or event payloads
    if isinstance(value, Mapping):
        block_type = value.get("type")
        if block_type is not None:
            if block_type in _TEXT_BLOCK_TYPES:
                text = value.get("text")
                if isinstance(text, str):
                    return text
                delta = value.get("delta")
                return delta if isinstance(delta, str) else ""

            if block_type == "response.output_text.delta":
                delta = value.get("delta")
                return delta if isinstance(delta, str) else extract_text(delta)

            # Never emit reasoning, tool calls, refusals, or other non-text blocks
            return ""

        for key in ("token", "chunk", "delta", "content"):
            if key in value:
                return extract_text(value[key])

        text = value.get("text")
        return text if isinstance(text, str) else ""

    # Responses API content blocks (list or tuple of blocks)
    if isinstance(value, (list, tuple)):
        return "".join(extract_text(item) for item in value)

    return ""


@dataclass
class ChatEvent:
    """Normalized application-level event emitted during chat execution."""

    event_type: str
    data: Any


@dataclass
class ConversationContext:
    """Context metadata about a conversation required by the chat module."""

    conversation_id: uuid.UUID
    user_id: uuid.UUID
    title: str | None
    document_count: int
    has_uploaded_documents: bool
