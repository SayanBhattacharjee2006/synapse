import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.ai.graph.graph import get_graph
from app.ai.rag.retrieval.schemas import DocumentSummarySchema
from app.ai.schema import (
    DocumentAwareWebQuerySchema,
    EvaluatorResponseSchema,
    RouterType,
)
from app.features.chat.chat_eval.service import run_evaluation
from evals.evaluators.answer_evaluator.schema import AnswerEvalSchema
from evals.evaluators.graph_evaluator.graph_evaluator import (
    parse_task_event,
    validate_graph_execution,
)
from evals.evaluators.retreival_evaluator.schema import RetrievalEvalSchema
from evals.result import result_aggregator
from evals.runner.eval_runner import evaluation_runner


def _mock_llm_returning(text: str):
    mock = AsyncMock()
    mock.ainvoke = AsyncMock(return_value=AIMessage(content=text))
    return mock


def _mock_router_returning(
    route: RouterType,
    rag_query: str | None = None,
    web_query: str | None = None,
):
    mock = AsyncMock()
    mock.ainvoke = AsyncMock(
        return_value=EvaluatorResponseSchema(
            router=route,
            rag_query=rag_query,
            web_query=web_query,
        )
    )
    return mock


def _mock_optimizer_returning(web_query: str):
    structured = AsyncMock()
    structured.ainvoke = AsyncMock(
        return_value=DocumentAwareWebQuerySchema(web_query=web_query)
    )
    mock = SimpleNamespace(with_structured_output=lambda schema: structured)
    return mock


# ============================================================================
# 1. Task Event Parsing & Monotonic Sequence Correlation Unit Tests
# ============================================================================


def test_parse_task_event_start_and_result_payloads():
    start_payload = {
        "id": "task-123",
        "name": "evaluator",
        "input": {"messages": [HumanMessage(content="secret user msg")]},
        "triggers": ("branch:to:evaluator",),
    }
    parsed_start = parse_task_event(start_payload, seq=1)
    assert parsed_start == {
        "seq": 1,
        "task_id": "task-123",
        "node": "evaluator",
        "event_type": "task_start",
        "failed": False,
    }
    assert "input" not in parsed_start
    assert "triggers" not in parsed_start

    result_payload = {
        "id": "task-123",
        "name": "evaluator",
        "error": None,
        "result": {"router": RouterType.RAG, "retrieved_context": "sensitive"},
        "interrupts": [],
    }
    parsed_result = parse_task_event(result_payload, seq=2)
    assert parsed_result == {
        "seq": 2,
        "task_id": "task-123",
        "node": "evaluator",
        "event_type": "task_result",
        "failed": False,
    }
    assert "result" not in parsed_result

    error_payload = {
        "id": "task-456",
        "name": "retreiver",
        "error": "RuntimeError('boom')",
        "result": None,
        "interrupts": [],
    }
    parsed_error = parse_task_event(error_payload, seq=3)
    assert parsed_error == {
        "seq": 3,
        "task_id": "task-456",
        "node": "retreiver",
        "event_type": "task_result",
        "failed": True,
    }


def test_validate_graph_execution_detects_missing_unexpected_ordering_and_incomplete():
    # Missing node ('full_context_builder' absent)
    events_missing = [
        {"seq": 1, "task_id": "1", "node": "summarisation", "event_type": "task_start", "failed": False},
        {"seq": 2, "task_id": "1", "node": "summarisation", "event_type": "task_result", "failed": False},
        {"seq": 3, "task_id": "2", "node": "evaluator", "event_type": "task_start", "failed": False},
        {"seq": 4, "task_id": "2", "node": "evaluator", "event_type": "task_result", "failed": False},
        {"seq": 5, "task_id": "3", "node": "llm", "event_type": "task_start", "failed": False},
        {"seq": 6, "task_id": "3", "node": "llm", "event_type": "task_result", "failed": False},
    ]
    res_missing = validate_graph_execution("none", events_missing)
    assert res_missing["missing_nodes"] == ["full_context_builder"]
    assert res_missing["execution_valid"] is False

    # Unexpected node ('web' ran on 'none' route)
    events_unexpected = [
        {"seq": 1, "task_id": "1", "node": "summarisation", "event_type": "task_start", "failed": False},
        {"seq": 2, "task_id": "1", "node": "summarisation", "event_type": "task_result", "failed": False},
        {"seq": 3, "task_id": "2", "node": "evaluator", "event_type": "task_start", "failed": False},
        {"seq": 4, "task_id": "2", "node": "evaluator", "event_type": "task_result", "failed": False},
        {"seq": 5, "task_id": "3", "node": "web", "event_type": "task_start", "failed": False},
        {"seq": 6, "task_id": "3", "node": "web", "event_type": "task_result", "failed": False},
        {"seq": 7, "task_id": "4", "node": "full_context_builder", "event_type": "task_start", "failed": False},
        {"seq": 8, "task_id": "4", "node": "full_context_builder", "event_type": "task_result", "failed": False},
        {"seq": 9, "task_id": "5", "node": "llm", "event_type": "task_start", "failed": False},
        {"seq": 10, "task_id": "5", "node": "llm", "event_type": "task_result", "failed": False},
    ]
    res_unexp = validate_graph_execution("none", events_unexpected)
    assert res_unexp["unexpected_nodes"] == ["web"]
    assert res_unexp["execution_valid"] is False

    # Invalid ordering ('llm' started before 'full_context_builder' completed)
    events_bad_order = [
        {"seq": 1, "task_id": "1", "node": "summarisation", "event_type": "task_start", "failed": False},
        {"seq": 2, "task_id": "1", "node": "summarisation", "event_type": "task_result", "failed": False},
        {"seq": 3, "task_id": "2", "node": "evaluator", "event_type": "task_start", "failed": False},
        {"seq": 4, "task_id": "2", "node": "evaluator", "event_type": "task_result", "failed": False},
        {"seq": 5, "task_id": "3", "node": "full_context_builder", "event_type": "task_start", "failed": False},
        {"seq": 6, "task_id": "4", "node": "llm", "event_type": "task_start", "failed": False},
        {"seq": 7, "task_id": "3", "node": "full_context_builder", "event_type": "task_result", "failed": False},
        {"seq": 8, "task_id": "4", "node": "llm", "event_type": "task_result", "failed": False},
    ]
    res_order = validate_graph_execution("none", events_bad_order)
    assert res_order["ordering_violations"]
    assert res_order["execution_valid"] is False

    # Node started but did not complete
    events_incomplete = [
        {"seq": 1, "task_id": "1", "node": "summarisation", "event_type": "task_start", "failed": False},
        {"seq": 2, "task_id": "1", "node": "summarisation", "event_type": "task_result", "failed": False},
        {"seq": 3, "task_id": "2", "node": "evaluator", "event_type": "task_start", "failed": False},
    ]
    res_inc = validate_graph_execution("none", events_incomplete, aborted=False)
    assert res_inc["failed_nodes"] == ["evaluator"]
    assert "evaluator" in res_inc["missing_nodes"]
    assert res_inc["execution_valid"] is False


