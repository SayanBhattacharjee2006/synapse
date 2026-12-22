from typing import Any

from langchain_core.messages import HumanMessage

from app.features.chat.chat_eval.schema import EvaluationResult
from evals.evaluators.graph_evaluator.graph_evaluator import (
    parse_task_event,
    validate_graph_execution,
)


async def run_evaluation(
    question: str,
    conversation_id: str,
    checkpoint_thread_id: str,
    has_uploaded_documents: bool,
    graph,
) -> EvaluationResult:

    config = {
        "configurable": {
            "thread_id": checkpoint_thread_id,
        }
    }

    inputs = {
        "messages": [HumanMessage(content=question)],
        "conversation_id": str(conversation_id),
        "has_uploaded_documents": has_uploaded_documents,
        "document_retrieval_executed": False,
    }

    task_events: list[dict[str, Any]] = []
    latest_state: dict[str, Any] = {}
    seq = 0

    try:
        async for mode, chunk in graph.astream(
            inputs,
            config=config,
            stream_mode=["tasks", "values"],
            version="v1",
        ):
            if mode == "tasks":
                seq += 1
                parsed = parse_task_event(chunk, seq=seq)
                if parsed is not None:
                    task_events.append(parsed)
            elif mode == "values" and isinstance(chunk, dict):
                latest_state = chunk
    except Exception as exc:
        partial_execution = validate_graph_execution(
            route=latest_state.get("router"),
            task_events=task_events,
            aborted=True,
            error_type=type(exc).__name__,
        )
        try:
            setattr(exc, "graph_execution", partial_execution)
            if "retrieved_context" in latest_state:
                setattr(exc, "_retrieved_context", latest_state.get("retrieved_context"))
        except Exception:
            pass
        raise

    response = latest_state
    graph_execution = validate_graph_execution(
        route=response.get("router"),
        task_events=task_events,
        aborted=False,
    )

    try:
        messages = response.get("messages") or []
        if not messages:
            raise ValueError("Graph returned no messages.")

        answer_message = messages[-1]
        answer_text = answer_message.text

        if not isinstance(answer_text, str) or not answer_text.strip():
            content = getattr(answer_message, "content", None)

            block_types = (
                [
                    block.get("type", "unknown")
                    for block in content
                    if isinstance(block, dict)
                ]
                if isinstance(content, list)
                else []
            )

            raise ValueError(
                f"Graph returned no textual answer. Content block types: {block_types}"
            )

        document_retrieval_executed = (
            "retreiver" in graph_execution.get("executed_nodes", [])
        ) or bool(response.get("document_retrieval_executed", False))

        return EvaluationResult(
            router=response["router"],
            retrieved_context=response.get("retrieved_context"),
            web_context=response.get("web_context"),
            answer=answer_text,
            document_retrieval_executed=document_retrieval_executed,
            graph_execution=graph_execution,
        )
    except Exception as exc:
        try:
            setattr(exc, "graph_execution", graph_execution)
            if "retrieved_context" in response:
                setattr(exc, "_retrieved_context", response.get("retrieved_context"))
        except Exception:
            pass
        raise
