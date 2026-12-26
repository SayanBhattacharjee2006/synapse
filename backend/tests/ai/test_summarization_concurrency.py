import asyncio
from unittest.mock import AsyncMock, patch
import warnings

from langchain_core.documents import Document as LangchainDocument
import pytest
from pydantic import ValidationError

from app.ai.rag.summarization import service as summarization_service
from app.ai.rag.summarization.schemas import IntermediateSummary
from app.ai.rag.summarization.service import (
    execute_mapper_stage,
    execute_reducer_stage,
    generate_document_profile,
    get_summarization_semaphore,
)
from app.ai.rag.summarization.tiktoken import get_tokenizer
from app.contracts.document_profile import DocumentProfile
from app.core.config import Settings, settings


def _reset_summarization_semaphore():
    summarization_service._summarization_semaphore = None
    summarization_service._summarization_semaphore_limit = None


def _make_text(token_count: int, seed: str = "alpha") -> str:
    tokenizer = get_tokenizer()
    base = tokenizer.encode(f" {seed}")
    toks = (base * ((token_count // len(base)) + 1))[:token_count]
    return tokenizer.decode(toks).strip()


def test_summarization_concurrency_default_and_env_override(monkeypatch):
    monkeypatch.delenv("MAX_CONCURRENT_SUMMARIZATION_CALLS", raising=False)
    default_settings = Settings()
    assert default_settings.MAX_CONCURRENT_SUMMARIZATION_CALLS == 3
    assert settings.MAX_CONCURRENT_SUMMARIZATION_CALLS == 3

    monkeypatch.setenv("MAX_CONCURRENT_SUMMARIZATION_CALLS", "5")
    overridden = Settings()
    assert overridden.MAX_CONCURRENT_SUMMARIZATION_CALLS == 5


@pytest.mark.parametrize("bad_value", ["0", "-1", "-5", "abc", "1.5", "true", "false"])
def test_summarization_concurrency_rejects_invalid_env_values(monkeypatch, bad_value):
    monkeypatch.setenv("MAX_CONCURRENT_SUMMARIZATION_CALLS", bad_value)
    with pytest.raises(ValidationError) as exc_info:
        Settings()
    assert "MAX_CONCURRENT_SUMMARIZATION_CALLS" in str(exc_info.value)


@pytest.mark.parametrize("bad_python_value", [0, -2, True, False, "invalid"])
def test_summarization_concurrency_rejects_invalid_python_values(bad_python_value):
    with pytest.raises(ValidationError) as exc_info:
        Settings(MAX_CONCURRENT_SUMMARIZATION_CALLS=bad_python_value)
    assert "MAX_CONCURRENT_SUMMARIZATION_CALLS" in str(exc_info.value)


@pytest.mark.asyncio
async def test_mapper_concurrency_bounded_and_preserves_order():
    _reset_summarization_semaphore()
    # 7 distinct chunks grouped at small threshold so each chunk becomes a mapper group
    chunks = [
        LangchainDocument(page_content=_make_text(30, f"topic{i}"))
        for i in range(7)
    ]

    active = 0
    max_active = 0

    async def fake_summarize(group):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        text = group[0].page_content
        # Stagger sleep duration inversely so earlier groups finish later without reordering output
        delay = 0.03 if "topic0" in text else 0.01
        await asyncio.sleep(delay)
        active -= 1
        return IntermediateSummary(summary=f"summary:{text[:12]}")

    try:
        with (
            patch.object(settings, "SUMMARY_CHUNK_GROUPING_THRESHOLD", 25),
            patch.object(settings, "MAX_CONCURRENT_SUMMARIZATION_CALLS", 3),
            patch.object(summarization_service, "summarize_group", side_effect=fake_summarize),
        ):
            results = await execute_mapper_stage(chunks)

        assert max_active == 3
        assert len(results) == 7
        for i, item in enumerate(results):
            assert item.summary.startswith(f"summary:topic{i}")
    finally:
        _reset_summarization_semaphore()


@pytest.mark.asyncio
async def test_reducer_concurrency_bounded_and_preserves_grouping_order():
    _reset_summarization_semaphore()
    summaries = [
        IntermediateSummary(summary=_make_text(30, f"part{i}"))
        for i in range(10)
    ]

    active = 0
    max_active = 0

    async def fake_intermediate(group):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return IntermediateSummary(summary=_make_text(15, "merged"))

    mock_final = AsyncMock(
        return_value=DocumentProfile(summary="Final profile", topics=["A"])
    )

    try:
        with (
            patch.object(settings, "INTERMEDIATE_SUMMARY_THRESOLD", 50),
            patch.object(settings, "MAX_REDUCER_INPUT_TOKENS", 100),
            patch.object(settings, "MAX_CONCURRENT_SUMMARIZATION_CALLS", 2),
            patch.object(summarization_service, "intermediate_reducer", side_effect=fake_intermediate),
            patch.object(summarization_service, "final_reducer", mock_final),
        ):
            profile = await execute_reducer_stage(summaries)

        assert profile.summary == "Final profile"
        assert max_active == 2
        mock_final.assert_awaited_once()
    finally:
        _reset_summarization_semaphore()


@pytest.mark.asyncio
async def test_mapper_and_reducer_share_single_concurrency_limit():
    _reset_summarization_semaphore()
    chunks = [LangchainDocument(page_content=_make_text(30, f"m{i}")) for i in range(6)]
    summaries = [IntermediateSummary(summary=_make_text(30, f"r{i}")) for i in range(8)]

    combined_active = 0
    max_combined_active = 0

    async def fake_summarize(_group):
        nonlocal combined_active, max_combined_active
        combined_active += 1
        max_combined_active = max(max_combined_active, combined_active)
        await asyncio.sleep(0.02)
        combined_active -= 1
        return IntermediateSummary(summary="mapped")

    async def fake_intermediate(_group):
        nonlocal combined_active, max_combined_active
        combined_active += 1
        max_combined_active = max(max_combined_active, combined_active)
        await asyncio.sleep(0.02)
        combined_active -= 1
        return IntermediateSummary(summary=_make_text(10, "reduced"))

    async def fake_final(summary):
        return DocumentProfile(summary=summary.summary, topics=["Shared"])

    try:
        with (
            patch.object(settings, "SUMMARY_CHUNK_GROUPING_THRESHOLD", 25),
            patch.object(settings, "INTERMEDIATE_SUMMARY_THRESOLD", 40),
            patch.object(settings, "MAX_REDUCER_INPUT_TOKENS", 80),
            patch.object(settings, "MAX_CONCURRENT_SUMMARIZATION_CALLS", 3),
            patch.object(summarization_service, "summarize_group", side_effect=fake_summarize),
            patch.object(summarization_service, "intermediate_reducer", side_effect=fake_intermediate),
            patch.object(summarization_service, "final_reducer", side_effect=fake_final),
        ):
            sem_a = get_summarization_semaphore()
            sem_b = get_summarization_semaphore()
            assert sem_a is sem_b
            assert sem_a._value == 3

            # Even when mapper and reducer execute concurrently, shared semaphore caps total at 3
            mapped, reduced = await asyncio.gather(
                execute_mapper_stage(chunks),
                execute_reducer_stage(summaries),
            )

        assert len(mapped) == 6
        assert reduced.topics == ["Shared"]
        assert max_combined_active == 3
    finally:
        _reset_summarization_semaphore()


@pytest.mark.asyncio
async def test_summarization_concurrency_propagates_exceptions_and_cancellation():
    _reset_summarization_semaphore()
    chunks = [LangchainDocument(page_content=_make_text(30, f"c{i}")) for i in range(6)]
    calls = 0

    async def failing_summarize(_group):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("LLM request failed")
        await asyncio.sleep(0.01)
        return IntermediateSummary(summary="ok")

    try:
        with (
            patch.object(settings, "SUMMARY_CHUNK_GROUPING_THRESHOLD", 25),
            patch.object(settings, "MAX_CONCURRENT_SUMMARIZATION_CALLS", 2),
            patch.object(summarization_service, "summarize_group", side_effect=failing_summarize),
        ):
            with pytest.raises(ValueError, match="LLM request failed"):
                await generate_document_profile(chunks)
            # Semaphore permits must all be released after exception
            assert get_summarization_semaphore()._value == 2

        started = 0
        all_slots_busy = asyncio.Event()

        async def hanging_summarize(_group):
            nonlocal started
            started += 1
            if started == 2:
                all_slots_busy.set()
            await asyncio.sleep(10)
            return IntermediateSummary(summary="never")

        with (
            patch.object(settings, "SUMMARY_CHUNK_GROUPING_THRESHOLD", 25),
            patch.object(settings, "MAX_CONCURRENT_SUMMARIZATION_CALLS", 2),
            patch.object(summarization_service, "summarize_group", side_effect=hanging_summarize),
            warnings.catch_warnings(record=True) as caught_warnings,
        ):
            warnings.simplefilter("always", RuntimeWarning)
            task = asyncio.create_task(generate_document_profile(chunks))
            await all_slots_busy.wait()
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            assert task.cancelled()
            assert get_summarization_semaphore()._value == 2
            unawaited = [
                w for w in caught_warnings if "was never awaited" in str(w.message)
            ]
            assert not unawaited
    finally:
        _reset_summarization_semaphore()