def test_validate_both_parallel_branch_order_independence():
    # Case A: retreiver starts/completes before doc_aware_web_optimizer
    events_a = [
        {"seq": 1, "task_id": "1", "node": "summarisation", "event_type": "task_start", "failed": False},
        {"seq": 2, "task_id": "1", "node": "summarisation", "event_type": "task_result", "failed": False},
        {"seq": 3, "task_id": "2", "node": "evaluator", "event_type": "task_start", "failed": False},
        {"seq": 4, "task_id": "2", "node": "evaluator", "event_type": "task_result", "failed": False},
        {"seq": 5, "task_id": "3", "node": "doc_summary_retrieval", "event_type": "task_start", "failed": False},
        {"seq": 6, "task_id": "3", "node": "doc_summary_retrieval", "event_type": "task_result", "failed": False},
        {"seq": 7, "task_id": "4", "node": "retreiver", "event_type": "task_start", "failed": False},
        {"seq": 8, "task_id": "5", "node": "doc_aware_web_optimizer", "event_type": "task_start", "failed": False},
        {"seq": 9, "task_id": "4", "node": "retreiver", "event_type": "task_result", "failed": False},
        {"seq": 10, "task_id": "5", "node": "doc_aware_web_optimizer", "event_type": "task_result", "failed": False},
        {"seq": 11, "task_id": "6", "node": "web", "event_type": "task_start", "failed": False},
        {"seq": 12, "task_id": "6", "node": "web", "event_type": "task_result", "failed": False},
        {"seq": 13, "task_id": "7", "node": "full_context_builder", "event_type": "task_start", "failed": False},
        {"seq": 14, "task_id": "7", "node": "full_context_builder", "event_type": "task_result", "failed": False},
        {"seq": 15, "task_id": "8", "node": "llm", "event_type": "task_start", "failed": False},
        {"seq": 16, "task_id": "8", "node": "llm", "event_type": "task_result", "failed": False},
    ]
    assert validate_graph_execution("both", events_a)["execution_valid"] is True

    # Case B: doc_aware_web_optimizer + web finish BEFORE retreiver finishes, full_context_builder still waits
    events_b = [
        {"seq": 1, "task_id": "1", "node": "summarisation", "event_type": "task_start", "failed": False},
        {"seq": 2, "task_id": "1", "node": "summarisation", "event_type": "task_result", "failed": False},
        {"seq": 3, "task_id": "2", "node": "evaluator", "event_type": "task_start", "failed": False},
        {"seq": 4, "task_id": "2", "node": "evaluator", "event_type": "task_result", "failed": False},
        {"seq": 5, "task_id": "3", "node": "doc_summary_retrieval", "event_type": "task_start", "failed": False},
        {"seq": 6, "task_id": "3", "node": "doc_summary_retrieval", "event_type": "task_result", "failed": False},
        {"seq": 7, "task_id": "5", "node": "doc_aware_web_optimizer", "event_type": "task_start", "failed": False},
        {"seq": 8, "task_id": "4", "node": "retreiver", "event_type": "task_start", "failed": False},
        {"seq": 9, "task_id": "5", "node": "doc_aware_web_optimizer", "event_type": "task_result", "failed": False},
        {"seq": 10, "task_id": "6", "node": "web", "event_type": "task_start", "failed": False},
        {"seq": 11, "task_id": "6", "node": "web", "event_type": "task_result", "failed": False},
        {"seq": 12, "task_id": "4", "node": "retreiver", "event_type": "task_result", "failed": False},
        {"seq": 13, "task_id": "7", "node": "full_context_builder", "event_type": "task_start", "failed": False},
        {"seq": 14, "task_id": "7", "node": "full_context_builder", "event_type": "task_result", "failed": False},
        {"seq": 15, "task_id": "8", "node": "llm", "event_type": "task_start", "failed": False},
        {"seq": 16, "task_id": "8", "node": "llm", "event_type": "task_result", "failed": False},
    ]
    assert validate_graph_execution("both", events_b)["execution_valid"] is True


