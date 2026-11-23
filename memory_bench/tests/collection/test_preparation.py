import builtins
import importlib
import json
import os
import random
import sys
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import h5py
import pytest
import yaml

from memory_bench.collection import prepare_session
from memory_bench.collection.collect_session import collect_session
from memory_bench.collection.prepare_intervent import prepare_intervents, scan_sources
from memory_bench.collection.prepare_session import _shared_task_bindings, assign_variants, init, sample_tasks
from memory_bench.collection.sample_instances import _enrich_stable_scene, assemble_scene_assets
from memory_bench.session import Session
from memory_bench.utils.scene.instances import load_intervent_assignments
from memory_bench.utils.scene.state import read_json, write_json


def template_snapshot(bindings, models=None):
    models = {} if models is None else models
    initializers = {}
    for name in bindings.values():
        category, model = models[name] if name in models else name.rsplit("_", 2)[:2]
        initializers[name] = {
            "class_module": "omnigibson.objects.dataset_object",
            "class_name": "DatasetObject",
            "args": {"name": name, "category": category, "model": model, "scale": [1, 1, 1]},
        }
    return {
        "metadata": {"task": {"inst_to_name": bindings}},
        "objects_info": {"init_info": initializers},
        "state": {
            "registry": {
                "object_registry": {name: {"object_name": name} for name in bindings.values()},
                "system_registry": {},
            }
        },
    }


@pytest.fixture
def sampling_session(tmp_path, sampling_config):
    config = sampling_config
    config["instance_sampling"]["count"] = 150
    config["paths"] = {
        "omnigibson_data_root": str(tmp_path / "data"),
        "intervent_rawdata_root": str(tmp_path / "raw"),
        "output_root": str(tmp_path / "output"),
    }
    config_path = tmp_path / "session.yaml"
    config_path.write_text(yaml.safe_dump(config))
    session = Session.load(config_path)
    json_dir = session.paths.scene_json_dir
    json_dir.mkdir(parents=True)
    bindings = {
        "mug.n.04_1": "mug_231",
        "countertop.n.01_1": "bar_egwapq_0",
        **{f"cabinet.n.01_{index + 1}": f"top_cabinet_tynnnw_{index}" for index in range(2)},
    }
    for activity in session.task.key_activities + (session.task.query_activity,):
        path = json_dir / f"house_double_floor_lower_task_{activity}_0_0_template.json"
        path.write_text(json.dumps(template_snapshot(bindings, {"mug_231": ("mug", "pskrgy")})))
    stable = template_snapshot({instance: name for instance, name in bindings.items() if instance != "mug.n.04_1"})
    (json_dir / "house_double_floor_lower_stable.json").write_text(json.dumps(stable))
    prefix = f"house_double_floor_lower_task_{session.task.key_activities[0]}"
    instance_dir = json_dir / f"{prefix}_instances"
    instance_dir.mkdir()
    return session, config_path, instance_dir, prefix, bindings


@pytest.mark.parametrize("source_ids", [[1, 4, 9], list(range(1, 11)), list(range(1, 152))])
def test_assigns_all_available_tros_and_reloads_actual_count(sampling_session, source_ids):
    session, config_path, instance_dir, prefix, bindings = sampling_session
    config_before = config_path.read_bytes()
    originals = {}
    for source_id in source_ids:
        path = instance_dir / f"{prefix}_0_{source_id}_template-tro_state.json"
        original = json.dumps({instance: {"object_name": name} for instance, name in bindings.items()})
        path.write_text(original)
        originals[path] = original
    (instance_dir / "unrelated-tro_state.json").write_text("{}")
    assert session.config["instance_sampling"]["count"] == 150

    assign_variants(session)

    assignment_path = session.paths.session_dir / "variant_assignments.json"
    saved = assignment_path.read_text()
    manifest = json.loads(saved)
    assert manifest["asset_requirements"]["mug"] == ["mug_231"]
    assert manifest["asset_sources"]["mug_231"] == "key_1"
    assert manifest["count"] == len(source_ids)
    assert [entry["source_task_instance_id"] for entry in manifest["instances"]] == sorted(source_ids)
    assert [entry["instance_id"] for entry in manifest["instances"]] == list(range(1, len(source_ids) + 1))
    counts = Counter(entry["variant_id"] for entry in manifest["instances"])
    assert max(counts.values()) - min(counts.values()) <= 1
    assert all(path.read_text() == original for path, original in originals.items())
    assert session.config["instance_sampling"]["count"] == 150
    assert session.instance_count == len(source_ids)
    reloaded = Session.load(config_path)
    assert reloaded.config["instance_sampling"]["count"] == 150
    assert reloaded.instance_count == len(source_ids)
    assert yaml.safe_load(config_path.read_text())["instance_sampling"]["count"] == 150
    assert config_path.read_bytes() == config_before
    session_root = assignment_path.parent
    frozen = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in session_root.rglob("*.json")}
    with pytest.raises(FileExistsError, match="Variant assignments already exist"):
        assign_variants(session)
    assert all((path.read_bytes(), path.stat().st_mtime_ns) == value for path, value in frozen.items())
    assert assignment_path.read_text() == saved
    assert not (session_root / "tro").exists()
    assert not (session_root / "instances.json").exists()


def test_source_scan_records_metadata_without_modifying_recording(sampling_session, monkeypatch):
    session, _, _, _, _ = sampling_session
    source = session.paths.intervent_rawdata_root / "task-0000/episode_0001.hdf5"
    source.parent.mkdir(parents=True)
    with h5py.File(source, "w") as stream:
        stream.create_dataset("data/demo_0/action", data=[[0.0]])
    source_before = source.read_bytes()
    monkeypatch.setattr(
        "memory_bench.collection.prepare_intervent.inspect_source",
        lambda path, *args: {"hdf5": str(path), "demo": 0},
    )
    report = scan_sources(session)
    assert report["tasks"]["intervent_1"]["compatible_metadata"] == 1
    path = session.paths.session_dir / "source_inventory.json"
    assert json.loads(path.read_text()) == report
    assert source.read_bytes() == source_before
    assert not session.paths.reports_dir.exists()


def test_assignment_rejects_an_empty_tro_directory(sampling_session):
    session, _, instance_dir, _, _ = sampling_session
    (instance_dir / "unrelated-tro_state.json").write_text("{}")
    with pytest.raises(ValueError, match="No sampled .* TRO files found"):
        assign_variants(session)
    assert not (session.paths.session_dir / "variant_assignments.json").exists()


def test_collection_requires_prepared_instance(sampling_session):
    session, _, _, _, _ = sampling_session
    with pytest.raises(FileNotFoundError, match="instance_0001.json"):
        collect_session(session)


@pytest.mark.parametrize("instance_count", [None, 2])
@pytest.mark.parametrize("seed", [None, 0, 42])
def test_sampler_uses_config_and_assignment_uses_actual_outputs(sampling_session, monkeypatch, instance_count, seed):
    session, config_path, instance_dir, prefix, _ = sampling_session
    session.instance_sampling.update(count=5, seed=17)
    config_path.write_text(yaml.safe_dump(session.config))
    original_config = config_path.read_bytes()
    source_ids = (1, 4, 9) if instance_count is None else (1,)
    calls = []
    monkeypatch.setenv("OMNIGIBSON_DATA_PATH", "previous-data")
    monkeypatch.setenv("OMNIGIBSON_TASK_INSTANCES_DATASET", "previous-instances")

    def run(command, **kwargs):
        assert kwargs["check"] is True
        assert os.environ["OMNIGIBSON_DATA_PATH"] == str(session.paths.omnigibson_data_root)
        assert os.environ["OMNIGIBSON_TASK_INSTANCES_DATASET"] == str(session.paths.task_instances_dir)
        calls.append(command)
        if Path(command[1]).name == "multiply_b1k_tasks.py":
            for source_id in source_ids:
                (instance_dir / f"{prefix}_0_{source_id}_template-tro_state.json").write_text("{}")

    monkeypatch.setattr(prepare_session.subprocess, "run", run)
    argv = ["prepare_session", str(config_path), "sample"]
    if instance_count is not None:
        argv.extend(["--instance-count", str(instance_count)])
    if seed is not None:
        argv.extend(["--seed", str(seed)])
    monkeypatch.setattr(sys, "argv", argv)
    prepare_session.main()
    assert [Path(command[1]).name for command in calls] == [
        "sample_b1k_tasks.py", "multiply_b1k_tasks.py", "sample_robot_pose.py", "sample_b1k_tasks.py",
    ]
    multiply = calls[1]
    assert multiply[multiply.index("--end_idx") + 1] == str(instance_count if instance_count is not None else 5)
    assert multiply[multiply.index("--seed") + 1] == str(seed if seed is not None else 17)
    assert "--headless" in multiply
    assert all(command[command.index("--output_dir") + 1] == str(instance_dir.parent) for command in calls)
    assert calls[-1][calls[-1].index("--activity") + 1] == session.segments[session.query_id]["activity"]
    assign_variants(session)
    assert session.instance_count == len(source_ids)
    assert config_path.read_bytes() == original_config
    calls.clear()
    with pytest.raises(FileExistsError, match="Task variants already assigned"):
        sample_tasks(session)
    assert calls == []


