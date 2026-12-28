from collections.abc import Sequence


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _mean_nested_metrics(records: Sequence[dict], key: str) -> dict[str, float] | None:
    present = [record[key] for record in records if isinstance(record.get(key), dict) and record[key]]
    if not present:
        return None
    subkeys = present[0].keys()
    return {
        subkey: sum(item[subkey] for item in present) / len(present)
        for subkey in subkeys
        if all(subkey in item for item in present)
    }


def summarize_results(records: Sequence[dict], expected: int) -> dict:
    """Aggregate per-episode result JSON records into a task-level summary.

    Enforces strict completeness: aggregate score and rollout metrics are only computed
    when every expected rollout has completed with zero errors and zero missing records.
    """
    completed = [record for record in records if record["status"] == "completed"]
    n_completed = len(completed)
    n_errors = len(records) - n_completed
    n_missing = expected - len(records)
    n_successes = sum(bool(record["success"]) for record in completed)
    is_complete = expected > 0 and n_completed == expected and n_errors == 0 and n_missing == 0

    # "completed" is the rollout status. Legacy records only measured memory decisions.
    has_completion = bool(completed) and all(isinstance(r.get("task_completed"), bool) for r in completed)
    n_task_completions = sum(r["task_completed"] for r in completed) if has_completion else None

    # Legacy episode-level decisions cannot be pooled with per-object decisions.
    if all(isinstance(r.get("memory_decisions"), dict) for r in completed):
        decisions = [d for r in completed for d in r["memory_decisions"].values()]
    elif all(isinstance(r.get("memory_decision"), dict) for r in completed):
        decisions = [r["memory_decision"] for r in completed]
    else:
        decisions = []
    n_memory_decided = sum(bool(d["decided"]) for d in decisions)
    n_memory_correct = sum(bool(d["decided"] and d["correct"]) for d in decisions)

    results = {
        "expected": expected,
        "completed": n_completed,
        "errors": n_errors,
        "missing": n_missing,
        "is_complete": is_complete,
        "task_completions": n_task_completions,
        "memory_decided": n_memory_decided,
        "memory_correct": n_memory_correct,
        "successes": n_successes,
        "completion_rate": n_task_completions / expected if is_complete and n_task_completions is not None else None,
        "mem_acc": n_memory_correct / n_memory_decided if (is_complete and n_memory_decided > 0) else None,
        "success_rate": n_successes / expected if is_complete else None,
    }

    if is_complete:
        mean_agent_distance = _mean_nested_metrics(completed, "agent_distance")
        if mean_agent_distance is not None:
            results["mean_agent_distance"] = mean_agent_distance

    results["mean_steps"] = _mean([record["steps"] for record in completed]) if is_complete else None
    results["mean_wall_time_s"] = _mean([record["wall_time_s"] for record in completed]) if is_complete else None
    return results


__all__ = ["summarize_results"]
