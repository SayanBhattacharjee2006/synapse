import asyncio
from uuid import uuid4

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver  #
from loguru import logger

from app.ai.graph.graph import get_graph
from app.core.config import settings
from app.features.chat.chat_eval.service import run_evaluation

from ..evaluators.answer_evaluator.answer_evaluation import answer_evaluation
from ..evaluators.graph_evaluator.graph_evaluator import validate_graph_execution
from ..evaluators.retreival_evaluator.retreival_evaluation import retrieval_evaluation
from ..evaluators.router_evaluator.router_evaluator import router_evaluation


async def evaluation_runner(
    validated_inputs,
    conversation_id,
    has_uploaded_documents,
    validated_outputs,
):
    results = []

    async with AsyncPostgresSaver.from_conn_string(
        str(settings.DATABASE_URL).replace("+asyncpg", "")
    ) as checkpoint_saver:

        await checkpoint_saver.setup()
        graph = get_graph(checkpoint_saver)

        evaluation_run_id = str(uuid4())

        for index, input_data in enumerate(validated_inputs):

            checkpoint_thread_id = f"eval:{evaluation_run_id}:{index}"

            logger.info(
                "evaluation.case.started | "
                "run_id={} | case_index={} | "
                "conversation_id={} | checkpoint_thread_id={}",
                evaluation_run_id,
                index,
                conversation_id,
                checkpoint_thread_id,
            )

            try:
                res = await run_evaluation(
                    question=input_data["question"],
                    conversation_id=conversation_id,
                    checkpoint_thread_id=checkpoint_thread_id,
                    has_uploaded_documents=has_uploaded_documents,
                    graph=graph,
                )
            except Exception as exc:
                logger.exception(
                    "evaluation.case.failed | "
                    "run_id={} | case_index={} | "
                    "conversation_id={} | checkpoint_thread_id={}",
                    evaluation_run_id,
                    index,
                    conversation_id,
                    checkpoint_thread_id,
                )
                graph_execution = getattr(exc, "graph_execution", None)
                if graph_execution is None:
                    graph_execution = validate_graph_execution(
                        route=None,
                        task_events=[],
                        aborted=True,
                        error_type=type(exc).__name__,
                    )
                results.append(
                    {
                        "evaluation_run_id": evaluation_run_id,
                        "case_index": index,
                        "checkpoint_thread_id": checkpoint_thread_id,
                        "question": input_data["question"],
                        "expected_answer": validated_outputs[index]["reference_answer"],
                        "generated_answer": None,
                        "expected_route": validated_outputs[index]["expected_route"],
                        "predicted_route": graph_execution.get("route"),
                        "document_retrieval_executed": "retreiver"
                        in graph_execution.get("completed_nodes", []),
                        "router_evaluation": None,
                        "answer_evaluation": None,
                        "retrieval_evaluation": None,
                        "graph_execution": graph_execution,
                        "status": "aborted",
                        "aborted": True,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )
                continue

            expected_route = validated_outputs[index]["expected_route"]

            should_evaluate_retrieval = (
                expected_route in {"rag", "both"}
                and res.document_retrieval_executed
            )

            router_eval_res, answer_eval_res, retrieval_eval_res = await asyncio.gather(
                asyncio.to_thread(
                    router_evaluation,
                    validated_outputs[index]["expected_route"],
                    res.router.value,
                ),
                answer_evaluation(
                    question=input_data["question"],
                    expected_answer=validated_outputs[index]["reference_answer"],
                    generated_answer=res.answer,
                    router=res.router,
                    retrieved_context=res.retrieved_context,
                    web_context=res.web_context,
                ),
                (
                    retrieval_evaluation(
                        question=input_data["question"],
                        reference_answer=validated_outputs[index]["reference_answer"],
                        retrieved_context=res.retrieved_context,
                        reference_evidence=validated_outputs[index].get(
                            "reference_evidence"
                        ),
                    )
                    if should_evaluate_retrieval
                    else asyncio.sleep(0, result=None)
                ),
            )

            logger.info(
                "evaluation.case.completed | "
                "run_id={} | case_index={} | "
                "checkpoint_thread_id={}",
                evaluation_run_id,
                index,
                checkpoint_thread_id,
            )

            results.append(
                {
                    "evaluation_run_id": evaluation_run_id,
                    "case_index": index,
                    "checkpoint_thread_id": checkpoint_thread_id,
                    "question": input_data["question"],
                    "expected_answer": validated_outputs[index]["reference_answer"],
                    "generated_answer": res.answer,
                    "expected_route": validated_outputs[index]["expected_route"],
                    "predicted_route": res.router.value,
                    "document_retrieval_executed": res.document_retrieval_executed,
                    "router_evaluation": router_eval_res,
                    "answer_evaluation": answer_eval_res,
                    "retrieval_evaluation": retrieval_eval_res,
                    "graph_execution": res.graph_execution,
                    "status": "completed",
                    "aborted": False,
                }
            )

    return results
