"""Release split boundaries and provenance for tasks with overlapping episode numbers."""

import json
from pathlib import Path

import numpy as np
import pytest
from lerobot.datasets import LeRobotDataset

from memory_bench.episodes.pack_release import pack_release
from memory_bench.tasks import TASKS
from memory_bench.utils.episode.recipe import episode_annotations
from memory_bench.utils.scene.state import read_json, write_json


def test_joint_sample_uses_dense_tasks_and_training_only(tmp_path):
    sources = []
    for code in ("mb000", "mb006"):
        name = next(name for name in TASKS if name.startswith(code))
        root = tmp_path / code
        split = tmp_path / f"{code}.json"
        write_json(split, {
            "task_name": name, "train": [2, 4], "test": [0], "reserve": [1], "verified_replay_revisions": [code],
        })
        sources.append((root, split))
        write_json(root / "sessions" / name / "variant_assignments.json", {
            "instances": [{"instance_id": 3, "variant_id": "A"}],
        })
        episode_id = "episode_00000002"
        shard = root / "replay_shards" / name / episode_id
        task = TASKS[name].query_instruction
        ds = LeRobotDataset.create(
            repo_id=f"test/{code}", root=shard, fps=30, robot_type="R1Pro",
            features={"action": {"dtype": "float32", "shape": (2,), "names": ["x", "y"]}},
        )
        for i in range(4):
            ds.add_frame({"action": np.array([i, 0], dtype=np.float32), "task": task})
        ds.save_episode()
        ds.finalize()
        recipe = {
            "episode_id": episode_id, "instance_id": 3, "session_id": name,
            "output": {"fps": 30, "total_frames": 4},
            "segments": [
                {"role": "key_task", "activity": "store", "id": "key", "frames": [0, 2], "instruction": "Store"},
                {"role": "query_task", "activity": "query", "id": "query", "frames": [2, 4], "instruction": task},
            ],
        }
        write_json(root / "recipes" / name / f"{episode_id}.json", recipe)
        write_json(shard / "annotations" / f"{episode_id}.json", episode_annotations(recipe, 0))
        write_json(shard / "complete.json", {"session_id": name, "episode_ids": [episode_id]})
        write_json(shard / "meta/omnigibson.json", {"cam_intrinsics": {"head": np.eye(3)}, "omnigibson_git_hash": code})

    packed = pack_release(tmp_path / "sample", sources, sample_count=1)
    records = read_json(packed / "meta/source_episodes.json")
    assert [(r["task_index"], r["episode_index"], r["instance_id"]) for r in records] == [(0, 0, 3), (1, 1, 3)]
    assert [r["task_name"][:5] for r in records] == ["mb000", "mb006"]
    assert read_json(packed / "meta/omnigibson.json")["omnigibson_git_hashes"] == ["mb000", "mb006"]
    assert read_json(packed / "meta/info.json")["total_frames"] == 8


def test_reject_split_overlap_before_packing(tmp_path):
    split = tmp_path / "bad.json"
    split.write_text(json.dumps({"task_name": next(iter(TASKS)), "train": [2], "test": [2], "reserve": []}))
    with pytest.raises(ValueError, match="disjoint"):
        pack_release(tmp_path / "release", [(tmp_path, split)])


def test_catalog_stores_unrounded_query_mean(tmp_path):
    from types import SimpleNamespace

    from memory_bench.episodes.pack_single_task import _build_catalog_and_legacy_files
    from memory_bench.eval.dataset import EvaluationDataset

    task = next(iter(TASKS.values()))
    layout = SimpleNamespace(instances=tmp_path, catalog_path=Path("metadata/task.jsonl"))
    catalog = tmp_path / layout.catalog_path
    catalog.parent.mkdir()
    text, _ = _build_catalog_and_legacy_files(
        layout, task, [10, 10, 11], is_full_train=True, test_query_lengths=[900]
    )
    row = json.loads(text)
    assert row["mean_query_steps"] == 31 / 3 and "max_steps" not in row
    catalog.write_text(text)
    task_dir = catalog.parent / task.task_name
    write_json(task_dir / "test_episodes.json", {"instances": []})
    write_json(task_dir / "task_history.json", {"episodes": {}})
    assert EvaluationDataset.load(task.task_name, tmp_path).mean_query_steps == 31 / 3

    nested = SimpleNamespace(task_name="nested", query_instruction="Retrieve")
    text, _ = _build_catalog_and_legacy_files(
        layout, nested, [], is_full_train=False, primary_session=task.task_name, test_query_lengths=[900]
    )
    assert [json.loads(line)["mean_query_steps"] for line in text.splitlines()] == [31 / 3, 31 / 3]
