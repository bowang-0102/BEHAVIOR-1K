"""Build the frozen MB001 training set and paired replay/Query evaluation scenes."""

import argparse
import filecmp
import json
import shutil
import tempfile
from pathlib import Path

from memory_bench.episodes.pack_dataset import pack_shards
from memory_bench.tasks import TASKS
from memory_bench.utils.episode.recipe import episode_annotations, validate_annotations
from memory_bench.utils.scene.state import read_json


REPO = Path(__file__).resolve().parents[2]
SPLIT = REPO / "memory_bench/tools/splits/mb001_v1.json"
TEST_START_INDEX = 100


def pack_single_task(source_root, train_count=None, dataset_root=None):
    root = Path(source_root).resolve()
    split = read_json(SPLIT)
    task = TASKS[split["task_name"]]
    task_name = task.task_name
    train, test, reserve = (split[name] for name in ("train", "test", "reserve"))
    all_ids = train + test + reserve
    if len(set(all_ids)) != len(all_ids):
        raise ValueError("Episode IDs must be unique across the train, test and reserve sets")
    if train_count is None:
        train_count = len(train)
    if train != sorted(train) or not 1 <= train_count <= len(train):
        raise ValueError(f"Expected sorted training IDs and a train count between 1 and {len(train)}")

    full_dataset = root / "memory_bench_mb001_lerobot"
    destination = Path(dataset_root).resolve() if dataset_root else full_dataset
    instances = root / "memory_bench_task_instances"
    if train_count < len(train) and destination == full_dataset:
        raise ValueError("Use --dataset-root for a subset; the default directory is for the full training set")
    if destination.exists():
        raise FileExistsError(f"Training dataset already exists: {destination}")
    if destination.is_relative_to(instances) or destination.is_relative_to(root / "replay_shards"):
        raise ValueError(f"Training destination overlaps evaluation or replay inputs: {destination}")

    assignment = read_json(root / "sessions" / task_name / "variant_assignments.json")
    variants = {v["instance_id"]: v for v in assignment["instances"]}
    scene_dir = Path("scenes") / task.scene_model / "json" / f"{task_name}_instances"
    shard_inputs, source_episodes, test_records = [], [], []
    seen_instances = set()
    with tempfile.TemporaryDirectory(prefix=".mb001-scenes-", dir=root) as tmp:
        build = Path(tmp) / instances.name
        (build / scene_dir).mkdir(parents=True)
        metadata = build / "metadata"
        metadata.mkdir()
        for number in train[:train_count] + test:
            episode_id = f"episode_{number:08d}"
            shard = root / "replay_shards" / task_name / episode_id
            completion = read_json(shard / "complete.json")
            recipe = read_json(root / "recipes" / task_name / f"{episode_id}.json")
            annotation = read_json(shard / "annotations" / f"{episode_id}.json")
            validate_annotations(annotation)
            if (
                completion != {"session_id": task_name, "episode_ids": [episode_id]}
                or annotation["episode_id"] != episode_id
                or annotation["session_id"] != task_name
                or annotation != episode_annotations(recipe, 0)
            ):
                raise ValueError(f"Shard or recipe identity mismatch: {episode_id}")
            instance_id = recipe["instance_id"]
            variant = variants[instance_id]
            if instance_id in seen_instances:
                raise ValueError(f"Repeated source instance: {instance_id}")
            seen_instances.add(instance_id)
            record = {
                "instance_id": instance_id,
                "variant_id": variant["variant_id"],
                "segment_order": [s["id"] for s in annotation["segments"] if s["role"] != "bridge_task"],
            }
            if number in train:
                revision = read_json(shard / "meta/omnigibson.json")["omnigibson_git_hash"]
                if revision not in split["verified_replay_revisions"]:
                    raise ValueError(f"Unreviewed simulator revision for {episode_id}: {revision}")
                record.update(episode_id=episode_id, episode_index=len(source_episodes), omnigibson_git_hash=revision)
                source_episodes.append(record)
                shard_inputs.append((0, task, shard, {episode_id}))
                continue

            output = recipe["output"]
            query_frame = output["query_start_frame"]
            if not annotation["memory_spans"] or any(
                span["query_start_frame"] != query_frame for span in annotation["memory_spans"]
            ):
                raise ValueError(f"Query boundary differs from the replay annotation: {episode_id}")
            test_index = TEST_START_INDEX + len(test_records)
            test_id = f"episode_{test_index:08d}"
            record.update(
                episode_index=test_index,
                episode_id=test_id,
                source_episode_id=episode_id,
                scene_model=task.scene_model,
                query_start_frame=query_frame,
            )
            for key, field, suffix in (
                ("replay_scene", "replay_scene_file", "scene"),
                ("query_start", "query_start_scene_file", "query_start"),
            ):
                src = root / output[key]
                if src.name != f"{episode_id}_{suffix}.json":
                    raise ValueError(f"Wrong {key} file for {episode_id}: {src}")
                if key == "query_start":
                    scene = read_json(src)
                    binding = scene["metadata"]["task"]["inst_to_name"]
                    # Composition renames the recorded robot to the common replay robot.
                    expected = {**variant["bindings"]["query"], "agent.n.01_1": scene["robot"]["name"]}
                    if binding != expected:
                        raise ValueError(f"Query scene bindings differ from instance {instance_id}")
                path = scene_dir / f"{test_id}_{suffix}.json"
                shutil.copyfile(src, build / path)
                record[field] = path.as_posix()
            test_records.append(record)

        meta = {
            "task_name": task_name,
            "path_base": "memory_bench_task_instances/",
            "fields": {
                "replay_scene_file": "Full scene used with the composed trajectory to replay the episode from its start.",
                "query_start_scene_file": "World state immediately before the expert's first Query action.",
            },
            "instances": test_records,
        }
        (metadata / "instances.json").write_text(json.dumps(meta, indent=2) + "\n")
        task_row = {"task_index": 0, "task_name": task_name, "task": task.query_instruction}
        (metadata / "task.jsonl").write_text(json.dumps(task_row) + "\n")
        if instances.exists():
            expected = {p.relative_to(build) for p in build.rglob("*") if p.is_file()}
            existing = {p.relative_to(instances) for p in instances.rglob("*") if p.is_file()}
            if expected != existing or any(not filecmp.cmp(build / p, instances / p, shallow=False) for p in expected):
                raise FileExistsError(f"Existing test instances differ from the frozen release: {instances}")
        else:
            build.rename(instances)

    pack_shards([task], shard_inputs, destination, source_episodes=source_episodes)
    return destination, instances


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=REPO / "outputs/memory_bench_mb001_final")
    parser.add_argument("--train-count", type=int, help="Number of training episodes to pack (default: all in split)")
    parser.add_argument("--dataset-root", type=Path, help="Training output directory (required for a subset)")
    args = parser.parse_args()
    for path in pack_single_task(args.source_root, args.train_count, args.dataset_root):
        print(path)


if __name__ == "__main__":
    main()
