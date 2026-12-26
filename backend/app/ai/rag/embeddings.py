from functools import lru_cache
import time

from langchain_openai import OpenAIEmbeddings

from app.core.logging import logger

DENSE_EMBEDDING_MODEL = "text-embedding-3-small"


@lru_cache(maxsize=1)
def get_dense_embeddings():
    return OpenAIEmbeddings(model=DENSE_EMBEDDING_MODEL)


async def embed_chunks_in_batches(texts: list[str], batch_size: int = 32):
    dense_vectors = []

    logger.bind(chunk_count=len(texts)).info("document.embedding.started")

    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        batch_number = i // batch_size + 1
        batch_chunk_count = len(batch)

        logger.bind(
            batch_number=batch_number,
            chunk_count=batch_chunk_count,
        ).info("document.embedding.batch.started")

        t0 = time.perf_counter()
        batch_dense = await get_dense_embeddings().aembed_documents(batch)
        dense_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        logger.bind(
            batch_number=batch_number,
            chunk_count=batch_chunk_count,
            embedding_type="dense",
            model_name=DENSE_EMBEDDING_MODEL,
            duration_ms=dense_duration_ms,
        ).info("document.embedding.batch.model.completed")

        dense_vectors.extend(batch_dense)

    logger.bind(chunk_count=len(texts)).info("document.embedding.completed")
    return dense_vectors
