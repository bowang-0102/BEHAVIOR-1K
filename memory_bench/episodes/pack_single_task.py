"""Pack one Memory Bench task's training trajectories, test scenes, and observation-only histories."""

import argparse
import fcntl
import filecmp
import json
import math
import os
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

# Initialize LeRobot's Torch libraries before Arrow for the simulation environment's native runtime.
from lerobot.datasets.compute_stats import aggregate_stats

import av
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from lerobot.configs.video import VIDEO_ENCODER_INFO_KEYS
from lerobot.datasets.feature_utils import features_equal_for_merge
from lerobot.datasets.io_utils import load_stats, write_stats, write_tasks
from lerobot.datasets.utils import DEFAULT_DATA_PATH, DEFAULT_EPISODES_PATH, DEFAULT_VIDEO_PATH

from memory_bench.tasks import get_task
from memory_bench.utils.episode.recipe import episode_annotations, validate_annotations
from memory_bench.utils.scene.state import read_json

REPO = Path(__file__).resolve().parents[2]
SPLIT = REPO / "memory_bench/tools/splits/mb001_v1.json"
TEST_START_INDEX = 100
CAMERAS = ("zed_link_camera_0", "left_realsense_link_camera_0", "right_realsense_link_camera_0")
OBSERVATION_COLUMNS = ["frame_index", "timestamp", "observation.state"]
PROPRIOCEPTION_DIM = 61
EVAL_TIMEOUT_MULTIPLIER = 1.5


@dataclass(frozen=True)
class _ReleaseLayout:
    """Resolved source, destination, and release paths for one task publication."""

    root: Path
    release: Path
    destination: Path
    instances: Path
    scene_dir: Path
    task_metadata_dir: Path
    history_relative: Path
    history_dir: Path
    prior_relative: Path
    prior_index: Path
    legacy_history: Path
    episodes_path: Path
    observations_path: Path
    catalog_path: Path

    @classmethod
    def build(
        cls,
        source_root: str | Path,
        task_name: str,
        scene_model: str,
        train_count: int,
        total_train: int,
        dataset_root: str | Path | None,
        release_root: str | Path | None,
    ) -> "_ReleaseLayout":
        root = Path(source_root).resolve()
        release = Path(release_root).resolve() if release_root is not None else root
        full_dataset = release / f"memory_bench_{task_name.split('_', 1)[0]}_lerobot"
        destination = Path(dataset_root).resolve() if dataset_root else full_dataset
        instances = release / "memory_bench_task_instances"
        history_relative = Path("task_history") / task_name
        legacy_history = release / "memory_bench_history" / task_name

        if train_count < total_train and destination == full_dataset:
            raise ValueError("Use --dataset-root for a subset; the default directory is for the full training set")
        if (
            root.is_relative_to(destination)
            or release.is_relative_to(destination)
            or any(destination.is_relative_to(p) for p in (instances, legacy_history.parent, root / "replay_shards"))
        ):
            raise ValueError(f"Training destination overlaps evaluation or replay inputs: {destination}")

        task_metadata_dir = Path("metadata") / task_name
        return cls(
            root=root,
            release=release,
            destination=destination,
            instances=instances,
            scene_dir=Path("scenes") / scene_model / "json" / f"{task_name}_instances",
            task_metadata_dir=task_metadata_dir,
            history_relative=history_relative,
            history_dir=instances / history_relative,
            prior_relative=Path("prior_observations") / task_name,
            prior_index=Path("metadata/prior_observations.json"),
            legacy_history=legacy_history,
            episodes_path=task_metadata_dir / "test_episodes.json",
            observations_path=task_metadata_dir / "task_history.json",
            catalog_path=Path("metadata/task.jsonl"),
        )


def _check_video(path: Path, frames: int, fps: int, height: int, width: int) -> bool:
    """Validate video stream metadata and return whether it contains B-frames."""
    with av.open(str(path)) as video:
        (stream,) = video.streams
        if (stream.frames, stream.start_time, stream.average_rate, stream.height, stream.width) != (
            frames,
            0,
            fps,
            height,
            width,
        ):
            raise ValueError(f"Video does not match the declared frame timeline or shape: {path}")
        return stream.codec_context.has_b_frames


def _read_rgb_frame(path: Path, index: int, fps: int) -> np.ndarray:
    """Seek to a preceding keyframe and decode the requested display timestamp."""
    with av.open(str(path)) as video:
        stream = video.streams.video[0]
        timestamp = Fraction(index, fps)
        video.seek(int(timestamp / stream.time_base), stream=stream)
        for frame in video.decode(stream):
            pts_time = frame.pts * stream.time_base
            if pts_time == timestamp:
                return frame.to_ndarray(format="rgb24")
            if pts_time > timestamp:
                break
    raise ValueError(f"Missing frame {index} in {path}")


def _trim_video(source_path: Path, output_path: Path, frame_count: int, *, has_b_frames: bool) -> None:
    """Trim a video to ``[0, frame_count)``, re-encoding losslessly when B-frames reorder packets."""
    # Packet order equals display order without B frames. For reordered inputs,
    # trim decoded frames and encode losslessly to exclude every future frame.
    codec = ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0"] if has_b_frames else ["-c:v", "copy"]
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-i",
            str(source_path),
            "-map",
            "0:v:0",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-frames:v",
            str(frame_count),
            *codec,
            "-movflags",
            "+faststart",
            str(output_path),
        ],
        check=True,
    )


