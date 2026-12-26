"""Reversible, idempotent Qdrant migration from multi-vector collections to dense + native BM25 collections.

Copies existing `dense` vectors (1536-d Cosine), point IDs, and full payloads in bounded batches
from:
  - `documents` -> `documents_v2`
  - `document_summaries` -> `document_summaries_v2`

Original collections remain completely untouched as rollback targets.
"""

import argparse
import asyncio
from pathlib import Path
import sys

# Allow direct invocation (`python scripts/migrate_qdrant_collections.py`) from backend/
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qdrant_client import AsyncQdrantClient, models

from app.ai.rag.vector_store.collections import build_bm25_text_index_params
from app.core.config import settings


async def ensure_target_collection(
    qclient: AsyncQdrantClient,
    target_name: str,
    text_field: str,
) -> None:
    bm25_params = build_bm25_text_index_params()
    if not await qclient.collection_exists(target_name):
        await qclient.create_collection(
            collection_name=target_name,
            vectors_config={
                "dense": models.VectorParams(
                    size=1536, distance=models.Distance.COSINE
                ),
            },
        )
        print(f"Created collection: {target_name}")

    info = await qclient.get_collection(target_name)
    existing_schema = info.payload_schema or {}
    required_indexes: dict[str, models.PayloadSchemaType | models.TextIndexParams] = {
        text_field: bm25_params,
        "document_id": models.PayloadSchemaType.KEYWORD,
        "conversation_id": models.PayloadSchemaType.KEYWORD,
    }
    for field_name, field_schema in required_indexes.items():
        if field_name not in existing_schema:
            await qclient.create_payload_index(
                collection_name=target_name,
                field_name=field_name,
                field_schema=field_schema,
            )
            print(f"Created payload index {target_name}.{field_name}")


async def migrate_collection_pair(
    qclient: AsyncQdrantClient,
    source_name: str,
    target_name: str,
    text_field: str,
    batch_size: int = 50,
) -> dict:
    if not await qclient.collection_exists(source_name):
        raise RuntimeError(f"Source collection '{source_name}' does not exist")

    await ensure_target_collection(qclient, target_name, text_field)

    copied = 0
    next_offset = None

    while True:
        records, next_offset = await qclient.scroll(
            collection_name=source_name,
            limit=batch_size,
            offset=next_offset,
            with_payload=True,
            with_vectors=["dense"],
        )
        if not records:
            break

        points: list[models.PointStruct] = []
        for record in records:
            vector = record.vector
            if isinstance(vector, dict):
                dense_vec = vector["dense"]
            else:
                dense_vec = vector

            points.append(
                models.PointStruct(
                    id=record.id,
                    vector={"dense": dense_vec},
                    payload=record.payload or {},
                )
            )

        await qclient.upsert(
            collection_name=target_name,
            points=points,
            wait=True,
        )
        copied += len(points)
        print(f"  {source_name} -> {target_name}: migrated {copied} points...")

        if next_offset is None:
            break

    src_count = (await qclient.count(source_name, exact=True)).count
    dst_count = (await qclient.count(target_name, exact=True)).count
    target_info = await qclient.get_collection(target_name)
    schema_keys = sorted((target_info.payload_schema or {}).keys())

    if dst_count < src_count:
        raise RuntimeError(
            f"Migration verification failed for {target_name}: src={src_count}, dst={dst_count}"
        )

    return {
        "source": source_name,
        "target": target_name,
        "source_count": src_count,
        "target_count": dst_count,
        "copied_this_run": copied,
        "payload_schema_keys": schema_keys,
    }


