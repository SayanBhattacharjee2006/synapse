import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from langchain_core.documents import Document as LangchainDocument
import pytest

from app.ai.rag import document_knowledge_service as dks_module
from app.ai.rag.document_knowledge_service import DocumentKnowledgeService
from app.ai.rag.ingestion import service as ingestion_module
from app.contracts.document_profile import DocumentProfile
from app.features.documents.application.document_processing_service import (
    DocumentProcessingService,
)
from app.features.documents.application.enums import (
    ProcessingStatusEnum,
    UploadStatusEnum,
)
from app.features.documents.application.exceptions import ObjectNotFoundError
from app.features.documents.infrastructure.integrations.document_knowledge_pipeline_adapter import (
    DocumentKnowledgePipelineAdapter,
)
from app.features.documents.infrastructure.persistence.models import Document


class _FakeDocumentRepo:
    def __init__(self, document: Document) -> None:
        self.document = document

    async def claim_for_processing(self, document_id: uuid.UUID):
        if self.document.id == document_id and not self.document.is_deleted:
            self.document.processing_status = ProcessingStatusEnum.processing
            return self.document
        return None

    async def get_by_id(
        self, document_id: uuid.UUID, include_soft_deleted: bool = False
    ):
        if self.document.id != document_id:
            return None
        if not include_soft_deleted and self.document.is_deleted:
            return None
        return self.document

    async def update_document_summary(
        self, document_id, summary, topics, summary_status, generated_at
    ):
        if self.document.id == document_id:
            self.document.summary = summary
            self.document.topics = topics
            self.document.summary_status = summary_status
            self.document.summary_generated_at = generated_at

    async def update_processing_status(
        self, document_id, status, error_message=None
    ):
        if self.document.id == document_id:
            self.document.processing_status = status
            self.document.error_message = error_message


class _FakeBeginTransaction:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, *_exc):
        if exc_type is not None:
            self._session.rolled_back = True
        else:
            self._session.committed = True
        return False


class _FakeAsyncSession:
    def __init__(self, active_tracker: list | None = None) -> None:
        self._active_tracker = active_tracker
        self.committed = False
        self.rolled_back = False

    def begin(self):
        return _FakeBeginTransaction(self)

    async def __aenter__(self):
        if self._active_tracker is not None:
            self._active_tracker.append(self)
        return self

    async def __aexit__(self, *_exc):
        if self._active_tracker is not None:
            self._active_tracker.pop()
        return False


def _make_doc() -> Document:
    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    return Document(
        id=doc_id,
        user_id=user_id,
        conversation_id=convo_id,
        filename="sample.pdf",
        mime_type="application/pdf",
        file_size=128,
        s3_key=f"documents/{user_id}/{convo_id}/{doc_id}/sample.pdf",
        upload_status=UploadStatusEnum.completed,
        processing_status=ProcessingStatusEnum.pending,
        summary_status=ProcessingStatusEnum.pending,
        is_deleted=False,
    )


