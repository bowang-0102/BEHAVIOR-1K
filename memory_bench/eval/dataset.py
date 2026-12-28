import json
import math
from dataclasses import dataclass
from pathlib import Path

from memory_bench.utils.scene.state import read_json


@dataclass
class EvaluationEpisode:
    episode_id: str
    variant_id: str
    query_start_frame: int
    query_start_scene_file: Path
    history: dict


@dataclass
class EvaluationDataset:
    """Task settings and rollout inputs in published episode order."""

    task_name: str
    root: Path
    instruction: str
    mean_query_steps: float
    episodes: list[EvaluationEpisode]

    @classmethod
    def load(cls, task_name: str, task_instances_root: str | Path) -> "EvaluationDataset":
        root = Path(task_instances_root).resolve()
        metadata_dir = root / "metadata"
        with (metadata_dir / "task.jsonl").open() as stream:
            rows = (json.loads(line) for line in stream if line.strip())
            matches = [row for row in rows if row["task_name"] == task_name]
        if len(matches) != 1:
            raise ValueError(f"Expected one task entry for {task_name!r} in {metadata_dir / 'task.jsonl'}")
        task = matches[0]

        mean = task.get("mean_query_steps")
        if isinstance(mean, bool) or not isinstance(mean, (int, float)) or not math.isfinite(mean) or mean <= 0:
            raise ValueError(f"Invalid mean_query_steps for {task_name}: {mean!r}")

        metadata = Path("metadata") / task_name
        episodes_metadata = read_json(root / metadata / "test_episodes.json")
        history_metadata = read_json(root / metadata / "task_history.json")["episodes"]

        episodes = []
        for episode in episodes_metadata["instances"]:
            episode_id = episode["episode_id"]
            scene_file = Path(episode["query_start_scene_file"])
            episodes.append(
                EvaluationEpisode(
                    episode_id=episode_id,
                    variant_id=episode["variant_id"],
                    query_start_frame=episode["query_start_frame"],
                    query_start_scene_file=root / scene_file,
                    history=history_metadata[episode_id],
                )
            )
        return cls(
            task_name=task_name,
            root=root,
            instruction=task["task"],
            mean_query_steps=mean,
            episodes=episodes,
        )


__all__ = ["EvaluationDataset", "EvaluationEpisode"]
