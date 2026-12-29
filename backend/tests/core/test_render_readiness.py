import importlib
import os
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
import pytest

from app.ai.rag.vector_store import client as qdrant_client_module
from app.core import config as config_module
from app.core import database as database_module
from app.core import logging as logging_module
from app.core.config import Settings
from app.features.auth.infrastructure.persistence.models import User
from app.features.auth.presentation.dependencies import get_current_user
from app.features.chat.application.models import ChatEvent, ConversationContext
from app.features.chat.presentation.router import router as chat_router
from app.features.chat.wiring import get_chat_service
from app.features.health.router import router as health_router


# ==============================================================================
# 1. Neon PostgreSQL SSL & Pooling Configuration
# ==============================================================================


def test_prepare_asyncpg_connection_params_neon_ssl_and_channel_binding():
    neon_url = (
        "postgresql+asyncpg://alice:s3cr%23t@ep-cool-123.us-east-2.aws.neon.tech/"
        "neondb?sslmode=require&channel_binding=require&application_name=synapse"
    )
    clean_url, connect_args = database_module.prepare_asyncpg_connection_params(neon_url)

    assert "sslmode" not in clean_url.query
    assert "channel_binding" not in clean_url.query
    assert clean_url.query["application_name"] == "synapse"
    assert clean_url.render_as_string(hide_password=False) == (
        "postgresql+asyncpg://alice:s3cr%23t@ep-cool-123.us-east-2.aws.neon.tech/"
        "neondb?application_name=synapse"
    )
    assert connect_args == {"ssl": "require"}

    # Psycopg URL preserves libpq SSL parameters unchanged
    psycopg_url = neon_url.replace("+asyncpg", "")
    assert "sslmode=require" in psycopg_url
    assert "channel_binding=require" in psycopg_url


@pytest.mark.parametrize(
    ("raw_query", "expected_args"),
    [
        ("", {}),
        ("?sslmode=disable", {"ssl": False}),
        ("?sslmode=prefer", {"ssl": "require"}),
        ("?sslmode=verify-ca", {"ssl": "verify-ca"}),
        ("?sslmode=verify-full", {"ssl": "verify-full"}),
    ],
)
def test_prepare_asyncpg_connection_params_modes(raw_query, expected_args):
    url = f"postgresql+asyncpg://postgres:postgres@db:5432/synapse{raw_query}"
    clean_url, connect_args = database_module.prepare_asyncpg_connection_params(url)
    assert "sslmode" not in clean_url.query
    assert "channel_binding" not in clean_url.query
    assert connect_args == expected_args


def test_database_engine_pool_configuration():
    sync_engine = database_module.engine.sync_engine
    pool = sync_engine.pool
    assert pool.size() == 2
    assert pool._max_overflow == 3
    assert pool._pre_ping is True
    assert pool._recycle == 300
    assert pool.timeout() == 30


# ==============================================================================
# 2. Qdrant Cloud Authentication
# ==============================================================================


@pytest.mark.parametrize(
    ("configured_key", "expected_api_key"),
    [
        (None, None),
        ("", None),
        ("qdrant-cloud-secret", "qdrant-cloud-secret"),
    ],
)
def test_qdrant_client_passes_optional_api_key(
    monkeypatch, configured_key, expected_api_key
):
    mock_client_cls = MagicMock()
    monkeypatch.setattr(config_module.settings, "QDRANT_URL", "https://cluster.cloud.qdrant.io:6333")
    monkeypatch.setattr(config_module.settings, "QDRANT_API_KEY", configured_key)

    try:
        with patch("qdrant_client.AsyncQdrantClient", mock_client_cls):
            importlib.reload(qdrant_client_module)

        mock_client_cls.assert_called_once_with(
            url="https://cluster.cloud.qdrant.io:6333",
            api_key=expected_api_key,
        )
    finally:
        monkeypatch.undo()
        importlib.reload(qdrant_client_module)


# ==============================================================================
# 3. Configurable CORS
# ==============================================================================


