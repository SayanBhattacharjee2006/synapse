import asyncio
from langchain_core.documents import Document

from app.ai.rag.summarization.grouping import group_by_tokens
from app.ai.rag.summarization.mapper import summarize_group
from app.ai.rag.summarization.reducer import final_reducer, intermediate_reducer
from app.ai.rag.summarization.schemas import IntermediateSummary
from app.ai.rag.summarization.tiktoken import get_token_count, get_tokenizer
from app.contracts.document_profile import DocumentProfile
from app.core.config import settings
from app.core.logging import logger

_summarization_semaphore: asyncio.Semaphore | None = None
_summarization_semaphore_limit: int | None = None


def get_summarization_semaphore() -> asyncio.Semaphore:
    """Return the shared process-level semaphore for summarization LLM calls."""
    global _summarization_semaphore, _summarization_semaphore_limit
    limit = settings.MAX_CONCURRENT_SUMMARIZATION_CALLS
    if (
        _summarization_semaphore is None
        or _summarization_semaphore_limit != limit
    ):
        _summarization_semaphore = asyncio.Semaphore(limit)
        _summarization_semaphore_limit = limit
    return _summarization_semaphore


async def _call_bounded(semaphore: asyncio.Semaphore, fn, *args):
    """Acquire the shared semaphore before constructing and awaiting an LLM task."""
    async with semaphore:
        return await fn(*args)


async def _gather_bounded(
    semaphore: asyncio.Semaphore,
    fn,
    items: list,
) -> list:
    """Run bounded async calls and ensure siblings unwind before propagating errors."""
    tasks: list[asyncio.Task] = []
    try:
        async with asyncio.TaskGroup() as tg:
            tasks = [
                tg.create_task(_call_bounded(semaphore, fn, item))
                for item in items
            ]
    except ExceptionGroup as eg:
        raise eg.exceptions[0] from eg
    return [task.result() for task in tasks]


def _group_atomic_token_units(tokens: list) -> list[list]:
    """Group each non-empty token with any trailing empty padding tokens."""
    units: list[list] = []
    for tok in tokens:
        if tok == "" and units:
            units[-1].append(tok)
        else:
            units.append([tok])
    return units


def _split_oversized_summaries(
    summaries: list[IntermediateSummary],
    max_single_tokens: int,
    split_trigger_tokens: int,
) -> list[IntermediateSummary]:
    """Split summaries exceeding the safe prompt ceiling along complete token units without dropping text."""
    if max_single_tokens <= 0:
        raise ValueError("max_single_tokens must be positive.")

    tokenizer = get_tokenizer()
    result: list[IntermediateSummary] = []

    for item in summaries:
        token_ids = tokenizer.encode(item.summary)
        if len(token_ids) <= split_trigger_tokens:
            result.append(item)
            continue

        units = _group_atomic_token_units(token_ids)
        pos = 0
        n_units = len(units)
        while pos < n_units:
            end = pos + 1
            token_budget = len(units[pos])
            while (
                end < n_units
                and token_budget + len(units[end]) <= max_single_tokens
            ):
                token_budget += len(units[end])
                end += 1

            while end - pos > 1:
                candidate_text = tokenizer.decode(
                    [tok for unit in units[pos:end] for tok in unit]
                )
                if len(tokenizer.encode(candidate_text)) <= max_single_tokens:
                    break
                end -= 1

            piece_text = tokenizer.decode(
                [tok for unit in units[pos:end] for tok in unit]
            )
            if piece_text.strip():
                result.append(IntermediateSummary(summary=piece_text))
            pos = end

    return result


async def _run_reduction_round(
    groups: list[list[IntermediateSummary]],
    threshold: int,
    semaphore: asyncio.Semaphore | None = None,
) -> list[IntermediateSummary]:
    """Reduce multi-item and oversized singleton groups while preserving within-budget singletons."""
    sem = semaphore if semaphore is not None else get_summarization_semaphore()
    indexed_groups: list[tuple[int, list[IntermediateSummary]]] = []
    results: list[IntermediateSummary | None] = [None] * len(groups)

    for idx, group in enumerate(groups):
        if len(group) == 1 and get_token_count(group[0].summary) <= threshold:
            results[idx] = group[0]
        else:
            indexed_groups.append((idx, group))

    if indexed_groups:
        reduced = await _gather_bounded(
            sem,
            intermediate_reducer,
            [group for _, group in indexed_groups],
        )
        for (idx, _), summary in zip(indexed_groups, reduced):
            results[idx] = summary

    return [item for item in results if item is not None]


async def execute_mapper_stage(
    chunks: list[Document],
    semaphore: asyncio.Semaphore | None = None,
) -> list[IntermediateSummary]:
    sem = semaphore if semaphore is not None else get_summarization_semaphore()
    mapper_threshold = settings.SUMMARY_CHUNK_GROUPING_THRESHOLD
    document_groups = group_by_tokens(
        chunks,
        lambda x: x.page_content,
        threshold=mapper_threshold,
    )
    group_token_counts = [
        sum(get_token_count(doc.page_content) for doc in group)
        for group in document_groups
    ]
    logger.bind(
        chunk_count=len(chunks),
        threshold=mapper_threshold,
        group_count=len(document_groups),
        group_sizes=[len(group) for group in document_groups],
        group_token_counts=group_token_counts,
    ).info("document.summary.mapper.started")

    summarized_groups = await _gather_bounded(
        sem, summarize_group, document_groups
    )

    output_summary_token_counts = [
        get_token_count(item.summary) for item in summarized_groups
    ]
    logger.bind(
        chunk_count=len(chunks),
        group_count=len(document_groups),
        output_summary_count=len(summarized_groups),
        output_summary_token_counts=output_summary_token_counts,
    ).info("document.summary.mapper.completed")

    return summarized_groups