# ============================================================================
# 2. Live LangGraph Path Execution Tests (get_graph + InMemorySaver)
# ============================================================================


@pytest.mark.asyncio
async def test_graph_execution_none_route():
    graph = get_graph(InMemorySaver())
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Hello!")),
    ):
        res = await run_evaluation("Hi", "c1", "thread-none", False, graph)

    ge = res.graph_execution
    assert ge["execution_valid"] is True
    assert ge["route"] == "none"
    assert ge["executed_nodes"] == ["summarisation", "evaluator", "full_context_builder", "llm"]
    assert ge["completed_nodes"] == ["summarisation", "evaluator", "full_context_builder", "llm"]
    assert ge["missing_nodes"] == []
    assert ge["unexpected_nodes"] == []
    assert ge["ordering_violations"] == []


@pytest.mark.asyncio
async def test_graph_execution_rag_route():
    graph = get_graph(InMemorySaver())
    summaries = [
        DocumentSummarySchema(
            document_id="00000000-0000-0000-0000-000000000001",
            conversation_id="c1",
            user_id="00000000-0000-0000-0000-000000000002",
            filename="report.pdf",
            summary="Q1 report",
            topics=["finance"],
        )
    ]
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.RAG, rag_query="Q1 revenue")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=summaries)),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(return_value=("Revenue is 10M", True, ["report.pdf"]))),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Revenue is 10M.")),
    ):
        res = await run_evaluation("What was Q1 revenue?", "c1", "thread-rag", True, graph)

    ge = res.graph_execution
    assert ge["execution_valid"] is True
    assert ge["route"] == "rag"
    assert ge["completed_nodes"] == [
        "summarisation",
        "evaluator",
        "doc_summary_retrieval",
        "retreiver",
        "full_context_builder",
        "llm",
    ]
    assert res.retrieved_context == "Revenue is 10M"


@pytest.mark.asyncio
async def test_graph_execution_web_route():
    graph = get_graph(InMemorySaver())
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.WEB, web_query="latest python release")),
        patch("app.ai.graph.nodes.web_retrieval.search_tavily", AsyncMock(return_value={"results": [{"title": "Py", "url": "https://python.org", "content": "3.13"}]})),
        patch("app.ai.graph.nodes.web_retrieval.create_search_response", return_value="Python 3.13 released"),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Python 3.13.")),
    ):
        res = await run_evaluation("Latest python?", "c1", "thread-web", False, graph)

    ge = res.graph_execution
    assert ge["execution_valid"] is True
    assert ge["route"] == "web"
    assert ge["completed_nodes"] == [
        "summarisation",
        "evaluator",
        "web",
        "full_context_builder",
        "llm",
    ]
    assert res.web_context == "Python 3.13 released"


@pytest.mark.asyncio
async def test_graph_execution_both_route_and_parallel_convergence():
    graph = get_graph(InMemorySaver())
    summaries = [
        DocumentSummarySchema(
            document_id="00000000-0000-0000-0000-000000000001",
            conversation_id="c1",
            user_id="00000000-0000-0000-0000-000000000002",
            filename="doc.pdf",
            summary="Company financials",
            topics=["revenue"],
        )
    ]

    async def slow_retreive_context(*args, **kwargs):
        await asyncio.sleep(0.05)
        return ("Internal revenue 5M", True, ["doc.pdf"])

    async def fast_search_tavily(query):
        return {"results": [{"title": "Market", "url": "https://example.com", "content": "Industry 50M"}]}

    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.BOTH, rag_query="internal rev", web_query="market rev")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=summaries)),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", side_effect=slow_retreive_context),
        patch("app.ai.graph.nodes.web_retrieval.structured_llm", _mock_optimizer_returning("company market revenue comparison")),
        patch("app.ai.graph.nodes.web_retrieval.search_tavily", side_effect=fast_search_tavily),
        patch("app.ai.graph.nodes.web_retrieval.create_search_response", return_value="Industry 50M"),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("5M vs 50M.")),
    ):
        res = await run_evaluation("Compare our revenue with industry", "c1", "thread-both", True, graph)

    ge = res.graph_execution
    assert ge["execution_valid"] is True
    assert ge["route"] == "both"
    assert set(ge["completed_nodes"]) == {
        "summarisation",
        "evaluator",
        "doc_summary_retrieval",
        "retreiver",
        "doc_aware_web_optimizer",
        "web",
        "full_context_builder",
        "llm",
    }
    # Verify defer=True converged: full_context_builder ran after BOTH retreiver and web finished
    assert ge["completed_nodes"].index("retreiver") < ge["completed_nodes"].index("full_context_builder")
    assert ge["completed_nodes"].index("web") < ge["completed_nodes"].index("full_context_builder")
    assert ge["completed_nodes"].index("full_context_builder") < ge["completed_nodes"].index("llm")