@pytest.mark.parametrize("instance_count", [0, -1])
@pytest.mark.parametrize("from_cli", [True, False])
def test_sampler_rejects_nonpositive_count_before_starting(sampling_session, monkeypatch, capsys, instance_count, from_cli):
    session, config_path, _, _, _ = sampling_session
    argv = ["prepare_session", str(config_path), "sample"]
    if from_cli:
        argv.extend(["--instance-count", str(instance_count)])
    else:
        session.instance_sampling["count"] = instance_count
        config_path.write_text(yaml.safe_dump(session.config))
    run = Mock()
    monkeypatch.setattr(prepare_session.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as error:
        prepare_session.main()

    assert error.value.code == 2
    field = "--instance-count" if from_cli else "instance_sampling.count"
    assert f"{field} must be positive" in capsys.readouterr().err
    run.assert_not_called()


@pytest.mark.parametrize("instance_option, instance_name", [(None, "instance_0001"), ("--instance_id", "instance_0013")])
def test_collection_startup_uses_standard_paths_and_session_frequency(
    sampling_session, monkeypatch, instance_option, instance_name
):
    from joylo.scripts import launch_og
    from memory_bench.collection import collect_session as collection

    session, config_path, _, _, _ = sampling_session
    monkeypatch.setenv("OMNIGIBSON_DATA_PATH", "previous-data")
    monkeypatch.setenv("OMNIGIBSON_TASK_INSTANCES_DATASET", "previous-instances")
    session.bridge["action_frequency"] = 60
    config_path.write_text(yaml.safe_dump(session.config))
    collector = SimpleNamespace(scene_file={}, recording_dir=session.paths.recordings_dir / instance_name)
    constructor = Mock(return_value=collector)
    monkeypatch.setattr(collection, "SessionCollector", constructor)
    monkeypatch.setitem(sys.modules, "joylo.gello.utils.og_teleop_utils", SimpleNamespace(
        generate_basic_environment_config=lambda *args: {"env": {}},
    ))
    server = SimpleNamespace(serve=Mock())
    server_type = Mock(return_value=server)
    monkeypatch.setitem(sys.modules, "joylo.gello.robots.og_robot", SimpleNamespace(OGRobotServer=server_type))
    argv = ["--session-config", str(config_path), "--hostname", "192.0.2.1", "--robot-port", "6107"]
    if instance_option is not None:
        argv.extend([instance_option, "13"])
    launch_og.main(launch_og.tyro.cli(launch_og.Args, args=argv))
    assert os.environ["OMNIGIBSON_DATA_PATH"] == str(session.paths.omnigibson_data_root)
    assert os.environ["OMNIGIBSON_TASK_INSTANCES_DATASET"] == "previous-instances"
    instance_path, output_path = constructor.call_args.args[1:]
    assert instance_path == session.paths.session_dir / "tro" / f"{instance_name}.json"
    assert output_path == session.paths.recordings_dir / instance_name
    settings = server_type.call_args.kwargs
    assert settings["recording_path"] == str(output_path)
    assert settings["host"] == "192.0.2.1" and settings["port"] == 6107
    assert settings["config"]["env"]["action_frequency"] == 60
    assert settings["config"]["env"]["physics_frequency"] == 240
    server.serve.assert_called_once()


@pytest.mark.parametrize("configured_count", [1, 150])
@pytest.mark.parametrize("stage,instance_id,cli_instance_id", [
    ("build_episodes", None, None),
    ("build_episodes", 2, None),
    ("build_episodes", None, 2),
    ("build_episodes", 1, 3),
    ("compose_episodes", None, None),
    ("compose_episodes", 2, None),
    ("compose_episodes", None, 2),
    ("compose_episodes", 1, 3),
    ("replay_episodes", None, None),
    ("replay_episodes", 2, None),
    ("replay_episodes", None, 2),
    ("replay_episodes", 1, 3),
])
def test_episode_commands_use_actual_assignment_count(
    sampling_session, monkeypatch, configured_count, stage, instance_id, cli_instance_id,
):
    session, config_path, instance_dir, prefix, _ = sampling_session
    session.config["instance_sampling"]["count"] = configured_count
    session.composition.update(instance_id=instance_id, order_seed=17)
    config_path.write_text(yaml.safe_dump(session.config))
    original_config = config_path.read_bytes()
    for source_id in (1, 4, 9):
        (instance_dir / f"{prefix}_0_{source_id}_template-tro_state.json").write_text("{}")
    assign_variants(session)
    recipe_root = session.paths.recipes_dir
    recipe_root.mkdir(parents=True)
    selected_instance = cli_instance_id if cli_instance_id is not None else instance_id
    for recipe_instance_id in (1, 2, 3):
        if stage == "build_episodes":
            continue
        if stage == "replay_episodes" and selected_instance is not None and recipe_instance_id != selected_instance:
            continue
        recipe = {"instance_id": recipe_instance_id, "episode_id": f"episode_{recipe_instance_id - 1:08d}"}
        (recipe_root / f"{recipe['episode_id']}.json").write_text(json.dumps(recipe))
    module = importlib.import_module(f"memory_bench.episodes.{stage}")
    dispatched = []
    orders = []
    demos = []
    if stage == "build_episodes":
        def build(session, instance_id, order):
            dispatched.append(instance_id)
            orders.append(order)
            demos.append(session.composition["demo_id"])
        monkeypatch.setattr(module, "build_episode", build)
    else:
        def consume(session, recipe):
            dispatched.append(recipe["instance_id"])
        if stage == "compose_episodes":
            monkeypatch.setattr(module, "compose_episode", consume)
        else:
            monkeypatch.setattr(module, "replay_episode", consume)
            simulator = SimpleNamespace(app=object(), clear=Mock(), shutdown=Mock())
            monkeypatch.setitem(sys.modules, "omnigibson", simulator)
    argv = [stage, str(config_path)]
    if cli_instance_id is not None:
        argv.extend(["--instance-id", str(cli_instance_id)])
        if stage == "build_episodes":
            argv.extend(["--seed", "0", "--demo-id", "2"])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("OMNIGIBSON_DATA_PATH", "previous-data")
    monkeypatch.setenv("OMNIGIBSON_TASK_INSTANCES_DATASET", "previous-instances")
    module.main()
    assert os.environ["OMNIGIBSON_DATA_PATH"] == str(session.paths.omnigibson_data_root)
    assert os.environ["OMNIGIBSON_TASK_INSTANCES_DATASET"] == "previous-instances"
    expected_ids = [1, 2, 3] if selected_instance is None else [selected_instance]
    assert dispatched == expected_ids
    assert config_path.read_bytes() == original_config
    if stage == "replay_episodes":
        assert simulator.clear.call_count == len(expected_ids) - 1
        simulator.shutdown.assert_called_once_with()
    if stage == "build_episodes":
        rng = random.Random(0 if cli_instance_id is not None else 17)
        all_orders = [rng.choice(session.composition["task_orders"]) for _ in range(3)]
        assert orders == [all_orders[index - 1] for index in expected_ids]
        assert demos == [2 if cli_instance_id is not None else 1] * len(expected_ids)


def test_batch_build_skips_existing_recipe_without_changing_other_orders(sampling_session, monkeypatch):
    from memory_bench.episodes import build_episodes

    session, config_path, _, _, _ = sampling_session
    session.composition.update(instance_id=None, order_seed=17)
    monkeypatch.setattr(Session, "load", Mock(return_value=session))
    monkeypatch.setattr(Session, "instance_count", property(lambda self: 3))
    session.paths.recipes_dir.mkdir(parents=True)
    existing = session.paths.recipes_dir / "episode_00000001.json"
    existing.write_text('{"instance_id": 2}')
    original = existing.read_bytes()
    build = Mock()
    monkeypatch.setattr(build_episodes, "build_episode", build)
    monkeypatch.setattr(sys, "argv", ["build_episodes", str(config_path)])

    build_episodes.main()

    rng = random.Random(17)
    orders = [rng.choice(session.composition["task_orders"]) for _ in range(3)]
    assert [call.args[1] for call in build.call_args_list] == [1, 3]
    assert [call.args[2] for call in build.call_args_list] == [orders[0], orders[2]]
    assert existing.read_bytes() == original


def test_compose_and_replay_ranges_append_only_new_episodes(sampling_session, monkeypatch):
    from memory_bench.episodes import compose_episodes, replay_episodes

    session, config_path, _, _, _ = sampling_session
    monkeypatch.setenv("OMNIGIBSON_DATA_PATH", str(session.paths.omnigibson_data_root))
    write_json(session.paths.session_dir / "variant_assignments.json", {"instances": [1, 2, 3]})

    def add_recipe(instance_id):
        episode_id = f"episode_{instance_id - 1:08d}"
        write_json(session.paths.recipes_dir / f"{episode_id}.json", {
            "session_id": session.session_id, "instance_id": instance_id, "episode_id": episode_id,
        })

    def compose(session, recipe):
        episode_id = recipe["episode_id"]
        composed.append(episode_id)
        output = {}
        for field, suffix in (("hdf5", ".hdf5"), ("replay_scene", "_scene.json")):
            path = session.paths.episodes_dir / f"{episode_id}{suffix}"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            output[field] = str(path.relative_to(session.paths.output_root))
        (session.paths.recipes_dir / f"{episode_id}.json").write_text(json.dumps({**recipe, "output": output}))

    def run(module):
        monkeypatch.setattr(sys, "argv", [module.__name__, str(config_path), "--instance-range", "1-2"])
        module.main()

    def export_episode(session, recipe):
        dataset = session.paths.export_dir
        info = dataset / "meta" / "info.json"
        index = read_json(info)["total_episodes"] if info.exists() else 0
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_text(json.dumps({"total_episodes": index + 1}))
        write_json(dataset / "annotations" / f"{recipe['episode_id']}.json", {
            "session_id": session.session_id, "episode_id": recipe["episode_id"], "episode_index": index,
        })
        return 12

    composed = []
    monkeypatch.setattr(compose_episodes, "compose_episode", compose)
    simulator = SimpleNamespace(app=None, clear=Mock())
    monkeypatch.setitem(sys.modules, "omnigibson", simulator)
    render = Mock(side_effect=export_episode)
    monkeypatch.setattr(replay_episodes, "replay_episode", render)
    add_recipe(1)
    add_recipe(3)

    run(compose_episodes)
    assert composed == ["episode_00000000"]
    run(replay_episodes)
    marker = session.paths.export_dir / "complete.json"
    marker.unlink()
    run(replay_episodes)
    assert read_json(marker)["episode_ids"] == ["episode_00000000"]

    add_recipe(2)
    run(compose_episodes)
    run(replay_episodes)
    assert composed == ["episode_00000000", "episode_00000001"]
    assert [call.args[1]["instance_id"] for call in render.call_args_list] == [1, 2]
    assert read_json(marker)["episode_ids"] == ["episode_00000000", "episode_00000001"]


def test_replay_retry_rebuilds_after_unannotated_episode(sampling_session, monkeypatch):
    from memory_bench.episodes import replay_episodes

    session, config_path, _, _, _ = sampling_session
    write_json(session.paths.session_dir / "variant_assignments.json", {"instances": [1, 2, 3]})
    for i in range(1, 4):
        episode_id = f"episode_{i - 1:08d}"
        scene = session.paths.episodes_dir / f"{episode_id}.json"
        write_json(scene, {})
        trajectory = scene.with_suffix(".hdf5")
        trajectory.touch()
        write_json(session.paths.recipes_dir / f"{episode_id}.json", {
            "session_id": session.session_id, "instance_id": i, "episode_id": episode_id,
            "output": {"replay_scene": str(scene), "hdf5": str(trajectory)},
        })

    root = session.paths.export_dir
    info = root / "meta/info.json"
    marker = root / "complete.json"

    def export(session, recipe):
        index = read_json(info)["total_episodes"] if info.exists() else 0
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_text(json.dumps({"total_episodes": index + 1}))
        if recipe["instance_id"] == 2:
            raise RuntimeError("stopped before annotation")
        write_json(root / "annotations" / f"{recipe['episode_id']}.json", {
            "session_id": session.session_id, "episode_id": recipe["episode_id"], "episode_index": index,
        })
        return 1

    monkeypatch.setitem(sys.modules, "omnigibson", SimpleNamespace(app=None, clear=Mock()))
    monkeypatch.setattr(replay_episodes, "replay_episode", export)
    args = ["replay_episodes", str(config_path), "--instance-range", "1-3"]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(RuntimeError, match="stopped before annotation"):
        replay_episodes.main()
    assert read_json(marker)["episode_ids"] == ["episode_00000000"]
    assert read_json(info)["total_episodes"] == 2

    monkeypatch.setattr(sys, "argv", [*args, "--skip-instance", "2"])
    with pytest.raises(SystemExit) as caught:
        replay_episodes.main()
    assert caught.value.code == os.EX_DATAERR
    root.rename(root.with_name("failed_replay"))
    replay_episodes.main()
    assert read_json(marker)["episode_ids"] == ["episode_00000000", "episode_00000002"]
    assert read_json(root / "annotations/episode_00000002.json")["episode_index"] == 1


@pytest.mark.parametrize("failed_instance", [None, 1, 2])
def test_replay_closes_simulator_on_completion_and_failure(sampling_session, monkeypatch, capsys, failed_instance):
    from memory_bench.episodes import replay_episodes

    session, _, _, _, _ = sampling_session
    session.composition["instance_id"] = None
    monkeypatch.setattr(Session, "load", Mock(return_value=session))
    monkeypatch.setattr(Session, "instance_count", property(lambda self: 2))
    session.paths.recipes_dir.mkdir(parents=True)
    for instance_id in (1, 2):
        episode_id = f"episode_{instance_id - 1:08d}"
        (session.paths.recipes_dir / f"{episode_id}.json").write_text(json.dumps({
            "instance_id": instance_id, "episode_id": episode_id,
        }))
    events = []

    def replay(session, recipe):
        instance_id = recipe["instance_id"]
        events.append(f"replay:{instance_id}")
        if instance_id == failed_instance:
            raise RuntimeError("render failed")
        return 10

    simulator = SimpleNamespace(
        app=SimpleNamespace(_app=SimpleNamespace(post_quit=Mock(side_effect=lambda code: events.append(f"quit:{code}")))),
        clear=Mock(side_effect=lambda: events.append("clear")),
        shutdown=Mock(side_effect=lambda: events.append("shutdown")),
    )
    monkeypatch.setitem(sys.modules, "omnigibson", simulator)
    monkeypatch.setattr(replay_episodes, "replay_episode", replay)
    monkeypatch.setattr(sys, "argv", ["replay_episodes", "session.yaml"])

    if failed_instance is None:
        replay_episodes.main()
        assert events == ["replay:1", "clear", "replay:2", "shutdown"]
        assert "Exported episode_00000001: 10 frames" in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="render failed"):
            replay_episodes.main()
        rendered = ["replay:1"] if failed_instance == 1 else ["replay:1", "clear", "replay:2"]
        assert events == [*rendered, "quit:1", "shutdown"]
        assert "RuntimeError: render failed" in capsys.readouterr().err
    simulator.shutdown.assert_called_once_with()
    completion = session.paths.export_dir / "complete.json"
    assert completion.exists() == (failed_instance is None)
    if completion.exists():
        assert json.loads(completion.read_text()) == {
            "session_id": session.session_id, "episode_ids": ["episode_00000000", "episode_00000001"],
        }