def pack_history_episode(
    shard: Path,
    annotation: dict[str, Any],
    episode_dir: Path,
    frame_count: int,
    *,
    reuse: bool,
) -> dict[str, Any]:
    """Write or verify one history and return paths relative to the published test bundle."""
    public_dir = Path("task_history") / annotation["session_id"] / episode_dir.name
    info = read_json(shard / "meta/info.json")
    fps = info["fps"]
    length = annotation["total_frames"]

    if (info["total_episodes"], info["total_frames"], fps) != (1, length, annotation["fps"]):
        raise ValueError(f"Replay metadata differs from annotation: {shard}")
    if not 0 < frame_count < length:
        raise ValueError(f"Invalid Query boundary {frame_count} for {shard}")

    # pack_single_task consumes one completed episode per replay shard.
    (episode_file,) = (shard / "meta/episodes").glob("chunk-*/file-*.parquet")
    (episode,) = pq.read_table(episode_file).to_pylist()
    if (episode["episode_index"], episode["dataset_from_index"], episode["dataset_to_index"], episode["length"]) != (
        0,
        0,
        length,
        length,
    ):
        raise ValueError(f"Unexpected episode range in {shard}")

    # Slice and validate proprioception + timestamp alignment.
    data_path = shard / info["data_path"].format(
        chunk_index=episode["data/chunk_index"],
        file_index=episode["data/file_index"],
    )
    data = pq.read_table(data_path, columns=OBSERVATION_COLUMNS)
    if len(data) != length:
        raise ValueError(f"Replay table length differs from annotation: {data_path}")
    # Drop source schema metadata (including training-only field descriptions).
    history = data.slice(0, frame_count).replace_schema_metadata(None)
    indices = np.arange(frame_count)
    if not np.array_equal(history["frame_index"].to_numpy(), indices) or not np.allclose(
        history["timestamp"].to_numpy().astype(np.float64) * fps, indices, rtol=1e-6, atol=1e-3
    ):
        raise ValueError(f"History frames and timestamps do not align: {data_path}")
    state_type = history.schema.field("observation.state").type
    if (
        info["features"]["observation.state"]["shape"] != [PROPRIOCEPTION_DIM]
        or getattr(state_type, "list_size", None) != PROPRIOCEPTION_DIM
    ):
        raise ValueError(f"Unexpected R1Pro proprioception layout: {data_path}")

    videos_dir = episode_dir / "videos"
    states_dir = episode_dir / "states"
    if not reuse:
        episode_dir.mkdir()
        videos_dir.mkdir()
        states_dir.mkdir()

    obs_path = states_dir / "observations.parquet"
    if reuse:
        if not pq.read_table(obs_path).equals(history, check_metadata=True):
            raise ValueError(f"Existing observations differ from source history: {obs_path}")
    else:
        pq.write_table(history, obs_path)

    # Export or verify each camera stream up to the Query boundary.
    intrinsics = read_json(shard / "meta/omnigibson.json")["cam_intrinsics"]
    videos = {}
    for camera in CAMERAS:
        key = f"observation.rgb.{camera}"
        prefix = f"videos/{key}"
        video_path = shard / info["video_path"].format(
            video_key=key,
            chunk_index=episode[f"{prefix}/chunk_index"],
            file_index=episode[f"{prefix}/file_index"],
        )
        output = videos_dir / f"{camera}.mp4"
        height, width, _ = info["features"][key]["shape"]
        if episode[f"{prefix}/from_timestamp"] != 0:
            raise ValueError(f"Expected a single episode starting at frame zero: {video_path}")

        has_b_frames = _check_video(video_path, length, fps, height, width)
        if not reuse:
            _trim_video(video_path, output, frame_count, has_b_frames=has_b_frames)
        _check_video(output, frame_count, fps, height, width)

        for frame_idx in (0, frame_count - 1):
            if not np.array_equal(_read_rgb_frame(output, frame_idx, fps), _read_rgb_frame(video_path, frame_idx, fps)):
                raise ValueError(f"History frame {frame_idx} differs from its source: {output}")
        videos[camera] = {
            "path": (public_dir / "videos" / output.name).as_posix(),
            "intrinsics": intrinsics[camera],
        }

    if (
        set(episode_dir.iterdir()) != {videos_dir, states_dir}
        or set(states_dir.iterdir()) != {obs_path}
        or {p.name for p in videos_dir.iterdir()} != {f"{camera}.mp4" for camera in CAMERAS}
    ):
        raise ValueError(f"Unexpected files in public history: {episode_dir}")

    return {
        "num_frames": frame_count,
        "fps": fps,
        "observations": (public_dir / "states" / obs_path.name).as_posix(),
        "videos": videos,
    }