@pytest.mark.asyncio
async def test_rag_and_both_with_empty_document_summaries():
    graph = get_graph(InMemorySaver())

    # 1. RAG with empty summaries still executes retreiver
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.RAG, rag_query="q")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=[])),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(return_value=("", False, []))),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("No docs found.")),
    ):
        res_rag = await run_evaluation("Any docs?", "c1", "thread-rag-empty", True, graph)

    assert res_rag.graph_execution["execution_valid"] is True
    assert "retreiver" in res_rag.graph_execution["completed_nodes"]
    assert res_rag.document_retrieval_executed is True

    # 2. BOTH with empty summaries still executes both downstream branches
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.BOTH, rag_query="q", web_query="web q")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=[])),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(return_value=("", False, []))),
        patch("app.ai.graph.nodes.web_retrieval.search_tavily", AsyncMock(return_value={"results": []})),
        patch("app.ai.graph.nodes.web_retrieval.create_search_response", return_value=""),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Fallback answer.")),
    ):
        res_both = await run_evaluation("Search both", "c1", "thread-both-empty", True, graph)

    assert res_both.graph_execution["execution_valid"] is True
    assert {"retreiver", "doc_aware_web_optimizer", "web"}.issubset(
        set(res_both.graph_execution["completed_nodes"])
    )


# ============================================================================
# 3. Existing Graceful Failure Fallback Behavior Tests
# ============================================================================


@pytest.mark.asyncio
async def test_graceful_fallbacks_optimizer_web_and_doc_summary_failures():
    graph = get_graph(InMemorySaver())
    summaries = [
        DocumentSummarySchema(
            document_id="00000000-0000-0000-0000-000000000001",
            conversation_id="c1",
            user_id="00000000-0000-0000-0000-000000000002",
            filename="doc.pdf",
            summary="Summary",
            topics=["t"],
        )
    ]

    # 1. Optimizer failure -> falls back to original optimized_web_query and web runs
    failing_structured = AsyncMock()
    failing_structured.ainvoke = AsyncMock(side_effect=RuntimeError("optimizer failed"))
    failing_opt_llm = SimpleNamespace(with_structured_output=lambda s: failing_structured)
    captured_queries: list[str] = []

    async def capture_tavily(query: str):
        captured_queries.append(query)
        return {"results": []}

    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.BOTH, rag_query="r", web_query="original web query")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=summaries)),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(return_value=("ctx", True, ["doc.pdf"]))),
        patch("app.ai.graph.nodes.web_retrieval.structured_llm", failing_opt_llm),
        patch("app.ai.graph.nodes.web_retrieval.search_tavily", side_effect=capture_tavily),
        patch("app.ai.graph.nodes.web_retrieval.create_search_response", return_value=""),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Answered with fallback.")),
    ):
        res_opt = await run_evaluation("Q", "c1", "thread-opt-fail", True, graph)

    assert captured_queries == ["original web query"]
    assert res_opt.graph_execution["execution_valid"] is True

    # 2. Web retrieval failure -> returns empty results and graph proceeds
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.WEB, web_query="news")),
        patch("app.ai.graph.nodes.web_retrieval.search_tavily", AsyncMock(side_effect=RuntimeError("tavily down"))),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Answered without web.")),
    ):
        res_web_fail = await run_evaluation("News?", "c1", "thread-web-fail", False, graph)

    assert res_web_fail.web_context == ""
    assert res_web_fail.graph_execution["execution_valid"] is True

    # 3. Document summary retrieval failure -> returns empty summaries and retreiver continues
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.RAG, rag_query="docs")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(side_effect=RuntimeError("qdrant summary down"))),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(return_value=("fallback chunk", True, ["doc.pdf"]))),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Answered via chunk fallback.")),
    ):
        res_sum_fail = await run_evaluation("Docs?", "c1", "thread-sum-fail", True, graph)

    assert res_sum_fail.graph_execution["execution_valid"] is True
    assert "retreiver" in res_sum_fail.graph_execution["completed_nodes"]


# ============================================================================
# 4. Aborted Execution Propagation, Partial Trace, and Checkpoint Isolation
# ============================================================================