@pytest.mark.parametrize("instance_id", [0, -1, 4])
@pytest.mark.parametrize("from_cli", [False, True])
def test_replay_rejects_out_of_range_instance(sampling_session, monkeypatch, instance_id, from_cli):
    from memory_bench.episodes import replay_episodes

    session, _, _, _, _ = sampling_session
    session.composition["instance_id"] = None if from_cli else instance_id
    monkeypatch.setattr(Session, "load", Mock(return_value=session))
    monkeypatch.setattr(Session, "instance_count", property(lambda self: 3))
    replay = Mock()
    monkeypatch.setattr(replay_episodes, "replay_episode", replay)
    argv = ["replay_episodes", "session.yaml"]
    if from_cli:
        argv.extend(["--instance-id", str(instance_id)])
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as error:
        replay_episodes.main()

    assert error.value.code == 2
    replay.assert_not_called()


def test_initialization_refuses_existing_session(sampling_session):
    session, config_path, instance_dir, prefix, bindings = sampling_session
    stable_path = (
        session.paths.omnigibson_data_root
        / "2026-challenge-task-instances/scenes/house_double_floor_lower/json/house_double_floor_lower_stable.json"
    )
    stable_path.parent.mkdir(parents=True)
    stable_path.write_bytes((instance_dir.parent / "house_double_floor_lower_stable.json").read_bytes())
    init(session)
    snapshot_path = session.paths.session_dir / "session.json"
    saved = snapshot_path.read_text()
    tro_path = instance_dir / f"{prefix}_0_1_template-tro_state.json"
    tro_path.write_text(json.dumps({instance: {"object_name": name} for instance, name in bindings.items()}))
    assign_variants(session)

    reloaded = Session.load(config_path)
    assert reloaded.instance_count == 1
    assignments_path = session.paths.session_dir / "variant_assignments.json"
    assignments_before = assignments_path.read_bytes()
    with pytest.raises(FileExistsError, match="Session already prepared"):
        init(reloaded)

    assert snapshot_path.read_text() == saved
    assert assignments_path.read_bytes() == assignments_before
    assert reloaded.instance_count == 1


