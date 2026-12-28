import asyncio
from datetime import datetime, timezone
import inspect
import os
from pathlib import Path
import tempfile
from typing import Any, Callable
import uuid
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.features.documents.application.enums import ProcessingStatusEnum
from app.features.documents.application.interfaces.document_knowledge_pipeline import (
    DocumentKnowledgePipeline,
)
from app.features.documents.application.interfaces.document_repository import (
    DocumentRepository,
)
from app.features.documents.application.interfaces.object_storage import (
    ObjectStorage,
)


class DocumentProcessingService:

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        document_repo_factory: Callable[[AsyncSession], DocumentRepository],
        storage: ObjectStorage,
        knowledge_pipeline: DocumentKnowledgePipeline,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._document_repo_factory = document_repo_factory
        self._storage = storage
        self._knowledge_pipeline = knowledge_pipeline
        self._semaphore = (
            semaphore if semaphore is not None else asyncio.Semaphore(1)
        )

    def _cleanup_temp_file(self, temp_file_path: str | None) -> None:
        """Delete a temporary processing file idempotently."""
        if not temp_file_path:
            return
        try:
            os.remove(temp_file_path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.bind(temp_file_path=temp_file_path).warning(
                "document.temp_file_cleanup_failed"
            )

    async def process_document_by_id(self, document_id: uuid.UUID) -> None:
        """Process document using an independent database session with concurrency limiting."""
        async with self._semaphore:
            await self._execute_processing(document_id)

    async def _execute_processing(self, document_id: uuid.UUID) -> None:
        temp_file_path: str | None = None

        # 1. Claim document for processing in an independent short-lived transaction
        async with self._session_factory() as session:
            async with session.begin():
                documents = self._document_repo_factory(session)
                document = await documents.claim_for_processing(document_id)
                if document is None:
                    logger.bind(document_id=str(document_id)).info(
                        "document.processing.claim_skipped_or_already_active"
                    )
                    return
                conversation_id = document.conversation_id
                user_id = document.user_id
                filename = document.filename
                s3_key = document.s3_key

        logger.bind(
            document_id=str(document_id),
            filename=filename,
        ).info("document.processing.started")

        # 2. Execute download and knowledge pipeline with no database session open
        try:
            # Check deletion boundary before expensive operations
            async with self._session_factory() as session:
                async with session.begin():
                    documents = self._document_repo_factory(session)
                    current = await documents.get_by_id(document_id)
                    if current is None or current.is_deleted:
                        logger.bind(document_id=str(document_id)).warning(
                            "document.processing.aborted_due_to_deletion"
                        )
                        return

            # Download S3 object to local temporary file
            suffix = Path(filename).suffix or ".tmp"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                temp_file_path = tmp.name

            await self._storage.download_file(s3_key, temp_file_path)

            # Release temporary file immediately after parsing/chunking when supported
            pipeline_kwargs: dict[str, Any] = {}
            params = inspect.signature(
                self._knowledge_pipeline.process_document_knowledge
            ).parameters
            if "on_file_consumed" in params:
                pipeline_kwargs["on_file_consumed"] = (
                    lambda: self._cleanup_temp_file(temp_file_path)
                )

            # Delegate knowledge indexing and algorithmic summarization to adapter
            doc_profile = (
                await self._knowledge_pipeline.process_document_knowledge(
                    document_id=document_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    filename=filename,
                    file_path=temp_file_path,
                    **pipeline_kwargs,
                )
            )

            # 3. Post-processing deletion race check & atomic summary/status persistence
            should_cleanup_vectors = False
            async with self._session_factory() as session:
                async with session.begin():
                    documents = self._document_repo_factory(session)
                    current = await documents.get_by_id(
                        document_id, include_soft_deleted=True
                    )
                    if current is None or current.is_deleted:
                        logger.bind(document_id=str(document_id)).warning(
                            "document.processing.race_detected_cleaning_up"
                        )
                        should_cleanup_vectors = True
                    else:
                        await documents.update_document_summary(
                            document_id=document_id,
                            summary=doc_profile.summary if doc_profile else None,
                            topics=doc_profile.topics if doc_profile else None,
                            summary_status=ProcessingStatusEnum.completed,
                            generated_at=datetime.now(timezone.utc),
                        )
                        await documents.update_processing_status(
                            document_id,
                            status=ProcessingStatusEnum.completed,
                            error_message=None,
                        )

            if should_cleanup_vectors:
                # Clean up vectors that were indexed during race outside DB session
                await self._knowledge_pipeline.delete_document_knowledge(
                    document_id
                )
                return

            logger.bind(document_id=str(document_id)).info(
                "document.processing.completed"
            )

        except Exception as e:
            logger.bind(document_id=str(document_id)).exception(
                "document.processing.failed"
            )
            try:
                async with self._session_factory() as session:
                    async with session.begin():
                        documents = self._document_repo_factory(session)
                        current = await documents.get_by_id(
                            document_id, include_soft_deleted=True
                        )
                        if current is not None and not current.is_deleted:
                            await documents.update_processing_status(
                                document_id,
                                status=ProcessingStatusEnum.failed,
                                error_message=str(e),
                            )
            except Exception:
                logger.bind(document_id=str(document_id)).warning(
                    "document.processing.status_update_failed"
                )

        finally:
            self._cleanup_temp_file(temp_file_path)
