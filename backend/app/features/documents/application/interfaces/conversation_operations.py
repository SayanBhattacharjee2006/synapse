from abc import ABC, abstractmethod
import uuid


class ConversationOperations(ABC):

    @abstractmethod
    async def validate_ownership(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID
    ) -> bool:
        """Validate that a conversation exists, is active, and is owned by the user."""
        raise NotImplementedError

    @abstractmethod
    async def set_document_count(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID, count: int
    ) -> None:
        """Set the conversation document count in the active transaction without committing."""
        raise NotImplementedError

    @abstractmethod
    async def adjust_document_count(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID, delta: int
    ) -> None:
        """Increment or decrement the document count metadata for a conversation (legacy)."""
        raise NotImplementedError