def test_query_uses_first_key_identity_without_rewriting_templates(sampling_session):
    session, config_path, instance_dir, prefix, bindings = sampling_session
    query_path = instance_dir.parent / f"house_double_floor_lower_task_{session.task.query_activity}_0_0_template.json"
    query_bindings = {**bindings, "mug.n.04_1": "mug_987"}
    query = template_snapshot(query_bindings, {"mug_987": ("mug", "pskrgy")})
    # An unbound copy of the same model must not make role resolution ambiguous.
    query["objects_info"]["init_info"]["mug_decoy"] = deepcopy(query["objects_info"]["init_info"]["mug_987"])
    query["objects_info"]["init_info"]["mug_decoy"]["args"]["name"] = "mug_decoy"
    query_path.write_text(json.dumps(query))
    originals = {path: path.read_bytes() for path in instance_dir.parent.glob("*.json")}
    config_before = config_path.read_bytes()
    (instance_dir / f"{prefix}_0_1_template-tro_state.json").write_text(
        json.dumps({instance: {"object_name": name} for instance, name in bindings.items()})
    )

    assign_variants(session)

    manifest = json.loads((session.paths.session_dir / "variant_assignments.json").read_text())
    instance = manifest["instances"][0]
    assert instance["bindings"]["key_1"]["mug.n.04_1"] == "mug_231"
    assert instance["bindings"]["query"]["mug.n.04_1"] == "mug_231"
    stable = json.loads((instance_dir.parent / "house_double_floor_lower_stable.json").read_text())
    enriched, _ = _enrich_stable_scene(session, instance, stable, manifest["asset_sources"])
    assert enriched["objects_info"]["init_info"]["mug_231"]["args"]["model"] == "pskrgy"
    assert "mug_987" not in enriched["objects_info"]["init_info"]
    assert config_path.read_bytes() == config_before
    assert all(path.read_bytes() == original for path, original in originals.items())


def test_ambiguous_sampled_identity_fails_before_freezing(sampling_session):
    session, _, instance_dir, prefix, bindings = sampling_session
    key_path = instance_dir.parent / f"{prefix}_0_0_template.json"
    template = template_snapshot(
        {**bindings, "mug.n.04_2": "mug_232"},
        {"mug_231": ("mug", "pskrgy"), "mug_232": ("mug", "pskrgy")},
    )
    key_path.write_text(json.dumps(template))
    (instance_dir / f"{prefix}_0_1_template-tro_state.json").write_text("{}")

    with pytest.raises(ValueError, match="Ambiguous inserted model"):
        assign_variants(session)

    assert not (session.paths.session_dir / "variant_assignments.json").exists()
    assert not (session.paths.session_dir / "tro").exists()


def test_wrong_model_is_not_shared_across_tasks(sampling_session):
    session, _, instance_dir, prefix, bindings = sampling_session
    key_path = instance_dir.parent / f"{prefix}_0_0_template.json"
    key_path.write_text(json.dumps(template_snapshot(bindings, {"mug_231": ("mug", "amutpr")})))

    with pytest.raises(ValueError, match="Different inserted models use the same sampled name"):
        _shared_task_bindings(session, instance_dir.parent)


def test_unknown_query_role_fails_before_freezing(sampling_session):
    session, _, instance_dir, prefix, _ = sampling_session
    session.config["assets"]["requirements"]["mug"]["instances"] = ["mug.n.04_99"]
    (instance_dir / f"{prefix}_0_1_template-tro_state.json").write_text("{}")

    with pytest.raises(KeyError, match="mug.n.04_99"):
        assign_variants(session)

    assert not (session.paths.session_dir / "variant_assignments.json").exists()
    assert not (session.paths.session_dir / "tro").exists()


def test_shared_scene_protects_resolved_assets(sampling_session, monkeypatch):
    session, _, instance_dir, prefix, _ = sampling_session
    (instance_dir / f"{prefix}_0_1_template-tro_state.json").write_text("{}")
    assign_variants(session)
    assignments = json.loads(
        (session.paths.session_dir / "variant_assignments.json").read_text()
    )
    stable = json.loads((instance_dir.parent / "house_double_floor_lower_stable.json").read_text())
    enriched, _ = _enrich_stable_scene(session, assignments["instances"][0], stable, assignments["asset_sources"])
    intervents = {}
    for key in ("intervent_1", "intervent_2"):
        name = f"intervent_fixture_{key[-1]}"
        source = instance_dir / f"{key}.json"
        source.write_text(json.dumps(template_snapshot({"fixture.n.01_1": name})))
        intervents[key] = {"objects": {"used": [name]}, "entry": json.loads(source.read_text())}
    scene, assets = assemble_scene_assets(session, assignments, enriched, intervents)
    assert assets["requirements"]["mug"] == ["mug_231"]
    assert assets["assets"]["mug_231"]["source"] == "insert"
    assert "intervent_fixture_1" in scene["objects_info"]["init_info"]
    intervents["intervent_1"]["objects"]["used"] = ["mug_231"]
    with pytest.raises(ValueError, match="overlap protected"):
        assemble_scene_assets(session, assignments, enriched, intervents)
    intervents["intervent_1"]["objects"]["used"] = ["intervent_fixture_1"]
    intervents["intervent_2"]["objects"]["used"] = ["intervent_fixture_1"]
    with pytest.raises(ValueError, match="Intervening assets overlap between"):
        assemble_scene_assets(session, assignments, enriched, intervents)


