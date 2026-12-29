from qdrant_client import AsyncQdrantClient

from app.core.config import settings

client = AsyncQdrantClient(
    url=settings.QDRANT_URL,
    api_key=settings.QDRANT_API_KEY or None,
)

