import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid
import weakref

from langchain_core.documents import Document as LangchainDocument
import pytest
from qdrant_client import models

import app.ai.rag.ingestion.service as ingestion_service
from app.ai.rag.ingestion.service import (
    DEFAULT_INGESTION_BATCH_SIZE,
    ingest_document,
)
from app.ai.rag.vector_store import document_chunks
from app.ai.rag.vector_store.document_chunks import build_chunk_points
from app.core.config import settings


def _make_chunks(
    count: int,
    document_id: str | None = None,
    conversation_id: str = "conv-1",
    user_id: str = "user-1",
    filename: str = "manual.pdf",
) -> list[LangchainDocument]:
    doc_id = document_id or str(uuid.uuid4())
    return [
        LangchainDocument(
            page_content=f"Chunk content {idx}",
            metadata={
                "document_id": doc_id,
                "conversation_id": conversation_id,
                "user_id": user_id,
                "filename": filename,
            },
        )
        for idx in range(count)
    ]


@pytest.mark.asyncio
async def test_ingest_document_processes_batches_incrementally_and_releases_memory(monkeypatch):
    chunks = _make_chunks(5)
    events: list[tuple[str, int]] = []
    batch_point_refs: list[weakref.ref] = []
    batch_vector_refs: list[weakref.ref] = []

    class _VectorList(list):
        pass

    async def fake_embed(texts: list[str], batch_size: int = 32):
        # Prior batch points and vectors must already be released before next batch embeds
        if batch_point_refs:
            gc.collect()
            assert all(ref() is None for ref in batch_point_refs)
            assert all(ref() is None for ref in batch_vector_refs)
        events.append(("embed", len(texts)))
        vecs = _VectorList([[0.1] * 4 for _ in texts])
        batch_vector_refs.append(weakref.ref(vecs))
        return vecs

    async def fake_upsert(points: list[models.PointStruct], batch_size: int = 25):
        events.append(("upsert", len(points)))
        assert len(points) <= 2
        assert batch_size == 2
        batch_point_refs.append(weakref.ref(points[0]))

    # Use monkeypatch instead of MagicMock so mock call_args_list does not retain points
    monkeypatch.setattr(ingestion_service, "embed_chunks_in_batches", fake_embed)
    monkeypatch.setattr(ingestion_service, "upsert_document_chunks", fake_upsert)

    await ingest_document(chunks, batch_size=2)

    assert events == [
        ("embed", 2),
        ("upsert", 2),
        ("embed", 2),
        ("upsert", 2),
        ("embed", 1),
        ("upsert", 1),
    ]
    gc.collect()
    assert all(ref() is None for ref in batch_point_refs)
    assert all(ref() is None for ref in batch_vector_refs)


@pytest.mark.asyncio
async def test_ingest_document_default_batch_size_bounds_60_chunks():
    chunks = _make_chunks(60)
    embed_sizes: list[int] = []
    upsert_sizes: list[int] = []

    async def fake_embed(texts: list[str], batch_size: int = 32):
        assert len(texts) <= DEFAULT_INGESTION_BATCH_SIZE
        assert batch_size == DEFAULT_INGESTION_BATCH_SIZE
        embed_sizes.append(len(texts))
        return [[0.2] * 4 for _ in texts]

    async def fake_upsert(points: list[models.PointStruct], batch_size: int = 25):
        assert len(points) <= DEFAULT_INGESTION_BATCH_SIZE
        assert batch_size == DEFAULT_INGESTION_BATCH_SIZE
        upsert_sizes.append(len(points))

    with (
        patch("app.ai.rag.ingestion.service.embed_chunks_in_batches", side_effect=fake_embed),
        patch("app.ai.rag.ingestion.service.upsert_document_chunks", side_effect=fake_upsert),
    ):
        await ingest_document(chunks)

    assert embed_sizes == [25, 25, 10]
    assert upsert_sizes == [25, 25, 10]


@pytest.mark.asyncio
@pytest.mark.parametrize("returned_count", [1, 3])
async def test_ingest_document_raises_on_embedding_count_mismatch(returned_count):
    chunks = _make_chunks(2)
    mock_upsert = AsyncMock()

    with (
        patch(
            "app.ai.rag.ingestion.service.embed_chunks_in_batches",
            AsyncMock(return_value=[[0.1] * 4 for _ in range(returned_count)]),
        ),
        patch("app.ai.rag.ingestion.service.upsert_document_chunks", mock_upsert),
    ):
        with pytest.raises(ValueError, match="Embedding count mismatch"):
            await ingest_document(chunks, batch_size=2)

    mock_upsert.assert_not_awaited()


