import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from langchain_core.documents import Document as LangchainDocument
import pytest

from app.ai.rag.document_knowledge_service import DocumentKnowledgeService
from app.contracts.document_profile import DocumentProfile
from app.core.config import settings


def _make_sample_chunks(document_id: uuid.UUID, conversation_id: uuid.UUID, user_id: uuid.UUID):
    return [
        LangchainDocument(
            page_content="Sample chunk text.",
            metadata={
                "document_id": str(document_id),
                "conversation_id": str(conversation_id),
                "user_id": str(user_id),
                "filename": "test.pdf",
            },
        )
    ]


@pytest.mark.asyncio
async def test_process_document_knowledge_success_does_not_trigger_cleanup():
    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    chunks = _make_sample_chunks(doc_id, convo_id, user_id)
    expected_profile = DocumentProfile(summary="Summary", topics=["Topic A"])

    mock_load = AsyncMock(return_value=chunks)
    mock_ingest = AsyncMock(return_value=None)
    mock_profile = AsyncMock(return_value=expected_profile)
    mock_store_summary = AsyncMock(return_value=None)
    mock_del_chunks = AsyncMock(return_value=None)
    mock_del_summary = AsyncMock(return_value=None)

    service = DocumentKnowledgeService()

    with (
        patch("app.ai.rag.document_knowledge_service.load_and_chunk_document", mock_load),
        patch("app.ai.rag.document_knowledge_service.ingest_document", mock_ingest),
        patch("app.ai.rag.document_knowledge_service.generate_document_profile", mock_profile),
        patch("app.ai.rag.document_knowledge_service.store_document_summary", mock_store_summary),
        patch("app.ai.rag.document_knowledge_service.delete_document_chunks", mock_del_chunks),
        patch("app.ai.rag.document_knowledge_service.delete_document_summary", mock_del_summary),
    ):
        result = await service.process_document_knowledge(
            document_id=doc_id,
            conversation_id=convo_id,
            user_id=user_id,
            filename="test.pdf",
            file_path="/tmp/test.pdf",
        )

    assert result == expected_profile
    mock_store_summary.assert_awaited_once_with(
        document_id=doc_id,
        conversation_id=convo_id,
        user_id=user_id,
        filename="test.pdf",
        document_profile=expected_profile,
    )
    mock_del_chunks.assert_not_awaited()
    mock_del_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_waits_for_ingestion_to_settle_when_profile_fails_first():
    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    chunks = _make_sample_chunks(doc_id, convo_id, user_id)
    events: list[str] = []
    profile_failed = asyncio.Event()
    original_error = RuntimeError("reducer made no progress")

    async def slow_ingest(_chunks):
        await profile_failed.wait()
        await asyncio.sleep(0.02)
        events.append("ingest.finished")

    async def failing_profile(_chunks):
        events.append("profile.failed")
        profile_failed.set()
        raise original_error

    async def fake_delete_chunks(target_id):
        assert target_id == doc_id
        events.append("cleanup.chunks")

    async def fake_delete_summary(target_id):
        assert target_id == doc_id
        events.append("cleanup.summary")

    mock_store_summary = AsyncMock()
    service = DocumentKnowledgeService()

    with (
        patch("app.ai.rag.document_knowledge_service.load_and_chunk_document", AsyncMock(return_value=chunks)),
        patch("app.ai.rag.document_knowledge_service.ingest_document", side_effect=slow_ingest),
        patch("app.ai.rag.document_knowledge_service.generate_document_profile", side_effect=failing_profile),
        patch("app.ai.rag.document_knowledge_service.store_document_summary", mock_store_summary),
        patch("app.ai.rag.document_knowledge_service.delete_document_chunks", side_effect=fake_delete_chunks),
        patch("app.ai.rag.document_knowledge_service.delete_document_summary", side_effect=fake_delete_summary),
    ):
        with pytest.raises(RuntimeError, match="reducer made no progress") as exc_info:
            await service.process_document_knowledge(
                document_id=doc_id,
                conversation_id=convo_id,
                user_id=user_id,
                filename="test.pdf",
                file_path="/tmp/test.pdf",
            )

    assert exc_info.value is original_error
    assert events == [
        "profile.failed",
        "ingest.finished",
        "cleanup.chunks",
        "cleanup.summary",
    ]
    mock_store_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_runs_when_profile_succeeds_and_ingestion_fails():
    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    chunks = _make_sample_chunks(doc_id, convo_id, user_id)
    events: list[str] = []
    ingest_failed = asyncio.Event()
    original_error = RuntimeError("chunk upsert failed")

    async def failing_ingest(_chunks):
        events.append("ingest.failed")
        ingest_failed.set()
        raise original_error

    async def slow_profile(_chunks):
        await ingest_failed.wait()
        await asyncio.sleep(0.02)
        events.append("profile.finished")
        return DocumentProfile(summary="Summary", topics=["Topic A"])

    mock_del_chunks = AsyncMock(side_effect=lambda _id: events.append("cleanup.chunks"))
    mock_del_summary = AsyncMock(side_effect=lambda _id: events.append("cleanup.summary"))
    mock_store_summary = AsyncMock()
    service = DocumentKnowledgeService()

    with (
        patch("app.ai.rag.document_knowledge_service.load_and_chunk_document", AsyncMock(return_value=chunks)),
        patch("app.ai.rag.document_knowledge_service.ingest_document", side_effect=failing_ingest),
        patch("app.ai.rag.document_knowledge_service.generate_document_profile", side_effect=slow_profile),
        patch("app.ai.rag.document_knowledge_service.store_document_summary", mock_store_summary),
        patch("app.ai.rag.document_knowledge_service.delete_document_chunks", mock_del_chunks),
        patch("app.ai.rag.document_knowledge_service.delete_document_summary", mock_del_summary),
    ):
        with pytest.raises(RuntimeError, match="chunk upsert failed") as exc_info:
            await service.process_document_knowledge(
                document_id=doc_id,
                conversation_id=convo_id,
                user_id=user_id,
                filename="test.pdf",
                file_path="/tmp/test.pdf",
            )

    assert exc_info.value is original_error
    assert events == [
        "ingest.failed",
        "profile.finished",
        "cleanup.chunks",
        "cleanup.summary",
    ]
    mock_del_chunks.assert_awaited_once_with(doc_id)
    mock_del_summary.assert_awaited_once_with(doc_id)
    mock_store_summary.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_runs_when_summary_persistence_fails():
    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    chunks = _make_sample_chunks(doc_id, convo_id, user_id)
    original_error = ConnectionError("qdrant summary store failed")

    mock_del_chunks = AsyncMock()
    mock_del_summary = AsyncMock()
    service = DocumentKnowledgeService()

    with (
        patch("app.ai.rag.document_knowledge_service.load_and_chunk_document", AsyncMock(return_value=chunks)),
        patch("app.ai.rag.document_knowledge_service.ingest_document", AsyncMock(return_value=None)),
        patch(
            "app.ai.rag.document_knowledge_service.generate_document_profile",
            AsyncMock(return_value=DocumentProfile(summary="Summary", topics=["Topic A"])),
        ),
        patch(
            "app.ai.rag.document_knowledge_service.store_document_summary",
            AsyncMock(side_effect=original_error),
        ),
        patch("app.ai.rag.document_knowledge_service.delete_document_chunks", mock_del_chunks),
        patch("app.ai.rag.document_knowledge_service.delete_document_summary", mock_del_summary),
    ):
        with pytest.raises(ConnectionError, match="qdrant summary store failed") as exc_info:
            await service.process_document_knowledge(
                document_id=doc_id,
                conversation_id=convo_id,
                user_id=user_id,
                filename="test.pdf",
                file_path="/tmp/test.pdf",
            )

    assert exc_info.value is original_error
    mock_del_chunks.assert_awaited_once_with(doc_id)
    mock_del_summary.assert_awaited_once_with(doc_id)


