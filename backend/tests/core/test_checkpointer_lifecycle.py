import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi import FastAPI
from langchain_core.messages import AIMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
import pytest

from app import main as main_module
from app.ai.graph.graph import get_graph
from app.ai.schema import EvaluatorResponseSchema, RouterType
from app.features.chat.infrastructure.ai.langgraph_chat_engine import (
    LangGraphChatEngine,
)


class _FakeAsyncCursor:
    def __init__(self, conn: "_FakeAsyncConnection") -> None:
        self._conn = conn
        self._rows: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, query, params=None, **_kwargs):
        q = str(query)
        self._conn.executed_queries.append((q, params))
        if self._conn.stale and q == "":
            self._conn.closed = True
            self._conn.broken = True
            self._conn.pgconn.status = psycopg.pq.ConnStatus.BAD
            self._conn.pgconn.transaction_status = psycopg.pq.TransactionStatus.UNKNOWN
            self._conn.info.transaction_status = psycopg.pq.TransactionStatus.UNKNOWN
            raise psycopg.OperationalError(
                "consuming input failed: SSL connection has been closed unexpectedly"
            )
        if self._conn.closed:
            raise psycopg.OperationalError("the connection is closed")

        self._rows = self._conn.store.handle_execute(q, params)
        return self

    async def executemany(self, query, params_seq, **_kwargs):
        if self._conn.closed:
            raise psycopg.OperationalError("the connection is closed")
        for params in params_seq:
            self._conn.store.handle_execute(str(query), params)

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)

    def __aiter__(self):
        self._iter = iter(self._rows)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class _FakeCheckpointStore:
    """Minimal in-memory backing store supporting AsyncPostgresSaver queries."""

    def __init__(self) -> None:
        self.checkpoints: dict[tuple[str, str], dict] = {}
        self.writes: dict[tuple[str, str, str], list] = {}
        self.lock = asyncio.Lock()

    def handle_execute(self, query: str, params):
        q_lower = " ".join(query.lower().split())
        if not q_lower:
            return []
        if "select" in q_lower and "from checkpoints" in q_lower:
            if not params:
                return []
            thread_id = params[0]
            ns = params[1] if len(params) > 1 else ""
            row = self.checkpoints.get((thread_id, ns))
            return [row] if row is not None else []
        if "insert into checkpoints" in q_lower and params:
            thread_id, ns, checkpoint_id, parent_id, checkpoint_json, metadata_json = params[:6]
            self.checkpoints[(thread_id, ns)] = {
                "thread_id": thread_id,
                "checkpoint_ns": ns,
                "checkpoint_id": checkpoint_id,
                "parent_checkpoint_id": parent_id,
                "checkpoint": getattr(checkpoint_json, "obj", checkpoint_json),
                "metadata": getattr(metadata_json, "obj", metadata_json),
                "channel_values": [],
                "pending_writes": [],
            }
            return []
        return []


