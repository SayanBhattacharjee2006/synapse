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

VALID_ROUTES = {"none", "rag", "web", "both"}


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

            expected_route = validated_outputs[index]["expected_route"]
            reference_answer = validated_outputs[index]["reference_answer"]
            reference_evidence = validated_outputs[index].get("reference_evidence")

            res = None
            evaluation_error: Exception | None = None

            try:
                res = await run_evaluation(
                    question=input_data["question"],
                    conversation_id=conversation_id,
                    checkpoint_thread_id=checkpoint_thread_id,
                    has_uploaded_documents=has_uploaded_documents,
                    graph=graph,
                )
            except Exception as exc:
                evaluation_error = exc
                logger.exception(
                    "evaluation.case.failed | "
                    "run_id={} | case_index={} | "
                    "conversation_id={} | checkpoint_thread_id={}",
                    evaluation_run_id,
                    index,
                    conversation_id,
                    checkpoint_thread_id,
                )

            if res is not None:
                graph_execution = res.graph_execution or validate_graph_execution(
                    route=res.router,
                    task_events=[],
                    aborted=False,
                )
                predicted_route = res.router.value
                generated_answer = res.answer
                retrieved_context = res.retrieved_context
                web_context = res.web_context
                router_for_answer_eval = res.router
                evaluator_completed = True
            else:
                assert evaluation_error is not None
                graph_execution = getattr(evaluation_error, "graph_execution", None)
                if graph_execution is None:
                    graph_execution = validate_graph_execution(
                        route=None,
                        task_events=[],
                        aborted=True,
                        error_type=type(evaluation_error).__name__,
                    )
                predicted_route = graph_execution.get("route")
                generated_answer = None
                retrieved_context = getattr(evaluation_error, "_retrieved_context", None)
                web_context = None
                router_for_answer_eval = None
                evaluator_completed = "evaluator" in graph_execution.get(
                    "completed_nodes", []
                )

            document_retrieval_executed = "retreiver" in graph_execution.get(
                "executed_nodes", []
            )
            retrieval_completed = "retreiver" in graph_execution.get(
                "completed_nodes", []
            )

            should_evaluate_router = (
                res is not None
                or (evaluator_completed and predicted_route in VALID_ROUTES)
            )
            should_evaluate_answer = (
                generated_answer is not None and router_for_answer_eval is not None
            )
            should_evaluate_retrieval = (
                expected_route in {"rag", "both"}
                and document_retrieval_executed
                and retrieval_completed
                and retrieved_context is not None
            )

            gathered = await asyncio.gather(
                (
                    asyncio.to_thread(
                        router_evaluation,
                        expected_route,
                        predicted_route,
                    )
                    if should_evaluate_router
                    else asyncio.sleep(0, result=None)
                ),
                (
                    answer_evaluation(
                        question=input_data["question"],
                        expected_answer=reference_answer,
                        generated_answer=generated_answer,
                        router=router_for_answer_eval,
                        retrieved_context=retrieved_context,
                        web_context=web_context,
                    )
                    if should_evaluate_answer
                    else asyncio.sleep(0, result=None)
                ),
                (
                    retrieval_evaluation(
                        question=input_data["question"],
                        reference_answer=reference_answer,
                        retrieved_context=retrieved_context,
                        reference_evidence=reference_evidence,
                    )
                    if should_evaluate_retrieval
                    else asyncio.sleep(0, result=None)
                ),
                return_exceptions=True,
            )

            router_eval_res, answer_eval_res, retrieval_eval_res = gathered
            for idx, outcome in enumerate((router_eval_res, answer_eval_res, retrieval_eval_res)):
                if isinstance(outcome, Exception):
                    if evaluation_error is None:
                        evaluation_error = outcome
                    logger.opt(exception=outcome).error(
                        "evaluation.case.scoring_failed | "
                        "run_id={} | case_index={} | "
                        "conversation_id={} | checkpoint_thread_id={}",
                        evaluation_run_id,
                        index,
                        conversation_id,
                        checkpoint_thread_id,
                    )
                    if idx == 0:
                        router_eval_res = None
                    elif idx == 1:
                        answer_eval_res = None
                    else:
                        retrieval_eval_res = None

            case_record = {
                "evaluation_run_id": evaluation_run_id,
                "case_index": index,
                "checkpoint_thread_id": checkpoint_thread_id,
                "question": input_data["question"],
                "expected_answer": reference_answer,
                "generated_answer": generated_answer,
                "expected_route": expected_route,
                "predicted_route": predicted_route,
                "document_retrieval_executed": document_retrieval_executed,
                "router_evaluation": router_eval_res,
                "answer_evaluation": answer_eval_res,
                "retrieval_evaluation": retrieval_eval_res,
                "graph_execution": graph_execution,
                "evaluation_status": (
                    "failed" if evaluation_error is not None else "completed"
                ),
            }
            if evaluation_error is not None:
                case_record["error_type"] = type(evaluation_error).__name__
                case_record["error"] = str(evaluation_error)
            else:
                logger.info(
                    "evaluation.case.completed | "
                    "run_id={} | case_index={} | "
                    "checkpoint_thread_id={}",
                    evaluation_run_id,
                    index,
                    checkpoint_thread_id,
                )

            results.append(case_record)

    return results
