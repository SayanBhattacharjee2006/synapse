from qdrant_client import models

from app.ai.rag.vector_store.client import client
from app.core.config import settings


def build_bm25_text_index_params() -> models.TextIndexParams:
    """Build English-normalized native BM25 full-text payload index parameters."""
    return models.TextIndexParams(
        type=models.TextIndexType.TEXT,
        tokenizer=models.TokenizerType.WORD,
        lowercase=True,
        stopwords=models.Language.ENGLISH,
        stemmer=models.SnowballParams(
            type=models.Snowball.SNOWBALL,
            language=models.SnowballLanguage.ENGLISH,
        ),
        scoring=True,
    )


async def ensure_payload_indexes(
    collection_name: str,
    indexes: dict[str, models.PayloadSchemaType | models.TextIndexParams],
) -> None:
    """Ensure required payload indexes exist idempotently on the target collection."""
    info = await client.get_collection(collection_name)
    existing_schema = info.payload_schema or {}

    for field_name, field_schema in indexes.items():
        if field_name not in existing_schema:
            await client.create_payload_index(
                collection_name=collection_name,
                field_name=field_name,
                field_schema=field_schema,
            )


async def create_collections() -> None:
    """Initialize dense-only Qdrant collections and native BM25 payload indexes."""
    bm25_text_params = build_bm25_text_index_params()

    if not await client.collection_exists(settings.QDRANT_DOCUMENTS_COLLECTION):
        await client.create_collection(
            collection_name=settings.QDRANT_DOCUMENTS_COLLECTION,
            vectors_config={
                "dense": models.VectorParams(
                    size=1536, distance=models.Distance.COSINE
                ),
            },
        )
    await ensure_payload_indexes(
        settings.QDRANT_DOCUMENTS_COLLECTION,
        {
            "page_content": bm25_text_params,
            "document_id": models.PayloadSchemaType.KEYWORD,
            "conversation_id": models.PayloadSchemaType.KEYWORD,
        },
    )

    if not await client.collection_exists(
        settings.QDRANT_DOCUMENT_SUMMARY_COLLECTION
    ):
        await client.create_collection(
            collection_name=settings.QDRANT_DOCUMENT_SUMMARY_COLLECTION,
            vectors_config={
                "dense": models.VectorParams(
                    size=1536, distance=models.Distance.COSINE
                )
            },
        )
    await ensure_payload_indexes(
        settings.QDRANT_DOCUMENT_SUMMARY_COLLECTION,
        {
            "summary": bm25_text_params,
            "document_id": models.PayloadSchemaType.KEYWORD,
            "conversation_id": models.PayloadSchemaType.KEYWORD,
        },
    )