def test_build_chunk_points_raises_on_embedding_count_mismatch():
    chunks = _make_chunks(2)
    with pytest.raises(ValueError, match="Embedding count mismatch"):
        build_chunk_points(chunks, [[0.1] * 4])


@pytest.mark.asyncio
async def test_ingest_document_propagates_qdrant_failure_without_continuing():
    chunks = _make_chunks(5)
    mock_client = MagicMock()
    mock_client.upsert = AsyncMock(side_effect=[None, ConnectionError("qdrant down")])

    with (
        patch(
            "app.ai.rag.ingestion.service.embed_chunks_in_batches",
            AsyncMock(side_effect=lambda texts, _bs: [[0.3] * 4 for _ in texts]),
        ),
        patch.object(document_chunks, "client", mock_client),
        patch.object(settings, "QDRANT_DOCUMENTS_COLLECTION", "documents_v2"),
    ):
        with pytest.raises(ConnectionError, match="qdrant down"):
            await ingest_document(chunks, batch_size=2)

    assert mock_client.upsert.await_count == 2


@pytest.mark.asyncio
async def test_ingest_document_empty_input_and_invalid_batch_size():
    mock_embed = AsyncMock()
    mock_upsert = AsyncMock()

    with (
        patch("app.ai.rag.ingestion.service.embed_chunks_in_batches", mock_embed),
        patch("app.ai.rag.ingestion.service.upsert_document_chunks", mock_upsert),
    ):
        await ingest_document([])

    mock_embed.assert_not_awaited()
    mock_upsert.assert_not_awaited()

    with pytest.raises(ValueError, match="positive integer"):
        await ingest_document(_make_chunks(1), batch_size=0)


@pytest.mark.asyncio
async def test_ingest_document_deterministic_ids_prevent_duplicates_on_retry_and_preserve_payload():
    doc_a = str(uuid.uuid4())
    doc_b = str(uuid.uuid4())
    chunks_a = _make_chunks(5, document_id=doc_a, conversation_id="conv-x", filename="a.pdf")
    chunks_b = _make_chunks(5, document_id=doc_b, conversation_id="conv-x", filename="b.pdf")

    qdrant_store: dict[str, models.PointStruct] = {}
    upsert_calls = 0

    async def fake_client_upsert(collection_name: str, points: list[models.PointStruct]):
        nonlocal upsert_calls
        upsert_calls += 1
        assert collection_name == "documents_v2"
        # Simulate failure on 2nd batch of first attempt for doc_a
        if upsert_calls == 2:
            raise RuntimeError("transient qdrant error")
        for pt in points:
            qdrant_store[str(pt.id)] = pt

    mock_client = MagicMock()
    mock_client.upsert = AsyncMock(side_effect=fake_client_upsert)

    with (
        patch(
            "app.ai.rag.ingestion.service.embed_chunks_in_batches",
            AsyncMock(side_effect=lambda texts, _bs: [[0.5] * 1536 for _ in texts]),
        ),
        patch.object(document_chunks, "client", mock_client),
        patch.object(settings, "QDRANT_DOCUMENTS_COLLECTION", "documents_v2"),
    ):
        with pytest.raises(RuntimeError, match="transient qdrant error"):
            await ingest_document(chunks_a, batch_size=2)

        assert len(qdrant_store) == 2

        # Retry without clearing Qdrant first: batch 0..1 overwrites same IDs; 2..4 added.
        await ingest_document(chunks_a, batch_size=2)
        assert len(qdrant_store) == 5

        # Different document_id with identical content produces 5 distinct point IDs
        await ingest_document(chunks_b, batch_size=2)
        assert len(qdrant_store) == 10

    doc_a_points = [pt for pt in qdrant_store.values() if pt.payload["document_id"] == doc_a]
    assert len(doc_a_points) == 5
    for idx, pt in enumerate(
        sorted(doc_a_points, key=lambda p: int(p.payload["page_content"].split()[-1]))
    ):
        parsed_uuid = uuid.UUID(str(pt.id))
        assert parsed_uuid.version == 5
        assert set(pt.vector.keys()) == {"dense"}
        assert pt.payload == {
            "page_content": f"Chunk content {idx}",
            "document_id": doc_a,
            "conversation_id": "conv-x",
            "user_id": "user-1",
            "filename": "a.pdf",
        }
