import asyncio
from datetime import datetime, timezone
from typing import Any
import uuid
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.features.documents.application.constants import ALLOWED_EXTENSIONS
from app.features.documents.application.enums import (
    ProcessingStatusEnum,
    UploadStatusEnum,
)
from app.features.documents.application.exceptions import (
    DocumentNotFoundError,
    DocumentUploadInvalidError,
    ObjectNotFoundError,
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


class DocumentService:

    def __init__(
        self,
        session: AsyncSession,
        document_repo: DocumentRepository,
        storage: ObjectStorage,
        conversation_ops: ConversationOperations,
        knowledge_pipeline: DocumentKnowledgePipeline,
    ) -> None:
        self._session = session
        self._documents = document_repo
        self._storage = storage
        self._conversation_ops = conversation_ops
        self._knowledge_pipeline = knowledge_pipeline

    async def initiate_upload(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        filename: str,
        content_type: str,
        file_size: int,
    ) -> dict:
        logger.bind(
            conversation_id=str(conversation_id),
            user_id=str(user_id),
            filename=filename,
            file_size=file_size,
        ).info("document.upload_initiate.started")

        # 1. Validate conversation ownership
        await self._conversation_ops.validate_ownership(
            conversation_id, user_id
        )

        # 2. Validate filename and extension
        if not filename or "." not in filename:
            raise DocumentUploadInvalidError(
                "Valid filename with extension is required"
            )

        ext = filename.rsplit(".", 1)[-1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise DocumentUploadInvalidError(
                f"Invalid file extension '.{ext}'. Allowed extensions: {', '.join(ALLOWED_EXTENSIONS)}"
            )

        # 3. Validate content type
        if not content_type:
            raise DocumentUploadInvalidError("Content-Type is required")

        # 4. Validate file size
        if file_size <= 0:
            raise DocumentUploadInvalidError("File size must be greater than 0")

        if file_size > settings.MAX_FILE_SIZE:
            raise DocumentUploadInvalidError(
                f"File size {file_size} exceeds maximum limit of {settings.MAX_FILE_SIZE} bytes"
            )

        # 5. Generate document ID and controlled S3 key
        document_id = uuid.uuid4()
        s3_key = f"documents/{user_id}/{conversation_id}/{document_id}/{filename}"

        # 6. Generate presigned PUT URL before committing database record
        presigned_url = await self._storage.generate_presigned_upload_url(
            key=s3_key,
            content_type=content_type,
            expires_in=900,
        )

        # 7. Create document record via repository with pending status
        try:
            await self._documents.create_document(
                document_id=document_id,
                user_id=user_id,
                conversation_id=conversation_id,
                filename=filename,
                mime_type=content_type,
                file_size=file_size,
                s3_key=s3_key,
                upload_status=UploadStatusEnum.pending,
                processing_status=ProcessingStatusEnum.pending,
            )
            await self._session.commit()
        except asyncio.CancelledError:
            await self._session.rollback()
            raise
        except Exception:
            await self._session.rollback()
            raise

        logger.bind(
            document_id=str(document_id),
            s3_key=s3_key,
        ).info("document.upload_initiate.completed")

        return {
            "document_id": document_id,
            "presigned_url": presigned_url,
            "required_headers": {"Content-Type": content_type},
            "expires_in": 900,
            "s3_key": s3_key,
        }

    async def confirm_upload(
        self,
        conversation_id: uuid.UUID,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Any:
        logger.bind(
            conversation_id=str(conversation_id),
            document_id=str(document_id),
            user_id=str(user_id),
        ).info("document.upload_confirm.started")

        document = await self._documents.get_by_id_and_owner(
            document_id, conversation_id, user_id
        )
        if document is None:
            raise DocumentNotFoundError(f"Document '{document_id}' not found")

        # Idempotency: if already confirmed, return existing document
        if document.upload_status == UploadStatusEnum.completed:
            return document

        # Verify object exists in S3 outside database write transaction
        try:
            metadata = await self._storage.get_object_metadata(document.s3_key)
        except ObjectNotFoundError as e:
            raise DocumentUploadInvalidError(
                f"S3 object '{document.s3_key}' not found. Direct upload to S3 must be completed first."
            ) from e

        actual_size = metadata.get("size", 0)
        if actual_size <= 0:
            raise DocumentUploadInvalidError("Uploaded file in S3 is empty")

        if actual_size > settings.MAX_FILE_SIZE:
            raise DocumentUploadInvalidError(
                f"Uploaded file size ({actual_size}) exceeds maximum allowed limit"
            )

        content_type = metadata.get("content_type") or document.mime_type
        confirmed_at = datetime.now(timezone.utc)

        # Single atomic transaction for document upload confirmation and conversation count
        try:
            await self._documents.update_upload_status(
                document_id=document_id,
                status=UploadStatusEnum.completed,
                confirmed_at=confirmed_at,
                file_size=actual_size,
                mime_type=content_type,
            )

            active_count = await self._documents.count_by_conversation(
                conversation_id
            )
            await self._conversation_ops.set_document_count(
                conversation_id, user_id, active_count
            )

            await self._session.commit()
        except asyncio.CancelledError:
            await self._session.rollback()
            raise
        except Exception:
            await self._session.rollback()
            raise

        refreshed = await self._documents.get_by_id(document_id)
        assert refreshed is not None

        logger.bind(
            document_id=str(document_id),
            actual_size=actual_size,
        ).info("document.upload_confirm.completed")

        return refreshed

    async def get_document(
        self,
        conversation_id: uuid.UUID,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> Any:
        await self._conversation_ops.validate_ownership(
            conversation_id, user_id
        )

        document = await self._documents.get_by_id_and_owner(
            document_id, conversation_id, user_id
        )
        if document is None:
            raise DocumentNotFoundError(f"Document '{document_id}' not found")

        return document

    async def list_documents(
        self,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> list[Any]:
        await self._conversation_ops.validate_ownership(
            conversation_id, user_id
        )

        return await self._documents.list_by_conversation(
            conversation_id, user_id
        )

    async def delete_document(
        self,
        conversation_id: uuid.UUID,
        document_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        logger.bind(
            conversation_id=str(conversation_id),
            document_id=str(document_id),
            user_id=str(user_id),
        ).info("document.delete.started")

        document = await self._documents.get_by_id_and_owner(
            document_id, conversation_id, user_id, include_soft_deleted=True
        )
        if document is None:
            raise DocumentNotFoundError(f"Document '{document_id}' not found")

        # Phase 1: Prevent new processing claims by marking is_deleted = True and committing
        if not document.is_deleted:
            try:
                await self._documents.mark_deletion_started(document_id)
                await self._session.commit()
            except asyncio.CancelledError:
                await self._session.rollback()
                raise
            except Exception:
                await self._session.rollback()
                raise

        # External cleanup (Qdrant & S3); Phase 1 soft-delete persists if these fail
        await self._knowledge_pipeline.delete_document_knowledge(document_id)
        await self._storage.delete_object(document.s3_key)

        # Phase 2: Atomically synchronize conversation count and physically delete DB record
        try:
            active_count = await self._documents.count_by_conversation(
                conversation_id
            )
            await self._conversation_ops.set_document_count(
                conversation_id, user_id, active_count
            )
            await self._documents.hard_delete(document_id)
            await self._session.commit()
        except asyncio.CancelledError:
            await self._session.rollback()
            raise
        except Exception:
            await self._session.rollback()
            raise

        logger.bind(document_id=str(document_id)).info(
            "document.delete.completed"
        )