@pytest.mark.asyncio
async def test_temp_file_removed_immediately_after_parsing_and_chunking():
    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    observed_temp_paths: list[str] = []
    lifecycle_states: list[tuple[str, bool]] = []
    active_sessions: list[_FakeAsyncSession] = []

    class _FakeStorage:
        async def download_file(self, _key: str, destination_path: str) -> str:
            assert len(active_sessions) == 0
            with open(destination_path, "wb") as f:
                f.write(b"raw pdf bytes")
            observed_temp_paths.append(destination_path)
            lifecycle_states.append(("after_download", os.path.exists(destination_path)))
            return destination_path

    async def fake_load_and_chunk(**kwargs):
        assert len(active_sessions) == 0
        file_path = kwargs["file_path"]
        lifecycle_states.append(("during_parse_chunk", os.path.exists(file_path)))
        return [
            LangchainDocument(
                page_content="parsed chunk",
                metadata={"document_id": str(doc.id)},
            )
        ]

    async def fake_ingest(_chunks):
        assert len(active_sessions) == 0
        lifecycle_states.append(("during_ingest", os.path.exists(observed_temp_paths[0])))

    async def fake_profile(_chunks):
        assert len(active_sessions) == 0
        lifecycle_states.append(("during_profile", os.path.exists(observed_temp_paths[0])))
        return DocumentProfile(summary="Summary", topics=["Topic"])

    async def fake_store_summary(**_kwargs):
        assert len(active_sessions) == 0
        lifecycle_states.append(("during_store_summary", os.path.exists(observed_temp_paths[0])))

    knowledge_service = DocumentKnowledgeService()
    pipeline = DocumentKnowledgePipelineAdapter(knowledge_service)
    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(active_sessions),
        document_repo_factory=lambda _session: repo,
        storage=_FakeStorage(),
        knowledge_pipeline=pipeline,
    )

    with (
        patch.object(dks_module, "load_and_chunk_document", side_effect=fake_load_and_chunk),
        patch.object(dks_module, "ingest_document", side_effect=fake_ingest),
        patch.object(dks_module, "generate_document_profile", side_effect=fake_profile),
        patch.object(dks_module, "store_document_summary", side_effect=fake_store_summary),
        patch.object(dks_module, "delete_document_chunks", AsyncMock()),
        patch.object(dks_module, "delete_document_summary", AsyncMock()),
    ):
        await proc.process_document_by_id(doc.id)

    assert len(observed_temp_paths) == 1
    assert lifecycle_states == [
        ("after_download", True),
        ("during_parse_chunk", True),
        ("during_ingest", False),
        ("during_profile", False),
        ("during_store_summary", False),
    ]
    assert not os.path.exists(observed_temp_paths[0])
    assert doc.processing_status == ProcessingStatusEnum.completed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "download_exc",
    [ObjectNotFoundError("missing"), OSError("disk write error")],
)
async def test_temp_file_removed_when_download_or_write_fails(download_exc):
    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    observed_paths: list[str] = []

    class _FailingStorage:
        async def download_file(self, _key: str, destination_path: str) -> str:
            observed_paths.append(destination_path)
            with open(destination_path, "wb") as f:
                f.write(b"partial")
            raise download_exc

    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(),
        document_repo_factory=lambda _session: repo,
        storage=_FailingStorage(),
        knowledge_pipeline=DocumentKnowledgePipelineAdapter(DocumentKnowledgeService()),
    )

    await proc.process_document_by_id(doc.id)

    assert len(observed_paths) == 1
    assert not os.path.exists(observed_paths[0])
    assert doc.processing_status == ProcessingStatusEnum.failed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["parse", "chunk"])
async def test_temp_file_removed_when_parsing_or_chunking_fails(failure_point):
    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    observed_paths: list[str] = []

    class _FakeStorage:
        async def download_file(self, _key: str, destination_path: str) -> str:
            observed_paths.append(destination_path)
            with open(destination_path, "wb") as f:
                f.write(b"body")
            return destination_path

    async def fake_load_document(file_path: str):
        assert os.path.exists(file_path)
        if failure_point == "parse":
            raise ValueError("corrupt file")
        return [LangchainDocument(page_content="loaded page", metadata={})]

    async def fake_split_documents(_docs):
        if failure_point == "chunk":
            raise RuntimeError("chunking failed")
        return []

    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(),
        document_repo_factory=lambda _session: repo,
        storage=_FakeStorage(),
        knowledge_pipeline=DocumentKnowledgePipelineAdapter(DocumentKnowledgeService()),
    )

    with (
        patch.object(ingestion_module, "load_document", side_effect=fake_load_document),
        patch.object(ingestion_module, "split_documents", side_effect=fake_split_documents),
    ):
        await proc.process_document_by_id(doc.id)

    assert len(observed_paths) == 1
    assert not os.path.exists(observed_paths[0])
    assert doc.processing_status == ProcessingStatusEnum.failed


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["ingest", "profile", "store_summary"])
async def test_temp_file_and_qdrant_cleaned_on_downstream_failures(stage):
    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    observed_paths: list[str] = []

    class _FakeStorage:
        async def download_file(self, _key: str, destination_path: str) -> str:
            observed_paths.append(destination_path)
            with open(destination_path, "wb") as f:
                f.write(b"body")
            return destination_path

    async def fake_ingest(_chunks):
        assert not os.path.exists(observed_paths[0])
        if stage == "ingest":
            raise RuntimeError("embedding failed")

    async def fake_profile(_chunks):
        assert not os.path.exists(observed_paths[0])
        if stage == "profile":
            raise RuntimeError("summarizer failed")
        return DocumentProfile(summary="S", topics=["T"])

    async def fake_store(**_kwargs):
        assert not os.path.exists(observed_paths[0])
        if stage == "store_summary":
            raise ConnectionError("summary upsert failed")

    mock_del_chunks = AsyncMock()
    mock_del_summary = AsyncMock()

    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(),
        document_repo_factory=lambda _session: repo,
        storage=_FakeStorage(),
        knowledge_pipeline=DocumentKnowledgePipelineAdapter(DocumentKnowledgeService()),
    )

    with (
        patch.object(
            dks_module,
            "load_and_chunk_document",
            AsyncMock(return_value=[LangchainDocument(page_content="x", metadata={})]),
        ),
        patch.object(dks_module, "ingest_document", side_effect=fake_ingest),
        patch.object(dks_module, "generate_document_profile", side_effect=fake_profile),
        patch.object(dks_module, "store_document_summary", side_effect=fake_store),
        patch.object(dks_module, "delete_document_chunks", mock_del_chunks),
        patch.object(dks_module, "delete_document_summary", mock_del_summary),
    ):
        await proc.process_document_by_id(doc.id)

    assert not os.path.exists(observed_paths[0])
    assert doc.processing_status == ProcessingStatusEnum.failed
    mock_del_chunks.assert_awaited_once_with(doc.id)
    mock_del_summary.assert_awaited_once_with(doc.id)