@pytest.fixture
def simulated_preparation(sampling_session, monkeypatch):
    # Load external configuration before the fixture substitutes the simulation runtime.
    from joylo.gello.utils import og_teleop_cfg  # noqa: F401
    """Exercise the complete preparation loop with a deterministic simulator substitute."""
    import sys
    from types import SimpleNamespace

    import torch as th
    from omnigibson.object_states import OnTop, ToggledOn

    from memory_bench.collection import sample_instances as sampling
    from memory_bench.tests.helpers import freeze_intervent_sources, make_scene_snapshot, write_recording
    from memory_bench.utils.scene.state import read_json, write_json

    session, _, instance_dir, prefix, bindings = sampling_session
    session.config["ignored_doors"] = [
        "key_room_door", "intervent_room_sliding_door", "other_intervent_room_door",
    ]
    pose = {"position": [0, 0, 0], "orientation": [0, 0, 0, 1]}
    # Later Keys/Query need object templates, but no independent robot pose.
    for path in instance_dir.parent.glob(f"{prefix}_0_0_template.json"):
        template = read_json(path)
        template["metadata"]["task"]["robot_poses"] = {"robot": [pose]}
        path.write_text(json.dumps(template))
    stable_path = instance_dir.parent / "house_double_floor_lower_stable.json"
    stable = read_json(stable_path)
    stable["objects_info"]["init_info"]["unrelated"] = {"args": {"category": "fixture", "model": "other"}}
    stable["state"]["registry"]["object_registry"]["unrelated"] = {"settled": 0}
    stable["objects_info"]["init_info"]["door_fixture"] = {"args": {"category": "door", "model": "test"}}
    stable["state"]["registry"]["object_registry"]["door_fixture"] = {"open": False}
    for name, category, rooms in (
        ("key_room_door", "door", ["corridor_0", session.segments["key_1"]["room_id"]]),
        ("intervent_room_sliding_door", "sliding_door", ["corridor_0", session.segments["intervent_1"]["room_id"]]),
        ("other_intervent_room_door", "door", ["kitchen_0", session.segments["intervent_2"]["room_id"]]),
        ("garage_room_door", "door", ["corridor_0", "garage_0"]),
        ("visual_dependency_door", "door", ["kitchen_0", "living_room_1"]),
        ("single_corridor_door", "sliding_door", "corridor_0"),
        ("unrelated_room_door", "door", ["unused_room_0"]),
        ("outside_open_door", "door", ["kitchen_0", "garden_0"]),
        ("key_room_cabinet", "cabinet", [session.segments["key_1"]["room_id"]]),
    ):
        stable["objects_info"]["init_info"][name] = {
            "args": {"category": category, "model": "test", "in_rooms": rooms},
        }
        stable["state"]["registry"]["object_registry"][name] = {"open": False, "joint_pos": [0.0]}
    stable["state"]["registry"]["object_registry"]["outside_open_door"] = {"open": True, "joint_pos": [0.7]}
    stable["objects_info"]["init_info"]["garden_tree"] = {
        "args": {"category": "tree", "in_rooms": ["garden_0"]},
    }
    stable["state"]["registry"]["object_registry"]["garden_tree"] = {"position": [10, 10, 0]}
    stable_path.write_text(json.dumps(stable))
    for index in (1, 2, 3):
        source = {instance: {"object_name": name} for instance, name in bindings.items()}
        source["mug.n.04_1"]["on_top"] = bindings["countertop.n.01_1"]
        source["robot_poses"] = {"robot": [{**pose, "position": [index * 0.1, 0, 0]}]}
        (instance_dir / f"{prefix}_0_{index}_template-tro_state.json").write_text(json.dumps(source))
    assign_variants(session)
    instances = {}
    for index in (1, 2, 3):
        instances[str(index)] = {}
        for key in ("intervent_1", "intervent_2"):
            name = f"intervent_fixture_{key[-1]}"
            entry = make_scene_snapshot({"robot": 0, name: 0})
            entry["metadata"]["task"]["inst_to_name"] = {"fixture.n.01_1": name}
            entry["objects_info"]["init_info"][name]["args"]["in_rooms"] = [session.segments[key]["room_id"]]
            entry["state"]["registry"]["object_registry"][name]["offset"] = index
            directory = session.paths.intervent_rawdata_root / f"{key}_{index}"
            directory.mkdir(parents=True)
            source = directory / "source.hdf5"
            write_recording(source, entry, entry, session.segments[key]["activity"])
            write_json(directory / "entry.json", entry)
            write_json(directory / "exit.json", entry)
            manifest = {
                "identity": {"id": key}, "interface": {},
                "task": {"role": "intervent_task"},
                "source": {"hdf5": str(source), "demo": 0},
                "states": {"directory": str(directory), "entry": "entry.json", "exit": "exit.json"},
                "objects": {"used": [name]},
            }
            write_json(directory / "segment.json", manifest)
            instances[str(index)][key] = str((directory / "segment.json").resolve())
    freeze_intervent_sources(session, instances)

    class Robot:
        name = "robot"

        def __init__(self, scene):
            self.scene = scene
            self.position = [0, 0, 0]

        def reset(self):
            raise AssertionError("Preparation must not apply the teleop reset pose")

        def set_position_orientation(self, position, orientation, **kwargs):
            self.position = position
            self.scene.snapshot["state"]["registry"]["object_registry"][self.name] = {
                "position": list(position), "orientation": list(orientation), "joint_positions": [0.0],
            }

        def get_joint_positions(self):
            return th.tensor([0.0])

        def get_position_orientation(self):
            return th.tensor(self.position, dtype=th.float64), th.tensor([0, 0, 0, 1])

    class Scene:
        def __init__(self, snapshot):
            self.snapshot = deepcopy(snapshot)
            self.snapshot["init_info"] = {"args": {"scene_file": deepcopy(snapshot)}}
            self.snapshot["objects_info"]["init_info"]["robot"] = {"args": {"model": "r1pro"}}
            self.snapshot["state"]["registry"]["object_registry"]["robot"] = {"position": [0, 0, 0]}
            self.robots = [Robot(self)]
            self.trav_map = SimpleNamespace(floor_heights=[0])
            self._seg_map = SimpleNamespace(get_room_instance_by_point=lambda point: "kitchen_0")

        @property
        def objects(self):
            return [self.object_registry("name", name) for name in self.snapshot["objects_info"]["init_info"]]

        def save(self, **kwargs):
            return deepcopy(self.snapshot)

        def dump_state(self, **kwargs):
            return deepcopy(self.snapshot["state"])

        def load_state(self, state, **kwargs):
            self.snapshot["state"] = deepcopy(state)

        def restore(self, snapshot, **kwargs):
            self.snapshot = deepcopy(snapshot)

        def write_task_metadata(self, *, key, data):
            self.snapshot["metadata"]["task"][key] = deepcopy(data)

        def object_registry(self, field, name):
            def load(state, **kwargs):
                self.snapshot["state"]["registry"]["object_registry"][name] = deepcopy(state)

            def state():
                return self.snapshot["state"]["registry"]["object_registry"][name]

            def set_toggle(value):
                state()["toggled_on"] = value
                return True

            return SimpleNamespace(
                name=name,
                initialized=True,
                load_state=load,
                states={
                    OnTop: SimpleNamespace(get_value=lambda other: state().get("on_top") == other.name),
                    ToggledOn: SimpleNamespace(
                        get_value=lambda: state().get("toggled_on", False), set_value=set_toggle,
                    ),
                },
            )

    created, exit_codes = [], []

    def environment(*, configs):
        assert "garden_tree" not in configs["scene"]["scene_file"]["objects_info"]["init_info"]
        scene = Scene(configs["scene"]["scene_file"])
        env = SimpleNamespace(scene=scene, close=lambda: None)
        env.task = SimpleNamespace(
            update_activity=Mock(),
            initialize_activity=initialize_activity,
            sampler=SimpleNamespace(
                _parse_inroom_object_room_assignment=Mock(),
                _build_sampling_order=Mock(return_value=None),
                _sample_initial_conditions_final=Mock(return_value=None),
            ),
            compiled_task=SimpleNamespace(check_initial_conditions=Mock(return_value=(
                True, {"satisfied": [], "unsatisfied": []},
            ))),
        )
        created.append(env)
        return env

    def initialize_activity(env):
        mapping = env.scene.snapshot["metadata"]["task"]["inst_to_name"]

        class Object:
            def __init__(self, name):
                self.name = name

            def load_state(self, state, **kwargs):
                env.scene.snapshot["state"]["registry"]["object_registry"][self.name] = deepcopy(state)

        env.task.object_scopes = [{role: Object(name) for role, name in mapping.items()}]
        env.task.update_bddl_scope_metadata = lambda *args: None
        return True, {}

    physics_steps = 0

    def step_physics():
        nonlocal physics_steps
        physics_steps += 1
        if physics_steps % 120 == 0:
            created[-1].scene.snapshot["state"]["registry"]["object_registry"]["unrelated"]["settled"] += 1

    monkeypatch.setitem(sys.modules, "omnigibson", SimpleNamespace(
        Environment=environment,
        sim=SimpleNamespace(step_physics=step_physics),
        app=SimpleNamespace(_app=SimpleNamespace(post_quit=exit_codes.append)),
        shutdown=lambda: None,
    ))
    monkeypatch.setitem(sys.modules, "omnigibson.macros", SimpleNamespace(gm=SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "omnigibson.utils.python_utils", SimpleNamespace(
        recursively_convert_to_torch=deepcopy,
    ))
    return session, sampling, created, exit_codes


def test_prepared_instances_load_after_moving_output_root(simulated_preparation, tmp_path):
    import shutil

    from memory_bench.utils.scene.instances import load_instance_scene

    session, sampling, _, _ = simulated_preparation
    _, tro_root = sampling.sample_instances(session)
    tro_path = tro_root / "instance_0001.json"
    expected_instance, expected_scene = load_instance_scene(session, tro_path)
    destination = tmp_path / "relocated-memory-bench"
    shutil.move(session.paths.output_root, destination)
    config = deepcopy(session.config)
    config["paths"]["output_root"] = str(destination)
    config_path = tmp_path / "relocated.yaml"
    config_path.write_text(yaml.safe_dump(config))
    moved = Session.load(config_path)
    instance, scene = load_instance_scene(moved, moved.paths.resolve(str(tro_path.relative_to(session.paths.output_root))))
    assert instance == expected_instance and scene == expected_scene
    assert moved.paths.resolve(instance["source_tro"]).is_file()
    assert not Path(instance["source_tro"]).is_absolute()


def test_preparation_freezes_variant_unary_states_without_rewriting_sampled_tros(simulated_preparation, monkeypatch):
    from memory_bench.tasks import TASKS
    from memory_bench.utils.scene.instances import load_instance_scene
    from memory_bench.utils.scene.state import scene_objects

    session, sampling, _, _ = simulated_preparation
    task = session.task
    initial = {
        variant: {
            **task.init[variant],
            "key_1": [
                *task.init[variant]["key_1"],
                ["toggled_on", "mug.n.04_1"] if variant == "A" else ["not", ["toggled_on", "mug.n.04_1"]],
            ],
        }
        for variant in task.variants
    }
    monkeypatch.setitem(TASKS, task.task_name, replace(task, init=initial))
    assignments = read_json(session.paths.session_dir / "variant_assignments.json")
    sources = {
        session.paths.resolve(entry["source_tro"]): session.paths.resolve(entry["source_tro"]).read_bytes()
        for entry in assignments["instances"]
    }
    _, tro_root = sampling.sample_instances(session)
    observed = set()
    for path in sorted(tro_root.glob("*.json")):
        instance, scene = load_instance_scene(session, path)
        state = scene_objects(scene)["mug_231"]
        assert state.get("toggled_on", False) is (instance["variant_id"] == "A")
        assert state["on_top"] == "bar_egwapq_0"
        observed.add(instance["variant_id"])
    assert observed == {"A", "B"}
    assert all(path.read_bytes() == original for path, original in sources.items())


def test_preparation_rejects_variant_conditions_that_drift_after_sampling(simulated_preparation, monkeypatch):
    session, sampling, created, exit_codes = simulated_preparation
    import omnigibson as og

    original_step = og.sim.step_physics

    def drift():
        original_step()
        state = created[-1].scene.snapshot["state"]["registry"]["object_registry"].get("mug_231", {})
        if "on_top" in state:
            state["on_top"] = "wrong_support"

    monkeypatch.setattr(og.sim, "step_physics", drift)
    with pytest.raises(ValueError, match="First-Key initial conditions are not satisfied for variant"):
        sampling.sample_instances(session)
    assert exit_codes == [1]
    assert not list((session.paths.session_dir / "tro").glob("*.json"))


def test_sampling_cli_configures_simulator_before_recording_decode(simulated_preparation, monkeypatch):
    import sys
    from types import SimpleNamespace

    session, sampling, created, _ = simulated_preparation

    class Settings(SimpleNamespace):
        def __setattr__(self, name, value):
            if self.__dict__.get("locked", False) and name != "locked":
                raise RuntimeError("Simulator settings are locked after launch")
            super().__setattr__(name, value)

    settings = Settings()
    original = sampling.FrameReader

    def launch_reader(*args, **kwargs):
        assert os.environ["OMNIGIBSON_DATA_PATH"] == str(session.paths.omnigibson_data_root)
        assert os.environ["OMNIGIBSON_TASK_INSTANCES_DATASET"] == "previous-instances"
        settings.locked = True
        return original(*args, **kwargs)

    monkeypatch.setitem(sys.modules, "omnigibson.macros", SimpleNamespace(gm=settings))
    monkeypatch.setattr(sampling, "FrameReader", launch_reader)
    monkeypatch.setattr(sampling.Session, "load", lambda _: session)
    monkeypatch.setattr(sys, "argv", ["sample_instances", "session.yaml"])
    monkeypatch.setenv("OMNIGIBSON_DATA_PATH", "previous-data")
    monkeypatch.setenv("OMNIGIBSON_TASK_INSTANCES_DATASET", "previous-instances")
    sampling.main()
    tro_root = session.paths.session_dir / "tro"
    assert settings.HEADLESS is True
    assert len(created) == 1 and len(list(tro_root.glob("*.json"))) == 3


@pytest.mark.parametrize("explicit_source_bindings", [False, True])
def test_sampling_writes_only_shared_template_and_final_tros(simulated_preparation, explicit_source_bindings):
    from memory_bench.utils.scene.instances import load_instance_scene
    from memory_bench.utils.scene.state import read_json, scene_objects

    session, sampling, created, _ = simulated_preparation
    if explicit_source_bindings:
        assignments = read_json((session.paths.session_dir / "variant_assignments.json"))
        for entry in assignments["instances"]:
            source = session.paths.resolve(entry["source_tro"])
            template = read_json(source.parent.parent / (
                f"{session.scene_model}_task_{session.task.key_activities[0]}_0_0_template.json"
            ))
            bindings = dict(template["metadata"]["task"]["inst_to_name"])
            tro = read_json(source)
            first, second = "cabinet.n.01_1", "cabinet.n.01_2"
            bindings[first], bindings[second] = bindings[second], bindings[first]
            tro[first], tro[second] = tro[second], tro[first]
            tro["inst_to_name"] = bindings
            source.write_text(json.dumps(tro))
    template_path, tro_root = sampling.sample_instances(session)
    root = template_path.parent
    assert {path.name for path in root.iterdir()} == {
        "variant_assignments.json", "scene_template.json", "tro", "assets.json", "intervent_assignments.json"
    }
    assert len(list(tro_root.glob("*.json"))) == 3
    shared_positions = set()
    for path in sorted(tro_root.glob("*.json")):
        record, scene = load_instance_scene(session, path)
        assert record["validation"] == {"first_key_initial_predicates": {"satisfied": [], "unsatisfied": []}}
        assert "key_entries" not in record and "query_start" not in record
        assert record["robot"] == scene["robot"]
        assert record["robot"]["position"] == [record["instance_id"] * 0.1, 0, 0]
        assert set(record["robot"]) == {"position", "orientation"}
        assert "robot" not in scene_objects(record) and "robot" not in scene_objects(scene)
        assert "robot" not in scene["objects_info"]["init_info"]
        raw = read_json(path)
        assert not {"bindings", "variant_id", "assignments", "seed", "status", "task_metadata"} & raw.keys()
        assert scene["metadata"]["task"]["inst_to_name"] == record["bindings"]["key_1"]
        shared_positions.add(tuple(record["robot"]["position"]))
        assert scene_objects(scene)["unrelated"]["settled"] == 3
        assert scene_objects(scene)["door_fixture"]["open"] is False
        for name in ("key_room_door", "intervent_room_sliding_door", "other_intervent_room_door"):
            assert name not in scene_objects(scene)
            assert name not in scene["objects_info"]["init_info"]
            assert name not in scene_objects(record)
        for name in (
            "key_room_cabinet", "garage_room_door", "single_corridor_door",
            "visual_dependency_door",
        ):
            assert scene_objects(scene)[name] == {"open": False, "joint_pos": [0.0]}
        assert scene_objects(scene)["outside_open_door"] == {"open": True, "joint_pos": [0.7]}
        assert "unrelated_room_door" not in scene_objects(scene)
        assert "unrelated_room_door" not in scene["objects_info"]["init_info"]
        assert "unrelated" in scene_objects(record)
        assert "door_fixture" not in scene_objects(record)
        for name in ("intervent_fixture_1", "intervent_fixture_2"):
            assert scene_objects(scene)[name]["offset"] == record["instance_id"]
        for role, name in record["bindings"]["key_1"].items():
            assert scene_objects(scene)[name]["object_name"] == name
    assert len(shared_positions) == 3
    assert scene_objects(read_json(template_path))["unrelated"]["settled"] == 1
    assert scene_objects(read_json(template_path))["door_fixture"]["open"] is False
    for name in ("key_room_door", "intervent_room_sliding_door", "other_intervent_room_door"):
        assert name not in scene_objects(read_json(template_path))
    assert len(created) == 1
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in root.rglob("*.json")}
    with pytest.raises(FileExistsError, match="Prepared instances already exist"):
        sampling.sample_instances(session)
    assert len(created) == 1
    assert all((path.read_bytes(), path.stat().st_mtime_ns) == saved for path, saved in before.items())


