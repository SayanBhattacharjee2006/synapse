def calculate_router_metrics(confusion_matrix, routes, total_tests):

    per_route = {}
    active_routes = []

    for route in routes:

        true_positive = confusion_matrix[route][route]

        support = sum(confusion_matrix[route].values())

        predicted_count = sum(
            confusion_matrix[actual_route][route] for actual_route in routes
        )

        precision = true_positive / predicted_count if predicted_count else 0.0

        recall = true_positive / support if support else 0.0

        f1_score = (
            2 * precision * recall / (precision + recall) if precision + recall else 0.0
        )

        per_route[route] = {
            "support": support,
            "predicted": predicted_count,
            "precision": precision * 100,
            "recall": recall * 100,
            "f1_score": f1_score * 100,
        }

        if support > 0 or predicted_count > 0:
            active_routes.append(route)

    macro_precision = (
        sum(per_route[r]["precision"] for r in active_routes) / len(active_routes)
        if active_routes
        else 0
    )

    macro_recall = (
        sum(per_route[r]["recall"] for r in active_routes) / len(active_routes)
        if active_routes
        else 0
    )

    macro_f1 = (
        sum(per_route[r]["f1_score"] for r in active_routes) / len(active_routes)
        if active_routes
        else 0
    )

    weighted_f1 = (
        sum(per_route[r]["f1_score"] * per_route[r]["support"] for r in routes)
        / total_tests
        if total_tests
        else 0
    )

    return {
        "per_route": per_route,
        "macro_precision": macro_precision,
        "macro_recall": macro_recall,
        "macro_f1": macro_f1,
        "weighted_f1": weighted_f1,
    }


def _aggregate_graph_execution(results: list[dict]) -> tuple[dict, list[dict]]:
    routes = ["none", "rag", "web", "both", "unknown"]

    total_evaluated = 0
    completed_executions = 0
    aborted_executions = 0
    valid_executions = 0
    invalid_executions = 0

    total_missing_node_violations = 0
    total_unexpected_node_violations = 0
    total_ordering_violations = 0

    missing_node_frequency: dict[str, int] = {}
    unexpected_node_frequency: dict[str, int] = {}
    failed_node_frequency: dict[str, int] = {}
    not_started_node_frequency: dict[str, int] = {}

    by_route_stats = {
        route: {
            "total_executions": 0,
            "valid_executions": 0,
            "invalid_executions": 0,
            "aborted_executions": 0,
        }
        for route in routes
    }

    graph_execution_failures: list[dict] = []

    for result in results:
        graph_exec = result.get("graph_execution")
        if not isinstance(graph_exec, dict):
            continue

        total_evaluated += 1
        is_aborted = bool(graph_exec.get("aborted", False))
        is_valid = bool(graph_exec.get("execution_valid", False)) and not is_aborted

        route_key = str(graph_exec.get("route") or "unknown").strip().lower()
        if route_key not in by_route_stats:
            route_key = "unknown"

        route_stat = by_route_stats[route_key]
        route_stat["total_executions"] += 1

        if is_aborted:
            aborted_executions += 1
            route_stat["aborted_executions"] += 1
        else:
            completed_executions += 1

        if is_valid:
            valid_executions += 1
            route_stat["valid_executions"] += 1
        else:
            invalid_executions += 1
            route_stat["invalid_executions"] += 1
            graph_execution_failures.append(result)

        missing_nodes = graph_exec.get("missing_nodes") or []
        unexpected_nodes = graph_exec.get("unexpected_nodes") or []
        ordering_violations = graph_exec.get("ordering_violations") or []
        failed_nodes = graph_exec.get("failed_nodes") or []
        not_started_nodes = graph_exec.get("not_started_nodes") or []

        total_missing_node_violations += len(missing_nodes)
        total_unexpected_node_violations += len(unexpected_nodes)
        total_ordering_violations += len(ordering_violations)

        for node in missing_nodes:
            missing_node_frequency[node] = missing_node_frequency.get(node, 0) + 1

        for node in unexpected_nodes:
            unexpected_node_frequency[node] = unexpected_node_frequency.get(node, 0) + 1

        for node in failed_nodes:
            failed_node_frequency[node] = failed_node_frequency.get(node, 0) + 1

        for node in not_started_nodes:
            not_started_node_frequency[node] = not_started_node_frequency.get(node, 0) + 1

    by_route = {}
    for route, stats in by_route_stats.items():
        if stats["total_executions"] == 0:
            continue
        by_route[route] = {
            **stats,
            "validity_rate": (
                stats["valid_executions"] / stats["total_executions"] * 100
            ),
        }

    summary = {
        "total_evaluated": total_evaluated,
        "completed_executions": completed_executions,
        "aborted_executions": aborted_executions,
        "valid_executions": valid_executions,
        "invalid_executions": invalid_executions,
        "validity_rate": (
            valid_executions / total_evaluated * 100 if total_evaluated else 0.0
        ),
        "total_missing_node_violations": total_missing_node_violations,
        "total_unexpected_node_violations": total_unexpected_node_violations,
        "total_ordering_violations": total_ordering_violations,
        "missing_node_frequency": missing_node_frequency,
        "unexpected_node_frequency": unexpected_node_frequency,
        "failed_node_frequency": failed_node_frequency,
        "not_started_node_frequency": not_started_node_frequency,
        "by_route": by_route,
    }

    return summary, graph_execution_failures