@pytest.mark.asyncio
async def test_temp_file_removed_on_processing_cancellation():
    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    observed_paths: list[str] = []
    parse_started = asyncio.Event()

    class _FakeStorage:
        async def download_file(self, _key: str, destination_path: str) -> str:
            observed_paths.append(destination_path)
            with open(destination_path, "wb") as f:
                f.write(b"body")
            return destination_path

    async def slow_parse(**_kwargs):
        parse_started.set()
        await asyncio.sleep(10)
        return []

    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(),
        document_repo_factory=lambda _session: repo,
        storage=_FakeStorage(),
        knowledge_pipeline=DocumentKnowledgePipelineAdapter(DocumentKnowledgeService()),
    )

    with patch.object(dks_module, "load_and_chunk_document", side_effect=slow_parse):
        task = asyncio.create_task(proc.process_document_by_id(doc.id))
        await parse_started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    assert task.cancelled()
    assert not os.path.exists(observed_paths[0])


def test_cleanup_temp_file_safe_when_missing_or_none():
    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(),
        document_repo_factory=lambda _session: repo,
        storage=AsyncMock(),
        knowledge_pipeline=AsyncMock(),
    )
    proc._cleanup_temp_file(None)
    proc._cleanup_temp_file(f"/nonexistent-dir-{uuid.uuid4()}/missing.pdf")


@pytest.mark.asyncio
async def test_oversized_summary_profile_triggers_app_error_handling_and_cleanup():
    from app.ai.rag.vector_store import document_summaries as ds_module

    doc = _make_doc()
    repo = _FakeDocumentRepo(doc)
    observed_paths: list[str] = []

    class _FakeStorage:
        async def download_file(self, _key: str, destination_path: str) -> str:
            observed_paths.append(destination_path)
            with open(destination_path, "wb") as f:
                f.write(b"body")
            return destination_path

    oversized_profile = DocumentProfile(
        summary="summary word " * 900,  # > 8191 UTF-8 bytes
        topics=["huge"],
    )
    mock_embed = MagicMock()
    mock_embed.aembed_query = AsyncMock()
    mock_del_chunks = AsyncMock()
    mock_del_summary = AsyncMock()

    proc = DocumentProcessingService(
        session_factory=lambda: _FakeAsyncSession(),
        document_repo_factory=lambda _session: repo,
        storage=_FakeStorage(),
        knowledge_pipeline=DocumentKnowledgePipelineAdapter(DocumentKnowledgeService()),
    )

    with (
        patch.object(
            dks_module,
            "load_and_chunk_document",
            AsyncMock(return_value=[LangchainDocument(page_content="x", metadata={})]),
        ),
        patch.object(dks_module, "ingest_document", AsyncMock()),
        patch.object(
            dks_module,
            "generate_document_profile",
            AsyncMock(return_value=oversized_profile),
        ),
        patch.object(ds_module, "get_dense_embeddings", return_value=mock_embed),
        patch.object(dks_module, "delete_document_chunks", mock_del_chunks),
        patch.object(dks_module, "delete_document_summary", mock_del_summary),
    ):
        await proc.process_document_by_id(doc.id)

    mock_embed.aembed_query.assert_not_awaited()
    mock_del_chunks.assert_awaited_once_with(doc.id)
    mock_del_summary.assert_awaited_once_with(doc.id)
    assert not os.path.exists(observed_paths[0])
    assert doc.processing_status == ProcessingStatusEnum.failed
    assert doc.error_message is not None
    assert "exceeds safe byte bound" in doc.error_message
