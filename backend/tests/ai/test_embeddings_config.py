from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.ai.rag import embeddings
from app.core.config import settings


def test_fastembed_models_pass_configured_onnx_threads_and_stay_cached():
    embeddings.get_sparse_embeddings.cache_clear()
    embeddings.get_late_interaction_embeddings.cache_clear()

    mock_sparse_cls = MagicMock(return_value=object())
    mock_late_cls = MagicMock(return_value=object())

    try:
        with (
            patch.object(embeddings, "SparseTextEmbedding", mock_sparse_cls),
            patch.object(embeddings, "LateInteractionTextEmbedding", mock_late_cls),
            patch.object(settings, "FASTEMBED_ONNX_THREADS", 2),
        ):
            s1 = embeddings.get_sparse_embeddings()
            s2 = embeddings.get_sparse_embeddings()
            l1 = embeddings.get_late_interaction_embeddings()
            l2 = embeddings.get_late_interaction_embeddings()

        assert s1 is s2
        assert l1 is l2
        mock_sparse_cls.assert_called_once_with(
            model_name="qdrant/bm25",
            threads=2,
        )
        mock_late_cls.assert_called_once_with(
            model_name="answerdotai/answerai-colbert-small-v1",
            threads=2,
        )
    finally:
        embeddings.get_sparse_embeddings.cache_clear()
        embeddings.get_late_interaction_embeddings.cache_clear()


@pytest.mark.asyncio
async def test_embed_chunks_in_batches_logs_timing_and_preserves_outputs():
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
        patch.object(embeddings, "embed_sparse_documents", return_value=["sp1", "sp2"]),
        patch.object(
            embeddings,
            "embed_late_interaction_documents",
            return_value=["li1", "li2"],
        ),
        patch.object(embeddings, "logger", _FakeLogger()),
    ):
        dense, sparse, multi = await embeddings.embed_chunks_in_batches(["c1", "c2"], batch_size=32)

    assert dense == [[0.1, 0.2], [0.3, 0.4]]
    assert sparse == ["sp1", "sp2"]
    assert multi == ["li1", "li2"]

    model_logs = [r for r in bound_records if "embedding_type" in r]
    assert [r["embedding_type"] for r in model_logs] == ["dense", "sparse", "late_interaction"]
    assert [r["model_name"] for r in model_logs] == [
        "text-embedding-3-small",
        "qdrant/bm25",
        "answerdotai/answerai-colbert-small-v1",
    ]
    for entry in model_logs:
        assert entry["batch_number"] == 1
        assert entry["chunk_count"] == 2
        assert entry["onnx_threads"] == settings.FASTEMBED_ONNX_THREADS
        assert isinstance(entry["duration_ms"], float)
        assert entry["duration_ms"] >= 0.0