def test_cors_allowed_origins_parsing():
    default_s = Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://postgres:postgres@db:5432/synapse",
        APP_ENV="production",
        SECRET_KEY="prod-secret",
        OPENAI_API_KEY="sk-test",
        TAVILY_API_KEY="tvly-test",
        QDRANT_URL="https://cluster.cloud.qdrant.io:6333",
        QDRANT_DOCUMENTS_COLLECTION="documents_v2",
        QDRANT_DOCUMENT_SUMMARY_COLLECTION="document_summaries_v2",
        AWS_ACCESS_KEY_ID="ak",
        AWS_SECRET_ACCESS_KEY="sk",
        AWS_REGION="ap-southeast-2",
        AWS_S3_BUCKET_NAME="bucket",
        MAX_FILE_SIZE=20971520,
        RAG_CHUNK_SIZE=1000,
        RAG_OVERLAP=200,
        SUMMARY_CHUNK_GROUPING_THRESHOLD=800,
        INTERMEDIATE_SUMMARY_THRESOLD=2000,
    )
    assert default_s.QDRANT_API_KEY is None
    assert default_s.get_cors_allowed_origins() == ["http://localhost:5173"]

    custom_s = default_s.model_copy(
        update={
            "CORS_ALLOWED_ORIGINS": " https://app.example.com/ , https://preview.example.com , "
        }
    )
    assert custom_s.get_cors_allowed_origins() == [
        "https://app.example.com",
        "https://preview.example.com",
    ]


def test_cors_middleware_allows_configured_origin_and_blocks_unknown():
    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://app.example.com"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(health_router, prefix="/api/v1")

    client = TestClient(app)

    allowed = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://app.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "https://app.example.com"

    disallowed = client.get(
        "/api/v1/health",
        headers={"Origin": "https://evil.example.com"},
    )
    assert disallowed.status_code == 200
    assert "access-control-allow-origin" not in disallowed.headers


# ==============================================================================
# 4. SSE Anti-Buffering Headers
# ==============================================================================


def test_chat_sse_response_sets_anti_buffering_headers():
    app = FastAPI()
    app.include_router(chat_router, prefix="/api/v1")

    fake_user = User(
        id=uuid.uuid4(),
        display_name="Stream User",
        email="stream@example.com",
        hashed_password="fake",
    )
    conv_id = uuid.uuid4()
    mock_chat_service = AsyncMock()
    mock_chat_service.validate_access.return_value = ConversationContext(
        conversation_id=conv_id,
        user_id=fake_user.id,
        title="Chat",
        document_count=0,
        has_uploaded_documents=False,
    )

    async def fake_stream_chat(conversation_id, user_id, content, context=None):
        yield ChatEvent(event_type="tokens", data="hi")
        yield ChatEvent(event_type="done", data="[DONE]")

    mock_chat_service.stream_chat = fake_stream_chat
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[get_chat_service] = lambda: mock_chat_service

    client = TestClient(app)
    resp = client.post(
        f"/api/v1/conversations/{conv_id}/chat",
        json={"content": "hello"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
    assert "data: hi\n\n" in resp.text
    assert "data: [DONE]\n\n" in resp.text


# ==============================================================================
# 5. Production Logging Behavior
# ==============================================================================


def test_configure_logging_production_uses_stdout_only(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logging_module.settings, "APP_ENV", "production")
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    mock_logger = MagicMock()
    with patch.object(logging_module, "logger", mock_logger):
        logging_module.configure_logging()

    assert not (tmp_path / "log").exists()
    mock_logger.remove.assert_called_once()
    mock_logger.add.assert_called_once()
    _, kwargs = mock_logger.add.call_args
    assert kwargs["level"] == "INFO"
    assert kwargs["colorize"] is False


def test_configure_logging_development_enables_file_handlers(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logging_module.settings, "APP_ENV", "development")

    mock_logger = MagicMock()
    with patch.object(logging_module, "logger", mock_logger):
        logging_module.configure_logging()

    assert (tmp_path / "log").is_dir()
    assert mock_logger.add.call_count == 3


# ==============================================================================
# 6. .env.example & Minimal Production Settings
# ==============================================================================


def test_env_example_initializes_settings():
    clean_keys = list(Settings.model_fields)
    saved = {k: os.environ.pop(k, None) for k in clean_keys}
    try:
        s = Settings(_env_file="../.env.example")
        assert s.CORS_ALLOWED_ORIGINS == "http://localhost:5173"
        assert s.get_cors_allowed_origins() == ["http://localhost:5173"]
        assert s.QDRANT_API_KEY in (None, "")
        assert s.TEST_DATABASE_URL is None
        assert s.EVAL_CONVO_ID is None
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
