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

    has_memory = bool(completed) and all(isinstance(record.get("memory_decision"), dict) for record in completed)
    n_memory_decided = sum(bool(record["memory_decision"]["decided"]) for record in completed) if has_memory else 0
    n_memory_correct = sum(bool(record["memory_decision"]["correct"]) for record in completed) if has_memory else 0

    results = {
        "expected": expected,
        "completed": n_completed,
        "errors": n_errors,
        "missing": n_missing,
        "successes": n_successes,
        "memory_decided": n_memory_decided,
        "memory_correct": n_memory_correct,
        "is_complete": is_complete,
        "sr": n_successes / expected if is_complete else None,
        "mem_acc": n_memory_correct / n_memory_decided if (is_complete and has_memory and n_memory_decided > 0) else None,
        "completion_rate": n_memory_decided / expected if (is_complete and has_memory) else None,
        "mean_steps": _mean([record["steps"] for record in completed]) if is_complete else None,
        "mean_wall_time_s": _mean([record["wall_time_s"] for record in completed]) if is_complete else None,
    }

    if is_complete:
        mean_agent_distance = _mean_nested_metrics(completed, "agent_distance")
        if mean_agent_distance is not None:
            results["mean_agent_distance"] = mean_agent_distance

    return results


__all__ = ["summarize_results"]
