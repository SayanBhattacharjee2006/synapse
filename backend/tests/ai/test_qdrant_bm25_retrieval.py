from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from langchain_core.documents import Document as LangchainDocument
from qdrant_client import models

from app.ai.rag.ingestion.service import ingest_document
from app.ai.rag.retrieval.schemas import DocumentSummarySchema
from app.ai.rag.retrieval.service import (
    retreive_context,
    retrieve_document_summaries,
)
from app.ai.rag.vector_store import collections, document_chunks, document_summaries
from app.contracts.document_profile import DocumentProfile
from app.core.config import settings


def test_build_bm25_text_index_params_matches_english_config():
    params = collections.build_bm25_text_index_params()
    assert isinstance(params, models.TextIndexParams)
    assert params.type == models.TextIndexType.TEXT
    assert params.tokenizer == models.TokenizerType.WORD
    assert params.lowercase is True
    assert params.stopwords == models.Language.ENGLISH
    assert params.stemmer == models.SnowballParams(
        type=models.Snowball.SNOWBALL,
        language=models.SnowballLanguage.ENGLISH,
    )
    assert params.scoring is True


@pytest.mark.asyncio
async def test_create_collections_builds_dense_only_and_idempotent_indexes():
    mock_client = MagicMock()
    mock_client.collection_exists = AsyncMock(side_effect=[False, False])
    mock_client.create_collection = AsyncMock()
    mock_client.get_collection = AsyncMock(
        return_value=SimpleNamespace(payload_schema={})
    )
    mock_client.create_payload_index = AsyncMock()

    with (
        patch.object(collections, "client", mock_client),
        patch.object(settings, "QDRANT_DOCUMENTS_COLLECTION", "documents_v2"),
        patch.object(
            settings, "QDRANT_DOCUMENT_SUMMARY_COLLECTION", "document_summaries_v2"
        ),
    ):
        await collections.create_collections()

    assert mock_client.create_collection.await_count == 2
    for call in mock_client.create_collection.await_args_list:
        kwargs = call.kwargs
        assert list(kwargs["vectors_config"].keys()) == ["dense"]
        assert kwargs["vectors_config"]["dense"].size == 1536
        assert "sparse_vectors_config" not in kwargs

    created_indexes = [
        (c.kwargs["collection_name"], c.kwargs["field_name"], c.kwargs["field_schema"])
        for c in mock_client.create_payload_index.await_args_list
    ]
    fields_by_col: dict[str, set[str]] = {}
    for col, field, schema in created_indexes:
        fields_by_col.setdefault(col, set()).add(field)
        if field in ("page_content", "summary"):
            assert isinstance(schema, models.TextIndexParams)
            assert schema.scoring is True
        else:
            assert schema == models.PayloadSchemaType.KEYWORD

    assert fields_by_col["documents_v2"] == {
        "page_content",
        "document_id",
        "conversation_id",
    }
    assert fields_by_col["document_summaries_v2"] == {
        "summary",
        "document_id",
        "conversation_id",
    }


@pytest.mark.asyncio
async def test_ingest_document_builds_dense_only_points_and_preserves_metadata():
    chunks = [
        LangchainDocument(
            page_content="Chunk one text",
            metadata={
                "document_id": "d1",
                "conversation_id": "c1",
                "user_id": "u1",
                "filename": "paper.pdf",
            },
        )
    ]
    captured_points: list[models.PointStruct] = []

    async def fake_upsert(points, batch_size=25):
        captured_points.extend(points)

    with (
        patch(
            "app.ai.rag.ingestion.service.embed_chunks_in_batches",
            AsyncMock(return_value=[[0.1] * 1536]),
        ),
        patch("app.ai.rag.ingestion.service.upsert_document_chunks", fake_upsert),
    ):
        await ingest_document(chunks)

    assert len(captured_points) == 1
    pt = captured_points[0]
    assert set(pt.vector.keys()) == {"dense"}
    assert len(pt.vector["dense"]) == 1536
    assert pt.payload == {
        "page_content": "Chunk one text",
        "document_id": "d1",
        "conversation_id": "c1",
        "user_id": "u1",
        "filename": "paper.pdf",
    }