def _verify_training_release(
    destination: Path,
    source_episodes: list[dict[str, Any]],
    shard_inputs: list[tuple[int, Any, Path, set[str]]],
) -> None:
    """Reuse a completed release only if its episode mapping and packed files match the requested split."""
    if read_json(destination / "meta/source_episodes.json") != source_episodes:
        raise FileExistsError(f"Existing training release uses different sources: {destination}")
    for filename in ("meta/stats.json", "meta/omnigibson.json", "meta/tasks.jsonl", "meta/tasks.parquet"):
        if not (destination / filename).is_file():
            raise FileNotFoundError(destination / filename)

    info = read_json(destination / "meta/info.json")
    file_width = max(3, len(str(max(len(shard_inputs) - 1, 0))))
    expected_frames = 0
    for index, (_, _, shard, _) in enumerate(shard_inputs):
        source = read_json(shard / "meta/info.json")
        length = source["total_frames"]

        annotation = read_json(destination / "annotations/task-0000" / f"episode_{index:08d}.json")
        validate_annotations(annotation)

        meta_path = destination / "meta/episodes/chunk-000" / f"file-{index:0{file_width}d}.parquet"
        columns = ["episode_index", "dataset_from_index", "dataset_to_index", "length"]
        (episode,) = pq.read_table(meta_path, columns=columns).to_pylist()
        if [episode[key] for key in columns] != [index, expected_frames, expected_frames + length, length] or (
            annotation["episode_index"],
            annotation["total_frames"],
        ) != (index, length):
            raise ValueError(f"Packed training episode metadata differs from replay shard: {shard}")

        data_file = destination / info["data_path"].format(chunk_index=0, file_index=index)
        if pq.read_metadata(data_file).num_rows != length:
            raise ValueError(f"Training frame count differs from replay shard: {data_file}")

        for key, feature in source["features"].items():
            if feature["dtype"] == "video":
                source_file = shard / source["video_path"].format(video_key=key, chunk_index=0, file_index=0)
                packed_file = destination / info["video_path"].format(video_key=key, chunk_index=0, file_index=index)
                if packed_file.stat().st_size != source_file.stat().st_size:
                    raise ValueError(f"Training video differs from replay shard: {packed_file}")
        expected_frames += length

    if (info["total_episodes"], info["total_frames"]) != (len(source_episodes), expected_frames):
        raise ValueError(f"Existing training release has different totals: {destination}")


def _resolve_existing_history(layout: _ReleaseLayout, task_name: str) -> Path | None:
    """Locate an already-published history directory across current and legacy layouts."""
    candidates = [
        path
        for path in (layout.history_dir, layout.legacy_history, layout.instances / layout.prior_relative)
        if path.exists()
    ]
    if len(candidates) > 1:
        raise FileExistsError(f"Multiple history directories found for {task_name}")
    return candidates[0] if candidates else None


