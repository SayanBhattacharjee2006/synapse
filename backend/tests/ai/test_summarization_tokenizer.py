import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock, patch

from langchain_core.documents import Document
import pytest
import tiktoken

from app.ai.rag.summarization.grouping import group_by_tokens
from app.ai.rag.summarization.schemas import IntermediateSummary
from app.ai.rag.summarization.service import (
    _split_oversized_summaries,
    execute_reducer_stage,
)
from app.ai.rag.summarization.tiktoken import get_token_count, get_tokenizer
from app.core.config import settings
from app.contracts.document_profile import DocumentProfile


def test_summarization_tokenizer_avoids_loading_external_tiktoken_library():
    backend_dir = Path(__file__).resolve().parents[2]
    script = (
        "import sys; "
        "from app.ai.rag.summarization.tiktoken import get_tokenizer, get_token_count; "
        "tok = get_tokenizer(); "
        "cnt = get_token_count('Distributed RAG summarization architecture 12345 🚀'); "
        "assert cnt > 0; "
        "assert 'tiktoken' not in sys.modules; "
        "assert tok.decode(tok.encode('sample text')) == 'sample text'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(backend_dir),
        env={**os.environ},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


def test_tokenizer_is_cached_and_roundtrips_all_text_classes():
    tok1 = get_tokenizer()
    tok2 = get_tokenizer()
    assert tok1 is tok2

    assert tok1.encode("") == []
    assert tok1.decode([]) == ""
    assert get_token_count("") == 0

    samples = [
        "Modern distributed RAG pipeline with Qdrant BM25 + RRF.",
        "doc_id=e5c71e2f-312d-4d2c-a630-7d1e40239678 MAX_REDUCER_INPUT_TOKENS",
        "def fn(x: int) -> list[str]:\n    return [str(x)]\n\t\r\n",
        "सिनैप्स एआई दस्तावेज़ सारांश 🚀✅⚡📊❌",
        "分散データベースシステムにおけるハイブリッド検索と性能評価 12000",
        "تستخدم قاعدة البيانات المتجهة البحث الهجين",
        "L'architecture distribuée garantit la résilience des requêtes.",
        "SGVsbG8gd29ybGQgdGhpcyBhIHRlc3Qgb2YgYmFzZTY0IQ==",
    ]
    for sample in samples:
        encoded = tok1.encode(sample)
        assert len(encoded) == get_token_count(sample)
        assert tok1.decode(encoded) == sample


def test_conservative_estimator_does_not_underestimate_reference_o200k_base():
    reference = tiktoken.encoding_for_model("gpt-4o-mini")

    corpora = {
        "tech_prose": (
            "Modern distributed databases rely on deterministic state machine replication "
            "to survive network partitions while preserving linearizable reads. "
            "Reciprocal Rank Fusion blends dense cosine rankings with BM25 lexical scores. "
            * 4
        ),
        "identifiers_uuids": (
            "doc_id=e5c71e2f-312d-4d2c-a630-7d1e40239678 "
            "s3_key=documents/ff4db813-79c8-44b1-bdd4-82ce78aca836/spec.pdf "
            "DocumentKnowledgePipelineAdapter MAX_CONCURRENT_SUMMARIZATION_CALLS "
            * 3
        ),
        "python_code": (
            "async def execute_reducer_stage(summary_list: list[IntermediateSummary]) -> DocumentProfile:\n"
            "    max_tokens = max(threshold * 2, getattr(settings, 'MAX_REDUCER_INPUT_TOKENS', 12000))\n"
            "    return [item for item in results if item is not None]\n"
            * 3
        ),
        "numbers_json": (
            '{"latency_ms":123.456,"mem_mib":266.70,"chunks":[12,345,6789],"ratio":0.9421}\n'
            * 6
        ),
        "markdown_table": (
            "| Endpoint | P95 Latency | Peak RSS | Status |\n"
            "|---|---|---|---|\n"
            "| `/api/v1/documents/upload` | 142.3 ms | 266.7 MiB | 200 OK |\n"
            * 6
        ),
        "hindi": "सिनैप्स एआई दस्तावेज़ सारांश और हाइब्रिड खोज प्रणाली का उपयोग करता है। " * 4,
        "japanese_cjk": "分散データベースシステムにおけるハイブリッド検索と性能評価 12000 " * 4,
        "arabic": "تستخدم قاعدة البيانات المتجهة البحث الهجين ودمج الترتيب المتبادل " * 4,
        "emoji_mixed": "Status ✅ Completed 🚀 Latency: 42ms ⚡ Memory: 266MiB 📊 Error ❌ " * 5,
        "base64": "SGVsbG8gd29ybGQgdGhpcyBhIHRlc3Qgb2YgYmFzZTY0IGVuY29kaW5nIGFuZCB0b2tlbiBlc3RpbWF0aW9uIQ== "
        * 5,
    }

    prose_like_keys = {"tech_prose", "identifiers_uuids", "python_code", "numbers_json", "markdown_table", "japanese_cjk"}
    for name, text in corpora.items():
        actual = len(reference.encode(text))
        estimated = get_token_count(text)
        assert estimated >= actual, f"{name}: underestimated ({estimated} < {actual})"
        if name in prose_like_keys:
            assert estimated <= actual * 2.0, (
                f"{name}: excessive overestimation ({estimated} > 2x {actual})"
            )


def test_group_by_tokens_respects_threshold_across_diverse_inputs():
    items = [
        Document(page_content="alpha beta gamma delta epsilon " * 3),
        Document(page_content='{"id":"e5c71e2f-312d-4d2c-a630-7d1e40239678","v":12345}'),
        Document(page_content="सिनैप्स एआई 🚀✅⚡"),
        Document(page_content="x" * 120),  # standalone oversized vs threshold=60
        Document(page_content="final small chunk"),
    ]
    groups = group_by_tokens(items, lambda d: d.page_content, threshold=60)

    assert len(groups) >= 3
    for group in groups:
        total = sum(get_token_count(d.page_content) for d in group)
        if len(group) > 1:
            assert total <= 60
        else:
            assert get_token_count(group[0].page_content) > 0


def test_split_oversized_summaries_handles_multibyte_and_code_boundaries():
    emoji_summary = IntermediateSummary(summary="🚀✅⚡📊❌ " * 25)
    code_and_indic = [
        IntermediateSummary(summary="DocumentKnowledgePipelineAdapter_" * 15),
        IntermediateSummary(summary="सिनैप्सएआईडेटाबेस " * 20),
    ]
    max_single = 25

    split_code_indic = _split_oversized_summaries(
        code_and_indic,
        max_single_tokens=max_single,
        split_trigger_tokens=max_single,
    )
    assert len(split_code_indic) > len(code_and_indic)
    for piece in split_code_indic:
        assert piece.summary != ""
        assert "\ufffd" not in piece.summary
        assert get_token_count(piece.summary) <= max_single
    assert "".join(p.summary for p in split_code_indic) == "".join(
        s.summary for s in code_and_indic
    )

    # Atomic unit splitting guarantees strict <= max_single even for 4-byte symbols.
    split_emoji = _split_oversized_summaries(
        [emoji_summary],
        max_single_tokens=max_single,
        split_trigger_tokens=max_single,
    )
    assert len(split_emoji) > 1
    for piece in split_emoji:
        assert piece.summary != ""
        assert "\ufffd" not in piece.summary
        assert get_token_count(piece.summary) <= max_single
    assert "".join(p.summary for p in split_emoji) == emoji_summary.summary


def test_split_oversized_summaries_strict_bounds_for_adversarial_tails_and_tiny_limits():
    adversarial = [
        IntermediateSummary(summary="abcdbefgbcd " * 40),
        IntermediateSummary(summary="🚀✅⚡📊❌ " * 15),
        IntermediateSummary(summary="सिनैप्सएआईडेटाबेस " * 15),
    ]
    for limit in (4, 5, 7, 13):
        split_pieces = _split_oversized_summaries(
            adversarial,
            max_single_tokens=limit,
            split_trigger_tokens=limit,
        )
        assert len(split_pieces) > len(adversarial)
        for piece in split_pieces:
            assert piece.summary.strip()
            assert "\ufffd" not in piece.summary
            assert get_token_count(piece.summary) <= limit

    # Single indivisible 4-byte emoji exceeds limit=2: never drop data or loop
    tiny_emoji = _split_oversized_summaries(
        [IntermediateSummary(summary="🚀" * 5)],
        max_single_tokens=2,
        split_trigger_tokens=2,
    )
    assert "".join(p.summary for p in tiny_emoji) == "🚀" * 5

    with pytest.raises(ValueError, match="max_single_tokens must be positive"):
        _split_oversized_summaries(adversarial, max_single_tokens=0, split_trigger_tokens=10)


def test_split_slices_do_not_drift_for_camel_code_or_prose():
    tok = get_tokenizer()
    for text in [
        "DocumentKnowledgePipelineAdapter_" * 12,
        "Modern distributed RAG systems with Qdrant BM25 and MAX_REDUCER_INPUT_TOKENS=12000. "
        * 12,
    ]:
        tokens = tok.encode(text)
        for i in range(0, len(tokens), 25):
            piece = tok.decode(tokens[i : i + 25])
            assert get_token_count(piece) <= 25


@pytest.mark.asyncio
async def test_execute_reducer_stage_preserves_threshold_and_12k_budget_on_dense_inputs():
    # Generate dense identifier/unicode/emoji summaries whose conservative counts
    # trigger multi-round reduction under tight INTERMEDIATE_SUMMARY_THRESOLD and 12k cap.
    dense_text = (
        "uuid=e5c71e2f-312d-4d2c-a630-7d1e40239678 metric=12345.6789 🚀 "
        * 120
    ).strip()
    assert get_token_count(dense_text) > 1500
    assert get_token_count(dense_text) <= 12000

    summaries = [IntermediateSummary(summary=dense_text) for _ in range(4)]
    observed_group_tokens: list[int] = []

    async def fake_intermediate(group):
        observed_group_tokens.append(
            sum(get_token_count(item.summary) for item in group)
        )
        return IntermediateSummary(summary="condensed summary")

    mock_final = AsyncMock(
        return_value=DocumentProfile(
            summary="Final profile",
            topics=["RAG", "Qdrant"],
        )
    )

    with (
        patch.object(settings, "INTERMEDIATE_SUMMARY_THRESOLD", 2000),
        patch.object(settings, "MAX_REDUCER_INPUT_TOKENS", 12000),
        patch(
            "app.ai.rag.summarization.service.intermediate_reducer",
            side_effect=fake_intermediate,
        ),
        patch(
            "app.ai.rag.summarization.service.final_reducer",
            mock_final,
        ),
    ):
        profile = await execute_reducer_stage(summaries)

    assert profile.summary == "Final profile"
    assert len(observed_group_tokens) >= 1
    assert all(tokens <= 12000 for tokens in observed_group_tokens)
    mock_final.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_reducer_stage_bounds_oversized_emoji_and_singleton_deadlock_within_12k():
    # Two >6,500-token emoji-heavy summaries create a post-fallback singleton deadlock
    # (~14,000+ combined > 12,000), plus a third >12,500-token summary requiring pre-split.
    emoji_block_7k = ("🚀✅⚡📊❌ DocumentKnowledgePipelineAdapter " * 150).strip()
    assert 6500 < get_token_count(emoji_block_7k) <= 12000
    oversized_13k = ("🚀✅⚡📊❌ abcdbefgbcd " * 650).strip()
    assert get_token_count(oversized_13k) > 12000

    summaries = [
        IntermediateSummary(summary=emoji_block_7k),
        IntermediateSummary(summary=emoji_block_7k),
        IntermediateSummary(summary=oversized_13k),
    ]
    observed_group_tokens: list[int] = []

    async def fake_intermediate(group):
        group_tokens = sum(get_token_count(item.summary) for item in group)
        observed_group_tokens.append(group_tokens)
        assert group_tokens <= 12000
        for item in group:
            assert get_token_count(item.summary) <= 12000
        return IntermediateSummary(summary="compact merged summary")

    mock_final = AsyncMock(
        return_value=DocumentProfile(
            summary="Bounded final profile",
            topics=["Bounds"],
        )
    )

    with (
        patch.object(settings, "INTERMEDIATE_SUMMARY_THRESOLD", 2000),
        patch.object(settings, "MAX_REDUCER_INPUT_TOKENS", 12000),
        patch(
            "app.ai.rag.summarization.service.intermediate_reducer",
            side_effect=fake_intermediate,
        ),
        patch(
            "app.ai.rag.summarization.service.final_reducer",
            mock_final,
        ),
    ):
        profile = await execute_reducer_stage(summaries)

    assert profile.summary == "Bounded final profile"
    assert observed_group_tokens
    assert all(tokens <= 12000 for tokens in observed_group_tokens)
    mock_final.assert_awaited_once()
