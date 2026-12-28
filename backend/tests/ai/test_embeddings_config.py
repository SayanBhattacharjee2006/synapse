from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import sys
import pytest
import tiktoken
from langchain_core.documents import Document

from app.ai.rag import embeddings
from app.ai.rag.ingestion.chunking import split_documents
from app.core.config import settings


def test_embeddings_module_has_no_fastembed_or_onnx_dependency():
    assert not hasattr(embeddings, "get_sparse_embeddings")
    assert not hasattr(embeddings, "get_late_interaction_embeddings")
    assert not hasattr(embeddings, "embed_sparse_documents")
    assert not hasattr(embeddings, "embed_sparse_query")
    assert not hasattr(embeddings, "embed_late_interaction_documents")
    assert not hasattr(embeddings, "embed_late_interaction_query")
    assert not hasattr(settings, "FASTEMBED_ONNX_THREADS")
    assert "fastembed" not in sys.modules
    assert "onnxruntime" not in sys.modules


def test_dense_embeddings_instance_is_cached_with_ctx_check_disabled():
    embeddings.get_dense_embeddings.cache_clear()
    mock_openai_cls = MagicMock(return_value=object())

    try:
        with patch.object(embeddings, "OpenAIEmbeddings", mock_openai_cls):
            d1 = embeddings.get_dense_embeddings()
            d2 = embeddings.get_dense_embeddings()

        assert d1 is d2
        mock_openai_cls.assert_called_once_with(
            model="text-embedding-3-small",
            check_embedding_ctx_length=False,
        )
    finally:
        embeddings.get_dense_embeddings.cache_clear()


def test_dense_embeddings_real_configuration_preserves_model_and_dimensions(
    monkeypatch,
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    embeddings.get_dense_embeddings.cache_clear()
    try:
        client = embeddings.get_dense_embeddings()
        assert client.model == "text-embedding-3-small"
        assert client.dimensions is None
        assert client.check_embedding_ctx_length is False
    finally:
        embeddings.get_dense_embeddings.cache_clear()


@pytest.mark.asyncio
async def test_dense_embeddings_skips_cl100k_base_initialization(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    embeddings.get_dense_embeddings.cache_clear()
    try:
        client = embeddings.get_dense_embeddings()
        mock_create = AsyncMock(
            return_value={"data": [{"embedding": [0.1, 0.2, 0.3]}]}
        )
        with (
            patch.object(client.async_client, "create", mock_create),
            patch.object(
                tiktoken,
                "get_encoding",
                side_effect=AssertionError("tiktoken.get_encoding should not run"),
            ),
            patch.object(
                tiktoken,
                "encoding_for_model",
                side_effect=AssertionError("tiktoken.encoding_for_model should not run"),
            ),
        ):
            doc_vecs = await client.aembed_documents(["bounded chunk"])
            query_vec = await client.aembed_query("search query")

        assert doc_vecs == [[0.1, 0.2, 0.3]]
        assert query_vec == [0.1, 0.2, 0.3]
        assert mock_create.await_count == 2
    finally:
        embeddings.get_dense_embeddings.cache_clear()


@pytest.mark.asyncio
async def test_chunking_guarantees_keep_all_chunks_within_embedding_token_limit():
    assert settings.RAG_CHUNK_SIZE == 1000
    assert settings.RAG_OVERLAP == 200
    assert settings.RAG_CHUNK_SIZE * 4 < embeddings.MAX_EMBEDDING_INPUT_TOKENS

    cl100k = tiktoken.encoding_for_model("text-embedding-3-small")

    docs = [
        Document(page_content=("Distributed RAG pipeline chunking test. " * 90)),
        Document(page_content="A" * 5000),
        Document(page_content="🚀✅⚡📊❌" * 600),
        Document(page_content="सिनैप्सडेटाबेस" * 200),
        Document(page_content="   \n\n\t   "),
    ]

    chunks = await split_documents(docs)
    assert len(chunks) > 0

    for chunk in chunks:
        assert 0 < len(chunk.page_content) <= settings.RAG_CHUNK_SIZE
        utf8_bytes = len(chunk.page_content.encode("utf-8"))
        assert utf8_bytes <= settings.RAG_CHUNK_SIZE * 4
        assert utf8_bytes < embeddings.MAX_EMBEDDING_INPUT_TOKENS
        assert len(cl100k.encode(chunk.page_content)) < embeddings.MAX_EMBEDDING_INPUT_TOKENS


@pytest.mark.asyncio
async def test_embed_chunks_in_batches_allows_bounded_unicode_and_rejects_oversized():
    mock_dense = SimpleNamespace(
        aembed_documents=AsyncMock(return_value=[[0.5, 0.6]])
    )
    bounded_emoji_chunk = "🚀" * settings.RAG_CHUNK_SIZE  # 4000 UTF-8 bytes < 8191
    exact_byte_ceiling = "a" * embeddings.MAX_EMBEDDING_INPUT_TOKENS  # 8191 bytes
    one_byte_over = "a" * (embeddings.MAX_EMBEDDING_INPUT_TOKENS + 1)  # 8192 bytes
    unicode_over = "🚀" * 2048  # 8192 UTF-8 bytes > 8191

    embeddings.validate_embedding_input_bounds("🚀" * 2047)  # 8188 UTF-8 bytes
    embeddings.validate_embedding_input_bounds([exact_byte_ceiling])
    with pytest.raises(ValueError, match="exceeds safe byte bound"):
        embeddings.validate_embedding_input_bounds(one_byte_over)
    with pytest.raises(ValueError, match="exceeds safe byte bound"):
        embeddings.validate_embedding_input_bounds(unicode_over)

    with patch.object(embeddings, "get_dense_embeddings", return_value=mock_dense):
        vecs = await embeddings.embed_chunks_in_batches([bounded_emoji_chunk], batch_size=32)
        assert vecs == [[0.5, 0.6]]
        assert mock_dense.aembed_documents.await_count == 1

        # Second chunk invalid -> fail before any batch hits OpenAI
        with pytest.raises(ValueError, match="at index 1 exceeds safe byte bound"):
            await embeddings.embed_chunks_in_batches(
                ["valid chunk", unicode_over], batch_size=1
            )
        assert mock_dense.aembed_documents.await_count == 1


@pytest.mark.asyncio
async def test_embed_chunks_in_batches_returns_dense_vectors_and_logs_timing():
    mock_dense = SimpleNamespace(
        aembed_documents=AsyncMock(return_value=[[0.1, 0.2], [0.3, 0.4]])
    )
    bound_records: list[dict] = []

    class _FakeLogger:
        def bind(self, **kwargs):
            bound_records.append(kwargs)
            return SimpleNamespace(info=lambda msg: None)

    with (
        patch.object(embeddings, "get_dense_embeddings", return_value=mock_dense),
        patch.object(embeddings, "logger", _FakeLogger()),
    ):
        dense = await embeddings.embed_chunks_in_batches(["c1", "c2"], batch_size=32)

    assert dense == [[0.1, 0.2], [0.3, 0.4]]

    model_logs = [r for r in bound_records if "embedding_type" in r]
    assert len(model_logs) == 1
    assert model_logs[0]["embedding_type"] == "dense"
    assert model_logs[0]["model_name"] == "text-embedding-3-small"
    assert model_logs[0]["batch_number"] == 1
    assert model_logs[0]["chunk_count"] == 2
    assert isinstance(model_logs[0]["duration_ms"], float)
    assert model_logs[0]["duration_ms"] >= 0.0