def result_aggregator(results):

    routes = ["none", "rag", "web", "both"]

    # Global aggregation

    total_tests = len(results)
    evaluated_router_count = 0
    evaluated_answer_count = 0

    correct_router_count = 0

    total_correctness = 0
    total_relevance = 0
    total_overall = 0

    total_groundedness = 0
    groundedness_count = 0

    total_retrieval_relevance = 0
    total_retrieval_completeness = 0
    retrieval_count = 0

    # Route aggregation

    route_stats = {
        route: {
            "tests": 0,
            "completed_tests": 0,
            "aborted_tests": 0,
            "correct_router": 0,
            "correctness": 0,
            "relevance": 0,
            "overall": 0,
            "groundedness": 0,
            "groundedness_count": 0,
            "retrieval_relevance": 0,
            "retrieval_completeness": 0,
            "retrieval_count": 0,
        }
        for route in routes
    }

    router_confusion_matrix = {
        actual_route: {predicted_route: 0 for predicted_route in routes}
        for actual_route in routes
    }

    # Failure reporting

    router_failures = []
    answer_failures = []
    low_groundedness = []
    low_relevance = []

    low_retrieval_relevance = []
    low_retrieval_completeness = []

    retrieval_tracking = {
        "executed": 0,
        "not_executed": 0,
        "evaluation_missing_after_execution": 0,
        "evaluation_present_without_execution": 0,
    }

    retrieval_evaluation_missing = []
    retrieval_evaluation_inconsistent = []
    aborted_cases = []

    # Process results

    for result in results:

        expected_route = str(result["expected_route"]).strip().lower()
        if expected_route not in routes:
            raise ValueError(f"Invalid expected route: {expected_route}")

        route_stat = route_stats[expected_route]
        route_stat["tests"] += 1

        graph_exec = result.get("graph_execution")
        is_aborted = bool(result.get("aborted", False)) or (
            isinstance(graph_exec, dict) and bool(graph_exec.get("aborted", False))
        )
        if is_aborted:
            route_stat["aborted_tests"] += 1
            aborted_cases.append(result)
            continue

        route_stat["completed_tests"] += 1

        predicted_route = str(result["predicted_route"]).strip().lower()
        if predicted_route not in routes:
            raise ValueError(f"Invalid predicted route: {predicted_route}")

        # Router evaluation

        evaluated_router_count += 1
        router_confusion_matrix[expected_route][predicted_route] += 1

        router_correct = expected_route == predicted_route

        if router_correct:
            correct_router_count += 1
            route_stat["correct_router"] += 1
        else:
            router_failures.append(result)

        # Answer evaluation

        answer_eval = result.get("answer_evaluation")
        if answer_eval is not None:
            evaluated_answer_count += 1
            total_correctness += answer_eval.correctness
            total_relevance += answer_eval.relevance
            total_overall += answer_eval.overall

            route_stat["correctness"] += answer_eval.correctness
            route_stat["relevance"] += answer_eval.relevance
            route_stat["overall"] += answer_eval.overall

            # Groundedness

            if answer_eval.groundedness is not None:
                total_groundedness += answer_eval.groundedness
                groundedness_count += 1

                route_stat["groundedness"] += answer_eval.groundedness
                route_stat["groundedness_count"] += 1

            # Answer failures

            if answer_eval.correctness < 3 or answer_eval.overall < 3:
                answer_failures.append(result)

            if (
                answer_eval.groundedness is not None
                and answer_eval.groundedness < 3
            ):
                low_groundedness.append(result)

            if answer_eval.relevance < 3:
                low_relevance.append(result)

        # Retrieval evaluation

        retrieval_executed = result["document_retrieval_executed"]

        retrieval_eval = result.get("retrieval_evaluation")

        if retrieval_executed:
            retrieval_tracking["executed"] += 1
        else:
            retrieval_tracking["not_executed"] += 1

        if retrieval_eval is not None:

            if not retrieval_executed:
                retrieval_tracking["evaluation_present_without_execution"] += 1
                retrieval_evaluation_inconsistent.append(result)

            else:
                total_retrieval_relevance += retrieval_eval.relevance
                total_retrieval_completeness += retrieval_eval.completeness
                retrieval_count += 1

                route_stat["retrieval_relevance"] += retrieval_eval.relevance
                route_stat["retrieval_completeness"] += retrieval_eval.completeness
                route_stat["retrieval_count"] += 1

                if retrieval_eval.relevance < 3:
                    low_retrieval_relevance.append(result)

                if retrieval_eval.completeness < 3:
                    low_retrieval_completeness.append(result)

        elif expected_route in {"rag", "both"} and retrieval_executed:
            retrieval_tracking["evaluation_missing_after_execution"] += 1
            retrieval_evaluation_missing.append(result)

    router_metrics = calculate_router_metrics(
        router_confusion_matrix, routes, evaluated_router_count
    )

    graph_execution_summary, graph_execution_failures = _aggregate_graph_execution(
        results
    )

    # Per-route metrics

    route_results = {}

    for route, stats in route_stats.items():

        tests = stats["tests"]
        completed = stats["completed_tests"]

        if tests == 0:
            continue

        route_results[route] = {
            "tests": tests,
            "router_accuracy": (
                stats["correct_router"] / completed * 100 if completed else 0
            ),
            "router_precision": router_metrics["per_route"][route]["precision"],
            "router_recall": router_metrics["per_route"][route]["recall"],
            "router_f1": router_metrics["per_route"][route]["f1_score"],
            "average_correctness": (
                stats["correctness"] / completed if completed else 0
            ),
            "average_relevance": (
                stats["relevance"] / completed if completed else 0
            ),
            "average_groundedness": (
                stats["groundedness"] / stats["groundedness_count"]
                if stats["groundedness_count"]
                else None
            ),
            "average_overall": (
                stats["overall"] / completed if completed else 0
            ),
            "average_retrieval_relevance": (
                stats["retrieval_relevance"] / stats["retrieval_count"]
                if stats["retrieval_count"]
                else None
            ),
            "average_retrieval_completeness": (
                stats["retrieval_completeness"] / stats["retrieval_count"]
                if stats["retrieval_count"]
                else None
            ),
        }

    # Final evaluation report

    aggregated_result = {
        "total_tests": total_tests,
        "metrics": {
            "router_accuracy": (
                correct_router_count / evaluated_router_count * 100
                if evaluated_router_count
                else 0
            ),
            "router_macro_precision": router_metrics["macro_precision"],
            "router_macro_recall": router_metrics["macro_recall"],
            "router_macro_f1": router_metrics["macro_f1"],
            "router_weighted_f1": router_metrics["weighted_f1"],
            "average_correctness": (
                total_correctness / evaluated_answer_count
                if evaluated_answer_count
                else 0
            ),
            "average_relevance": (
                total_relevance / evaluated_answer_count
                if evaluated_answer_count
                else 0
            ),
            "average_groundedness": (
                total_groundedness / groundedness_count if groundedness_count else None
            ),
            "average_overall": (
                total_overall / evaluated_answer_count
                if evaluated_answer_count
                else 0
            ),
            "average_retrieval_relevance": (
                total_retrieval_relevance / retrieval_count if retrieval_count else None
            ),
            "average_retrieval_completeness": (
                total_retrieval_completeness / retrieval_count
                if retrieval_count
                else None
            ),
        },
        "retrieval_tracking": retrieval_tracking,
        "graph_execution": graph_execution_summary,
        "by_route": route_results,
        "failures": {
            "router": router_failures,
            "answer": answer_failures,
            "low_groundedness": low_groundedness,
            "low_relevance": low_relevance,
            "low_retrieval_relevance": low_retrieval_relevance,
            "low_retrieval_completeness": low_retrieval_completeness,
            "retrieval_evaluation_missing": retrieval_evaluation_missing,
            "retrieval_evaluation_inconsistent": retrieval_evaluation_inconsistent,
            "graph_execution": graph_execution_failures,
            "aborted": aborted_cases,
        },
        # Preserve every individual evaluation result.
        # This is useful for debugging and later persistence.
        "results": results,
    }

    return aggregated_result
