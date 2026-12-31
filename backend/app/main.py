from fastapi import FastAPI
from app.features.health.router import router as health_router
from app.features.conversations.presentation.router import router as conversation_router
from contextlib import asynccontextmanager
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver # type: ignore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from app.core.config import settings
from app.ai.graph.graph import get_graph
from app.features.chat.presentation.router import router as chat_router
from fastapi.middleware.cors import CORSMiddleware
from app.features.auth.presentation.router import router as auth_router
from app.ai.rag.vector_store.collections import create_collections
from app.features.documents.presentation.router import router as documents_router
from app.core.logging import configure_logging, logger
from app.integrations.error_monitoring.sentry import configure_sentry

origins = settings.get_cors_allowed_origins()

configure_sentry()

@asynccontextmanager
async def lifespan(app: FastAPI):

    configure_logging()

    await create_collections()

    logger.info("application.startup")

    checkpoint_conninfo = str(settings.DATABASE_URL).replace("+asyncpg", "")
    async with AsyncConnectionPool(
        conninfo=checkpoint_conninfo,
        min_size=1,
        max_size=3,
        max_idle=300.0,
        max_lifetime=1800.0,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
        open=False,
    ) as checkpoint_pool:
        await checkpoint_pool.open(wait=True)
        checkpoint_saver = AsyncPostgresSaver(checkpoint_pool)
        await checkpoint_saver.setup()
        app.state.checkpoint_pool = checkpoint_pool
        app.state.checkpoint_saver = checkpoint_saver
        app.state.graph = get_graph(checkpoint_saver)
        logger.info("application.ready")
        yield

    logger.info("application.shutdown")



app = FastAPI(
    title = "synapse",
    version = "0.1.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router, prefix="/api/v1")
app.include_router(conversation_router, prefix="/api/v1")
app.include_router(chat_router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api/v1")
app.include_router(documents_router, prefix="/api/v1")

@app.get("/")
async def root():
    return {"status": "ok"}