@pytest.mark.asyncio
async def test_aborted_execution_preserves_exception_and_partial_trace():
    graph = get_graph(InMemorySaver())

    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.RAG, rag_query="q")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=[])),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(side_effect=RuntimeError("chunk store down"))),
    ):
        with pytest.raises(RuntimeError, match="chunk store down") as exc_info:
            await run_evaluation("Docs?", "c1", "thread-abort-rag", True, graph)

    ge = exc_info.value.graph_execution
    assert ge["aborted"] is True
    assert ge["status"] == "aborted"
    assert ge["execution_valid"] is False
    assert ge["route"] == "rag"
    assert ge["executed_nodes"] == ["summarisation", "evaluator", "doc_summary_retrieval", "retreiver"]
    assert ge["completed_nodes"] == ["summarisation", "evaluator", "doc_summary_retrieval"]
    assert ge["failed_nodes"] == ["retreiver"]
    assert ge["not_started_nodes"] == ["full_context_builder", "llm"]
    assert ge["missing_nodes"] == []
    assert ge["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_checkpoint_thread_isolation_between_cases():
    saver = InMemorySaver()
    graph = get_graph(saver)

    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Answer 1")),
    ):
        res1 = await run_evaluation("First question", "c1", "eval:run:0", False, graph)

    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Answer 2")),
    ):
        res2 = await run_evaluation("Second question", "c1", "eval:run:1", False, graph)

    cp0 = await saver.aget_tuple({"configurable": {"thread_id": "eval:run:0"}})
    cp1 = await saver.aget_tuple({"configurable": {"thread_id": "eval:run:1"}})

    assert res1.answer == "Answer 1"
    assert res2.answer == "Answer 2"
    assert len(cp0.checkpoint["channel_values"]["messages"]) == 2
    assert len(cp1.checkpoint["channel_values"]["messages"]) == 2
    assert cp1.checkpoint["channel_values"]["messages"][0].content == "Second question"


@pytest.mark.asyncio
async def test_evaluation_runner_and_result_aggregator_handle_aborted_and_misrouted_cases():
    saver = InMemorySaver()

    @asynccontextmanager
    async def fake_checkpointer(conn_str):
        yield saver

    async def fake_checkpointer_setup():
        return None

    saver.setup = fake_checkpointer_setup

    call_count = 0

    def route_side_effect(messages):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Misclassified: expected 'rag', predicted 'web', but graph executes WEB validly
            return EvaluatorResponseSchema(router=RouterType.WEB, web_query="q1")
        # Second case: predicts 'rag' and aborts inside retreiver
        return EvaluatorResponseSchema(router=RouterType.RAG, rag_query="q2")

    mock_router = AsyncMock()
    mock_router.ainvoke = AsyncMock(side_effect=route_side_effect)

    with (
        patch("evals.runner.eval_runner.AsyncPostgresSaver.from_conn_string", fake_checkpointer),
        patch("app.ai.graph.nodes.routing.router_llm", mock_router),
        patch("app.ai.graph.nodes.web_retrieval.search_tavily", AsyncMock(return_value={"results": []})),
        patch("app.ai.graph.nodes.web_retrieval.create_search_response", return_value=""),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Web answer")),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=[])),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(side_effect=RuntimeError("rag exploded"))),
        patch(
            "evals.runner.eval_runner.answer_evaluation",
            AsyncMock(
                return_value=AnswerEvalSchema(
                    correctness=4, relevance=5, groundedness=None, overall=4, reason="Good"
                )
            ),
        ),
        patch(
            "evals.runner.eval_runner.retrieval_evaluation",
            AsyncMock(return_value=RetrievalEvalSchema(relevance=5, completeness=5)),
        ),
    ):
        results = await evaluation_runner(
            validated_inputs=[{"question": "Q1"}, {"question": "Q2"}],
            conversation_id="c1",
            has_uploaded_documents=True,
            validated_outputs=[
                {"expected_route": "rag", "reference_answer": "A1", "reference_evidence": None},
                {"expected_route": "rag", "reference_answer": "A2", "reference_evidence": None},
            ],
        )

    assert len(results) == 2
    assert results[0]["evaluation_status"] == "completed"
    assert results[0]["router_evaluation"] == 0
    assert results[0]["document_retrieval_executed"] is False
    assert results[0]["graph_execution"]["status"] == "completed"
    assert results[0]["graph_execution"]["execution_valid"] is True
    assert results[0]["graph_execution"]["route"] == "web"

    assert results[1]["evaluation_status"] == "failed"
    assert results[1]["predicted_route"] == "rag"
    assert results[1]["router_evaluation"] == 1
    assert results[1]["document_retrieval_executed"] is True
    assert results[1]["answer_evaluation"] is None
    assert results[1]["retrieval_evaluation"] is None
    assert results[1]["graph_execution"]["status"] == "aborted"
    assert results[1]["graph_execution"]["aborted"] is True
    assert results[1]["graph_execution"]["failed_nodes"] == ["retreiver"]
    assert results[1]["graph_execution"]["not_started_nodes"] == ["full_context_builder", "llm"]

    agg = result_aggregator(results)
    ge_metrics = agg["graph_execution"]

    assert agg["total_tests"] == 2
    assert agg["metrics"]["router_accuracy"] == 50.0
    assert agg["metrics"]["average_correctness"] == 4.0
    assert agg["retrieval_tracking"]["executed"] == 1
    assert agg["retrieval_tracking"]["not_executed"] == 1
    assert agg["retrieval_tracking"]["evaluation_missing_after_execution"] == 0

    assert ge_metrics["total_evaluated"] == 2
    assert ge_metrics["completed_executions"] == 1
    assert ge_metrics["aborted_executions"] == 1
    assert ge_metrics["valid_executions"] == 1
    assert ge_metrics["invalid_executions"] == 0
    assert ge_metrics["validity_rate"] == 50.0
    assert ge_metrics["total_missing_node_violations"] == 0
    assert ge_metrics["failed_node_frequency"] == {"retreiver": 1}
    assert ge_metrics["not_started_node_frequency"] == {"full_context_builder": 1, "llm": 1}
    assert ge_metrics["by_route"]["web"]["validity_rate"] == 100.0
    assert ge_metrics["by_route"]["rag"]["aborted_executions"] == 1
    assert ge_metrics["by_route"]["rag"]["validity_rate"] == 0.0
    assert len(agg["failures"]["aborted"]) == 1
    assert len(agg["failures"]["evaluation"]) == 1
    assert len(agg["failures"]["graph_execution"]) == 0