async def verify_searchability(
    qclient: AsyncQdrantClient,
    chunks_collection: str,
    summaries_collection: str,
) -> None:
    sample_chunks, _ = await qclient.scroll(
        collection_name=chunks_collection,
        limit=1,
        with_payload=True,
        with_vectors=["dense"],
    )
    if sample_chunks:
        pt = sample_chunks[0]
        payload = pt.payload or {}
        convo_id = str(payload.get("conversation_id", ""))
        words = str(payload.get("page_content", "")).split()[:4]
        probe_query = " ".join(words) or "document"
        dense_vec = pt.vector["dense"]
        res = await qclient.query_points(
            collection_name=chunks_collection,
            prefetch=[
                models.Prefetch(
                    query=dense_vec,
                    using="dense",
                    limit=5,
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="conversation_id",
                                match=models.MatchValue(value=convo_id),
                            )
                        ]
                    ),
                ),
                models.Prefetch(
                    query=models.TextQuery(text=probe_query),
                    using="page_content",
                    limit=5,
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="conversation_id",
                                match=models.MatchValue(value=convo_id),
                            )
                        ]
                    ),
                ),
            ],
            query=models.RrfQuery(rrf=models.Rrf(k=2, weights=[1.0, 1.0])),
            with_payload=True,
            limit=3,
        )
        print(
            f"Verified hybrid Dense+BM25+RRF search on {chunks_collection}: "
            f"hits={len(res.points)}, top_score={res.points[0].score if res.points else None}"
        )

    sample_sums, _ = await qclient.scroll(
        collection_name=summaries_collection,
        limit=1,
        with_payload=True,
        with_vectors=["dense"],
    )
    if sample_sums:
        pt = sample_sums[0]
        payload = pt.payload or {}
        convo_id = str(payload.get("conversation_id", ""))
        words = str(payload.get("summary", "")).split()[:4]
        probe_query = " ".join(words) or "summary"
        dense_vec = pt.vector["dense"]
        res = await qclient.query_points(
            collection_name=summaries_collection,
            prefetch=[
                models.Prefetch(
                    query=dense_vec,
                    using="dense",
                    limit=5,
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="conversation_id",
                                match=models.MatchValue(value=convo_id),
                            )
                        ]
                    ),
                ),
                models.Prefetch(
                    query=models.TextQuery(text=probe_query),
                    using="summary",
                    limit=5,
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="conversation_id",
                                match=models.MatchValue(value=convo_id),
                            )
                        ]
                    ),
                ),
            ],
            query=models.RrfQuery(rrf=models.Rrf(k=2, weights=[1.0, 1.0])),
            with_payload=True,
            limit=3,
        )
        print(
            f"Verified hybrid Dense+BM25+RRF search on {summaries_collection}: "
            f"hits={len(res.points)}, top_score={res.points[0].score if res.points else None}"
        )


async def run_migration(
    qdrant_url: str,
    batch_size: int,
    source_docs: str,
    target_docs: str,
    source_summaries: str,
    target_summaries: str,
) -> list[dict]:
    qclient = AsyncQdrantClient(url=qdrant_url)
    try:
        docs_res = await migrate_collection_pair(
            qclient, source_docs, target_docs, "page_content", batch_size=batch_size
        )
        sum_res = await migrate_collection_pair(
            qclient, source_summaries, target_summaries, "summary", batch_size=batch_size
        )
        await verify_searchability(qclient, target_docs, target_summaries)
        return [docs_res, sum_res]
    finally:
        await qclient.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--qdrant-url", default=settings.QDRANT_URL)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--source-documents", default="documents")
    parser.add_argument("--target-documents", default="documents_v2")
    parser.add_argument("--source-summaries", default="document_summaries")
    parser.add_argument("--target-summaries", default="document_summaries_v2")
    args = parser.parse_args()

    results = asyncio.run(
        run_migration(
            qdrant_url=args.qdrant_url,
            batch_size=args.batch_size,
            source_docs=args.source_documents,
            target_docs=args.target_documents,
            source_summaries=args.source_summaries,
            target_summaries=args.target_summaries,
        )
    )
    for item in results:
        print("MIGRATED:", item)


if __name__ == "__main__":
    main()
