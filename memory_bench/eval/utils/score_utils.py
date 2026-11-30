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

    results = {
        "expected": expected,
        "completed": n_completed,
        "errors": n_errors,
        "missing": n_missing,
        "successes": n_successes,
        "is_complete": is_complete,
        "sr": n_successes / expected if is_complete else None,
        "q_score": _mean([record["q_score"]["final"] for record in completed]) if is_complete else None,
        "mean_steps": _mean([record["steps"] for record in completed]) if is_complete else None,
        "mean_wall_time_s": _mean([record["wall_time_s"] for record in completed]) if is_complete else None,
    }

    if is_complete:
        mean_agent_distance = _mean_nested_metrics(completed, "agent_distance")
        if mean_agent_distance is not None:
            results["mean_agent_distance"] = mean_agent_distance

    return results


__all__ = ["summarize_results"]
