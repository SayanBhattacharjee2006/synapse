from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db
from app.features.conversations.application.conversation_service import (
    ConversationService,
)
from app.features.conversations.application.interfaces.conversation_repository import (
    ConversationRepository,
)
from app.features.conversations.application.interfaces.message_repository import (
    MessageRepository,
)
from app.features.conversations.application.message_service import (
    MessageService,
)
from app.features.conversations.infrastructure.persistence.sqlalchemy_conversation_repository import (
    SQLAlchemyConversationRepository,
)
from app.features.conversations.infrastructure.persistence.sqlalchemy_message_repository import (
    SQLAlchemyMessageRepository,
)


def get_conversation_repository(
    session: AsyncSession = Depends(get_db),
) -> ConversationRepository:
    return SQLAlchemyConversationRepository(session)


def get_message_repository(
    session: AsyncSession = Depends(get_db),
) -> MessageRepository:
    return SQLAlchemyMessageRepository(session)


def get_conversation_service(
    session: AsyncSession = Depends(get_db),
    conv_repo: ConversationRepository = Depends(get_conversation_repository),
    msg_repo: MessageRepository = Depends(get_message_repository),
) -> ConversationService:
    return ConversationService(
        session=session,
        conv_repo=conv_repo,
        msg_repo=msg_repo,
    )


def get_message_service(
    session: AsyncSession = Depends(get_db),
    conv_repo: ConversationRepository = Depends(get_conversation_repository),
    msg_repo: MessageRepository = Depends(get_message_repository),
) -> MessageService:
    return MessageService(
        session=session,
        conv_repo=conv_repo,
        msg_repo=msg_repo,
    )