class _FakeAsyncConnection:
    """Minimal psycopg.AsyncConnection double compatible with psycopg_pool.AsyncConnectionPool."""

    # Class-level factory config mutated per test
    factory_fn = None

    def __init__(self, conn_id: int, store: _FakeCheckpointStore, stale: bool = False) -> None:
        self.conn_id = conn_id
        self.store = store
        self.stale = stale
        self.autocommit = True
        self.closed = False
        self.broken = False
        self.info = SimpleNamespace(
            transaction_status=psycopg.pq.TransactionStatus.IDLE,
            encoding="utf-8",
            server_version=160000,
        )
        self.executed_queries: list[tuple[str, object]] = []
        self.pgconn = SimpleNamespace(
            status=psycopg.pq.ConnStatus.OK,
            transaction_status=psycopg.pq.TransactionStatus.IDLE,
        )

    @classmethod
    async def connect(cls, conninfo: str = "", **kwargs):
        assert kwargs.get("autocommit") is True
        assert kwargs.get("prepare_threshold") == 0
        assert kwargs.get("row_factory") is dict_row
        return cls.factory_fn(conninfo, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def cursor(self, **_kwargs):
        return _FakeAsyncCursor(self)

    @asynccontextmanager
    async def pipeline(self):
        yield self

    async def execute(self, query, params=None, **_kwargs):
        async with self.cursor() as cur:
            await cur.execute(query, params)
            return cur

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    async def rollback(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


# ==============================================================================
# 1. FastAPI Lifespan Initialization & Clean Shutdown
# ==============================================================================


@pytest.mark.asyncio
async def test_lifespan_initializes_pooled_checkpointer_and_closes_on_shutdown(
    monkeypatch,
):
    neon_dsn = (
        "postgresql+asyncpg://user:pass@ep-demo.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )
    monkeypatch.setattr(main_module.settings, "DATABASE_URL", neon_dsn)

    events: list[str] = []
    captured_init: dict = {}

    class _FakePool:
        check_connection = AsyncConnectionPool.check_connection

        def __init__(self, **kwargs):
            captured_init.update(kwargs)
            events.append("pool.init")

        async def __aenter__(self):
            events.append("pool.aenter")
            return self

        async def __aexit__(self, exc_type, exc, tb):
            events.append("pool.aexit")
            return False

        async def open(self, wait: bool = False):
            events.append(f"pool.open(wait={wait})")

    fake_saver = MagicMock()
    fake_saver.setup = AsyncMock(side_effect=lambda: events.append("saver.setup"))
    fake_graph = object()

    test_app = FastAPI()

    with (
        patch.object(main_module, "configure_logging"),
        patch.object(main_module, "create_collections", new=AsyncMock()),
        patch.object(main_module, "AsyncConnectionPool", _FakePool),
        patch.object(
            main_module,
            "AsyncPostgresSaver",
            side_effect=lambda pool: (events.append("saver.init"), fake_saver)[1],
        ) as mock_saver_cls,
        patch.object(main_module, "get_graph", return_value=fake_graph) as mock_get_graph,
    ):
        async with main_module.lifespan(test_app):
            assert test_app.state.checkpoint_saver is fake_saver
            assert test_app.state.graph is fake_graph
            assert test_app.state.checkpoint_pool is not None
            assert "pool.aexit" not in events

    assert captured_init["conninfo"] == (
        "postgresql://user:pass@ep-demo.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require"
    )
    assert captured_init["min_size"] == 1
    assert captured_init["max_size"] == 3
    assert captured_init["max_idle"] == 300.0
    assert captured_init["max_lifetime"] == 1800.0
    assert captured_init["check"] is AsyncConnectionPool.check_connection
    assert captured_init["kwargs"] == {
        "autocommit": True,
        "prepare_threshold": 0,
        "row_factory": dict_row,
    }
    assert captured_init["open"] is False
    mock_saver_cls.assert_called_once_with(test_app.state.checkpoint_pool)
    mock_get_graph.assert_called_once_with(fake_saver)
    assert events == [
        "pool.init",
        "pool.aenter",
        "pool.open(wait=True)",
        "saver.init",
        "saver.setup",
        "pool.aexit",
    ]


@pytest.mark.asyncio
async def test_lifespan_closes_pool_when_serving_raises(monkeypatch):
    monkeypatch.setattr(
        main_module.settings,
        "DATABASE_URL",
        "postgresql+asyncpg://user:pass@db:5432/synapse?sslmode=require",
    )
    exited = False

    class _FakePool:
        check_connection = AsyncConnectionPool.check_connection

        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            nonlocal exited
            exited = True
            return False

        async def open(self, wait: bool = False):
            assert wait is True

    fake_saver = MagicMock()
    fake_saver.setup = AsyncMock()

    with (
        patch.object(main_module, "configure_logging"),
        patch.object(main_module, "create_collections", new=AsyncMock()),
        patch.object(main_module, "AsyncConnectionPool", _FakePool),
        patch.object(main_module, "AsyncPostgresSaver", return_value=fake_saver),
        patch.object(main_module, "get_graph", return_value=object()),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            async with main_module.lifespan(FastAPI()):
                raise RuntimeError("boom")

    assert exited is True


# ==============================================================================
# 2. Recovery After Simulated Stale/Closed SSL Connection
# ==============================================================================


@pytest.mark.asyncio
async def test_pooled_checkpointer_recovers_from_stale_ssl_connection():
    store = _FakeCheckpointStore()
    created_conns: list[_FakeAsyncConnection] = []

    def make_conn(_conninfo: str, **_kwargs):
        conn = _FakeAsyncConnection(conn_id=len(created_conns) + 1, store=store)
        created_conns.append(conn)
        return conn

    _FakeAsyncConnection.factory_fn = make_conn

    async with AsyncConnectionPool(
        conninfo="postgresql://user:pass@ep-demo.neon.tech/neondb?sslmode=require",
        connection_class=_FakeAsyncConnection,
        min_size=1,
        max_size=3,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
        open=False,
    ) as pool:
        await pool.open(wait=True)
        saver = AsyncPostgresSaver(pool)

        # First call uses connection #1 cleanly
        assert await saver.aget_tuple({"configurable": {"thread_id": "t-1"}}) is None
        assert len(created_conns) == 1
        assert not created_conns[0].closed

        # Simulate Neon closing the idle SSL connection behind the scenes
        created_conns[0].stale = True

        # check_connection pings "", catches OperationalError, discards #1, opens #2
        assert await saver.aget_tuple({"configurable": {"thread_id": "t-1"}}) is None
        assert created_conns[0].closed is True
        assert len(created_conns) >= 2
        assert not created_conns[-1].closed


# ==============================================================================
# 3. Concurrent Chat Requests Sharing Compiled Graph & Pooled Checkpointer
# ==============================================================================


@pytest.mark.asyncio
async def test_concurrent_chat_streams_share_graph_and_pooled_checkpointer():
    store = _FakeCheckpointStore()
    created_conns: list[_FakeAsyncConnection] = []

    def make_conn(_conninfo: str, **_kwargs):
        conn = _FakeAsyncConnection(conn_id=len(created_conns) + 1, store=store)
        created_conns.append(conn)
        return conn

    _FakeAsyncConnection.factory_fn = make_conn

    async with AsyncConnectionPool(
        conninfo="postgresql://user:pass@ep-demo.neon.tech/neondb?sslmode=require",
        connection_class=_FakeAsyncConnection,
        min_size=1,
        max_size=3,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
        open=False,
    ) as pool:
        await pool.open(wait=True)
        saver = AsyncPostgresSaver(pool)
        shared_graph = get_graph(saver)
        engine = LangGraphChatEngine(graph=shared_graph)

        async def fake_router_invoke(_messages):
            await asyncio.sleep(0.02)
            return EvaluatorResponseSchema(
                router=RouterType.NONE, rag_query=None, web_query=None
            )

        async def fake_llm_invoke(messages):
            await asyncio.sleep(0.02)
            prompt_text = str(messages[-1].content)
            return AIMessage(content=f"echo:{prompt_text}")

        mock_router = MagicMock()
        mock_router.ainvoke = AsyncMock(side_effect=fake_router_invoke)
        mock_llm = MagicMock()
        mock_llm.ainvoke = AsyncMock(side_effect=fake_llm_invoke)

        async def run_one(idx: int):
            convo_id = uuid.uuid4()
            user_id = uuid.uuid4()
            events = [
                ev
                async for ev in engine.stream_chat(
                    conversation_id=convo_id,
                    user_id=user_id,
                    content=f"hello-{idx}",
                    has_uploaded_documents=False,
                )
            ]
            return convo_id, events

        with (
            patch("app.ai.graph.nodes.routing.router_llm", mock_router),
            patch("app.ai.graph.nodes.context.llm", mock_llm),
            patch(
                "app.ai.graph.nodes.conversation.count_tokens_approximately",
                return_value=20,
            ),
        ):
            results = await asyncio.gather(*(run_one(i) for i in range(5)))

        assert len(results) == 5
        assert len(created_conns) <= 3  # Pool cap respected
        for convo_id, events in results:
            statuses = [ev.data["status"] for ev in events if ev.event_type == "status"]
            assert "routing" in statuses
            assert "generating" in statuses
            assert str(convo_id) in {tid for tid, _ in store.checkpoints.keys()}
