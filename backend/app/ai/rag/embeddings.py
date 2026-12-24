import asyncio
from functools import lru_cache
import time

from fastembed import LateInteractionTextEmbedding, SparseTextEmbedding
from langchain_openai import OpenAIEmbeddings

from app.core.config import settings
from app.core.logging import logger


@lru_cache(maxsize=1)
def get_dense_embeddings():
    return OpenAIEmbeddings(model="text-embedding-3-small")


@lru_cache(maxsize=1)
def get_sparse_embeddings():
    return SparseTextEmbedding(
        model_name="qdrant/bm25",
        threads=settings.FASTEMBED_ONNX_THREADS,
    )


@lru_cache(maxsize=1)
def get_late_interaction_embeddings():
    return LateInteractionTextEmbedding(
        model_name="answerdotai/answerai-colbert-small-v1",
        threads=settings.FASTEMBED_ONNX_THREADS,
    )


def embed_sparse_documents(texts: list[str]):
    return list(get_sparse_embeddings().embed(texts))


def embed_sparse_query(text: str):
    return list(get_sparse_embeddings().embed([text]))[0]


def embed_late_interaction_documents(texts: list[str]):
    return list(get_late_interaction_embeddings().embed(texts))


def embed_late_interaction_query(text: str):
    return list(get_late_interaction_embeddings().query_embed([text]))[0]


# these returns numpy arrays so we need to convert back to python lists thats why we used list() in all the returns


async def embed_chunks_in_batches(texts: list[str], batch_size: int = 32):
    dense_vectors = []
    sparse_vectors = []
    multi_vectors = []
    onnx_threads = settings.FASTEMBED_ONNX_THREADS

    logger.bind(
        chunk_count=len(texts),
        onnx_threads=onnx_threads,
    ).info("document.embedding.started")

    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        batch_number = i // batch_size + 1
        batch_chunk_count = len(batch)

        logger.bind(
            batch_number=batch_number,
            chunk_count=batch_chunk_count,
            onnx_threads=onnx_threads,
        ).info("document.embedding.batch.started")

        t0 = time.perf_counter()
        batch_dense = await get_dense_embeddings().aembed_documents(batch)
        dense_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        logger.bind(
            batch_number=batch_number,
            chunk_count=batch_chunk_count,
            embedding_type="dense",
            model_name="text-embedding-3-small",
            duration_ms=dense_duration_ms,
            onnx_threads=onnx_threads,
        ).info("document.embedding.batch.model.completed")

        t0 = time.perf_counter()
        batch_sparse = await asyncio.to_thread(embed_sparse_documents, batch)
        sparse_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        logger.bind(
            batch_number=batch_number,
            chunk_count=batch_chunk_count,
            embedding_type="sparse",
            model_name="qdrant/bm25",
            duration_ms=sparse_duration_ms,
            onnx_threads=onnx_threads,
        ).info("document.embedding.batch.model.completed")

        t0 = time.perf_counter()
        batch_multi = await asyncio.to_thread(embed_late_interaction_documents, batch)
        multi_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        logger.bind(
            batch_number=batch_number,
            chunk_count=batch_chunk_count,
            embedding_type="late_interaction",
            model_name="answerdotai/answerai-colbert-small-v1",
            duration_ms=multi_duration_ms,
            onnx_threads=onnx_threads,
        ).info("document.embedding.batch.model.completed")

        dense_vectors.extend(batch_dense)
        sparse_vectors.extend(batch_sparse)
        multi_vectors.extend(batch_multi)

    logger.bind(
        chunk_count=len(texts),
        onnx_threads=onnx_threads,
    ).info("document.embedding.completed")
    return dense_vectors, sparse_vectors, multi_vectors
