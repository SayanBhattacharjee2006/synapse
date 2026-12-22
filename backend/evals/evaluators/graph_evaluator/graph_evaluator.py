from collections.abc import Mapping
from typing import Any

COMMON_NODES: tuple[str, ...] = (
    "summarisation",
    "evaluator",
)


ALL_GRAPH_NODES: frozenset[str] = frozenset(
    {
        "summarisation",
        "evaluator",
        "doc_summary_retrieval",
        "retreiver",
        "doc_aware_web_optimizer",
        "web",
        "full_context_builder",
        "llm",
    }
)


EXPECTED_NODES_BY_ROUTE: dict[str, tuple[str, ...]] = {
    "none": (
        "summarisation",
        "evaluator",
        "full_context_builder",
        "llm",
    ),
    "rag": (
        "summarisation",
        "evaluator",
        "doc_summary_retrieval",
        "retreiver",
        "full_context_builder",
        "llm",
    ),
    "web": (
        "summarisation",
        "evaluator",
        "web",
        "full_context_builder",
        "llm",
    ),
    "both": (
        "summarisation",
        "evaluator",
        "doc_summary_retrieval",
        "retreiver",
        "doc_aware_web_optimizer",
        "web",
        "full_context_builder",
        "llm",
    ),
}


DEPENDENCY_EDGES_BY_ROUTE: dict[str, tuple[tuple[str, str], ...]] = {
    "none": (
        ("summarisation", "evaluator"),
        ("evaluator", "full_context_builder"),
        ("full_context_builder", "llm"),
    ),
    "rag": (
        ("summarisation", "evaluator"),
        ("evaluator", "doc_summary_retrieval"),
        ("doc_summary_retrieval", "retreiver"),
        ("retreiver", "full_context_builder"),
        ("full_context_builder", "llm"),
    ),
    "web": (
        ("summarisation", "evaluator"),
        ("evaluator", "web"),
        ("web", "full_context_builder"),
        ("full_context_builder", "llm"),
    ),
    "both": (
        ("summarisation", "evaluator"),
        ("evaluator", "doc_summary_retrieval"),
        ("doc_summary_retrieval", "retreiver"),
        ("doc_summary_retrieval", "doc_aware_web_optimizer"),
        ("doc_aware_web_optimizer", "web"),
        ("retreiver", "full_context_builder"),
        ("web", "full_context_builder"),
        ("full_context_builder", "llm"),
    ),
}


def parse_task_event(
    payload: Any,
    seq: int,
) -> dict[str, Any] | None:
    """
    Parse a LangGraph stream_mode='tasks' payload into minimal metadata.

    Extracts only:
    - Node identifier
    - Task identifier
    - Event type
    - Monotonic sequence number
    - Failure indicator

    Never retains raw inputs, messages, contexts, or task results.
    """

    if not isinstance(payload, Mapping):
        return None

    task_id = payload.get("id")
    node_name = payload.get("name")

    if not task_id or not node_name:
        return None

    is_start = "input" in payload and "result" not in payload and "error" not in payload

    is_result = "result" in payload or "error" in payload

    if is_start:
        return {
            "seq": seq,
            "task_id": str(task_id),
            "node": str(node_name),
            "event_type": "task_start",
            "failed": False,
        }

    if is_result:
        return {
            "seq": seq,
            "task_id": str(task_id),
            "node": str(node_name),
            "event_type": "task_result",
            "failed": payload.get("error") is not None,
        }

    return None


def _normalize_route(route: Any) -> str | None:
    """
    Normalize RouterType or string route into lowercase string.
    """

    if route is None:
        return None

    if hasattr(route, "value"):
        route = route.value

    normalized = str(route).strip().lower()

    return normalized if normalized else None