def _stage_test_episode(
    layout: _ReleaseLayout,
    shard: Path,
    recipe: dict[str, Any],
    annotation: dict[str, Any],
    task: Any,
    variant: dict[str, Any],
    episode_id: str,
    episode_metadata: dict[str, Any],
    test_index: int,
    build: Path,
    history_build: Path,
    *,
    reuse_history: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate and stage one test episode's scenes and observation-only history."""
    output = recipe["output"]
    query = annotation["segments"][-1]
    query_frame = output["query_start_frame"]
    if (
        query_frame != query["frames"][0]
        or not annotation["memory_spans"]
        or any(span["query_start_frame"] != query_frame for span in annotation["memory_spans"])
    ):
        raise ValueError(f"Query boundary differs from the replay annotation: {episode_id}")

    test_id = f"episode_{test_index:08d}"
    record: dict[str, Any] = {
        "episode_index": test_index,
        "episode_id": test_id,
        **episode_metadata,
        "scene_model": task.scene_model,
        "query_start_frame": query_frame,
    }

    instance_id = recipe["instance_id"]
    for key, field, suffix in (
        ("replay_scene", "replay_scene_file", "scene"),
        ("query_start", "query_start_scene_file", "query_start"),
    ):
        src = layout.root / output[key]
        if src.name != f"{episode_id}_{suffix}.json":
            raise ValueError(f"Wrong {key} file for {episode_id}: {src}")
        rel_path = layout.scene_dir / f"{test_id}_{suffix}.json"
        record[field] = rel_path.as_posix()

        if key == "query_start":
            scene = read_json(src)
            task_metadata = scene["metadata"]["task"]
            # Composition renames the recorded robot to the common replay robot.
            expected_bindings = {**variant["bindings"]["query"], "agent.n.01_1": scene["robot"]["name"]}
            if task_metadata["inst_to_name"] != expected_bindings:
                raise ValueError(f"Query scene bindings differ from instance {instance_id}")
            if "variant_id" in task_metadata and task_metadata["variant_id"] != variant["variant_id"]:
                raise ValueError(f"Query variant differs from instance {instance_id}")
        shutil.copyfile(src, build / rel_path)

    history_entry = pack_history_episode(
        shard,
        annotation,
        history_build / test_id,
        query_frame,
        reuse=reuse_history,
    )
    return record, history_entry


def _build_catalog_and_legacy_files(
    layout: _ReleaseLayout,
    task: Any,
    train_query_lengths: list[int],
    *,
    is_full_train: bool,
    test_query_lengths: list[int] | None = None,
    explicit_max_steps: int | None = None,
    primary_session: str | None = None,
) -> tuple[str, list[Path], list[Path]]:
    """Build updated ``metadata/task.jsonl`` content and collect matching legacy metadata files."""
    task_name = task.task_name
    catalog_file = layout.instances / layout.catalog_path
    rows = (
        [json.loads(line) for line in catalog_file.read_text().splitlines() if line.strip()]
        if catalog_file.exists()
        else []
    )
    # Older catalogs also stored the two manifest paths, now fixed by task name.
    by_name = {
        row["task_name"]: {
            "task_index": row["task_index"],
            "task_name": row["task_name"],
            "task": row["task"],
            "max_steps": row.get("max_steps"),
        }
        for row in rows
    }
    indices = {row["task_index"] for row in rows}
    if len(by_name) != len(rows) or len(indices) != len(rows):
        raise ValueError(f"Duplicate task name or index in {catalog_file}")

    saved = by_name.get(task_name)
    task_row: dict[str, Any] = {
        "task_index": saved["task_index"] if saved else max(indices, default=-1) + 1,
        "task_name": task_name,
        "task": task.query_instruction,
    }

    # Flat manifests belong to the task named in the old single-task release.
    flat_metadata = layout.instances / "metadata"
    old_episodes = flat_metadata / "instances.json"
    flat_manifests = [
        p
        for p in (old_episodes, flat_metadata / "test_episodes.json")
        if p.is_file() and read_json(p)["task_name"] == task_name
    ]
    legacy_files = list(flat_manifests)

    settings_path = flat_metadata / "evaluation.json"
    saved_budget = saved["max_steps"] if saved else None
    if settings_path.is_file():
        settings = read_json(settings_path)
        if settings["task_name"] == task_name:
            legacy_files.append(settings_path)
            if saved_budget is not None and saved_budget != settings["max_steps"]:
                raise FileExistsError(f"Existing evaluation budgets differ for {task_name}")
            saved_budget = settings["max_steps"]

    task_row["max_steps"] = saved_budget
    if is_full_train and train_query_lengths:
        task_row["max_steps"] = math.ceil(
            EVAL_TIMEOUT_MULTIPLIER * sum(train_query_lengths) / len(train_query_lengths)
        )
    elif explicit_max_steps is not None:
        task_row["max_steps"] = int(explicit_max_steps)
    elif task_row["max_steps"] is None:
        if primary_session and primary_session in by_name and by_name[primary_session].get("max_steps") is not None:
            task_row["max_steps"] = by_name[primary_session]["max_steps"]
        elif test_query_lengths:
            task_row["max_steps"] = math.ceil(
                EVAL_TIMEOUT_MULTIPLIER * sum(test_query_lengths) / len(test_query_lengths)
            )
    if (saved and saved["task"] != task.query_instruction) or (
        saved_budget is not None and saved_budget != task_row["max_steps"]
    ):
        raise FileExistsError(f"Existing evaluation settings differ for {task_name}")

    by_name[task_name] = task_row
    catalog_text = "".join(json.dumps(row) + "\n" for row in by_name.values())
    return catalog_text, flat_manifests, legacy_files


def _verify_existing_test_release(
    layout: _ReleaseLayout,
    build: Path,
    flat_manifests: list[Path],
    meta: dict[str, Any],
    index: dict[str, Any],
    test_records: list[dict[str, Any]],
    history_build: Path,
    histories: dict[str, Any],
    *,
    reuse_history: bool,
) -> list[Path]:
    """Verify any already-published test artifacts match the newly staged build and return legacy index files."""
    flat_metadata = layout.instances / "metadata"
    old_episodes = flat_metadata / "instances.json"
    old_index = history_build / "index.json"

    for manifest in (*flat_manifests, layout.instances / layout.episodes_path):
        if not manifest.exists():
            continue
        previous = read_json(manifest)
        for row, expected_row in zip(previous["instances"], test_records):
            if manifest == old_episodes:
                row.pop("source_episode_id", None)
                row.pop("instance_id", None)
            # Backfill missing fields only. The full comparison also checks episode identity and order.
            for field in ("variant_id", "segment_order"):
                row.setdefault(field, expected_row[field])
        if previous != meta:
            raise FileExistsError(f"Existing test episodes differ from the frozen release: {manifest}")

    published_scenes = layout.instances / layout.scene_dir
    if published_scenes.exists():
        expected_names = {p.name for p in (build / layout.scene_dir).iterdir()}
        if expected_names != {p.name for p in published_scenes.iterdir()} or any(
            not filecmp.cmp(build / layout.scene_dir / name, published_scenes / name, shallow=False)
            for name in expected_names
        ):
            raise FileExistsError(f"Existing test scenes differ from the frozen release: {published_scenes}")

    history_indices = [layout.instances / layout.observations_path]
    old_indices = [(old_index, Path("."))]
    extra_legacy_files: list[Path] = []
    if flat_manifests:
        history_indices.append(flat_metadata / "task_history.json")
        old_indices.append((layout.instances / layout.prior_index, layout.prior_relative))
        extra_legacy_files.extend([flat_metadata / "task_history.json", layout.instances / layout.prior_index])

    for path in history_indices:
        if path.exists() and read_json(path) != index:
            raise FileExistsError(f"Existing observation index differs from the frozen release: {path}")
    for path, base in old_indices:
        if not path.exists():
            continue
        previous = read_json(path)
        for episode in previous["episodes"].values():
            states = Path(episode["observations"]).relative_to(base)
            episode["observations"] = (layout.history_relative / states).as_posix()
            for stream in episode["videos"].values():
                video = Path(stream["path"]).relative_to(base)
                stream["path"] = (layout.history_relative / video).as_posix()
        if previous != index:
            raise FileExistsError(f"Existing observation index differs from the frozen release: {path}")

    if reuse_history:
        if {p.name for p in history_build.iterdir() if p != old_index} != set(histories):
            raise FileExistsError(f"Existing test history differs from the frozen release: {history_build}")

    return extra_legacy_files


def _remap_stats(stats, frame_offset, episode_offset, task_index):
    """Translate index statistics, including quantiles, without resampling observations."""
    stats = deepcopy(stats)
    for key, offset in (("index", frame_offset), ("episode_index", episode_offset), ("task_index", task_index)):
        for statistic, values in stats[key].items():
            values = np.asarray(values)
            if statistic == "count":
                pass
            elif key == "task_index":
                values = np.full_like(values, 0 if statistic == "std" else task_index)
            elif statistic != "std":
                values = values + offset
            stats[key][statistic] = values
    return stats


def pack_shards(tasks, shard_inputs, destination, *, overwrite=False, source_episodes=None):
    """Merge the specified completed shards using the supplied output task ordering."""
    for _, _, root, _ in shard_inputs:
        if root.resolve().is_relative_to(destination.resolve()) or destination.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Dataset destination overlaps replay sources: {destination}")

    sources = []
    for task_index, task, root, expected_ids in shard_inputs:
        marker = root / "complete.json"
        if not marker.is_file():
            raise ValueError(f"Incomplete replay shard (missing complete.json): {root}")
        completion = json.loads(marker.read_text())
        if completion["session_id"] != task.task_name:
            raise ValueError(f"Completion marker session differs from shard: {root}")
        info = json.loads((root / "meta/info.json").read_text())
        if info["codebase_version"] != "v3.0":
            raise ValueError(f"Expected LeRobot v3.0 shard: {root}")
        source_tasks = pd.read_parquet(root / "meta/tasks.parquet")
        if list(source_tasks.index) != [task.query_instruction] or source_tasks["task_index"].tolist() != [0]:
            raise ValueError(f"Shard must contain only its registered Query instruction: {root}")
        episode_ids = completion["episode_ids"]
        if not episode_ids or len(set(episode_ids)) != len(episode_ids) or len(episode_ids) != info["total_episodes"]:
            raise ValueError(f"Completion marker episode count differs from shard: {root}")
        if expected_ids is not None and set(episode_ids) != expected_ids:
            raise ValueError(f"Manifest episode coverage differs from completed shard: {root}")
        annotations = {}
        for episode_id in episode_ids:
            if Path(episode_id).name != episode_id:
                raise ValueError(f"Invalid source episode ID: {episode_id}")
            annotation = json.loads((root / "annotations" / f"{episode_id}.json").read_text())
            validate_annotations(annotation)
            if (annotation["session_id"], annotation["episode_id"], annotation["task"], annotation["fps"]) != (
                task.task_name,
                episode_id,
                task.query_instruction,
                info["fps"],
            ):
                raise ValueError(f"Annotation identity or Query instruction differs from shard: {episode_id}")
            index = annotation["episode_index"]
            if index in annotations:
                raise ValueError(f"Duplicate annotation episode index in {root}")
            annotations[index] = annotation
        if set(annotations) != set(range(info["total_episodes"])):
            raise ValueError(f"Annotation episode indices differ from shard: {root}")
        if {path.stem for path in (root / "annotations").glob("*.json")} != set(episode_ids):
            raise ValueError(f"Completion marker differs from annotation inventory: {root}")
        omni = json.loads((root / "meta/omnigibson.json").read_text())
        if not omni["cam_intrinsics"] or not omni["omnigibson_git_hash"]:
            raise ValueError(f"Missing camera intrinsics or simulator revision: {root}")
        if sources:
            first = sources[0]
            if (info["fps"], info["robot_type"]) != (first["info"]["fps"], first["info"]["robot_type"]):
                raise ValueError(f"Shard fps or robot_type differs: {root}")
            if not features_equal_for_merge(first["info"]["features"], info["features"]):
                raise ValueError(f"Shard feature schemas differ: {root}")
            comparable = dict(omni)
            if source_episodes is not None:
                # The single-task release records the verified revision of every input episode.
                comparable["omnigibson_git_hash"] = first["omni"]["omnigibson_git_hash"]
            if comparable != first["omni"]:
                raise ValueError(f"Shard camera intrinsics or simulator revision differs: {root}")
        sources.append(dict(root=root, info=info, annotations=annotations, omni=omni, task_index=task_index))

    info = deepcopy(sources[0]["info"])
    video_keys = [key for key, feature in info["features"].items() if feature["dtype"] == "video"]
    for key in video_keys:
        # Encoder settings may differ while the stored pixels and video schemas agree.
        for setting in VIDEO_ENCODER_INFO_KEYS:
            values = [source["info"]["features"][key]["info"].get(setting) for source in sources]
            if any(value != values[0] for value in values[1:]):
                info["features"][key]["info"][setting] = {} if setting == "video.extra_options" else None

    # The reader sorts filenames lexically. Widen every file number together
    # when flattening more than 1,000 files into a single MB task chunk.
    directories = ("data", "meta/episodes", *(f"videos/{key}" for key in video_keys))
    largest_chunk = max(
        sum(
            sum(1 for _ in (source["root"] / directory).glob("chunk-*/file-*"))
            for source in sources
            if source["task_index"] == task_index
        )
        for task_index in {source["task_index"] for source in sources}
        for directory in directories
    )
    file_width = max(3, len(str(largest_chunk - 1)))
    data_path, episodes_path, video_path = (
        pattern.replace("{file_index:03d}", f"{{file_index:0{file_width}d}}")
        for pattern in (DEFAULT_DATA_PATH, DEFAULT_EPISODES_PATH, DEFAULT_VIDEO_PATH)
    )

    frame_offset = episode_offset = 0
    source_stats = []
    data_schema = episode_schema = None
    file_counts = {}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".lerobot-pack-", dir=destination.parent) as temporary:
        build = Path(temporary) / "lerobot"
        (build / "meta").mkdir(parents=True)
        for source in sources:
            root, task_index = source["root"], source["task_index"]
            file_maps = {}
            for name, directory, pattern in (
                ("data", "data", data_path),
                ("meta/episodes", "meta/episodes", episodes_path),
                *((f"videos/{key}", f"videos/{key}", video_path) for key in video_keys),
            ):
                suffix = ".mp4" if name.startswith("videos/") else ".parquet"
                paths = sorted(
                    (root / directory).glob(f"chunk-*/file-*{suffix}"),
                    key=lambda path: (
                        int(path.parent.name.removeprefix("chunk-")),
                        int(path.stem.removeprefix("file-")),
                    ),
                )
                if not paths:
                    raise ValueError(f"Missing shard files: {root / directory}")
                first_file_index = file_counts.get((task_index, name), 0)
                file_counts[task_index, name] = first_file_index + len(paths)
                info["chunks_size"] = max(info["chunks_size"], first_file_index + len(paths))
                file_maps[name] = {}
                for file_index, path in enumerate(paths, start=first_file_index):
                    pair = (int(path.parent.name.removeprefix("chunk-")), int(path.stem.removeprefix("file-")))
                    relative = pattern.format(chunk_index=task_index, file_index=file_index, video_key=name[7:])
                    file_maps[name][pair] = (file_index, path, build / relative)

            seen_frames = 0
            for _, path, target in file_maps["data"].values():
                table = pq.read_table(path)
                if data_schema is None:
                    data_schema = table.schema
                elif not data_schema.equals(table.schema):
                    # Hugging Face cache fingerprints differ between valid shards.
                    # Compare fields here and retain each file's schema metadata below.
                    raise ValueError(f"Arrow data schemas differ: {path}")
                indices = table["index"].to_numpy()
                if not np.array_equal(indices, np.arange(seen_frames, seen_frames + len(table))):
                    raise ValueError(f"Shard frame indices are not consecutive: {path}")
                if not np.all(table["task_index"].to_numpy() == 0):
                    raise ValueError(f"Shard frame task indices differ from Query task: {path}")
                for key, offset in (("index", frame_offset), ("episode_index", episode_offset)):
                    column = table.schema.get_field_index(key)
                    values = pc.add(table[key], pa.scalar(offset, type=table[key].type))
                    table = table.set_column(column, table.schema.field(column), values)
                column = table.schema.get_field_index("task_index")
                table = table.set_column(
                    column,
                    table.schema.field(column),
                    pa.array([task_index] * len(table), type=table["task_index"].type),
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                pq.write_table(table, target)
                seen_frames += len(table)
            if seen_frames != source["info"]["total_frames"]:
                raise ValueError(f"Shard frame count differs from metadata: {root}")

            for key in video_keys:
                for _, path, target in file_maps[f"videos/{key}"].values():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)

            seen_episodes = set()
            for meta_file_index, path, target in file_maps["meta/episodes"].values():
                table = pq.read_table(path)
                if episode_schema is None:
                    episode_schema = table.schema
                elif not episode_schema.equals(table.schema):
                    raise ValueError(f"Arrow episode schemas differ: {path}")
                rows = table.to_pylist()
                for row in rows:
                    local_index = row["episode_index"]
                    if local_index in seen_episodes or local_index not in source["annotations"]:
                        raise ValueError(f"Invalid shard episode index: {path}: {local_index}")
                    seen_episodes.add(local_index)
                    annotation = deepcopy(source["annotations"][local_index])
                    if row["length"] != annotation["total_frames"] or row["tasks"] != [
                        tasks[task_index].query_instruction
                    ]:
                        raise ValueError(f"Episode metadata differs from annotation: {path}: {local_index}")
                    for name in ("data", *(f"videos/{key}" for key in video_keys)):
                        pair = (row[f"{name}/chunk_index"], row[f"{name}/file_index"])
                        row[f"{name}/chunk_index"] = task_index
                        row[f"{name}/file_index"] = file_maps[name][pair][0]
                    row["meta/episodes/chunk_index"] = task_index
                    row["meta/episodes/file_index"] = meta_file_index
                    row["episode_index"] += episode_offset
                    row["dataset_from_index"] += frame_offset
                    row["dataset_to_index"] += frame_offset
                    episode_stats = {}
                    for column, values in row.items():
                        if column.startswith("stats/"):
                            _, key, statistic = column.split("/")
                            episode_stats.setdefault(key, {})[statistic] = values
                    remapped = _remap_stats(episode_stats, frame_offset, episode_offset, task_index)
                    for key, statistics in remapped.items():
                        for statistic, values in statistics.items():
                            row[f"stats/{key}/{statistic}"] = np.asarray(values).tolist()
                    annotation.update(episode_index=row["episode_index"], task_index=task_index)
                    if source_episodes is not None:
                        del annotation["episode_id"], annotation["instance_id"]
                    annotation_path = (
                        build / "annotations" / f"task-{task_index:04d}" / f"episode_{row['episode_index']:08d}.json"
                    )
                    annotation_path.parent.mkdir(parents=True, exist_ok=True)
                    annotation_path.write_text(json.dumps(annotation, indent=2) + "\n")
                target.parent.mkdir(parents=True, exist_ok=True)
                pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), target)
            if seen_episodes != set(source["annotations"]):
                raise ValueError(f"Episode metadata count differs from completion marker: {root}")
            source_stats.append(_remap_stats(load_stats(root), frame_offset, episode_offset, task_index))
            frame_offset += source["info"]["total_frames"]
            episode_offset += source["info"]["total_episodes"]

        info.update(
            total_episodes=episode_offset,
            total_frames=frame_offset,
            total_tasks=len(tasks),
            splits={"train": f"0:{episode_offset}"},
            data_path=data_path,
            video_path=video_path if video_keys else None,
        )
        (build / "meta/info.json").write_text(json.dumps(info, indent=2) + "\n")
        omni = dict(sources[0]["omni"])
        if source_episodes is not None:
            actual = [
                (a["episode_id"], s["omni"]["omnigibson_git_hash"])
                for s in sources for a in sorted(s["annotations"].values(), key=lambda a: a["episode_index"])
            ]
            expected = [(r["episode_id"], r["omnigibson_git_hash"]) for r in source_episodes]
            if actual != expected:
                raise ValueError("Packed episode order or simulator revisions differ from the source list")
            revisions = sorted({revision for _, revision in actual})
            if len(revisions) > 1:
                omni["omnigibson_git_hash"] = None
                omni["omnigibson_git_hashes"] = revisions
            (build / "meta/source_episodes.json").write_text(json.dumps(source_episodes, indent=2) + "\n")
        (build / "meta/omnigibson.json").write_text(json.dumps(omni, indent=2) + "\n")
        write_tasks(
            pd.DataFrame(
                {"task_index": range(len(tasks))}, index=pd.Index([task.query_instruction for task in tasks], name="task")
            ),
            build,
        )
        (build / "meta/tasks.jsonl").write_text(
            "".join(
                json.dumps({"task_index": index, "task_name": task.task_name, "task": task.query_instruction}) + "\n"
                for index, task in enumerate(tasks)
            )
        )
        write_stats(aggregate_stats(source_stats), build)

        # Build failures leave the current published dataset intact. Restore it if publication fails.
        previous = Path(temporary) / "previous"
        if destination.exists():
            if not overwrite:
                raise FileExistsError(f"Dataset appeared during packing: {destination}")
            destination.rename(previous)
        try:
            build.rename(destination)
        except OSError:
            if previous.exists():
                previous.rename(destination)
            raise
    return destination


