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
    def load(cls, task_name: str, eval_root: str | Path) -> "EvaluationDataset":
        root = Path(eval_root).resolve()
        meta_dir = root / "meta"
        catalog_path = meta_dir / "tasks.jsonl"
        with catalog_path.open() as stream:
            rows = (json.loads(line) for line in stream if line.strip())
            matches = [row for row in rows if row["task_name"] == task_name]
        if len(matches) != 1:
            raise ValueError(f"Expected one task entry for {task_name!r} in {catalog_path}")
        task = matches[0]

        mean = task.get("mean_query_steps")
        if isinstance(mean, bool) or not isinstance(mean, (int, float)) or not math.isfinite(mean) or mean <= 0:
            raise ValueError(f"Invalid mean_query_steps for {task_name}: {mean!r}")

        episodes_metadata = read_json(meta_dir / "episodes" / f"{task_name}.json")

        episodes = []
        for episode in episodes_metadata["episodes"]:
            episode_id = episode["episode_id"]
            scene_file = Path(episode["query_start_scene_file"])
            episodes.append(
                EvaluationEpisode(
                    episode_id=episode_id,
                    variant_id=episode["variant_id"],
                    query_start_frame=episode["query_start_frame"],
                    query_start_scene_file=root / scene_file,
                    history=episode["history"],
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
