import asyncio
from collections.abc import Awaitable, Callable
import inspect
import uuid

from app.ai.rag.ingestion.service import (
    ingest_document,
    load_and_chunk_document,
)
from app.ai.rag.summarization.service import generate_document_profile
from app.ai.rag.vector_store.document_chunks import delete_document_chunks
from app.ai.rag.vector_store.document_summaries import (
    delete_document_summary,
    store_document_summary,
)
from app.contracts.document_profile import DocumentProfile
from app.core.logging import logger


class DocumentKnowledgeService:
    """Coordinates AI knowledge processing and vector store operations for documents."""

    async def process_document_knowledge(
        self,
        document_id: uuid.UUID,
        conversation_id: uuid.UUID,
        user_id: uuid.UUID,
        filename: str,
        file_path: str,
        on_file_consumed: Callable[[], Awaitable[None] | None] | None = None,
    ) -> DocumentProfile:
        logger.bind(
            document_id=str(document_id),
            conversation_id=str(conversation_id),
            user_id=str(user_id),
            filename=filename,
        ).info("knowledge_pipeline.indexing.started")

        text_chunks = await load_and_chunk_document(
            file_path=file_path,
            document_id=document_id,
            conversation_id=conversation_id,
            user_id=user_id,
            filename=filename,
        )

        # File is completely parsed into memory; release temporary file before vector/LLM work.
        if on_file_consumed is not None:
            callback_result = on_file_consumed()
            if inspect.isawaitable(callback_result):
                await callback_result

        try:
            # Execute ingestion before profile generation so their memory peaks do not overlap.
            await ingest_document(text_chunks)
            doc_profile = await generate_document_profile(text_chunks)

            # Store summary vector embedding in Qdrant summary collection
            await store_document_summary(
                document_id=document_id,
                conversation_id=conversation_id,
                user_id=user_id,
                filename=filename,
                document_profile=doc_profile,
            )
        except (Exception, asyncio.CancelledError):
            try:
                await self.delete_document_knowledge(document_id)
            except Exception:
                logger.bind(document_id=str(document_id)).exception(
                    "knowledge_pipeline.failure_cleanup.failed"
                )
            raise

        logger.bind(
            document_id=str(document_id),
            chunks=len(text_chunks),
        ).info("knowledge_pipeline.indexing.completed")

        return doc_profile

    async def delete_document_knowledge(
        self, document_id: uuid.UUID
    ) -> None:
        logger.bind(document_id=str(document_id)).info(
            "knowledge_pipeline.deletion.started"
        )
        # Delete both chunks and summary vectors in Qdrant without swallowing exceptions
        await delete_document_chunks(document_id)
        await delete_document_summary(document_id)

        logger.bind(document_id=str(document_id)).info(
            "knowledge_pipeline.deletion.completed"
        )