def pack_single_task(
    source_root: str | Path,
    train_count: int | None = None,
    dataset_root: str | Path | None = None,
    split_path: str | Path = SPLIT,
    release_root: str | Path | None = None,
    max_steps: int | None = None,
) -> tuple[Path | None, Path]:
    split = read_json(split_path)
    task = get_task(split["task_name"])
    task_name = task.task_name

    train, test, reserve = (split[name] for name in ("train", "test", "reserve"))
    all_ids = train + test + reserve
    if len(set(all_ids)) != len(all_ids):
        raise ValueError("Episode IDs must be unique across the train, test and reserve sets")
    is_test_only = len(train) == 0
    if train_count is None:
        train_count = len(train)
    if is_test_only:
        if train_count != 0 or not test:
            raise ValueError("Test-only split requires train_count == 0 and at least one test episode")
    elif train != sorted(train) or not 1 <= train_count <= len(train):
        raise ValueError(f"Expected sorted training IDs and a train count between 1 and {len(train)}")

    layout = _ReleaseLayout.build(
        source_root=source_root,
        task_name=task_name,
        scene_model=task.scene_model,
        train_count=train_count,
        total_train=len(train),
        dataset_root=dataset_root,
        release_root=release_root,
    )

    assignment = read_json(layout.root / "sessions" / task_name / "variant_assignments.json")
    variants = {v["instance_id"]: v for v in assignment["instances"]}
    train_set = set(train)

    shard_inputs: list[tuple[int, Any, Path, set[str]]] = []
    source_episodes: list[dict[str, Any]] = []
    test_records: list[dict[str, Any]] = []
    histories: dict[str, Any] = {}
    train_query_lengths: list[int] = []
    test_query_lengths: list[int] = []
    seen_instances: set[int] = set()

    layout.release.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        # Serialize publication to the shared catalog, including task index allocation.
        lock_fd = os.open(layout.release, os.O_RDONLY)
        stack.callback(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".memory-bench-pack-", dir=layout.release)))
        existing_history = _resolve_existing_history(layout, task_name)
        reuse_history = existing_history is not None

        build = tmp / layout.instances.name
        history_build = existing_history if existing_history is not None else tmp / task_name
        if not reuse_history:
            history_build.mkdir()
        (build / layout.scene_dir).mkdir(parents=True)
        (build / layout.task_metadata_dir).mkdir(parents=True)

        # Validate every split episode and separate training shards from staged test artifacts.
        for number in train[:train_count] + test:
            episode_id = f"episode_{number:08d}"
            shard = layout.root / "replay_shards" / task_name / episode_id
            completion = read_json(shard / "complete.json")
            recipe = read_json(layout.root / "recipes" / task_name / f"{episode_id}.json")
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

            query = annotation["segments"][-1]
            if query["role"] != "query_task" or query["frames"][1] != annotation["total_frames"]:
                raise ValueError(f"Expected a terminal Query in {episode_id}")

            revision = read_json(shard / "meta/omnigibson.json")["omnigibson_git_hash"]
            if revision not in split["verified_replay_revisions"]:
                raise ValueError(f"Unreviewed simulator revision for {episode_id}: {revision}")

            episode_metadata = {
                "variant_id": variant["variant_id"],
                "segment_order": [s["id"] for s in annotation["segments"] if s["role"] != "bridge_task"],
            }
            if number in train_set:
                train_query_lengths.append(query["frames"][1] - query["frames"][0])
                source_episodes.append(
                    {
                        "instance_id": instance_id,
                        **episode_metadata,
                        "episode_id": episode_id,
                        "episode_index": len(source_episodes),
                        "omnigibson_git_hash": revision,
                    }
                )
                shard_inputs.append((0, task, shard, {episode_id}))
                continue

            test_index = max(TEST_START_INDEX, len(train)) + len(test_records)
            record, history_entry = _stage_test_episode(
                layout=layout,
                shard=shard,
                recipe=recipe,
                annotation=annotation,
                task=task,
                variant=variant,
                episode_id=episode_id,
                episode_metadata=episode_metadata,
                test_index=test_index,
                build=build,
                history_build=history_build,
                reuse_history=reuse_history,
            )
            test_query_lengths.append(query["frames"][1] - query["frames"][0])
            test_records.append(record)
            histories[record["episode_id"]] = history_entry

        # Stage test manifests and updated catalog, then verify against any existing published release.
        meta = {
            "task_name": task_name,
            "path_base": "memory_bench_task_instances/",
            "fields": {
                "replay_scene_file": "Full scene used with the composed trajectory to replay the episode from its start.",
                "query_start_scene_file": "World state immediately before the expert's first Query action.",
            },
            "instances": test_records,
        }
        index = {"episodes": histories}
        (build / layout.episodes_path).write_text(json.dumps(meta, indent=2) + "\n")
        (build / layout.observations_path).write_text(json.dumps(index, indent=2) + "\n")

        explicit_budget = max_steps if max_steps is not None else split.get("max_steps")
        catalog_text, flat_manifests, legacy_files = _build_catalog_and_legacy_files(
            layout,
            task,
            train_query_lengths,
            is_full_train=(not is_test_only and train_count == len(train)),
            test_query_lengths=test_query_lengths,
            explicit_max_steps=explicit_budget,
            primary_session=split.get("primary_session"),
        )
        (build / layout.catalog_path).write_text(catalog_text)

        legacy_files.extend(
            _verify_existing_test_release(
                layout=layout,
                build=build,
                flat_manifests=flat_manifests,
                meta=meta,
                index=index,
                test_records=test_records,
                history_build=history_build,
                histories=histories,
                reuse_history=reuse_history,
            )
        )

        # Publish training dataset and test artifacts atomically (catalog last).
        if not is_test_only:
            if layout.destination.exists():
                _verify_training_release(layout.destination, source_episodes, shard_inputs)
            else:
                pack_shards([task], shard_inputs, layout.destination, source_episodes=source_episodes)

        if history_build != layout.history_dir:
            layout.history_dir.parent.mkdir(parents=True, exist_ok=True)
            history_build.rename(layout.history_dir)

        published_scenes = layout.instances / layout.scene_dir
        if not published_scenes.exists():
            published_scenes.parent.mkdir(parents=True, exist_ok=True)
            (build / layout.scene_dir).rename(published_scenes)

        (layout.instances / layout.task_metadata_dir).mkdir(parents=True, exist_ok=True)
        for rel_path in (layout.episodes_path, layout.observations_path, layout.catalog_path):
            target = layout.instances / rel_path
            if not target.exists() or not filecmp.cmp(build / rel_path, target, shallow=False):
                (build / rel_path).replace(target)

        for path in reversed(legacy_files):
            path.unlink(missing_ok=True)
        (layout.history_dir / "index.json").unlink(missing_ok=True)
        for parent in (layout.legacy_history.parent, layout.instances / layout.prior_relative.parent):
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()

    # Preserve the Python return contract for existing callers.
    return (None if is_test_only else layout.destination), layout.instances


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=REPO / "outputs/memory_bench_mb001_final")
    parser.add_argument("--split", type=Path, default=SPLIT, help="Frozen train/test/reserve split for the task")
    parser.add_argument("--release-root", type=Path, help="Destination for this task's release (default: source root)")
    parser.add_argument("--train-count", type=int, help="Number of training episodes to pack (default: all in split)")
    parser.add_argument("--dataset-root", type=Path, help="Training output directory (required for a subset)")
    parser.add_argument("--max-steps", type=int, help="Explicit evaluation step budget (for test-only releases without a training split)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    for path in pack_single_task(
        args.source_root, args.train_count, args.dataset_root, args.split, args.release_root, args.max_steps
    ):
        if path is not None:
            print(path)


if __name__ == "__main__":
    main()