async def execute_reducer_stage(
    summary_list: list[IntermediateSummary],
    semaphore: asyncio.Semaphore | None = None,
) -> DocumentProfile:
    if not summary_list:
        raise ValueError("Cannot reduce an empty summary list.")

    sem = semaphore if semaphore is not None else get_summarization_semaphore()

    threshold = settings.INTERMEDIATE_SUMMARY_THRESOLD
    max_rounds = getattr(settings, "MAX_SUMMARY_REDUCTION_ROUNDS", 15)
    max_reducer_input_tokens = max(
        threshold * 2,
        getattr(settings, "MAX_REDUCER_INPUT_TOKENS", 12000),
    )
    max_single_summary_tokens = max(threshold, max_reducer_input_tokens // 2)

    initial_token_counts = [get_token_count(s.summary) for s in summary_list]
    logger.bind(
        summary_count=len(summary_list),
        summary_token_counts=initial_token_counts,
        threshold=threshold,
        max_rounds=max_rounds,
        max_reducer_input_tokens=max_reducer_input_tokens,
    ).info("document.summary.reducer.started")

    reduction_round = 0
    while len(summary_list) > 1:
        reduction_round += 1
        if reduction_round > max_rounds:
            logger.bind(
                reduction_round=reduction_round - 1,
                remaining_summary_count=len(summary_list),
                max_rounds=max_rounds,
            ).error("document.summary.reducer.max_rounds_exceeded")
            raise RuntimeError(
                f"Document summarization exceeded maximum reduction rounds ({max_rounds}) "
                f"with {len(summary_list)} summaries remaining."
            )

        input_summary_count = len(summary_list)
        input_token_count = sum(get_token_count(s.summary) for s in summary_list)

        working_list = _split_oversized_summaries(
            summary_list,
            max_single_tokens=max_single_summary_tokens,
            split_trigger_tokens=max_reducer_input_tokens,
        )

        summarised_groups = group_by_tokens(
            working_list,
            lambda x: x.summary,
            threshold=threshold,
        )

        # If threshold grouping stalls into all singletons while multiple summaries exist,
        # re-group within the safe prompt token budget so summaries merge forward.
        effective_threshold = threshold
        if len(working_list) > 1 and all(
            len(group) == 1 for group in summarised_groups
        ):
            effective_threshold = max_reducer_input_tokens
            summarised_groups = group_by_tokens(
                working_list,
                lambda x: x.summary,
                threshold=effective_threshold,
            )
            # If even the prompt budget leaves only singletons, fine-split across
            # summary boundaries so adjacent pieces can merge within budget.
            if all(len(group) == 1 for group in summarised_groups):
                fine_split_tokens = max(
                    1, min(threshold, max_reducer_input_tokens // 4)
                )
                working_list = _split_oversized_summaries(
                    working_list,
                    max_single_tokens=fine_split_tokens,
                    split_trigger_tokens=fine_split_tokens,
                )
                summarised_groups = group_by_tokens(
                    working_list,
                    lambda x: x.summary,
                    threshold=effective_threshold,
                )

        group_sizes = [len(group) for group in summarised_groups]
        group_token_counts = [
            sum(get_token_count(item.summary) for item in group)
            for group in summarised_groups
        ]

        new_summary_list = await _run_reduction_round(
            summarised_groups,
            threshold=threshold,
            semaphore=sem,
        )

        output_summary_count = len(new_summary_list)
        output_token_count = sum(
            get_token_count(s.summary) for s in new_summary_list
        )

        logger.bind(
            reduction_round=reduction_round,
            input_summary_count=input_summary_count,
            input_token_count=input_token_count,
            effective_threshold=effective_threshold,
            group_count=len(summarised_groups),
            group_sizes=group_sizes,
            group_token_counts=group_token_counts,
            output_summary_count=output_summary_count,
            output_token_count=output_token_count,
        ).info("document.summary.reducer.round.completed")

        made_progress = (
            output_summary_count < input_summary_count
            or output_token_count < input_token_count
        )
        if not made_progress:
            logger.bind(
                reduction_round=reduction_round,
                input_summary_count=input_summary_count,
                input_token_count=input_token_count,
                output_summary_count=output_summary_count,
                output_token_count=output_token_count,
            ).error("document.summary.reducer.no_progress")
            raise RuntimeError(
                "Document summarization reducer made no progress during "
                f"round {reduction_round} "
                f"(summaries: {input_summary_count} -> {output_summary_count}, "
                f"tokens: {input_token_count} -> {output_token_count})."
            )

        summary_list = new_summary_list

    final_summary = await _call_bounded(sem, final_reducer, summary_list[0])

    logger.bind(
        reduction_rounds=reduction_round,
    ).info("document.summary.reducer.completed")

    return final_summary


async def generate_document_profile(
    chunks: list[Document],
    semaphore: asyncio.Semaphore | None = None,
) -> DocumentProfile:
    """Pure algorithmic document profile generation from LangChain chunks."""
    sem = semaphore if semaphore is not None else get_summarization_semaphore()
    intermediate_summaries = await execute_mapper_stage(chunks, semaphore=sem)
    document_profile = await execute_reducer_stage(
        intermediate_summaries, semaphore=sem
    )
    return document_profile

