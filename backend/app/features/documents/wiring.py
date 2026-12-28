import asyncio
from typing import Callable
from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.rag.document_knowledge_service import DocumentKnowledgeService
from app.core.config import settings
from app.core.database import session_factory as db_session_factory
from app.core.dependencies import get_db
from app.features.conversations.application.conversation_service import (
    ConversationService,
)
from app.features.conversations.wiring import get_conversation_service
from app.features.documents.application.document_processing_service import (
    DocumentProcessingService,
)
from app.features.documents.application.document_service import (
    DocumentService,
)
from app.features.documents.application.interfaces.conversation_operations import (
    ConversationOperations,
)
from app.features.documents.application.interfaces.document_knowledge_pipeline import (
    DocumentKnowledgePipeline,
)
from app.features.documents.application.interfaces.document_repository import (
    DocumentRepository,
)
from app.features.documents.application.interfaces.object_storage import (
    ObjectStorage,
)
from app.features.documents.infrastructure.integrations.conversation_adapter import (
    ConversationAdapter,
)
from app.features.documents.infrastructure.integrations.document_knowledge_pipeline_adapter import (
    DocumentKnowledgePipelineAdapter,
)
from app.features.documents.infrastructure.persistence.sqlalchemy_document_repository import (
    SQLAlchemyDocumentRepository,
)
from app.features.documents.infrastructure.storage.s3_storage_adapter import (
    S3StorageAdapter,
)

# Process-scoped concurrency semaphore shared across all DocumentProcessingService calls
_processing_semaphore: asyncio.Semaphore | None = None


def get_processing_semaphore() -> asyncio.Semaphore:
    global _processing_semaphore
    if _processing_semaphore is None:
        _processing_semaphore = asyncio.Semaphore(
            settings.MAX_CONCURRENT_DOCUMENT_PROCESSING
        )
    return _processing_semaphore


def get_object_storage() -> ObjectStorage:
    return S3StorageAdapter(
        bucket_name=settings.AWS_S3_BUCKET_NAME,
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        region_name=settings.AWS_REGION,
    )


def get_document_repository(
    session: AsyncSession = Depends(get_db),
) -> DocumentRepository:
    return SQLAlchemyDocumentRepository(session)


def get_processing_session_factory() -> Callable[[], AsyncSession]:
    return db_session_factory


def get_processing_repository_factory() -> Callable[[AsyncSession], DocumentRepository]:
    return SQLAlchemyDocumentRepository


def get_conversation_operations(
    conv_service: ConversationService = Depends(get_conversation_service),
) -> ConversationOperations:
    return ConversationAdapter(conv_service)


def get_document_knowledge_pipeline() -> DocumentKnowledgePipeline:
    return DocumentKnowledgePipelineAdapter(DocumentKnowledgeService())


def get_document_service(
    session: AsyncSession = Depends(get_db),
    document_repo: DocumentRepository = Depends(get_document_repository),
    storage: ObjectStorage = Depends(get_object_storage),
    conversation_ops: ConversationOperations = Depends(
        get_conversation_operations
    ),
    knowledge_pipeline: DocumentKnowledgePipeline = Depends(
        get_document_knowledge_pipeline
    ),
) -> DocumentService:
    return DocumentService(
        session=session,
        document_repo=document_repo,
        storage=storage,
        conversation_ops=conversation_ops,
        knowledge_pipeline=knowledge_pipeline,
    )


def get_document_processing_service(
    session_factory: Callable[[], AsyncSession] = Depends(
        get_processing_session_factory
    ),
    document_repo_factory: Callable[[AsyncSession], DocumentRepository] = Depends(
        get_processing_repository_factory
    ),
    storage: ObjectStorage = Depends(get_object_storage),
    knowledge_pipeline: DocumentKnowledgePipeline = Depends(
        get_document_knowledge_pipeline
    ),
    semaphore: asyncio.Semaphore = Depends(get_processing_semaphore),
) -> DocumentProcessingService:
    return DocumentProcessingService(
        session_factory=session_factory,
        document_repo_factory=document_repo_factory,
        storage=storage,
        knowledge_pipeline=knowledge_pipeline,
        semaphore=semaphore,
    )