# ============================================================================
# 5. Targeted Correction Pass Tests (Tests 1-8)
# ============================================================================


@pytest.mark.asyncio
async def test_1_successful_graph_failed_answer_extraction():
    saver = InMemorySaver()
    graph = get_graph(saver)

    # 1a. Direct run_evaluation with whitespace-only answer preserves completed graph trace
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("   ")),
    ):
        with pytest.raises(ValueError, match="no textual answer") as exc_info:
            await run_evaluation("Hi", "c1", "thread-empty-answer", False, graph)

    ge = exc_info.value.graph_execution
    assert ge["status"] == "completed"
    assert ge["aborted"] is False
    assert ge["execution_valid"] is True
    assert ge["completed_nodes"] == ["summarisation", "evaluator", "full_context_builder", "llm"]

    # 1b. Direct run_evaluation when graph finishes with empty messages still retains trace
    class _EmptyMessagesGraph:
        async def astream(self, inputs, config=None, stream_mode=None, version=None):
            yield ("tasks", {"id": "1", "name": "summarisation", "input": {}, "triggers": ()})
            yield ("tasks", {"id": "1", "name": "summarisation", "result": {}, "error": None, "interrupts": []})
            yield ("tasks", {"id": "2", "name": "evaluator", "input": {}, "triggers": ()})
            yield ("tasks", {"id": "2", "name": "evaluator", "result": {"router": RouterType.NONE}, "error": None, "interrupts": []})
            yield ("tasks", {"id": "3", "name": "full_context_builder", "input": {}, "triggers": ()})
            yield ("tasks", {"id": "3", "name": "full_context_builder", "result": {}, "error": None, "interrupts": []})
            yield ("tasks", {"id": "4", "name": "llm", "input": {}, "triggers": ()})
            yield ("tasks", {"id": "4", "name": "llm", "result": {}, "error": None, "interrupts": []})
            yield ("values", {"router": RouterType.NONE, "messages": []})

    with pytest.raises(ValueError, match="no messages") as empty_msg_exc:
        await run_evaluation("Hi", "c1", "thread-no-messages", False, _EmptyMessagesGraph())

    assert empty_msg_exc.value.graph_execution["status"] == "completed"
    assert empty_msg_exc.value.graph_execution["execution_valid"] is True

    # 1c. evaluation_runner records graph completed + evaluation failed, and aggregator separates them
    @asynccontextmanager
    async def fake_checkpointer(conn_str):
        yield saver

    saver.setup = AsyncMock(return_value=None)

    with (
        patch("evals.runner.eval_runner.AsyncPostgresSaver.from_conn_string", fake_checkpointer),
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("")),
        patch("evals.runner.eval_runner.answer_evaluation", AsyncMock()) as mock_ans_eval,
    ):
        results = await evaluation_runner(
            validated_inputs=[{"question": "Hi"}],
            conversation_id="c1",
            has_uploaded_documents=False,
            validated_outputs=[
                {"expected_route": "none", "reference_answer": "Hello!", "reference_evidence": None}
            ],
        )

    assert len(results) == 1
    case = results[0]
    assert case["graph_execution"]["status"] == "completed"
    assert case["graph_execution"]["execution_valid"] is True
    assert case["evaluation_status"] == "failed"
    assert case["router_evaluation"] == 1
    assert case["answer_evaluation"] is None
    assert mock_ans_eval.await_count == 0

    agg = result_aggregator(results)
    assert agg["graph_execution"]["completed_executions"] == 1
    assert agg["graph_execution"]["aborted_executions"] == 0
    assert agg["graph_execution"]["valid_executions"] == 1
    assert len(agg["failures"]["aborted"]) == 0
    assert len(agg["failures"]["graph_execution"]) == 0
    assert len(agg["failures"]["evaluation"]) == 1