def test_sampling_preserves_dependency_doors_and_honors_explicit_removal(simulated_preparation, monkeypatch):
    from joylo.gello.utils.og_teleop_cfg import ROOM_DEPENDENCIES

    session, sampling, _, _ = simulated_preparation
    dependencies = deepcopy(ROOM_DEPENDENCIES[session.scene_model])
    dependencies["kitchen"].append("garage")
    monkeypatch.setitem(ROOM_DEPENDENCIES, session.scene_model, dependencies)
    session.config["ignored_doors"] = ["single_corridor_door", "outside_open_door"]
    template_path, _ = sampling.sample_instances(session)
    template = read_json(template_path)
    assert "garage_0" in template["metadata"]["task"]["memory_bench_rooms"]
    assert "living_room_1" in template["metadata"]["task"]["memory_bench_rooms"]
    assert template["metadata"]["task"]["memory_bench_navigation_rooms"] == [
        "corridor_0", "kitchen_0", "living_room_0",
    ]
    for name in ("garage_room_door", "visual_dependency_door"):
        assert template["state"]["registry"]["object_registry"][name] == {"open": False, "joint_pos": [0.0]}
    for name in ("single_corridor_door", "outside_open_door"):
        assert name not in template["objects_info"]["init_info"]
        assert name not in template["state"]["registry"]["object_registry"]
    for name in ("key_room_door", "intervent_room_sliding_door", "other_intervent_room_door"):
        assert template["state"]["registry"]["object_registry"][name] == {"open": False, "joint_pos": [0.0]}
    assert "unrelated_room_door" not in template["objects_info"]["init_info"]
    assert "unrelated_room_door" not in template["state"]["registry"]["object_registry"]


