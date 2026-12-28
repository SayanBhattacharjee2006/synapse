import asyncio
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.features.documents import wiring
from app.features.documents.application.document_processing_service import (
    DocumentProcessingService,
)


def _reset_semaphore_cache():
    wiring._processing_semaphore = None


def test_default_concurrency_is_one(monkeypatch):
    monkeypatch.delenv("MAX_CONCURRENT_DOCUMENT_PROCESSING", raising=False)
    fresh = Settings()
    assert fresh.MAX_CONCURRENT_DOCUMENT_PROCESSING == 1
    assert settings.MAX_CONCURRENT_DOCUMENT_PROCESSING == 1

    direct_service = DocumentProcessingService(
        session_factory=MagicMock(),
        document_repo_factory=MagicMock(),
        storage=MagicMock(),
        knowledge_pipeline=MagicMock(),
    )
    assert direct_service._semaphore._value == 1

    _reset_semaphore_cache()
    try:
        with monkeypatch.context() as m:
            m.setattr(settings, "MAX_CONCURRENT_DOCUMENT_PROCESSING", 1)
            sem1 = wiring.get_processing_semaphore()
            sem2 = wiring.get_processing_semaphore()
            assert sem1 is sem2
            assert sem1._value == 1
    finally:
        _reset_semaphore_cache()


def test_env_override_is_respected(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_DOCUMENT_PROCESSING", "2")
    overridden = Settings()
    assert overridden.MAX_CONCURRENT_DOCUMENT_PROCESSING == 2

    _reset_semaphore_cache()
    try:
        with monkeypatch.context() as m:
            m.setattr(
                settings,
                "MAX_CONCURRENT_DOCUMENT_PROCESSING",
                overridden.MAX_CONCURRENT_DOCUMENT_PROCESSING,
            )
            sem = wiring.get_processing_semaphore()
            svc1 = wiring.get_document_processing_service(
                session_factory=MagicMock(),
                document_repo_factory=MagicMock(),
                storage=MagicMock(),
                knowledge_pipeline=MagicMock(),
                semaphore=sem,
            )
            svc2 = wiring.get_document_processing_service(
                session_factory=MagicMock(),
                document_repo_factory=MagicMock(),
                storage=MagicMock(),
                knowledge_pipeline=MagicMock(),
                semaphore=wiring.get_processing_semaphore(),
            )
            assert sem._value == 2
            assert svc1._semaphore is sem
            assert svc2._semaphore is sem
    finally:
        _reset_semaphore_cache()


@pytest.mark.parametrize("bad_value", ["0", "-1", "-5", "abc", "1.5", "true", "false"])
def test_invalid_env_values_are_rejected(monkeypatch, bad_value):
    monkeypatch.setenv("MAX_CONCURRENT_DOCUMENT_PROCESSING", bad_value)
    with pytest.raises(ValidationError) as exc_info:
        Settings()
    assert "MAX_CONCURRENT_DOCUMENT_PROCESSING" in str(exc_info.value)


@pytest.mark.parametrize("bad_python_value", [0, -2, True, False, "invalid"])
def test_invalid_python_values_are_rejected(bad_python_value):
    with pytest.raises(ValidationError) as exc_info:
        Settings(MAX_CONCURRENT_DOCUMENT_PROCESSING=bad_python_value)
    assert "MAX_CONCURRENT_DOCUMENT_PROCESSING" in str(exc_info.value)


@pytest.mark.asyncio
async def test_two_tasks_cannot_run_concurrently_when_limit_is_one(monkeypatch):
    _reset_semaphore_cache()
    try:
        with monkeypatch.context() as m:
            m.setattr(settings, "MAX_CONCURRENT_DOCUMENT_PROCESSING", 1)
            sem = wiring.get_processing_semaphore()

        service = DocumentProcessingService(
            session_factory=MagicMock(),
            document_repo_factory=MagicMock(),
            storage=MagicMock(),
            knowledge_pipeline=MagicMock(),
            semaphore=sem,
        )

        active = 0
        max_active = 0
        started_order: list[uuid.UUID] = []
        first_entered = asyncio.Event()

        async def fake_execute(doc_id: uuid.UUID) -> None:
            nonlocal active, max_active
            started_order.append(doc_id)
            active += 1
            max_active = max(max_active, active)
            first_entered.set()
            await asyncio.sleep(0.05)
            active -= 1

        service._execute_processing = AsyncMock(side_effect=fake_execute)

        doc1, doc2 = uuid.uuid4(), uuid.uuid4()
        t1 = asyncio.create_task(service.process_document_by_id(doc1))
        await first_entered.wait()
        t2 = asyncio.create_task(service.process_document_by_id(doc2))
        await asyncio.sleep(0.02)

        # While doc1 holds Semaphore(1), doc2 must still be waiting
        assert started_order == [doc1]
        assert max_active == 1

        await asyncio.gather(t1, t2)
        assert max_active == 1
        assert started_order == [doc1, doc2]
    finally:
        _reset_semaphore_cache()


@pytest.mark.asyncio
async def test_configured_limit_greater_than_one_allows_concurrent_execution(monkeypatch):
    _reset_semaphore_cache()
    try:
        with monkeypatch.context() as m:
            m.setattr(settings, "MAX_CONCURRENT_DOCUMENT_PROCESSING", 2)
            sem = wiring.get_processing_semaphore()

        service = DocumentProcessingService(
            session_factory=MagicMock(),
            document_repo_factory=MagicMock(),
            storage=MagicMock(),
            knowledge_pipeline=MagicMock(),
            semaphore=sem,
        )

        active = 0
        max_active = 0
        both_entered = asyncio.Event()

        async def fake_execute(doc_id: uuid.UUID) -> None:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            if active == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1.0)
            active -= 1

        service._execute_processing = AsyncMock(side_effect=fake_execute)

        await asyncio.gather(
            service.process_document_by_id(uuid.uuid4()),
            service.process_document_by_id(uuid.uuid4()),
        )
        assert max_active == 2
    finally:
        _reset_semaphore_cache()