def validate_graph_execution(
    route: Any,
    task_events: list[dict[str, Any]],
    aborted: bool = False,
    error_type: str | None = None,
) -> dict[str, Any]:
    """
    Validate captured graph node execution against the expected
    execution path for the actual router decision.

    Validates:
    - Required node execution
    - Missing node detection
    - Unexpected node detection
    - Failed node detection
    - Dependency ordering
    - Parallel branch execution
    - Routing decision availability
    - Aborted graph execution
    """

    normalized_route = _normalize_route(route)

    ordering_violations: list[str] = []

    # Validate the router decision.
    if normalized_route is not None and normalized_route not in EXPECTED_NODES_BY_ROUTE:
        raise ValueError(
            "Unsupported route for graph execution evaluation: " f"{normalized_route}"
        )

    executed_nodes: list[str] = []
    completed_nodes: list[str] = []
    failed_nodes: list[str] = []

    starts_by_task: dict[str, tuple[str, int]] = {}
    results_by_task: dict[str, tuple[str, int, bool]] = {}

    node_start_seqs: dict[str, list[int]] = {}
    node_end_seqs: dict[str, list[int]] = {}

    # Process events in execution sequence order.
    for event in sorted(
        task_events,
        key=lambda e: e["seq"],
    ):
        seq = int(event["seq"])
        task_id = str(event["task_id"])
        node = str(event["node"])

        event_type = event["event_type"]
        failed = bool(event.get("failed", False))

        if event_type == "task_start":

            if node not in executed_nodes:
                executed_nodes.append(node)

            starts_by_task[task_id] = (
                node,
                seq,
            )

            node_start_seqs.setdefault(
                node,
                [],
            ).append(seq)

        elif event_type == "task_result":

            results_by_task[task_id] = (
                node,
                seq,
                failed,
            )

            if task_id not in starts_by_task:

                ordering_violations.append(
                    f"Node '{node}' emitted task_result "
                    f"(seq={seq}, task_id={task_id}) "
                    "without a prior task_start"
                )

            else:

                _, start_seq = starts_by_task[task_id]

                if seq <= start_seq:
                    ordering_violations.append(
                        f"Node '{node}' completed (seq={seq}) "
                        f"before or at start (seq={start_seq})"
                    )

            if failed:

                if node not in failed_nodes:
                    failed_nodes.append(node)

            else:

                if node not in completed_nodes:
                    completed_nodes.append(node)

                node_end_seqs.setdefault(
                    node,
                    [],
                ).append(seq)

    # Identify nodes that started but never produced a result.
    for task_id, (node, start_seq) in starts_by_task.items():

        if task_id not in results_by_task:

            if node not in failed_nodes:
                failed_nodes.append(node)

            if not aborted:
                ordering_violations.append(
                    f"Node '{node}' started "
                    f"(seq={start_seq}, task_id={task_id}) "
                    "but did not complete"
                )

    # Determine expected path and permitted nodes.
    if normalized_route is not None:

        expected_nodes = EXPECTED_NODES_BY_ROUTE[normalized_route]

        edges = DEPENDENCY_EDGES_BY_ROUTE[normalized_route]

        allowed_nodes = set(expected_nodes)

    else:

        # No valid router decision.
        # Only the common execution prefix is permitted.

        expected_nodes = COMMON_NODES

        edges = (("summarisation", "evaluator"),)

        allowed_nodes = set(COMMON_NODES)

    # A routing decision is missing only when the evaluator
    # completed but no valid route was produced.
    routing_decision_missing = (
        normalized_route is None and "evaluator" in completed_nodes
    )

    # Identify nodes that should never have executed.
    unexpected_nodes = [node for node in executed_nodes if node not in allowed_nodes]

    # Handle incomplete and aborted executions separately.
    if aborted:

        # An aborted graph is not treated as a normal execution
        # with missing required nodes.
        missing_nodes: list[str] = []

        not_started_nodes = [
            node for node in expected_nodes if node not in executed_nodes
        ]

    else:

        missing_nodes = [node for node in expected_nodes if node not in completed_nodes]

        not_started_nodes = []

    # Validate dependency ordering using correlated event sequences.
    for upstream, downstream in edges:

        upstream_completions = node_end_seqs.get(upstream)
        downstream_starts = node_start_seqs.get(downstream)

        if upstream_completions and downstream_starts:

            latest_upstream_completion = max(upstream_completions)

            earliest_downstream_start = min(downstream_starts)

            if latest_upstream_completion >= earliest_downstream_start:
                ordering_violations.append(
                    f"Dependency violation: '{upstream}' "
                    f"completed at seq={latest_upstream_completion} "
                    f"after or when '{downstream}' "
                    f"started at seq={earliest_downstream_start}"
                )

        elif downstream_starts and not upstream_completions:

            ordering_violations.append(
                f"Dependency violation: '{downstream}' "
                f"started at seq={min(downstream_starts)} "
                f"before '{upstream}' completed"
            )

    # Final execution validity.
    execution_valid = (
        not aborted
        and not routing_decision_missing
        and not missing_nodes
        and not unexpected_nodes
        and not failed_nodes
        and not ordering_violations
    )

    return {
        "status": "aborted" if aborted else "completed",
        "aborted": aborted,
        "route": normalized_route,
        "routing_decision_missing": routing_decision_missing,
        "executed_nodes": executed_nodes,
        "completed_nodes": completed_nodes,
        "failed_nodes": failed_nodes,
        "not_started_nodes": not_started_nodes,
        "missing_nodes": missing_nodes,
        "unexpected_nodes": unexpected_nodes,
        "ordering_violations": ordering_violations,
        "execution_valid": execution_valid,
        "error_type": error_type,
    }