@pytest.mark.asyncio
async def test_3_4_5_6_retrieval_attempt_and_router_independence_under_failures():
    saver = InMemorySaver()

    @asynccontextmanager
    async def fake_checkpointer(conn_str):
        yield saver

    saver.setup = AsyncMock(return_value=None)

    # Scenario A (Tests 3 & 5): Router succeeds ('rag'), downstream retreiver starts and fails
    # Scenario B (Test 4): 'none' route -> retreiver never starts
    # Scenario C (Test 6): Evaluator itself fails -> no predicted route, router eval skipped, retreiver never starts
    call_idx = 0

    def router_side_effect(messages):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return EvaluatorResponseSchema(router=RouterType.RAG, rag_query="q")
        if call_idx == 2:
            return EvaluatorResponseSchema(router=RouterType.NONE)
        raise RuntimeError("router crashed")

    mock_router = AsyncMock()
    mock_router.ainvoke = AsyncMock(side_effect=router_side_effect)

    with (
        patch("evals.runner.eval_runner.AsyncPostgresSaver.from_conn_string", fake_checkpointer),
        patch("app.ai.graph.nodes.routing.router_llm", mock_router),
        patch("app.ai.graph.nodes.document_retrieval.retrieve_document_summaries", AsyncMock(return_value=[])),
        patch("app.ai.graph.nodes.document_retrieval.retreive_context", AsyncMock(side_effect=RuntimeError("qdrant down"))),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Plain answer")),
        patch("evals.runner.eval_runner.router_evaluation", wraps=lambda exp, pred: int(exp == pred)) as spy_router_eval,
        patch(
            "evals.runner.eval_runner.answer_evaluation",
            AsyncMock(
                return_value=AnswerEvalSchema(
                    correctness=5, relevance=5, groundedness=None, overall=5, reason="OK"
                )
            ),
        ) as mock_ans_eval,
        patch("evals.runner.eval_runner.retrieval_evaluation", AsyncMock()) as mock_ret_eval,
    ):
        results = await evaluation_runner(
            validated_inputs=[
                {"question": "Q1 (rag abort)"},
                {"question": "Q2 (none ok)"},
                {"question": "Q3 (evaluator fail)"},
            ],
            conversation_id="c1",
            has_uploaded_documents=True,
            validated_outputs=[
                {"expected_route": "rag", "reference_answer": "A1", "reference_evidence": None},
                {"expected_route": "none", "reference_answer": "A2", "reference_evidence": None},
                {"expected_route": "web", "reference_answer": "A3", "reference_evidence": None},
            ],
        )

    assert len(results) == 3

    # Tests 3 & 5 checks on Case 0
    c0 = results[0]
    assert c0["graph_execution"]["status"] == "aborted"
    assert c0["evaluation_status"] == "failed"
    assert "retreiver" in c0["graph_execution"]["executed_nodes"]
    assert "retreiver" not in c0["graph_execution"]["completed_nodes"]
    assert c0["graph_execution"]["failed_nodes"] == ["retreiver"]
    assert c0["document_retrieval_executed"] is True
    assert c0["predicted_route"] == "rag"
    assert c0["router_evaluation"] == 1
    assert c0["answer_evaluation"] is None
    assert c0["retrieval_evaluation"] is None

    # Test 4 check on Case 1
    c1 = results[1]
    assert c1["graph_execution"]["status"] == "completed"
    assert c1["evaluation_status"] == "completed"
    assert "retreiver" not in c1["graph_execution"]["executed_nodes"]
    assert c1["document_retrieval_executed"] is False

    # Test 6 check on Case 2 (evaluator failed)
    c2 = results[2]
    assert c2["graph_execution"]["status"] == "aborted"
    assert c2["evaluation_status"] == "failed"
    assert c2["predicted_route"] is None
    assert c2["router_evaluation"] is None
    assert c2["document_retrieval_executed"] is False
    assert c2["graph_execution"]["completed_nodes"] == ["summarisation"]
    assert c2["graph_execution"]["failed_nodes"] == ["evaluator"]
    assert spy_router_eval.call_count == 2  # Called for Q1 and Q2, skipped for Q3
    assert mock_ans_eval.await_count == 1  # Called only for Q2
    assert mock_ret_eval.await_count == 0


@pytest.mark.asyncio
async def test_7_explicit_stream_version_v1_format_verification():
    # 7a. Verify run_evaluation explicitly passes stream_mode=['tasks', 'values'] and version='v1'
    captured_kwargs: dict = {}
    graph = get_graph(InMemorySaver())
    orig_astream = graph.astream

    async def recording_astream(*args, **kwargs):
        captured_kwargs.update(kwargs)
        async for item in orig_astream(*args, **kwargs):
            yield item

    with (
        patch.object(graph, "astream", side_effect=recording_astream),
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("Streamed v1 answer")),
    ):
        res = await run_evaluation("Test v1", "c1", "thread-v1-check", False, graph)

    assert captured_kwargs["stream_mode"] == ["tasks", "values"]
    assert captured_kwargs["version"] == "v1"
    assert res.graph_execution["execution_valid"] is True

    # 7b. Verify actual v1 task-start, task-result, and values payloads from real LangGraph runtime
    observed_modes: list[str] = []
    parsed_events: list[dict] = []
    seq = 0
    with (
        patch("app.ai.graph.nodes.routing.router_llm", _mock_router_returning(RouterType.NONE)),
        patch("app.ai.graph.nodes.context.llm", _mock_llm_returning("OK")),
    ):
        async for mode, chunk in graph.astream(
            {
                "messages": [HumanMessage(content="Test v1")],
                "conversation_id": "c1",
                "has_uploaded_documents": False,
                "document_retrieval_executed": False,
            },
            config={"configurable": {"thread_id": "thread-v1-raw"}},
            stream_mode=["tasks", "values"],
            version="v1",
        ):
            observed_modes.append(mode)
            if mode == "tasks":
                seq += 1
                parsed = parse_task_event(chunk, seq=seq)
                assert parsed is not None
                parsed_events.append(parsed)
            elif mode == "values":
                assert isinstance(chunk, dict)

    assert "tasks" in observed_modes
    assert "values" in observed_modes
    assert any(e["event_type"] == "task_start" for e in parsed_events)
    assert any(e["event_type"] == "task_result" for e in parsed_events)


