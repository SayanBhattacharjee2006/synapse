import warnings

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from app.ai.llm import (
    final_reducer_llm,
    intermediate_reducer_llm,
    mapper_llm,
    router_llm,
    structured_llm,
)
from app.ai.rag.summarization.schemas import IntermediateSummary
from app.ai.schema import (
    DocumentAwareWebQuerySchema,
    EvaluatorResponseSchema,
    RouterType,
)
from app.contracts.document_profile import DocumentProfile
from evals.evaluators.answer_evaluator.answer_evaluation import answer_evaluation
from evals.evaluators.answer_evaluator.schema import AnswerEvalSchema
from evals.evaluators.retreival_evaluator.retreival_evaluation import (
    retrieval_evaluation,
)
from evals.evaluators.retreival_evaluator.schema import RetrievalEvalSchema


def _assert_no_pydantic_warnings(caught_warnings: list[warnings.WarningMessage]) -> None:
    pydantic_warnings = [
        w
        for w in caught_warnings
        if "pydantic" in str(w.message).lower()
        or "PydanticSerialization" in str(w.message)
    ]
    assert not pydantic_warnings, (
        "Unexpected Pydantic serialization warnings: "
        + "; ".join(str(w.message) for w in pydantic_warnings)
    )


@pytest.mark.asyncio
async def test_router_structured_output_no_warnings():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        res = await router_llm.ainvoke(
            [
                SystemMessage(
                    content="Classify query route: none for greetings, rag for documents, web for internet, both for both."
                ),
                HumanMessage(content="Hello, how are you?"),
            ]
        )

    assert isinstance(res, EvaluatorResponseSchema)
    assert isinstance(res.router, RouterType)
    assert res.router == RouterType.NONE
    _assert_no_pydantic_warnings(w)


@pytest.mark.asyncio
async def test_intermediate_summary_structured_output_no_warnings():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        res = await mapper_llm.ainvoke(
            [
                HumanMessage(
                    content="Summarize concisely: Synapse is a FastAPI and LangGraph AI assistant."
                )
            ]
        )

    assert isinstance(res, IntermediateSummary)
    assert isinstance(res.summary, str)
    assert res.summary.strip()
    assert intermediate_reducer_llm is mapper_llm
    _assert_no_pydantic_warnings(w)


@pytest.mark.asyncio
async def test_document_profile_structured_output_no_warnings():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        res = await final_reducer_llm.ainvoke(
            [
                HumanMessage(
                    content="Produce a summary and list of topics for: PostgreSQL stores conversations and Qdrant stores document embeddings."
                )
            ]
        )

    assert isinstance(res, DocumentProfile)
    assert isinstance(res.summary, str) and res.summary.strip()
    assert isinstance(res.topics, list) and len(res.topics) > 0
    assert all(isinstance(t, str) and t.strip() for t in res.topics)
    _assert_no_pydantic_warnings(w)


@pytest.mark.asyncio
async def test_answer_evaluation_structured_output_no_warnings():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        res = await answer_evaluation(
            question="What is 2 + 2?",
            expected_answer="4",
            generated_answer="2 + 2 equals 4.",
            router=RouterType.NONE,
            retrieved_context="",
            web_context="",
        )

    assert isinstance(res, AnswerEvalSchema)
    assert 0 <= res.correctness <= 5
    assert 0 <= res.relevance <= 5
    assert 0 <= res.overall <= 5
    assert isinstance(res.reason, str) and res.reason.strip()
    _assert_no_pydantic_warnings(w)


@pytest.mark.asyncio
async def test_retrieval_evaluation_structured_output_no_warnings():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        res = await retrieval_evaluation(
            question="Which database stores embeddings?",
            reference_answer="Qdrant stores document embeddings.",
            retrieved_context="Synapse uses Qdrant as its vector store for document embeddings.",
            reference_evidence={"expected_fact": "Qdrant stores document embeddings"},
        )

    assert isinstance(res, RetrievalEvalSchema)
    assert 0 <= res.relevance <= 5
    assert 0 <= res.completeness <= 5
    _assert_no_pydantic_warnings(w)


@pytest.mark.asyncio
async def test_web_query_optimizer_structured_output_no_warnings():
    optimizer = structured_llm.with_structured_output(DocumentAwareWebQuerySchema)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        res = await optimizer.ainvoke(
            [HumanMessage(content="Optimize web search query for Python 3.13 release notes")]
        )

    assert isinstance(res, DocumentAwareWebQuerySchema)
    assert isinstance(res.web_query, str) and res.web_query.strip()
    _assert_no_pydantic_warnings(w)