@pytest.mark.parametrize("configured", [False, True])
def test_sampling_without_ignored_doors_preserves_doors(simulated_preparation, configured):
    session, sampling, _, _ = simulated_preparation
    session.config.pop("ignored_doors")
    if configured:
        session.config["ignored_doors"] = []
    template_path, _ = sampling.sample_instances(session)
    template = read_json(template_path)
    for name in ("key_room_door", "intervent_room_sliding_door", "other_intervent_room_door"):
        assert template["state"]["registry"]["object_registry"][name] == {"open": False, "joint_pos": [0.0]}


@pytest.mark.parametrize("name, message", [
    ("missing_door", "Ignored doors are missing"),
    ("unrelated", "Ignored object is not a door"),
    ("top_cabinet_tynnnw_0", "Ignored doors are required by the tasks"),
])
def test_sampling_rejects_invalid_ignored_doors_before_loading_scene(simulated_preparation, name, message):
    session, sampling, created, _ = simulated_preparation
    session.config["ignored_doors"] = [name]
    with pytest.raises(ValueError, match=message):
        sampling.sample_instances(session)
    assert not created


@pytest.mark.parametrize("task_id, removed", [
    ("mb001", {"door_pxhbim_0", "door_pxhbim_1"}),
    ("mb002", {"door_pxhbim_0", "door_pxhbim_1"}),
    ("mb004", {"door_pxhbim_0", "door_pxhbim_1"}),
    ("mb006", {"door_pxhbim_1", "door_pxhbim_2"}),
])
def test_upper_floor_configs_remove_their_named_passages(simulated_preparation, task_id, removed):
    from memory_bench.utils.scene.instances import load_instance_scene

    session, sampling, _, _ = simulated_preparation
    config_path = next(Path("memory_bench/configs").glob(f"{task_id}_*.yaml"))
    session.config["ignored_doors"] = Session.load(config_path).config["ignored_doors"]
    stable_path = session.paths.scene_json_dir / f"{session.scene_model}_stable.json"
    stable = read_json(stable_path)
    door_rooms = {
        "door_pxhbim_0": ["living_room_0", "bathroom_1"],
        "door_pxhbim_1": ["living_room_0", "bedroom_0"],
        "door_pxhbim_2": ["living_room_0", "bedroom_1"],
        "door_pxhbim_3": ["living_room_0", "bedroom_2"],
        "door_dlncrt_0": ["bathroom_0"],
        "door_pevmgl_0": ["bathroom_0"],
    }
    for name, rooms in door_rooms.items():
        stable["objects_info"]["init_info"][name] = {"args": {"category": "door", "in_rooms": rooms}}
        stable["state"]["registry"]["object_registry"][name] = {"open": False}
    stable_path.write_text(json.dumps(stable))
    template_path, tro_root = sampling.sample_instances(session)
    scenes = [read_json(template_path)]
    scenes.extend(load_instance_scene(session, path)[1] for path in tro_root.glob("*.json"))
    # These doors only belong to a room outside this fixture's retained rooms.
    removed = removed | {"door_dlncrt_0", "door_pevmgl_0"}
    for scene in scenes:
        for name in door_rooms:
            assert (name in scene["objects_info"]["init_info"]) == (name not in removed)
            assert (name in scene["state"]["registry"]["object_registry"]) == (name not in removed)


def test_sampling_failure_preserves_completed_tros(simulated_preparation, monkeypatch):
    from memory_bench.utils.scene.state import read_json

    session, sampling, created, exit_codes = simulated_preparation
    original_write = sampling.write_json_atomic

    def interrupt(path, value):
        if path.name == "instance_0002.json":
            raise OSError("Simulated interruption")
        original_write(path, value)

    monkeypatch.setattr(sampling, "write_json_atomic", interrupt)
    with pytest.raises(OSError, match="Simulated interruption"):
        sampling.sample_instances(session)
    assert exit_codes == [1]
    root = session.paths.session_dir
    first = root / "tro/instance_0001.json"
    saved = first.read_bytes(), first.stat().st_mtime_ns
    assert not (root / "tro/instance_0002.json").exists()
    with pytest.raises(FileExistsError, match="Prepared instances already exist"):
        sampling.sample_instances(session)
    assert (first.read_bytes(), first.stat().st_mtime_ns) == saved
    assert len(list((root / "tro").glob("*.json"))) == 1
    assert len(created) == 1
    assignments = read_json(root / "variant_assignments.json")
    assert assignments["instances"][0]["instance_id"] == read_json(first)["instance_id"]


def test_failed_variant_sampling_does_not_publish_tro(simulated_preparation, monkeypatch):
    from memory_bench.utils.scene.state import read_json

    session, sampling, _, exit_codes = simulated_preparation
    first = read_json(session.paths.session_dir / "variant_assignments.json")["instances"][0]
    path = session.paths.resolve(first["source_tro"])
    tro = read_json(path)
    bindings = dict(first["bindings"]["key_1"])
    a, b = "cabinet.n.01_1", "cabinet.n.01_2"
    bindings[a], bindings[b] = bindings[b], bindings[a]
    tro["inst_to_name"] = bindings
    path.write_text(json.dumps(tro))
    og = sys.modules["omnigibson"]
    environment = og.Environment

    def failing_environment(**kwargs):
        env = environment(**kwargs)
        env.task.sampler._sample_initial_conditions_final.return_value = "unreachable support"
        return env

    monkeypatch.setattr(og, "Environment", failing_environment)
    with pytest.raises(ValueError, match="unreachable support"):
        sampling.sample_instances(session)
    assert exit_codes == [1]
    assert not (session.paths.session_dir / "tro").exists()


def test_failed_initial_predicates_do_not_publish_tro(simulated_preparation, monkeypatch):
    session, sampling, _, exit_codes = simulated_preparation
    og = sys.modules["omnigibson"]
    environment = og.Environment

    def failing_environment(**kwargs):
        env = environment(**kwargs)
        env.task.compiled_task.check_initial_conditions.return_value = (
            False, {"satisfied": [], "unsatisfied": ["inside"]},
        )
        return env

    monkeypatch.setattr(og, "Environment", failing_environment)
    with pytest.raises(ValueError, match="First-Key initial BDDL predicates are not satisfied"):
        sampling.sample_instances(session)
    assert exit_codes == [1]
    assert not (session.paths.session_dir / "tro").exists()


