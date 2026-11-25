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
    """Aggregate per-episode result JSON records into a task-level summary."""
    completed = [record for record in records if record["status"] == "completed"]
    n_completed = len(completed)
    n_successes = sum(bool(record["success"]) for record in completed)

    summary = {
        "expected": expected,
        "completed": n_completed,
        "errors": len(records) - n_completed,
        "missing": expected - len(records),
        "successes": n_successes,
        "sr": n_successes / n_completed if completed else None,
        "q_score": _mean([record["q_score"]["final"] for record in completed]),
        "mean_steps": _mean([record["steps"] for record in completed]),
        "mean_wall_time_s": _mean([record["wall_time_s"] for record in completed]),
    }

    mean_agent_distance = _mean_nested_metrics(completed, "agent_distance")
    if mean_agent_distance is not None:
        summary["mean_agent_distance"] = mean_agent_distance

    mean_norm_distance = _mean_nested_metrics(completed, "normalized_agent_distance")
    if mean_norm_distance is not None:
        summary["mean_normalized_agent_distance"] = mean_norm_distance

    norm_times = [
        record["time"]["normalized_time"]
        for record in completed
        if isinstance(record.get("time"), dict) and "normalized_time" in record["time"]
    ]
    if norm_times:
        summary["mean_normalized_time"] = _mean(norm_times)

    return summary


__all__ = ["summarize_results"]