def test_8_aggregation_consistency_and_legacy_compatibility():
    # Combine:
    # 1) Legacy record without graph_execution or evaluation_status (with dict scores)
    # 2) Completed valid graph where evaluation_status == 'failed' (e.g., answer scoring failed)
    # 3) Completed invalid graph path (missing 'web')
    # 4) Aborted downstream rag execution where router succeeded and retreiver failed after starting
    results = [
        {
            "expected_route": "none",
            "predicted_route": "none",
            "document_retrieval_executed": False,
            "router_evaluation": 1,
            "answer_evaluation": {
                "correctness": 5,
                "relevance": 5,
                "groundedness": None,
                "overall": 5,
                "reason": "Legacy pass",
            },
            "retrieval_evaluation": None,
        },
        {
            "expected_route": "none",
            "predicted_route": "none",
            "document_retrieval_executed": False,
            "router_evaluation": 1,
            "answer_evaluation": None,
            "retrieval_evaluation": None,
            "evaluation_status": "failed",
            "graph_execution": {
                "status": "completed",
                "aborted": False,
                "route": "none",
                "executed_nodes": ["summarisation", "evaluator", "full_context_builder", "llm"],
                "completed_nodes": ["summarisation", "evaluator", "full_context_builder", "llm"],
                "failed_nodes": [],
                "not_started_nodes": [],
                "missing_nodes": [],
                "unexpected_nodes": [],
                "ordering_violations": [],
                "execution_valid": True,
                "error_type": None,
            },
        },
        {
            "expected_route": "web",
            "predicted_route": "web",
            "document_retrieval_executed": False,
            "router_evaluation": 1,
            "answer_evaluation": AnswerEvalSchema(
                correctness=4, relevance=4, groundedness=4, overall=4, reason="OK"
            ),
            "retrieval_evaluation": None,
            "evaluation_status": "completed",
            "graph_execution": {
                "status": "completed",
                "aborted": False,
                "route": "web",
                "executed_nodes": ["summarisation", "evaluator", "full_context_builder", "llm"],
                "completed_nodes": ["summarisation", "evaluator", "full_context_builder", "llm"],
                "failed_nodes": [],
                "not_started_nodes": [],
                "missing_nodes": ["web"],
                "unexpected_nodes": [],
                "ordering_violations": [],
                "execution_valid": False,
                "error_type": None,
            },
        },
        {
            "expected_route": "rag",
            "predicted_route": "rag",
            "document_retrieval_executed": True,
            "router_evaluation": 1,
            "answer_evaluation": None,
            "retrieval_evaluation": None,
            "evaluation_status": "failed",
            "graph_execution": {
                "status": "aborted",
                "aborted": True,
                "route": "rag",
                "executed_nodes": ["summarisation", "evaluator", "doc_summary_retrieval", "retreiver"],
                "completed_nodes": ["summarisation", "evaluator", "doc_summary_retrieval"],
                "failed_nodes": ["retreiver"],
                "not_started_nodes": ["full_context_builder", "llm"],
                "missing_nodes": [],
                "unexpected_nodes": [],
                "ordering_violations": [],
                "execution_valid": False,
                "error_type": "RuntimeError",
            },
        },
    ]

    agg = result_aggregator(results)
    ge = agg["graph_execution"]

    # Graph counts vs evaluation failures vs aborted vs invalid path
    assert agg["total_tests"] == 4
    assert ge["total_evaluated"] == 3  # Legacy case excluded from graph metrics cleanly
    assert ge["completed_executions"] == 2  # Includes eval-failed completed run + invalid-path completed run
    assert ge["valid_executions"] == 1
    assert ge["invalid_executions"] == 1  # Invalid path distinct from aborted
    assert ge["aborted_executions"] == 1

    # Failures lists stay distinct
    assert len(agg["failures"]["graph_execution"]) == 1  # Invalid path only
    assert len(agg["failures"]["aborted"]) == 1  # Aborted graph only
    assert len(agg["failures"]["evaluation"]) == 2  # Eval-failed completed + aborted run

    # Router metrics include all 4 cases (including downstream aborted rag case)
    assert agg["metrics"]["router_accuracy"] == 100.0
    assert agg["by_route"]["rag"]["router_accuracy"] == 100.0

    # Retrieval tracking includes failed retrieval attempt without spurious missing-eval error
    assert agg["retrieval_tracking"]["executed"] == 1
    assert agg["retrieval_tracking"]["not_executed"] == 3
    assert agg["retrieval_tracking"]["evaluation_missing_after_execution"] == 0

    # Legacy-only aggregation continues cleanly
    legacy_agg = result_aggregator([results[0]])
    assert legacy_agg["total_tests"] == 1
    assert legacy_agg["graph_execution"]["total_evaluated"] == 0
    assert legacy_agg["metrics"]["average_correctness"] == 5.0
