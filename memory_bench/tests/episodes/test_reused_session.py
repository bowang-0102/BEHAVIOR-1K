"""Tests for cross-session recording reuse, validation, composition, and test-only packing."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import h5py
import numpy as np
import pytest
import yaml
from datasets import config as datasets_config
from lerobot.configs.video import VideoEncoderConfig
from lerobot.datasets import LeRobotDataset

from memory_bench.collection.prepare_reused_session import prepare_reused_session
from memory_bench.episodes.build_episodes import build_episode
from memory_bench.episodes.compose_episodes import compose_episode
from memory_bench.episodes.pack_single_task import CAMERAS, PROPRIOCEPTION_DIM, pack_single_task
from memory_bench.eval.dataset import EvaluationDataset
from memory_bench.session import Session
from memory_bench.tasks import COMPOSED_TASKS, TASKS, get_task
from memory_bench.tasks.base_task import MemoryTask
from memory_bench.tests.helpers import make_scene_snapshot, write_recording
from memory_bench.utils.episode.recipe import episode_annotations, validate_annotations
from memory_bench.utils.scene.instances import build_instance_tro, prepared_scene
from memory_bench.utils.scene.state import read_json, scene_objects, write_json, write_json_atomic

REUSED_CONFIGS = [
    "mb008_interleaved_put_away_mug_and_tissue_box.yaml",
    "mb009_interleaved_place_gaming_controller.yaml",
    "mb010_nested_retrieve_bottle_of_milk.yaml",
    "mb011_nested_place_radio_by_previous_state.yaml",
]


@pytest.mark.parametrize("config_name", REUSED_CONFIGS)
def test_reused_session_configs_validate_and_resolve_tasks(tmp_path, config_name):
    raw = yaml.safe_load((Path("memory_bench/configs") / config_name).read_text())
    raw["paths"] = {k: str(tmp_path) for k in raw["paths"]}
    cfg_path = tmp_path / config_name
    cfg_path.write_text(yaml.safe_dump(raw))

    session = Session.load(cfg_path)
    assert session.is_reused
    assert session.session_id == Path(config_name).stem == session.task.task_name
    assert session.external_ids
    assert session.benchmark["split"] == "test_only"
    assert get_task(session.session_id) is COMPOSED_TASKS[session.session_id]
    for order in session.composition["task_orders"]:
        assert session.segments[order[-2]]["role"] != "key_task", f"Key directly before query in {order}"


def test_reused_session_rejects_room_overlap_and_bad_dependencies(tmp_path):
    raw = yaml.safe_load(Path("memory_bench/configs/mb008_interleaved_put_away_mug_and_tissue_box.yaml").read_text())
    raw["paths"] = {k: str(tmp_path) for k in raw["paths"]}

    # 1. Room collision with memory_room
    bad_room = deepcopy(raw)
    bad_room["segments"]["mb002_k1"]["room_id"] = "living_room_0"
    p1 = tmp_path / "bad_room.yaml"
    p1.write_text(yaml.safe_dump(bad_room))
    with pytest.raises(ValueError, match="distinct room instances"):
        Session.load(p1)

    # 2. Cross-session dependency
    bad_dep = deepcopy(raw)
    bad_dep["segments"]["mb002_k1"]["depends_on"] = ["mb006_k1"]
    bad_dep["composition"]["task_orders"] = [["mb006_k1", "key_1", "mb002_k1", "mb006_k2", "key_2", "query"]]
    p2 = tmp_path / "bad_dep.yaml"
    p2.write_text(yaml.safe_dump(bad_dep))
    with pytest.raises(ValueError, match="outside mb002"):
        Session.load(p2)

    # 3. Order violating external dependency (k2 before k1)
    bad_order = deepcopy(raw)
    bad_order["composition"]["task_orders"] = [
        ["mb006_k2", "key_1", "mb002_k1", "mb006_k1", "key_2", "query"]
    ]
    p3 = tmp_path / "bad_order.yaml"
    p3.write_text(yaml.safe_dump(bad_order))
    with pytest.raises(ValueError, match="Unmet dependency"):
        Session.load(p3)

    # 4. Missing test_only split flag
    bad_split = deepcopy(raw)
    bad_split["benchmark"]["split"] = "train_test"
    p4 = tmp_path / "bad_split.yaml"
    p4.write_text(yaml.safe_dump(bad_split))
    with pytest.raises(ValueError, match="test_only"):
        Session.load(p4)


def _make_task(task_name, room_type, key_act, query_act, item_role, furn_role, item_name, furn_name):
    roles = (item_role, furn_role)
    usage = {k: roles for k in ("used", "read", "write", "protected")}
    return MemoryTask(
        task_name=task_name,
        scene_model="house_double_floor_lower",
        room_types=(room_type,),
        whitelist={},
        key_activities=(key_act,),
        intervent_activities=(),
        query_activity=query_act,
        query_instruction=f"Complete {query_act}.",
        key_instructions={"A": {key_act: f"Do {key_act}."}},
        variants={"A": {furn_role: furn_name}},
        object_usage={key_act: usage, query_act: usage},
        init={"A": {"key_1": [], "query": []}},
        goal={"A": {"key_1": [], "query": []}},
    )


def _make_parent_session(root, task, room_id, item_name, furn_name, item_role, furn_role, base_positions, instance_ids):
    """Create a minimal prepared parent session with complete recordings for given instance_ids."""
    sess_dir = root / "sessions" / task.task_name
    rec_root = root / "recordings" / task.task_name
    tro_dir = sess_dir / "tro"
    tro_dir.mkdir(parents=True, exist_ok=True)

    full_snap = make_scene_snapshot(base_positions)
    for name in (item_name, furn_name):
        full_snap["objects_info"]["init_info"][name]["args"]["in_rooms"] = [room_id]
    full_snap.setdefault("init_info", {"args": {}})
    template = prepared_scene(full_snap, "robot")
    write_json(sess_dir / "scene_template.json", template)

    write_json(sess_dir / "assets.json", {
        "session_id": task.task_name,
        "status": "frozen",
        "assets": {},
        "requirements": {item_name: [item_name], furn_name: [furn_name]},
        "protected": sorted([item_name, furn_name]),
        "intervent_objects": {},
    })

    bindings = {
        "key_1": {"agent.n.01_1": "robot", item_role: item_name, furn_role: furn_name},
        "query": {"agent.n.01_1": "robot", item_role: item_name, furn_role: furn_name},
    }
    assignments_instances = []
    for inst_id in instance_ids:
        assignments_instances.append({
            "instance_id": inst_id,
            "variant_id": "A",
            "bindings": deepcopy(bindings),
        })
        # Initial world state for this instance
        entry_k = make_scene_snapshot(base_positions)
        for name in (item_name, furn_name):
            entry_k["objects_info"]["init_info"][name]["args"]["in_rooms"] = [room_id]
        entry_k.setdefault("init_info", {"args": {}})
        tro_snap = prepared_scene(entry_k, "robot")
        tro_rec = {
            "session_id": task.task_name,
            "instance_id": inst_id,
            "scene_template": f"sessions/{task.task_name}/scene_template.json",
            "robot": deepcopy(entry_k["robot"]),
        }
        tro = build_instance_tro(template, tro_snap, tro_rec)
        tro_path = tro_dir / f"instance_{inst_id:04d}.json"
        write_json(tro_path, tro)

        # Key modifies item position (+1.0); Query moves item (+2.0)
        mid_pos = {**base_positions, item_name: base_positions[item_name] + 1.0}
        end_pos = {**base_positions, item_name: base_positions[item_name] + 2.0}
        exit_k = make_scene_snapshot(mid_pos)
        exit_q = make_scene_snapshot(end_pos)
        for snap in (exit_k, exit_q):
            for name in (item_name, furn_name):
                snap["objects_info"]["init_info"][name]["args"]["in_rooms"] = [room_id]

        demo_dir = rec_root / f"instance_{inst_id:04d}" / "demo_001"
        segments = {}
        for seg_id, act, s_in, s_out, fn in (
            ("key_1", task.key_activities[0], entry_k, exit_k, "key_01"),
            ("query", task.query_activity, exit_k, exit_q, "query"),
        ):
            h5_path = demo_dir / f"{fn}.hdf5"
            write_recording(h5_path, s_in, s_out, act)
            with h5py.File(h5_path, "r+") as f:
                f["data"].attrs["collection_complete"] = True
                f["data"].attrs["session_id"] = task.task_name
                f["data"].attrs["instance_id"] = inst_id
                f["data"].attrs["variant_id"] = "A"
                f["data"].attrs["run_id"] = "demo_001"
                f["data"].attrs["segment_id"] = seg_id
            write_json(demo_dir / f"{fn}_entry.json", s_in)
            write_json(demo_dir / f"{fn}_exit.json", s_out)
            segments[seg_id] = {
                "hdf5": str(h5_path.relative_to(root)),
                "demo": 0,
                "frames": [0, 2],
                "states": {
                    "directory": str(demo_dir.relative_to(root)),
                    "entry": f"{fn}_entry.json",
                    "exit": f"{fn}_exit.json",
                },
                "validation": {"entry": True, "exit": True},
            }
        write_json(demo_dir / "manifest.json", {
            "format": "memory_bench.collection_run.v1",
            "run_id": "demo_001",
            "session_id": task.task_name,
            "instance_id": inst_id,
            "variant_id": "A",
            "instance": str(tro_path.relative_to(root)),
            "status": "complete",
            "segment_ids": ["key_1", "query"],
            "segments": segments,
        })

    write_json(sess_dir / "variant_assignments.json", {
        "session_id": task.task_name,
        "count": len(instance_ids),
        "seed": 0,
        "status": "variants_assigned",
        "variants": ["A"],
        "asset_requirements": {item_name: [item_name], furn_name: [furn_name]},
        "instances": assignments_instances,
    })


def test_reused_session_prepare_anti_leakage_build_compose_and_test_only_pack(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_DATASETS_CACHE", str(tmp_path / "hf_cache"))
    monkeypatch.setattr(datasets_config, "HF_DATASETS_CACHE", tmp_path / "hf_cache")

    # Register synthetic primary, external, and composed tasks
    t_pri = _make_task(
        "test_l3_pri", "kitchen", "test_pri_k", "test_pri_q", "milk.n.01_1", "fridge.n.01_1", "milk_1", "fridge_1"
    )
    t_ext = _make_task(
        "test_l3_ext", "living_room", "test_ext_k", "test_ext_q", "radio.n.01_1", "sofa.n.01_1", "radio_1", "sofa_1"
    )
    t_l3 = replace(t_pri, task_name="mb999_nested_test")
    monkeypatch.setitem(TASKS, t_pri.task_name, t_pri)
    monkeypatch.setitem(TASKS, t_ext.task_name, t_ext)
    monkeypatch.setitem(COMPOSED_TASKS, t_l3.task_name, t_l3)

    # Build official stable scene + parent sessions
    pri_root = tmp_path / "out_pri"
    ext_root = tmp_path / "out_ext"
    l3_root = tmp_path / "out_l3"

    stable_snap = make_scene_snapshot({"robot": 0.0, "fridge_1": 1.0, "sofa_1": 5.0})
    stable_snap["objects_info"]["init_info"]["fridge_1"]["args"]["in_rooms"] = ["kitchen_0"]
    stable_snap["objects_info"]["init_info"]["sofa_1"]["args"]["in_rooms"] = ["living_room_0"]
    stable_snap.setdefault("init_info", {"args": {}})
    stable_scene = prepared_scene(stable_snap, "robot")
    stable_path = tmp_path / "house_double_floor_lower_stable.json"
    write_json(stable_path, stable_scene)

    _make_parent_session(
        pri_root, t_pri, "kitchen_0", "milk_1", "fridge_1", "milk.n.01_1", "fridge.n.01_1",
        {"robot": 0.0, "milk_1": 1.5, "fridge_1": 1.0}, [1, 2],
    )
    _make_parent_session(
        ext_root, t_ext, "living_room_0", "radio_1", "sofa_1", "radio.n.01_1", "sofa.n.01_1",
        {"robot": 4.0, "radio_1": 5.5, "sofa_1": 5.0}, [1, 2],
    )

    # Splits: instance 1 (ep 0) is TRAIN, instance 2 (ep 1) is TEST
    pri_split = tmp_path / "pri_split.json"
    ext_split = tmp_path / "ext_split.json"
    write_json(pri_split, {"task_name": t_pri.task_name, "train": [0], "test": [1], "reserve": []})
    write_json(ext_split, {"task_name": t_ext.task_name, "train": [0], "test": [1], "reserve": []})

    cfg = {
        "session_id": t_l3.task_name,
        "paths": {
            "omnigibson_data_root": str(tmp_path),
            "intervent_rawdata_root": str(tmp_path),
            "output_root": str(l3_root),
        },
        "benchmark": {"level": 3, "subtype": "retroactive_interference", "split": "test_only"},
        "scene_model": "house_double_floor_lower",
        "ignored_doors": [],
        "memory_room": "kitchen_0",
        "reuse": {
            "seed": 0,
            "count": 1,
            "primary_session": {
                "session_id": t_pri.task_name,
                "source_root": str(pri_root),
                "split_file": str(pri_split),
            },
            "external_sessions": {
                "ext": {
                    "session_id": t_ext.task_name,
                    "source_root": str(ext_root),
                    "split_file": str(ext_split),
                }
            },
        },
        "segments": {
            "key_1": {"role": "key_task", "activity": "test_pri_k", "room_id": "kitchen_0", "source": {"session": "primary", "segment_id": "key_1"}, "depends_on": []},
            "ext_k": {"role": "external_task", "activity": "test_ext_k", "room_id": "living_room_0", "source": {"session": "ext", "segment_id": "key_1"}, "depends_on": []},
            "ext_q": {"role": "external_task", "activity": "test_ext_q", "room_id": "living_room_0", "source": {"session": "ext", "segment_id": "query"}, "depends_on": ["ext_k"]},
            "query": {"role": "query_task", "activity": "test_pri_q", "room_id": "kitchen_0", "source": {"session": "primary", "segment_id": "query"}, "depends_on": ["key_1"]},
        },
        "composition": {
            "demo_id": 1,
            "order_seed": 0,
            "instance_id": None,
            "task_orders": [["key_1", "ext_k", "ext_q", "query"]],
        },
        "bridge": {"action_frequency": 30},
        "export": {"obs_modalities": ["proprio", "rgb"]},
    }
    cfg_path = tmp_path / "l3.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    session = Session.load(cfg_path)

    # 1. Anti-leakage guard MUST reject train instance_id=1
    with pytest.raises(ValueError, match="Data leakage blocked"):
        prepare_reused_session(session, primary_ids=[1], stable_scene_path=stable_path)

    # 2. Prepare using held-out test split (instance_id=2)
    # Bypass JoyLo import in crop_session_scene for lightweight unit test
    monkeypatch.setattr("memory_bench.collection.prepare_reused_session.crop_session_scene", lambda s, sc, req: sc)
    prepare_reused_session(session, stable_scene_path=stable_path)

    assets = read_json(session.paths.session_dir / "assets.json")
    assert set(assets["protected"]) == {"milk_1", "fridge_1", "radio_1", "sofa_1"}
    sources = read_json(session.paths.session_dir / "source_assignments.json")
    assert sources["instances"]["1"]["primary"]["instance_id"] == 2
    assert sources["instances"]["1"]["external"]["ext"]["instance_id"] == 2

    # 3. Mock physical bridge generator & run build_episode + compose_episode
    def fake_bridge(sess, bridge_scene, start_snap, end_snap, output, **kwargs):
        b_exit = deepcopy(start_snap)
        b_exit["robot"] = deepcopy(end_snap["robot"])
        scene_objects(b_exit)["robot"] = deepcopy(scene_objects(end_snap)["robot"])
        interface = write_recording(output, start_snap, b_exit, "bridge_navigation")
        write_json(output.parent / f"{output.stem}_entry.json", start_snap)
        write_json(output.parent / f"{output.stem}_exit.json", b_exit)
        return {
            "task": {"activity": "bridge_navigation"},
            "source": {"hdf5": str(output.relative_to(sess.paths.output_root)), "demo": 0, "frames": [0, 2]},
            "states": {"directory": str(output.parent.relative_to(sess.paths.output_root)), "entry": f"{output.stem}_entry.json", "exit": f"{output.stem}_exit.json"},
            "objects": {"used": [], "read": [], "write": []},
            "interface": interface,
        }

    monkeypatch.setattr("memory_bench.episodes.generate_bridges.generate_bridge", fake_bridge)
    recipe_path = build_episode(session, 1, ["key_1", "ext_k", "ext_q", "query"])
    composed_path = compose_episode(session, read_json(recipe_path))
    recipe = read_json(composed_path)

    # Verify nested ext_q ran BEFORE query_start and updated radio_1 (+2.0), while milk_1 stayed at +1.0
    query_start = read_json(session.paths.resolve(recipe["output"]["query_start"]))
    assert scene_objects(query_start)["radio_1"]["root_link"]["pos"][0] == pytest.approx(7.5)
    assert scene_objects(query_start)["milk_1"]["root_link"]["pos"][0] == pytest.approx(2.5)
    assert query_start["metadata"]["task"]["activity_name"] == "test_pri_q"

    ann = episode_annotations(recipe, 0)
    validate_annotations(ann)
    assert len(ann["memory_spans"]) == 1
    assert ann["memory_spans"][0]["key_id"] == "key_1"
    assert ann["memory_spans"][0]["query_id"] == "query"

    # 4. Verify test-only pack_single_task publishes memory_bench_eval without training LeRobot dataset
    ep_id = "episode_00000000"
    shard = l3_root / "replay_shards" / t_l3.task_name / ep_id
    total_frames = recipe["output"]["total_frames"]
    features = {
        "action": {"dtype": "float32", "shape": (23,), "names": [f"a{i}" for i in range(23)]},
        "observation.state": {"dtype": "float32", "shape": (PROPRIOCEPTION_DIM,), "names": [f"s{i}" for i in range(PROPRIOCEPTION_DIM)]},
    }
    for cam in CAMERAS:
        features[f"observation.rgb.{cam}"] = {"dtype": "video", "shape": (32, 32, 3), "names": ["height", "width", "channels"]}
    ds = LeRobotDataset.create(
        repo_id=f"memory-bench/{t_l3.task_name}",
        root=shard,
        fps=30,
        robot_type="r1pro",
        features=features,
        camera_encoder=VideoEncoderConfig(vcodec="h264", preset="ultrafast", crf=0),
        video_backend="pyav",
        encoder_threads=1,
        metadata_buffer_size=1,
    )
    for idx in range(total_frames):
        frame = {
            "action": np.zeros(23, dtype=np.float32),
            "observation.state": np.full(PROPRIOCEPTION_DIM, float(idx), dtype=np.float32),
            "task": t_l3.query_instruction,
        }
        for cam in CAMERAS:
            frame[f"observation.rgb.{cam}"] = np.full((32, 32, 3), idx % 200, dtype=np.uint8)
        ds.add_frame(frame)
    ds.save_episode()
    ds.finalize()
    write_json(shard / "complete.json", {"session_id": t_l3.task_name, "episode_ids": [ep_id]})
    write_json(shard / "annotations" / f"{ep_id}.json", ann)
    write_json(shard / "meta/omnigibson.json", {
        "omnigibson_git_hash": "testrev",
        "cam_intrinsics": {cam: [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]] for cam in CAMERAS},
    })

    split_path = session.paths.session_dir / "test_split.json"
    split_obj = read_json(split_path)
    split_obj["verified_replay_revisions"] = ["testrev"]
    write_json_atomic(split_path, split_obj)

    train_out, inst_out = pack_single_task(l3_root, split_path=split_path)
    assert train_out is None
    assert inst_out.name == "memory_bench_eval"
    assert (inst_out / "meta" / "info.json").is_file()
    assert (inst_out / "meta" / "tasks.jsonl").is_file()
    assert (inst_out / "meta" / "episodes" / f"{t_l3.task_name}.json").is_file()
    ann_path = inst_out / "annotations" / t_l3.task_name / "episode_00000100.json"
    assert ann_path.is_file()
    assert (inst_out / "scenes" / t_l3.task_name / "episode_00000100_replay_start.json").is_file()
    assert (inst_out / "scenes" / t_l3.task_name / "episode_00000100_query_start.json").is_file()
    hist_dir = inst_out / "histories" / t_l3.task_name / "episode_00000100"
    assert (hist_dir / "states.parquet").is_file()
    for cam in CAMERAS:
        assert (hist_dir / "videos" / f"{cam}.mp4").is_file()

    pub_ann = read_json(ann_path)
    validate_annotations(pub_ann)
    assert pub_ann["episode_index"] == 100
    assert pub_ann["task_index"] == 0
    assert "episode_id" not in pub_ann and "instance_id" not in pub_ann
    assert pub_ann["segments"] == ann["segments"]
    assert pub_ann["memory_spans"] == ann["memory_spans"]

    eval_ds = EvaluationDataset.load(t_l3.task_name, inst_out)
    assert len(eval_ds.episodes) == 1
    start, end = ann["segments"][-1]["frames"]
    row = json.loads((inst_out / "meta" / "tasks.jsonl").read_text())
    assert row["mean_query_steps"] == end - start
    assert "max_steps" not in row
    assert eval_ds.mean_query_steps == end - start
    assert eval_ds.episodes[0].query_start_frame == recipe["output"]["query_start_frame"]

    # Re-running is idempotent, and tampering with published annotations fails verification.
    assert pack_single_task(l3_root, split_path=split_path) == (None, inst_out)
    tampered = dict(pub_ann, task="tampered")
    write_json_atomic(ann_path, tampered)
    with pytest.raises(FileExistsError, match="test annotations"):
        pack_single_task(l3_root, split_path=split_path)