@pytest.mark.asyncio
async def test_cleanup_failure_logs_error_and_preserves_original_exception():
    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    chunks = _make_sample_chunks(doc_id, convo_id, user_id)
    original_error = RuntimeError("original summarization failure")

    bound_logger = MagicMock()
    mock_logger = MagicMock()
    mock_logger.bind.return_value = bound_logger

    service = DocumentKnowledgeService()

    with (
        patch("app.ai.rag.document_knowledge_service.load_and_chunk_document", AsyncMock(return_value=chunks)),
        patch("app.ai.rag.document_knowledge_service.ingest_document", AsyncMock(return_value=None)),
        patch(
            "app.ai.rag.document_knowledge_service.generate_document_profile",
            AsyncMock(side_effect=original_error),
        ),
        patch(
            "app.ai.rag.document_knowledge_service.delete_document_chunks",
            AsyncMock(side_effect=ConnectionError("cleanup unavailable")),
        ),
        patch("app.ai.rag.document_knowledge_service.delete_document_summary", AsyncMock()),
        patch("app.ai.rag.document_knowledge_service.logger", mock_logger),
    ):
        with pytest.raises(RuntimeError, match="original summarization failure") as exc_info:
            await service.process_document_knowledge(
                document_id=doc_id,
                conversation_id=convo_id,
                user_id=user_id,
                filename="test.pdf",
                file_path="/tmp/test.pdf",
            )

    assert exc_info.value is original_error
    bound_logger.exception.assert_called_once_with("knowledge_pipeline.failure_cleanup.failed")


@pytest.mark.asyncio
async def test_delete_document_knowledge_scopes_to_document_id_and_handles_missing_summary():
    doc_id = uuid.uuid4()
    chunks_client = AsyncMock()
    summaries_client = AsyncMock()
    service = DocumentKnowledgeService()

    with (
        patch("app.ai.rag.vector_store.document_chunks.client", chunks_client),
        patch("app.ai.rag.vector_store.document_summaries.client", summaries_client),
    ):
        await service.delete_document_knowledge(doc_id)

    chunks_client.delete.assert_awaited_once()
    chunk_call = chunks_client.delete.await_args.kwargs
    assert chunk_call["collection_name"] == settings.QDRANT_DOCUMENTS_COLLECTION
    must_conditions = chunk_call["points_selector"].filter.must
    assert len(must_conditions) == 1
    assert must_conditions[0].key == "document_id"
    assert must_conditions[0].match.value == str(doc_id)

    summaries_client.delete.assert_awaited_once()
    summary_call = summaries_client.delete.await_args.kwargs
    assert summary_call["collection_name"] == settings.QDRANT_DOCUMENT_SUMMARY_COLLECTION
    assert summary_call["points_selector"].points == [str(doc_id)]