@pytest.mark.asyncio
async def test_query_document_chunks_uses_dense_bm25_and_explicit_rrf_k2():
    mock_client = MagicMock()
    mock_client.query_points = AsyncMock(return_value=SimpleNamespace(points=[]))

    with (
        patch.object(document_chunks, "client", mock_client),
        patch.object(settings, "QDRANT_DOCUMENTS_COLLECTION", "documents_v2"),
    ):
        await document_chunks.query_document_chunks(
            dense_vector=[0.2] * 1536,
            query_text="self attention mechanism",
            document_ids=["doc-1", "doc-2"],
            conversation_id="conv-1",
            limit=5,
        )

    kwargs = mock_client.query_points.await_args.kwargs
    assert kwargs["collection_name"] == "documents_v2"
    assert kwargs["limit"] == 5
    assert kwargs["with_payload"] is True
    assert len(kwargs["prefetch"]) == 2

    dense_prefetch, bm25_prefetch = kwargs["prefetch"]
    assert dense_prefetch.using == "dense"
    assert dense_prefetch.limit == 20
    assert dense_prefetch.filter == kwargs["query_filter"]

    assert isinstance(bm25_prefetch.query, models.TextQuery)
    assert bm25_prefetch.query.text == "self attention mechanism"
    assert bm25_prefetch.using == "page_content"
    assert bm25_prefetch.limit == 20
    assert bm25_prefetch.filter == kwargs["query_filter"]

    assert isinstance(kwargs["query"], models.RrfQuery)
    assert kwargs["query"].rrf.k == 2
    assert kwargs["query"].rrf.weights == [1.0, 1.0]


@pytest.mark.asyncio
async def test_document_summaries_store_and_query_use_dense_and_native_bm25():
    mock_client = MagicMock()
    mock_client.upsert = AsyncMock()
    mock_client.query_points = AsyncMock(return_value=SimpleNamespace(points=[]))
    mock_embed = SimpleNamespace(aembed_query=AsyncMock(return_value=[0.3] * 1536))

    doc_id = uuid.uuid4()
    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    profile = DocumentProfile(summary="Hybrid retrieval summary", topics=["RRF", "BM25"])

    with (
        patch.object(document_summaries, "client", mock_client),
        patch.object(
            document_summaries, "get_dense_embeddings", return_value=mock_embed
        ),
        patch.object(
            settings, "QDRANT_DOCUMENT_SUMMARY_COLLECTION", "document_summaries_v2"
        ),
    ):
        await document_summaries.store_document_summary(
            document_id=doc_id,
            conversation_id=convo_id,
            user_id=user_id,
            filename="rag.pdf",
            document_profile=profile,
        )
        await document_summaries.query_document_summaries(
            dense_vector=[0.4] * 1536,
            query_text="Hybrid retrieval",
            conversation_id=str(convo_id),
            limit=5,
        )

    upserted_point = mock_client.upsert.await_args.kwargs["points"][0]
    assert set(upserted_point.vector.keys()) == {"dense"}
    assert upserted_point.payload["summary"] == "Hybrid retrieval summary"

    q_kwargs = mock_client.query_points.await_args.kwargs
    assert q_kwargs["collection_name"] == "document_summaries_v2"
    assert q_kwargs["prefetch"][1].using == "summary"
    assert q_kwargs["prefetch"][1].query == models.TextQuery(text="Hybrid retrieval")
    assert q_kwargs["query"] == models.RrfQuery(
        rrf=models.Rrf(k=2, weights=[1.0, 1.0])
    )


@pytest.mark.asyncio
async def test_retreive_context_accepts_rrf_scores_below_legacy_cutoff_and_empty():
    mock_embed = SimpleNamespace(aembed_query=AsyncMock(return_value=[0.5] * 1536))
    low_rrf_point = SimpleNamespace(
        score=0.18,  # Below legacy 0.3 ColBERT MaxSim threshold; valid under RRF
        payload={"page_content": "Exact match chunk", "filename": "notes.pdf"},
    )
    summary = DocumentSummarySchema(
        document_id=uuid.uuid4(),
        conversation_id="c1",
        user_id=uuid.uuid4(),
        summary="Notes summary",
        topics=["notes"],
        filename="notes.pdf",
    )

    with (
        patch("app.ai.rag.retrieval.service.get_dense_embeddings", return_value=mock_embed),
        patch(
            "app.ai.rag.retrieval.service.query_document_chunks",
            AsyncMock(return_value=SimpleNamespace(points=[low_rrf_point])),
        ),
    ):
        ctx, ok, sources = await retreive_context(
            "exact query", [summary], "c1", k=5
        )

    assert ok is True
    assert ctx == "Exact match chunk"
    assert sources == ["notes.pdf"]

    with (
        patch("app.ai.rag.retrieval.service.get_dense_embeddings", return_value=mock_embed),
        patch(
            "app.ai.rag.retrieval.service.query_document_chunks",
            AsyncMock(return_value=SimpleNamespace(points=[])),
        ),
        patch(
            "app.ai.rag.retrieval.service.query_document_summaries",
            AsyncMock(return_value=SimpleNamespace(points=[])),
        ),
    ):
        ctx2, ok2, sources2 = await retreive_context("missing", [], "c1", k=5)
        sums = await retrieve_document_summaries("missing", "c1", k=5)

    assert (ctx2, ok2, sources2) == ("", False, [])
    assert sums == []