def test_collection_reads_reformatted_intervent_allocation(simulated_preparation):
    from memory_bench.utils.scene.instances import load_instance_scene

    session, sampling, created, _ = simulated_preparation
    template_path, tro_root = sampling.sample_instances(session)
    allocation_path = template_path.parent / "intervent_assignments.json"
    allocation_path.write_text(allocation_path.read_text() + "\n")
    assert load_instance_scene(session, tro_root / "instance_0001.json")[0]["instance_id"] == 1
    assert len(created) == 1


def test_collector_restores_template_and_tro_without_scene_copy(simulated_preparation):
    from memory_bench.collection.collect_session import SessionCollector
    from memory_bench.utils.scene.instances import load_instance_scene

    session, sampling, created, _ = simulated_preparation
    template, tro_root = sampling.sample_instances(session)
    tro_path = tro_root / "instance_0001.json"
    _, expected_scene = load_instance_scene(session, tro_path)
    recording = template.parent / "recordings"
    collector = SessionCollector(session, tro_path, recording)
    live_scene = created[0].scene
    robot_state = deepcopy(live_scene.snapshot["state"]["registry"]["object_registry"]["robot"])
    robot_info = deepcopy(live_scene.snapshot["objects_info"]["init_info"]["robot"])
    collector.restore_initial_scene(live_scene)
    expected_scene["objects_info"]["init_info"]["robot"] = robot_info
    expected_scene["state"]["registry"]["object_registry"]["robot"] = robot_state
    assert created[0].scene.snapshot == expected_scene
    assert "robot" not in collector.scene_file["objects_info"]["init_info"]
    assert not recording.exists()
    assert not list(template.parent.rglob("scene.json"))


@pytest.mark.parametrize("serialized", [False, True])
def test_preparation_only_freezes_raw_sources(collected_episode, monkeypatch, serialized):
    session, _, _, _, inventory_path = collected_episode
    root = session.paths.session_dir
    (root / "intervent_assignments.json").unlink()
    variants = (root / "variant_assignments.json").read_bytes()
    inventory = read_json(inventory_path)
    if serialized:
        for task in inventory["tasks"].values():
            for candidate in task["candidates"]:
                with h5py.File(session.paths.resolve(candidate["hdf5"]), "a") as stream:
                    group = stream["data"][f"demo_{candidate['demo']}"]
                    count = len(group["state_json"])
                    del group["state_json"]
                    # Preparation must not try to decode these opaque serialized states.
                    group.create_dataset("state", data=[[0.0]] * count)
                    group.create_dataset("state_size", data=[1] * count)
    sources = {item["hdf5"]: session.paths.resolve(item["hdf5"]).read_bytes()
               for task in inventory["tasks"].values() for item in task["candidates"]}

    original_import = builtins.__import__

    def import_without_simulator(name, *args, **kwargs):
        if name == "omnigibson" or name.startswith("omnigibson."):
            raise AssertionError("Intervention preparation must not import the simulator")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_simulator)
    assigned = prepare_intervents(session, inventory)
    assert all(set(source) == {"hdf5", "demo"} for refs in assigned.values() for source in refs.values())
    frozen = (root / "intervent_assignments.json").read_bytes()
    for task in inventory["tasks"].values():
        task["candidates"] = []
    with pytest.raises(FileExistsError, match="Intervention assignments already exist"):
        prepare_intervents(session, inventory)
    assert (root / "intervent_assignments.json").read_bytes() == frozen
    assert (root / "variant_assignments.json").read_bytes() == variants
    assert all(session.paths.resolve(path).read_bytes() == content for path, content in sources.items())
    assert not session.paths.resolve("segments").exists()
    assert not list(session.paths.output_root.rglob("*normalized*"))
    assert not session.paths.reports_dir.exists()


@pytest.mark.parametrize("count", [3, 4, 6, 10])
def test_preparation_samples_interventions_without_replacement_each_round(collected_episode, count):
    session, _, _, _, inventory_path = collected_episode
    root = session.paths.session_dir
    output_path = root / "intervent_assignments.json"
    output_path.unlink()
    variants_path = root / "variant_assignments.json"
    variants = read_json(variants_path)
    variants["instances"] = [
        {**variants["instances"][0], "instance_id": index} for index in range(1, count + 1)
    ]
    variants_path.write_text(json.dumps(variants))

    inventory = read_json(inventory_path)
    candidates = inventory["tasks"]["intervent_1"]["candidates"]
    original = session.paths.resolve(candidates[0]["hdf5"])
    for index in range(3):
        extra = original.with_name(f"extra_source_{index}.hdf5")
        extra.write_bytes(original.read_bytes())
        candidates.append({**candidates[0], "hdf5": str(extra)})

    assigned = prepare_intervents(session, inventory)
    paths = [refs["intervent_1"]["hdf5"] for refs in assigned.values()]
    pool = {str(session.paths.resolve(candidate["hdf5"])) for candidate in candidates}
    assert len(paths) == count
    for start in range(0, count, len(pool)):
        round_paths = paths[start : start + len(pool)]
        assert len(set(round_paths)) == len(round_paths)
        assert set(round_paths) <= pool
    assert all(refs["intervent_2"] == assigned["1"]["intervent_2"] for refs in assigned.values())
    assert load_intervent_assignments(session) == assigned

    output_path.unlink()
    assert prepare_intervents(session, inventory) == assigned
    output_path.unlink()
    session.instance_sampling["seed"] = 42
    assert prepare_intervents(session, inventory) != assigned


@pytest.mark.parametrize("session_id, task_id, source_list", [
    ("mb000_retrieve_bottle_of_milk", 22, "task22_navigation_sources.json"),
    ("mb003_place_radio_by_previous_state", 34, "task34_stable_poster_sources.json"),
])
def test_preparation_uses_screened_sources(collected_episode, session_id, task_id, source_list):
    session, _, _, _, inventory_path = collected_episode
    root = session.paths.session_dir
    (root / "intervent_assignments.json").unlink()
    variants_path = root / "variant_assignments.json"
    variants = read_json(variants_path)
    variants["instances"].append({**variants["instances"][0], "instance_id": 2})
    variants_path.write_text(json.dumps(variants))

    inventory = read_json(inventory_path)
    session.config["session_id"] = inventory["session_id"] = session_id
    session.segments["intervent_1"]["source"] = {"task_id": 0}
    session.segments["intervent_2"]["source"] = {"task_id": task_id}
    candidates = inventory["tasks"]["intervent_2"]["candidates"]
    candidate = candidates[0]
    source = session.paths.resolve(candidate["hdf5"])
    accepted = read_json(Path(__file__).resolve().parents[2] / "tools" / source_list)
    selected = source.with_name(next(name for name, demo in accepted.items() if demo == candidate["demo"]))
    selected.write_bytes(source.read_bytes())
    candidates.append({**candidate, "hdf5": str(selected)})

    assigned = prepare_intervents(session, inventory)
    expected = {"hdf5": str(selected), "demo": candidate["demo"]}
    assert [refs["intervent_2"] for refs in assigned.values()] == [expected, expected]


def test_preparation_rejects_incompatible_asset_metadata(collected_episode, capsys):
    session, _, _, _, inventory_path = collected_episode
    root = session.paths.session_dir
    (root / "intervent_assignments.json").unlink()
    variants = read_json(root / "variant_assignments.json")
    variants["instances"].append({**variants["instances"][0], "instance_id": 2})
    (root / "variant_assignments.json").write_text(json.dumps(variants))
    inventory = read_json(inventory_path)
    candidate = inventory["tasks"]["intervent_1"]["candidates"][0]
    source = session.paths.resolve(candidate["hdf5"])
    incompatible = source.with_name("incompatible.hdf5")
    incompatible.write_bytes(source.read_bytes())
    name = candidate["used"][0]
    with h5py.File(incompatible, "a") as stream:
        scene = json.loads(stream["data"].attrs["scene_file"])
        scene["objects_info"]["init_info"][name]["args"]["model"] = "different_model"
        stream["data"].attrs["scene_file"] = json.dumps(scene)
    inventory["tasks"]["intervent_1"]["candidates"].append({**candidate, "hdf5": str(incompatible)})

    assigned = prepare_intervents(session, inventory)
    assert all(refs["intervent_1"] == {"hdf5": str(source), "demo": candidate["demo"]} for refs in assigned.values())
    assert f"Conflicting asset {name}: model" in capsys.readouterr().out
    assert not session.paths.reports_dir.exists()

