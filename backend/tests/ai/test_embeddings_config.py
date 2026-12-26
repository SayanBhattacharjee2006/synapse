from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import sys
import pytest

from app.ai.rag import embeddings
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


def test_dense_embeddings_instance_is_cached():
    embeddings.get_dense_embeddings.cache_clear()
    mock_openai_cls = MagicMock(return_value=object())

    try:
        with patch.object(embeddings, "OpenAIEmbeddings", mock_openai_cls):
            d1 = embeddings.get_dense_embeddings()
            d2 = embeddings.get_dense_embeddings()

        assert d1 is d2
        mock_openai_cls.assert_called_once_with(model="text-embedding-3-small")
    finally:
        embeddings.get_dense_embeddings.cache_clear()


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