@pytest.mark.asyncio
async def test_retrieval_and_summary_embedding_reject_oversized_inputs_before_provider_call():
    mock_embed = SimpleNamespace(aembed_query=AsyncMock())
    mock_client = MagicMock()
    mock_client.upsert = AsyncMock()
    mock_client.query_points = AsyncMock()

    oversized_query = "🚀" * 2048  # 8192 UTF-8 bytes > 8191
    bounded_query = "🚀" * 2047  # 8188 UTF-8 bytes <= 8191
    oversized_profile = DocumentProfile(
        summary="detailed summary token " * 600,  # > 8191 UTF-8 bytes
        topics=["oversized"],
    )

    with (
        patch("app.ai.rag.retrieval.service.get_dense_embeddings", return_value=mock_embed),
        patch.object(document_summaries, "get_dense_embeddings", return_value=mock_embed),
        patch.object(document_summaries, "client", mock_client),
        patch(
            "app.ai.rag.retrieval.service.query_document_summaries",
            AsyncMock(return_value=SimpleNamespace(points=[])),
        ),
        patch(
            "app.ai.rag.retrieval.service.query_document_chunks",
            AsyncMock(return_value=SimpleNamespace(points=[])),
        ),
    ):
        # 8,188-byte Unicode query passes validation cleanly
        assert await retrieve_document_summaries(bounded_query, "c1", k=5) == []
        _, ok_bounded, _ = await retreive_context(bounded_query, [], "c1", k=5)
        assert ok_bounded is False
        assert mock_embed.aembed_query.await_count == 2

        with pytest.raises(ValueError, match="exceeds safe byte bound"):
            await retrieve_document_summaries(oversized_query, "c1", k=5)

        with pytest.raises(ValueError, match="exceeds safe byte bound"):
            await retreive_context(oversized_query, [], "c1", k=5)

        with pytest.raises(ValueError, match="exceeds safe byte bound"):
            await document_summaries.store_document_summary(
                document_id=uuid.uuid4(),
                conversation_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                filename="huge.pdf",
                document_profile=oversized_profile,
            )

    # None of the rejected calls reached aembed_query or Qdrant upsert
    assert mock_embed.aembed_query.await_count == 2
    mock_client.upsert.assert_not_awaited()
    mock_client.query_points.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversized_query_in_chat_retrieval_uses_app_error_handling_without_leaking_provider_error():
    from langchain_core.messages import HumanMessage
    from app.ai.graph.nodes.document_retrieval import (
        document_summary_retrieval_node,
        retreive_context_node,
    )
    from app.features.chat.application.chat_service import ChatService
    from app.features.chat.application.interfaces.chat_engine import ChatEngine
    from app.features.chat.application.models import ConversationContext

    oversized_query = "oversized prompt " * 800  # > 8191 UTF-8 bytes
    mock_embed = SimpleNamespace(aembed_query=AsyncMock())

    class _RetrievalEngine(ChatEngine):
        async def stream_chat(self, conversation_id, user_id, content, has_uploaded_documents):
            state = {
                "messages": [HumanMessage(content=content)],
                "optimized_rag_query": content,
                "conversation_id": str(conversation_id),
            }
            summary_update = await document_summary_retrieval_node(state)
            state.update(summary_update)
            await retreive_context_node(state)
            yield  # pragma: no cover

        async def generate_title(self, content: str) -> str:
            return "Title"

    convo_id = uuid.uuid4()
    user_id = uuid.uuid4()
    fake_ops = SimpleNamespace(
        get_chat_context=AsyncMock(
            return_value=ConversationContext(
                conversation_id=convo_id,
                user_id=user_id,
                title="Existing",
                document_count=1,
                has_uploaded_documents=True,
            )
        ),
        update_generated_metadata=AsyncMock(),
    )
    chat_service = ChatService(chat_engine=_RetrievalEngine(), conversation_ops=fake_ops)

    with patch("app.ai.rag.retrieval.service.get_dense_embeddings", return_value=mock_embed):
        events = [
            ev
            async for ev in chat_service.stream_chat(convo_id, user_id, oversized_query)
        ]

    mock_embed.aembed_query.assert_not_awaited()
    assert [ev.event_type for ev in events] == ["error", "done"]
    assert events[0].data == {
        "status": "error",
        "message": "Something went wrong while processing your request.",
    }
