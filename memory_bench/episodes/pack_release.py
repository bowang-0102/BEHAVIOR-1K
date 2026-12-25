"""Publish single-task releases and a dense, joint LeRobot training set from frozen splits."""

import argparse
import json
from pathlib import Path

from memory_bench.episodes.pack_single_task import pack_shards, pack_single_task
from memory_bench.tasks import TASKS
from memory_bench.utils.episode.recipe import episode_annotations
from memory_bench.utils.scene.state import read_json, write_json_atomic


def pack_release(release, sources, *, sample_count=None):
    """Use source order for task indices. A sample only builds the small joint dataset."""
    inputs = []
    records = []
    tasks = []
    splits = {}
    for task_index, (root, split_path) in enumerate(sources):
        split = read_json(split_path)
        name = split["task_name"]
        task = TASKS[name]
        if task in tasks or split_path.name in splits:
            raise ValueError(f"Repeated task or split filename: {split_path}")
        splits[split_path.name] = split
        tasks.append(task)
        ids = split["train"] + split["test"] + split["reserve"]
        train = split["train"]
        if len(set(ids)) != len(ids) or not train or train != sorted(train):
            raise ValueError(f"Expected disjoint splits and sorted training IDs: {split_path}")
        if sample_count is not None and not 1 <= sample_count <= len(train):
            raise ValueError(f"Invalid sample count for {name}: {sample_count}")

        assignment = read_json(root / "sessions" / name / "variant_assignments.json")
        variants = {v["instance_id"]: v["variant_id"] for v in assignment["instances"]}
        for number in train[:sample_count]:
            episode_id = f"episode_{number:08d}"
            shard = root / "replay_shards" / name / episode_id
            recipe = read_json(root / "recipes" / name / f"{episode_id}.json")
            annotation = read_json(shard / "annotations" / f"{episode_id}.json")
            if recipe["instance_id"] != number + 1 or annotation != episode_annotations(recipe, 0):
                raise ValueError(f"Recipe mismatch: {shard}")
            revision = read_json(shard / "meta/omnigibson.json")["omnigibson_git_hash"]
            if revision not in split["verified_replay_revisions"]:
                raise ValueError(f"Unreviewed simulator revision for {shard}: {revision}")
            inputs.append((task_index, task, shard, {episode_id}))
            records.append({
                "task_name": name,
                "task_index": task_index,
                "episode_index": len(records),
                "episode_id": episode_id,
                "instance_id": recipe["instance_id"],
                "variant_id": variants[recipe["instance_id"]],
                "segment_order": [s["id"] for s in annotation["segments"] if s["role"] != "bridge_task"],
                "omnigibson_git_hash": revision,
            })

    destination = release / f"memory_bench_{len(tasks)}tasks_lerobot"
    if destination.exists():
        raise FileExistsError(destination)
    if sample_count is None:
        splits_dir = release / "splits"
        splits_dir.mkdir(parents=True, exist_ok=True)
        for root, split_path in sources:
            frozen = splits_dir / split_path.name
            split = splits[split_path.name]
            if frozen.exists() and read_json(frozen) != split:
                raise FileExistsError(f"Different split already published: {frozen}")
            if not frozen.exists():
                write_json_atomic(frozen, split)
            print(f"Packing {root.name}", flush=True)
            pack_single_task(root, split_path=frozen, release_root=release)
        catalog = release / "memory_bench_task_instances/metadata/task.jsonl"
        indices = {row["task_name"]: row["task_index"] for row in map(json.loads, catalog.read_text().splitlines())}
        if indices != {t.task_name: i for i, t in enumerate(tasks)}:
            raise ValueError("Evaluation task indices differ from training order")

    print(f"Packing {len(records)} training episodes into {destination}", flush=True)
    return pack_shards(tasks, inputs, destination, source_episodes=records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    parser.add_argument("--source", nargs=2, type=Path, action="append", required=True, metavar=("ROOT", "SPLIT"))
    parser.add_argument("--sample-count", type=int, help="Pack just the first N training episodes per task, joint only")
    args = parser.parse_args()
    pack_release(args.release, args.source, sample_count=args.sample_count)


if __name__ == "__main__":
    main()
