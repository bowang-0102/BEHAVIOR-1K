import json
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
    max_steps: int
    episodes: list[EvaluationEpisode]

    @classmethod
    def load(
        cls, task_name: str, task_instances_root: str | Path, max_steps: int | None = None
    ) -> "EvaluationDataset":
        root = Path(task_instances_root).resolve()
        metadata_dir = root / "metadata"
        with (metadata_dir / "task.jsonl").open() as stream:
            rows = (json.loads(line) for line in stream if line.strip())
            matches = [row for row in rows if row["task_name"] == task_name]
        if len(matches) != 1:
            raise ValueError(f"Expected one task entry for {task_name!r} in {metadata_dir / 'task.jsonl'}")
        task = matches[0]

        if max_steps is None:
            resolved_max_steps = int(task["max_steps"])
        else:
            if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
                raise ValueError(f"max_steps must be a positive integer, got {max_steps!r}")
            resolved_max_steps = max_steps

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
            max_steps=resolved_max_steps,
            episodes=episodes,
        )


__all__ = ["EvaluationDataset", "EvaluationEpisode"]
