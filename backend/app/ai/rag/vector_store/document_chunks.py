from typing import Any
import uuid

from langchain_core.documents import Document as LangchainDocument
from qdrant_client import models

from app.ai.rag.vector_store.client import client
from app.core.config import settings
from app.core.logging import logger


def build_chunk_points(
    text_chunks: list[LangchainDocument],
    dense_vectors: list[list[float]],
) -> list[models.PointStruct]:
    """Create dense-only Qdrant PointStruct instances for document chunks."""
    return [
        models.PointStruct(
            id=str(uuid.uuid4()),
            vector={
                "dense": dense_vectors[i],
            },
            payload={
                "page_content": text_chunks[i].page_content,
                **text_chunks[i].metadata,
            },
        )
        for i in range(len(text_chunks))
    ]


async def upsert_document_chunks(
    points: list[models.PointStruct], batch_size: int = 25
) -> None:
    """Upsert chunk points into the document chunks collection in batches."""
    logger.bind(
        collection_name=settings.QDRANT_DOCUMENTS_COLLECTION,
        points_upserted=len(points),
    ).info("qdrant.documents.upsert.started")

    for i in range(0, len(points), batch_size):
        await client.upsert(
            collection_name=settings.QDRANT_DOCUMENTS_COLLECTION,
            points=points[i : i + batch_size],
        )

    logger.bind(
        collection_name=settings.QDRANT_DOCUMENTS_COLLECTION,
        points_upserted=len(points),
    ).info("qdrant.documents.upsert.completed")


async def delete_document_chunks(document_id: uuid.UUID) -> None:
    """Delete all chunks belonging to a document from Qdrant."""
    await client.delete(
        collection_name=settings.QDRANT_DOCUMENTS_COLLECTION,
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="document_id",
                        match=models.MatchValue(value=str(document_id)),
                    )
                ]
            )
        ),
    )


async def query_document_chunks(
    dense_vector: list[float],
    query_text: str,
    document_ids: list[str] | None,
    conversation_id: str,
    limit: int = 5,
) -> Any:
    """Execute hybrid search across document chunks (Dense + native BM25 + RRF)."""
    if document_ids:
        query_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchAny(any=document_ids),
                )
            ]
        )
    else:
        query_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="conversation_id",
                    match=models.MatchValue(value=conversation_id),
                )
            ]
        )

    return await client.query_points(
        collection_name=settings.QDRANT_DOCUMENTS_COLLECTION,
        prefetch=[
            models.Prefetch(
                query=dense_vector,
                using="dense",
                limit=20,
                filter=query_filter,
            ),
            models.Prefetch(
                query=models.TextQuery(text=query_text),
                using="page_content",
                limit=20,
                filter=query_filter,
            ),
        ],
        query=models.RrfQuery(rrf=models.Rrf(k=2, weights=[1.0, 1.0])),
        query_filter=query_filter,
        with_payload=True,
        limit=limit,
    )

