from unittest.mock import AsyncMock, patch
import pytest

from app.ai.rag.summarization.schemas import IntermediateSummary
from app.ai.rag.summarization.service import execute_reducer_stage
from app.ai.rag.summarization.tiktoken import get_token_count, get_tokenizer
from app.contracts.document_profile import DocumentProfile


def _make_text_with_tokens(token_count: int, seed_word: str = "alpha") -> str:
    tokenizer = get_tokenizer()
    base_tokens = tokenizer.encode(f" {seed_word}")
    repeated = (base_tokens * ((token_count // len(base_tokens)) + 1))[:token_count]
    return tokenizer.decode(repeated).strip()


@pytest.mark.asyncio
async def test_reducer_empty_input_raises_value_error():
    with pytest.raises(ValueError, match="empty summary list"):
        await execute_reducer_stage([])


@pytest.mark.asyncio
async def test_reducer_single_summary_skips_intermediate_and_calls_final_once():
    summary = IntermediateSummary(summary="Compact single summary.")
    expected_profile = DocumentProfile(summary="Final summary", topics=["Topic A"])

    mock_inter = AsyncMock()
    mock_final = AsyncMock(return_value=expected_profile)

    with (
        patch("app.ai.rag.summarization.service.intermediate_reducer", mock_inter),
        patch("app.ai.rag.summarization.service.final_reducer", mock_final),
    ):
        result = await execute_reducer_stage([summary])

    assert result == expected_profile
    mock_inter.assert_not_awaited()
    mock_final.assert_awaited_once_with(summary)


@pytest.mark.asyncio
async def test_reducer_terminates_when_adjacent_summaries_would_form_singleton_deadlock():
    # Each summary has 1200 tokens (> 2000 / 2), so threshold=2000 alone creates all singletons.
    s1 = IntermediateSummary(summary=_make_text_with_tokens(1200, "alpha"))
    s2 = IntermediateSummary(summary=_make_text_with_tokens(1200, "beta"))
    s3 = IntermediateSummary(summary=_make_text_with_tokens(1200, "gamma"))

    calls: list[int] = []

    async def fake_intermediate(group):
        calls.append(len(group))
        # Simulate non-compressing output (~equal tokens to 1 summary) that previously stalled forever
        return IntermediateSummary(summary=_make_text_with_tokens(1200, "merged"))

    expected_profile = DocumentProfile(summary="Final merged", topics=["Test"])
    mock_final = AsyncMock(return_value=expected_profile)

    with (
        patch("app.ai.rag.summarization.service.intermediate_reducer", side_effect=fake_intermediate),
        patch("app.ai.rag.summarization.service.final_reducer", mock_final),
    ):
        result = await execute_reducer_stage([s1, s2, s3])

    assert result == expected_profile
    assert calls == [3]  # Regrouped safely within prompt budget and merged in 1 round
    mock_final.assert_awaited_once()


@pytest.mark.asyncio
async def test_reducer_mixed_groups_pass_through_within_budget_singleton():
    # With threshold=2000: [800, 800] merges, [700] passes through untouched in round 1.
    s1 = IntermediateSummary(summary=_make_text_with_tokens(800, "one"))
    s2 = IntermediateSummary(summary=_make_text_with_tokens(800, "two"))
    s3 = IntermediateSummary(summary=_make_text_with_tokens(700, "three"))

    group_sizes_called: list[int] = []

    async def fake_intermediate(group):
        group_sizes_called.append(len(group))
        return IntermediateSummary(summary=_make_text_with_tokens(500, "combined"))

    mock_final = AsyncMock(return_value=DocumentProfile(summary="Done", topics=["T"]))

    with (
        patch("app.ai.rag.summarization.service.intermediate_reducer", side_effect=fake_intermediate),
        patch("app.ai.rag.summarization.service.final_reducer", mock_final),
    ):
        result = await execute_reducer_stage([s1, s2, s3])

    assert result.summary == "Done"
    # Round 1: group of 2 reduces (500 tok), singleton s3 (700 tok) passes through untouched ->
    # Round 2: [500, 700] merges as group of 2 -> final_reducer
    assert group_sizes_called == [2, 2]
    mock_final.assert_awaited_once()


@pytest.mark.asyncio
async def test_reducer_splits_and_compresses_oversized_summary_safely():
    # Exceeds MAX_REDUCER_INPUT_TOKENS (12000): must not send raw 13000+ token item in one call.
    oversized = IntermediateSummary(summary=_make_text_with_tokens(13000, "omega"))
    small = IntermediateSummary(summary=_make_text_with_tokens(300, "tail"))

    max_group_tokens_seen = 0

    async def fake_intermediate(group):
        nonlocal max_group_tokens_seen
        total_toks = sum(get_token_count(item.summary) for item in group)
        max_group_tokens_seen = max(max_group_tokens_seen, total_toks)
        return IntermediateSummary(summary=_make_text_with_tokens(400, "compressed"))

    mock_final = AsyncMock(return_value=DocumentProfile(summary="Profile", topics=["Big"]))

    with (
        patch("app.ai.rag.summarization.service.intermediate_reducer", side_effect=fake_intermediate),
        patch("app.ai.rag.summarization.service.final_reducer", mock_final),
    ):
        result = await execute_reducer_stage([oversized, small])

    assert result.summary == "Profile"
    assert max_group_tokens_seen <= 12000
    mock_final.assert_awaited_once()


@pytest.mark.asyncio
async def test_reducer_raises_on_no_progress():
    # Construct two items each exceeding max_reducer_input_tokens // 2? No, make threshold tiny via settings patch
    # so even under fallback, simulated non-compressing split/singleton yields >= count and >= tokens.
    s1 = IntermediateSummary(summary=_make_text_with_tokens(50, "alpha"))
    s2 = IntermediateSummary(summary=_make_text_with_tokens(50, "beta"))

    async def stagnant_intermediate(group):
        # Simulate adversarial non-shrinking LLM returning a larger singleton than input
        return IntermediateSummary(summary=_make_text_with_tokens(120, "expanded"))

    with (
        patch("app.ai.rag.summarization.service.settings.INTERMEDIATE_SUMMARY_THRESOLD", 40),
        patch("app.ai.rag.summarization.service.settings.MAX_REDUCER_INPUT_TOKENS", 80),
        patch("app.ai.rag.summarization.service.intermediate_reducer", side_effect=stagnant_intermediate),
    ):
        with pytest.raises(RuntimeError, match="made no progress"):
            await execute_reducer_stage([s1, s2])


@pytest.mark.asyncio
async def test_reducer_raises_when_max_rounds_exceeded():
    # 5 items shrinking in token count slightly without reducing count quickly enough inside max_rounds=1
    s1 = IntermediateSummary(summary=_make_text_with_tokens(100, "a"))
    s2 = IntermediateSummary(summary=_make_text_with_tokens(100, "b"))
    s3 = IntermediateSummary(summary=_make_text_with_tokens(100, "c"))
    s4 = IntermediateSummary(summary=_make_text_with_tokens(100, "d"))

    async def slow_intermediate(group):
        return IntermediateSummary(summary=_make_text_with_tokens(90, "reduced"))

    with (
        patch("app.ai.rag.summarization.service.settings.INTERMEDIATE_SUMMARY_THRESOLD", 40),
        patch("app.ai.rag.summarization.service.settings.MAX_REDUCER_INPUT_TOKENS", 120),
        patch("app.ai.rag.summarization.service.settings.MAX_SUMMARY_REDUCTION_ROUNDS", 1),
        patch("app.ai.rag.summarization.service.intermediate_reducer", side_effect=slow_intermediate),
    ):
        with pytest.raises(RuntimeError, match="maximum reduction rounds"):
            await execute_reducer_stage([s1, s2, s3, s4])


@pytest.mark.asyncio
async def test_reducer_recovers_from_post_fallback_singleton_deadlock():
    # Each item stays <= 100 (MAX_REDUCER_INPUT_TOKENS), exceeds 40 (threshold),
    # and their sum (~125) exceeds 100 so even the 100-token fallback produces singletons.
    s1 = IntermediateSummary(summary=_make_text_with_tokens(65, "alpha"))
    s2 = IntermediateSummary(summary=_make_text_with_tokens(60, "beta"))
    assert 50 < get_token_count(s1.summary) <= 100
    assert 50 < get_token_count(s2.summary) <= 100
    assert get_token_count(s1.summary) + get_token_count(s2.summary) > 100

    seen_calls: list[tuple[int, int]] = []

    async def fake_intermediate(group):
        total_tokens = sum(get_token_count(item.summary) for item in group)
        seen_calls.append((len(group), total_tokens))
        assert total_tokens <= 100
        # Singletons do not compress; only multi-item cross-boundary groups condense.
        if len(group) == 1:
            return group[0]
        return IntermediateSummary(
            summary=_make_text_with_tokens(max(20, total_tokens // 2), "merged")
        )

    expected_profile = DocumentProfile(summary="Recovered profile", topics=["Recovery"])
    mock_final = AsyncMock(return_value=expected_profile)

    with (
        patch("app.ai.rag.summarization.service.settings.INTERMEDIATE_SUMMARY_THRESOLD", 40),
        patch("app.ai.rag.summarization.service.settings.MAX_REDUCER_INPUT_TOKENS", 100),
        patch("app.ai.rag.summarization.service.intermediate_reducer", side_effect=fake_intermediate),
        patch("app.ai.rag.summarization.service.final_reducer", mock_final),
    ):
        result = await execute_reducer_stage([s1, s2])

    assert result == expected_profile
    assert seen_calls
    assert all(group_size >= 2 for group_size, _ in seen_calls)
    mock_final.assert_awaited_once()


@pytest.mark.asyncio
async def test_reducer_non_shrinking_post_fallback_deadlock_raises_no_progress():
    # Genuinely non-shrinking summaries that return the same total tokens even after
    # boundary-crossing fine splits must still fail fast with "made no progress".
    s1 = IntermediateSummary(summary=_make_text_with_tokens(55, "alpha"))
    s2 = IntermediateSummary(summary=_make_text_with_tokens(55, "beta"))
    assert 40 < get_token_count(s1.summary) <= 80
    assert 40 < get_token_count(s2.summary) <= 80
    assert get_token_count(s1.summary) + get_token_count(s2.summary) > 80

    async def non_shrinking_intermediate(group):
        total_tokens = sum(get_token_count(item.summary) for item in group)
        return IntermediateSummary(
            summary=_make_text_with_tokens(total_tokens, "echo")
        )

    with (
        patch("app.ai.rag.summarization.service.settings.INTERMEDIATE_SUMMARY_THRESOLD", 40),
        patch("app.ai.rag.summarization.service.settings.MAX_REDUCER_INPUT_TOKENS", 80),
        patch(
            "app.ai.rag.summarization.service.intermediate_reducer",
            side_effect=non_shrinking_intermediate,
        ),
    ):
        with pytest.raises(RuntimeError, match="made no progress"):
            await execute_reducer_stage([s1, s2])
