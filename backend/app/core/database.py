from typing import Any

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


class Base(DeclarativeBase):
    """
        Base class for all sql models
    """
    pass


def prepare_asyncpg_connection_params(database_url: str) -> tuple[URL, dict[str, Any]]:
    """Strip asyncpg-incompatible libpq SSL query params and translate SSL into connect_args."""
    url = make_url(database_url)
    query = dict(url.query)
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)

    connect_args: dict[str, Any] = {}
    if isinstance(sslmode, (list, tuple)):
        sslmode = sslmode[-1] if sslmode else None

    if sslmode is not None:
        normalized = str(sslmode).strip().lower()
        if normalized == "disable":
            connect_args["ssl"] = False
        elif normalized in {"verify-ca", "verify-full"}:
            connect_args["ssl"] = normalized
        elif normalized in {"require", "prefer", "allow"}:
            connect_args["ssl"] = "require"

    return url.set(query=query), connect_args


_asyncpg_url, _asyncpg_connect_args = prepare_asyncpg_connection_params(
    str(settings.DATABASE_URL)
)

engine = create_async_engine(
    _asyncpg_url,
    connect_args=_asyncpg_connect_args,
    pool_size=2,
    max_overflow=3,
    pool_pre_ping=True,
    pool_recycle=300,
    pool_timeout=30,
)

session_factory = async_sessionmaker(
    engine,
    expire_on_commit=False,
    class_=AsyncSession,
)
