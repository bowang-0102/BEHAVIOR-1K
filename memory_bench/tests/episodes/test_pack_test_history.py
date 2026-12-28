import json
import subprocess

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from memory_bench.episodes.pack_single_task import (
    CAMERAS,
    OBSERVATION_COLUMNS,
    _ReleaseLayout,
    pack_history_episode,
)


@pytest.mark.parametrize("bframes", [0, 2])
def test_history_ends_before_query_and_contains_only_observations(tmp_path, bframes):
    shard = tmp_path / "source"
    (shard / "meta/episodes/chunk-000").mkdir(parents=True)
    total, boundary, fps = 15, 11, 10
    frame = np.arange(total)
    obs = pa.table({
        "frame_index": frame,
        "timestamp": frame.astype(np.float32) / fps,
        "observation.state": pa.array([[float(i)] * 61 for i in frame], type=pa.list_(pa.float32(), 61)),
        "action": frame,
    }).replace_schema_metadata({b"private": b"training-only"})
    pq.write_table(obs, shard / "data.parquet")
    row = {"episode_index": 0, "dataset_from_index": 0, "dataset_to_index": total, "length": total,
           "data/chunk_index": 0, "data/file_index": 0}
    features = {"observation.state": {"shape": [61]}}
    intrinsics = {}
    for camera in CAMERAS:
        key = f"observation.rgb.{camera}"
        features[key] = {"shape": [64, 64, 3]}
        intrinsics[camera] = [[50, 0, 32], [0, 50, 32], [0, 0, 1]]
        row.update({f"videos/{key}/chunk_index": 0, f"videos/{key}/file_index": 0,
                    f"videos/{key}/from_timestamp": 0})
        video = shard / f"{key}.mp4"
        if camera == CAMERAS[0]:
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=64x64:rate={fps}",
                 "-frames:v", str(total), "-c:v", "libx264", "-threads", "1", "-bf", str(bframes), str(video)],
                check=True,
            )
        else:
            video.hardlink_to(shard / f"observation.rgb.{CAMERAS[0]}.mp4")

    pq.write_table(pa.Table.from_pylist([row]), shard / "meta/episodes/chunk-000/file-000.parquet")
    (shard / "meta/info.json").write_text(json.dumps({
        "total_episodes": 1, "total_frames": total, "fps": fps, "data_path": "data.parquet",
        "video_path": "{video_key}.mp4", "features": features,
    }))
    (shard / "meta/omnigibson.json").write_text(json.dumps({"cam_intrinsics": intrinsics}))

    annotation = {"session_id": "test_task", "total_frames": total, "fps": fps}
    task_dir = tmp_path / "histories/test_task"
    task_dir.mkdir(parents=True)
    dest = task_dir / "episode_00000100"
    index = pack_history_episode(shard, annotation, dest, boundary, reuse=False)
    assert index == pack_history_episode(shard, annotation, dest, boundary, reuse=True)
    assert set(dest.iterdir()) == {dest / "states.parquet", dest / "videos"}
    assert index["states"] == f"histories/test_task/{dest.name}/states.parquet"
    history = pq.read_table(tmp_path / index["states"])
    assert history.equals(obs.select(OBSERVATION_COLUMNS).slice(0, boundary))
    assert history.schema.metadata is None
    for camera, stream in index["videos"].items():
        assert stream["path"] == f"histories/test_task/{dest.name}/videos/{camera}.mp4"
        video = tmp_path / stream["path"]
        # Independently decode every display frame, including a cut inside a GOP.
        decode = ["ffmpeg", "-v", "error", "-i"]
        raw = ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-threads", "1", "-"]
        actual = subprocess.check_output([*decode, str(video), *raw])
        expected = subprocess.check_output([
            *decode, str(shard / f"observation.rgb.{camera}.mp4"), "-frames:v", str(boundary), *raw,
        ])
        assert actual == expected
    (dest / "private.json").write_text("{}")
    with pytest.raises(ValueError, match="Unexpected files"):
        pack_history_episode(shard, annotation, dest, boundary, reuse=True)


def _write_minimal_obs_shard(shard, table, total=10, fps=10):
    (shard / "meta/episodes/chunk-000").mkdir(parents=True, exist_ok=True)
    pq.write_table(table, shard / "data.parquet")
    row = {
        "episode_index": 0,
        "dataset_from_index": 0,
        "dataset_to_index": total,
        "length": total,
        "data/chunk_index": 0,
        "data/file_index": 0,
    }
    pq.write_table(pa.Table.from_pylist([row]), shard / "meta/episodes/chunk-000/file-000.parquet")
    (shard / "meta/info.json").write_text(json.dumps({
        "total_episodes": 1,
        "total_frames": total,
        "fps": fps,
        "data_path": "data.parquet",
        "video_path": "{video_key}.mp4",
        "features": {"observation.state": {"shape": [61]}},
    }))


def test_history_rejects_drifted_timestamps_and_variable_length_state(tmp_path):
    total, boundary, fps = 10, 6, 10
    frame = np.arange(total)
    annotation = {"session_id": "test_task", "total_frames": total, "fps": fps}

    drifted_shard = tmp_path / "drifted"
    drifted_table = pa.table({
        "frame_index": frame,
        "timestamp": (frame.astype(np.float32) + 0.2) / fps,
        "observation.state": pa.array([[float(i)] * 61 for i in frame], type=pa.list_(pa.float32(), 61)),
    })
    _write_minimal_obs_shard(drifted_shard, drifted_table, total=total, fps=fps)
    with pytest.raises(ValueError, match="timestamps do not align"):
        pack_history_episode(drifted_shard, annotation, tmp_path / "out_drifted", boundary, reuse=False)

    varlen_shard = tmp_path / "varlen"
    varlen_table = pa.table({
        "frame_index": frame,
        "timestamp": frame.astype(np.float32) / fps,
        "observation.state": pa.array([[float(i)] * 61 for i in frame], type=pa.list_(pa.float32())),
    })
    _write_minimal_obs_shard(varlen_shard, varlen_table, total=total, fps=fps)
    with pytest.raises(ValueError, match="proprioception layout"):
        pack_history_episode(varlen_shard, annotation, tmp_path / "out_varlen", boundary, reuse=False)


def test_release_layout_uses_memory_bench_eval_and_rejects_overlap(tmp_path):
    task_name = "mb001_test_task"
    release_root = tmp_path / "release"
    layout = _ReleaseLayout.build(
        source_root=tmp_path / "src",
        task_name=task_name,
        train_count=1,
        total_train=1,
        dataset_root=None,
        release_root=release_root,
    )
    assert layout.eval_root == (release_root / "memory_bench_eval").resolve()
    assert layout.scene_dir == layout.annotation_dir.parent.parent / "scenes" / task_name
    assert layout.history_dir == layout.eval_root / "histories" / task_name
    assert layout.episodes_path.as_posix() == f"meta/episodes/{task_name}.json"
    assert layout.catalog_path.as_posix() == "meta/tasks.jsonl"
    assert layout.info_path.as_posix() == "meta/info.json"

    with pytest.raises(ValueError, match="overlaps evaluation"):
        _ReleaseLayout.build(
            source_root=tmp_path / "src",
            task_name=task_name,
            train_count=1,
            total_train=1,
            dataset_root=release_root / "memory_bench_eval" / "nested",
            release_root=release_root,
        )
