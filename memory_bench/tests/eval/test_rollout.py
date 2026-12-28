import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import pytest

from memory_bench.eval import eval as eval_cli
from memory_bench.eval import evaluator
from memory_bench.eval.dataset import EvaluationDataset, EvaluationEpisode
from memory_bench.eval.evaluator import EvalConfig
from memory_bench.eval.utils.eval_utils import ACTION_DIM, CAMERA_IMAGE_SIZES
from memory_bench.eval.utils.history_utils import TaskHistory
from memory_bench.utils.scene.state import read_json, write_json_atomic


def _dummy_obs(seed_val: float = 0.0) -> dict[str, np.ndarray]:
    obs = {"observation.state": np.full((61,), seed_val, dtype=np.float32)}
    for cam, size in CAMERA_IMAGE_SIZES.items():
        obs[f"observation.rgb.{cam}"] = np.zeros((size, size, 3), dtype=np.uint8)
    return obs


def _fake_snapshot(obj_model: str = "book_a") -> dict:
    return {
        "robot": {"name": "robot_r1"},
        "objects_info": {
            "init_info": {
                "robot_r1": {"args": {"model": "r1pro", "action_normalize": False}},
                "book_1": {"args": {"category": "book", "model": obj_model, "scale": [1.0, 1.0, 1.0], "fixed_base": False}},
            }
        },
    }


class _FakeMetric:
    def __init__(self, payload: dict):
        self.payload = payload
        self.reset_calls = 0
        self.step_calls = 0

    def reset(self):
        self.reset_calls += 1

    def step(self, **kwargs):
        self.step_calls += 1

    def aggregate(self):
        return dict(self.payload)


def test_cli_selects_task_bundle_and_indexes_in_manifest_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    metadata = tmp_path / "outputs/datasets/memory_bench_task_instances/metadata"
    metadata.mkdir(parents=True)
    episodes = []
    histories = {}
    policy_root = tmp_path / "policy"
    policy_root.mkdir()
    for i in [104, 100, 120]:
        episode_id = f"episode_{i:08d}"
        filename = f"{episode_id}.bin"
        (policy_root / filename).touch()
        episodes.append(
            {
                "episode_id": episode_id,
                "episode_index": i,
                "query_start_frame": 1,
                "query_start_scene_file": filename,
                "variant_id": "B",
                "segment_order": ["key_1", "query"],
            }
        )
        histories[episode_id] = {
            "num_frames": 1,
            "fps": 30,
            "observations": filename,
            "videos": {k: {"path": filename} for k in CAMERA_IMAGE_SIZES},
        }
    rows = []
    for index, name in enumerate(["task_a", "task_b"]):
        mean = 1.5 if name == "task_a" else 1270.76
        rows.append({"task_index": index, "task_name": name, "task": name, "mean_query_steps": mean})
        records = episodes[:1] if name == "task_a" else episodes
        write_json_atomic(metadata / name / "test_episodes.json", {"task_name": name, "instances": records})
        state_file = f"{name}.parquet"
        (policy_root / state_file).touch()
        write_json_atomic(
            metadata / name / "task_history.json",
            {
                "episodes": {
                    row["episode_id"]: {**histories[row["episode_id"]], "observations": state_file}
                    for row in records
                }
            },
        )
    (metadata / "task.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    for row in rows:
        name = row["task_name"]
        dataset = EvaluationDataset.load(name, task_instances_root=metadata.parent)
        assert (dataset.instruction, dataset.mean_query_steps) == (row["task"], row["mean_query_steps"])
        episode = dataset.episodes[0]
        assert episode.query_start_scene_file == metadata.parent / episodes[0]["query_start_scene_file"]
        for ep in dataset.episodes:
            history = TaskHistory(policy_root, ep.history)
            assert history.states == policy_root / f"{name}.parquet"
            assert history.videos == {camera: policy_root / f"{ep.episode_id}.bin" for camera in CAMERA_IMAGE_SIZES}

    runs = []

    def capture_run(self):
        runs.append((self.dataset, self.config, self.max_steps))
        return True

    monkeypatch.setattr(eval_cli.Evaluator, "run", capture_run)
    argv = ["run", "--task-name", "task_b", "--policy", "local"]
    for selection, expected in [
        ([], None),
        (["--instance-indices", "1", "--step-multiplier", "1.5", "--num-envs", "2", "--write-video"], [1]),
        (["--instance-indices", "2", "0"], [2, 0]),
    ]:
        monkeypatch.setattr(sys, "argv", argv + selection)
        eval_cli.main()
        dataset, config, max_steps = runs[-1]
        assert dataset.root == metadata.parent
        assert max_steps == (1907 if "--step-multiplier" in selection else 2542)
        assert config.instance_indices == expected
        assert config.num_envs == (2 if "--num-envs" in selection else 1)
        assert config.write_video == ("--write-video" in selection)
        assert [episode.episode_id for episode in dataset.episodes] == [record["episode_id"] for record in episodes]

    for invalid in [["-1"], ["3"], ["1", "1"]]:
        monkeypatch.setattr(sys, "argv", argv + ["--instance-indices", *invalid])
        with pytest.raises(SystemExit) as exc:
            eval_cli.main()
        assert exc.value.code == 2
    assert len(runs) == 3

    monkeypatch.setattr(sys, "argv", argv + ["--max-steps", "42"])
    with pytest.raises(SystemExit):
        eval_cli.parse_args()


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_invalid_step_multiplier(tmp_path, monkeypatch, value):
    monkeypatch.setattr(sys, "argv", ["run", "--task-name", "test", "--step-multiplier", str(value)])
    with pytest.raises(SystemExit) as exc:
        eval_cli.parse_args()
    assert exc.value.code == 2
    with pytest.raises(ValueError, match="step_multiplier"):
        EvalConfig(output_dir=tmp_path, step_multiplier=value)


@pytest.mark.parametrize("mean", [None, 0, -1, True, "5", float("nan"), float("inf")])
def test_evaluation_requires_valid_query_mean(tmp_path, mean):
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    row = {"task_name": "test", "max_steps": 5}
    if mean is not None:
        row["mean_query_steps"] = mean
    (metadata / "task.jsonl").write_text(json.dumps(row))
    with pytest.raises(ValueError, match="mean_query_steps"):
        EvaluationDataset.load("test", tmp_path)


def test_batched_rollout_handles_staggered_completion_metrics_and_video(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: seed)
    ep0 = EvaluationEpisode("episode_00000100", "A", 1, tmp_path / "q0.json", {"observations": "ep0.parquet"})
    ep1 = EvaluationEpisode("episode_00000101", "B", 1, tmp_path / "q1.json", {"observations": "ep1.parquet"})
    write_json_atomic(ep0.query_start_scene_file, _fake_snapshot())
    write_json_atomic(ep1.query_start_scene_file, _fake_snapshot())
    dataset = EvaluationDataset("task", tmp_path, "Query", 1, [ep0, ep1])

    policy = Mock()
    policy.act.side_effect = [
        np.ones((2, ACTION_DIM), dtype=np.float32),
        np.full((2, ACTION_DIM), 2.0, dtype=np.float32),
    ]

    env = Mock()
    env.num_envs = 2
    env.restore_batch.return_value = ({0: [False, False], 1: [False, False]}, {})
    env.initial_observations.return_value = [_dummy_obs(0.0), _dummy_obs(1.0)]
    env.step.side_effect = [
        [_dummy_obs(2.0), _dummy_obs(3.0)],
        [_dummy_obs(4.0), _dummy_obs(5.0)],
    ]
    # Step 0: ep0 succeeds, ep1 still incomplete. Step 1: ep1 reaches step_limit with 1/2 predicates satisfied.
    env.goal_satisfaction.side_effect = [[True, True], [False, False], [False, True]]
    metrics_by_env = {
        0: [_FakeMetric({"agent_distance": {"base": 1.2, "left": 0.3, "right": 0.4}})],
        1: [_FakeMetric({"agent_distance": {"base": 2.4, "left": 0.5, "right": 0.6}})],
    }
    env.create_metrics.side_effect = lambda env_idx: metrics_by_env[env_idx]

    written_frames = []
    fake_writers = []

    def fake_create_writer(fpath, resolution, rate):
        container = Mock()
        stream = Mock()
        stream.encode.return_value = []
        fake_writers.append((fpath, resolution, rate, container, stream))
        return container, stream

    monkeypatch.setattr(evaluator, "create_video_writer", fake_create_writer)
    monkeypatch.setattr(
        evaluator,
        "write_video",
        lambda frames, video_writer, batch_size, mode: written_frames.append((frames.shape, mode, video_writer)),
    )

    config = EvalConfig(output_dir=tmp_path, num_envs=2, seed=11, write_video=True, video_fps=30)
    video_dir = tmp_path / "videos"
    video_dir.mkdir()
    results = evaluator.Evaluator(dataset, policy, config).rollout_batch([ep0, ep1], env, video_dir=video_dir)

    assert policy.reset.call_args == call(seed=11, num_envs=2)
    assert policy.prepare_history.call_args == call([ep0.history, ep1.history])
    assert policy.act.call_args_list[0].args[1] == "Query"
    assert policy.act.call_args_list[1].args[1] == "Query"

    # Step 1 must zero out finished slot 0 while driving active slot 1.
    step1_actions = env.step.call_args_list[1].args[0]
    np.testing.assert_array_equal(step1_actions[0], np.zeros(ACTION_DIM, dtype=np.float32))
    np.testing.assert_array_equal(step1_actions[1], np.full(ACTION_DIM, 2.0, dtype=np.float32))

    assert (results[ep0.episode_id]["steps"], results[ep0.episode_id]["end_reason"], results[ep0.episode_id]["success"]) == (1, "success", True)
    assert (results[ep1.episode_id]["steps"], results[ep1.episode_id]["end_reason"], results[ep1.episode_id]["success"]) == (2, "step_limit", False)
    assert "q_score" not in results[ep0.episode_id] and "q_score" not in results[ep1.episode_id]
    assert results[ep0.episode_id]["agent_distance"]["base"] == 1.2
    assert results[ep1.episode_id]["agent_distance"]["base"] == 2.4
    assert len(fake_writers) == 2
    assert all(shape == (1, 448, 672, 3) and mode == "rgb" for shape, mode, _ in written_frames)
    assert len(written_frames) == 3  # 1 frame for ep0 + 2 frames for ep1
    assert all(container.close.called for _, _, _, container, _ in fake_writers)


def test_invalid_action_is_an_error_before_advancing_physics(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: seed)
    episode = EvaluationEpisode("ep", "A", 1, tmp_path / "q.json", {})
    write_json_atomic(episode.query_start_scene_file, _fake_snapshot())
    dataset = EvaluationDataset("task", tmp_path, "Q", 1, [episode])

    env = Mock()
    env.num_envs = 1
    env.restore_batch.return_value = ({0: [False]}, {})
    env.initial_observations.return_value = [_dummy_obs()]
    env.create_metrics.return_value = []
    policy = Mock()
    policy.act.return_value = np.full((1, ACTION_DIM), np.nan, dtype=np.float32)

    config = EvalConfig(output_dir=tmp_path, num_envs=1, seed=0)
    results = evaluator.Evaluator(dataset, policy, config).rollout_batch([episode], env)
    result = results["ep"]

    assert (result["status"], result["end_reason"], result["steps"]) == ("error", "act", 0)
    assert "q_score" not in result
    env.step.assert_not_called()


def test_restore_failure_isolates_failed_slot_from_healthy_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: seed)
    ep0 = EvaluationEpisode("ep_bad", "A", 1, tmp_path / "bad.json", {"id": 0})
    ep1 = EvaluationEpisode("ep_ok", "B", 1, tmp_path / "ok.json", {"id": 1})
    write_json_atomic(ep0.query_start_scene_file, _fake_snapshot())
    write_json_atomic(ep1.query_start_scene_file, _fake_snapshot())
    dataset = EvaluationDataset("task", tmp_path, "Q", 1, [ep0, ep1])

    env = Mock()
    env.num_envs = 2
    env.restore_batch.return_value = ({1: [False]}, {0: ValueError("bad snapshot")})
    env.initial_observations.return_value = [_dummy_obs(), _dummy_obs()]
    env.step.return_value = [_dummy_obs(), _dummy_obs()]
    env.goal_satisfaction.return_value = [True]
    env.create_metrics.return_value = []
    policy = Mock()
    policy.act.return_value = np.zeros((2, ACTION_DIM), dtype=np.float32)

    config = EvalConfig(output_dir=tmp_path, num_envs=2, seed=0)
    results = evaluator.Evaluator(dataset, policy, config).rollout_batch([ep0, ep1], env)

    assert results["ep_bad"]["status"] == "error" and results["ep_bad"]["end_reason"] == "restore"
    assert results["ep_ok"]["status"] == "completed" and results["ep_ok"]["success"] is True


def test_resume_runs_only_failed_and_missing_episodes(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: seed)
    run_dir = tmp_path / "eval_out"
    scene_dir = tmp_path / "scenes"
    ids = [f"episode_{n:08d}" for n in (100, 101, 102)]
    episodes = []
    for episode_id in ids:
        scene_path = scene_dir / f"{episode_id}.json"
        write_json_atomic(scene_path, _fake_snapshot())
        episodes.append(EvaluationEpisode(episode_id, "A", 10, scene_path, {"observations": f"{episode_id}/states.parquet"}))

    dataset = EvaluationDataset(
        root=tmp_path,
        task_name="task",
        instruction="Q",
        mean_query_steps=1,
        episodes=episodes,
    )

    def make_fake_env(task_name, num_envs=1):
        env = Mock()
        env.num_envs = num_envs
        env.restore_batch.side_effect = lambda slots: ({idx: [False] for idx in slots}, {})
        env.initial_observations.side_effect = lambda: [_dummy_obs() for _ in range(num_envs)]
        env.step.side_effect = lambda actions: [_dummy_obs() for _ in range(num_envs)]
        env.goal_satisfaction.return_value = [True]
        env.create_metrics.return_value = [_FakeMetric({"agent_distance": {"base": 1.0, "left": 0.2, "right": 0.3}})]
        return env

    monkeypatch.setattr(evaluator, "MemoryEnvironment", make_fake_env)
    policy = Mock()
    policy.act.side_effect = [
        np.zeros((1, ACTION_DIM), dtype=np.float32),
        np.full((1, ACTION_DIM), np.nan, dtype=np.float32),
        np.zeros((1, ACTION_DIM), dtype=np.float32),
        np.zeros((1, ACTION_DIM), dtype=np.float32),
    ]

    config = EvalConfig(output_dir=run_dir, instance_indices=[1, 0], num_envs=1, seed=0)
    runner = evaluator.Evaluator(dataset, policy, config)
    assert not runner.run()
    results = read_json(run_dir / "results.json")
    assert (results["completed"], results["errors"], results["missing"]) == (1, 1, 1)
    assert results["is_complete"] is False
    assert "q_score" not in results
    assert (results["success_rate"], results["mean_steps"], results["mean_wall_time_s"]) == (None, None, None)
    assert "mean_agent_distance" not in results

    config.instance_indices = None
    assert runner.run()
    assert policy.prepare_history.call_args_list == [
        call([episodes[i].history]) for i in (1, 0, 0, 2)
    ]

    results = read_json(run_dir / "results.json")
    assert results["is_complete"] is True
    assert results["successes"] == 3 and results["success_rate"] == 1.0
    assert results["mean_agent_distance"] == pytest.approx({"base": 1.0, "left": 0.2, "right": 0.3})
    run_cfg = read_json(run_dir / "run.json")
    assert run_cfg["mean_query_steps"] == 1
    assert run_cfg["step_multiplier"] == 2.0
    assert run_cfg["max_steps"] == 2

    config.seed = 1
    with pytest.raises(ValueError, match="Run settings changed"):
        runner.run()


def test_wall_time_starts_after_history_and_restore(monkeypatch, tmp_path):
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: seed)
    elapsed = 0

    def advance(seconds, value):
        nonlocal elapsed
        elapsed += seconds
        return value

    monkeypatch.setattr(evaluator, "time", SimpleNamespace(monotonic=lambda: elapsed))
    episode = EvaluationEpisode("ep", "A", 1, tmp_path / "q.json", {})
    write_json_atomic(episode.query_start_scene_file, _fake_snapshot())
    dataset = EvaluationDataset("task", tmp_path, "Q", 1, [episode])

    env = Mock()
    env.num_envs = 1
    env.restore_batch.side_effect = lambda slots: advance(20, ({0: [False]}, {}))
    env.initial_observations.return_value = [_dummy_obs()]
    env.step.side_effect = lambda action: advance(2, [_dummy_obs()])
    env.goal_satisfaction.return_value = [True]
    env.create_metrics.return_value = []

    policy = Mock()
    policy.prepare_history.side_effect = lambda histories: advance(10, None)
    policy.act.side_effect = lambda obs, instruction: advance(3, np.zeros((1, ACTION_DIM), dtype=np.float32))

    config = EvalConfig(output_dir=tmp_path, num_envs=1, seed=0)
    results = evaluator.Evaluator(dataset, policy, config).rollout_batch([episode], env)

    assert elapsed == 35 and results["ep"]["wall_time_s"] == 5


def test_multi_rollout_and_shared_output_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: seed)
    run_dir = tmp_path / "shared_out"
    scene_dir = tmp_path / "scenes"
    episodes = []
    for idx in (100, 101):
        ep_id = f"episode_{idx:08d}"
        scene_path = scene_dir / f"{ep_id}.json"
        write_json_atomic(scene_path, _fake_snapshot())
        episodes.append(EvaluationEpisode(ep_id, "A", 10, scene_path, {"observations": f"{ep_id}.parquet"}))

    dataset = EvaluationDataset("task", tmp_path, "Query", 1, episodes)
    created_envs = []

    def make_fake_env(task_name, num_envs=1):
        env = Mock()
        env.num_envs = num_envs
        env.restore_batch.side_effect = lambda slots: ({idx: [False] for idx in slots}, {})
        env.initial_observations.side_effect = lambda: [_dummy_obs() for _ in range(num_envs)]
        env.step.side_effect = lambda actions: [_dummy_obs() for _ in range(num_envs)]
        env.goal_satisfaction.return_value = [True]
        env.create_metrics.return_value = []
        created_envs.append(env)
        return env

    monkeypatch.setattr(evaluator, "MemoryEnvironment", make_fake_env)

    # Simulate two peer GPU processes sharing output_dir with disjoint instance_indices and num_rollouts=2.
    policy_a = Mock()
    policy_a.act.return_value = np.zeros((1, ACTION_DIM), dtype=np.float32)
    runner_a = evaluator.Evaluator(
        dataset,
        policy_a,
        EvalConfig(output_dir=run_dir, instance_indices=[0], num_envs=1, num_rollouts=2, seed=7),
    )
    assert runner_a.run()
    assert policy_a.reset.call_args_list == [call(seed=7, num_envs=1), call(seed=8, num_envs=1)]
    assert len(created_envs) == 1  # Single environment reused across rollouts.

    policy_b = Mock()
    policy_b.act.return_value = np.zeros((1, ACTION_DIM), dtype=np.float32)
    runner_b = evaluator.Evaluator(
        dataset,
        policy_b,
        EvalConfig(output_dir=run_dir, instance_indices=[1], num_envs=1, num_rollouts=2, seed=7),
    )
    assert runner_b.run()

    results = read_json(run_dir / "results.json")
    assert (results["expected"], results["completed"], results["successes"], results["missing"]) == (4, 4, 4, 0)
    for ep in episodes:
        for rollout_id in (0, 1):
            rec = read_json(run_dir / "episodes" / f"{ep.episode_id}_r{rollout_id}.json")
            assert rec["rollout_id"] == rollout_id and rec["seed"] == 7 + rollout_id


def test_restore_batch_preserves_awake_objects_and_steps_physics(monkeypatch):
    from memory_bench.eval import environment

    events = []

    class _FakeObject:
        def __init__(self, name: str, is_asleep: bool):
            self.name = name
            self.is_asleep = is_asleep

        def wake(self):
            self.is_asleep = False
            events.append(("wake", self.name))

        def sleep(self):
            self.is_asleep = True
            events.append(("sleep", self.name))

        def update_visuals(self):
            pass

    book = _FakeObject("hardback_51", is_asleep=True)
    clutter = _FakeObject("lamp_0", is_asleep=True)
    robot = Mock(action_dim=ACTION_DIM, control_enabled=True, is_asleep=False)
    robot.wake.side_effect = lambda: events.append(("wake", "robot"))

    def fake_scene_load_state(state, serialized=False):
        # Simulate moving the book back from the shelf: first load wakes it, clutter stays asleep.
        book.is_asleep = False

    def fake_entity_load_state(obj, object_state):
        # Second kinematic pass sees the object already at target pose and would re-sleep it.
        if object_state.get("is_asleep", False):
            obj.sleep()

    scene = SimpleNamespace(
        robots=[robot],
        objects=[book, clutter, robot],
        object_registry=SimpleNamespace(get_dict=lambda key: {"hardback_51": book, "lamp_0": clutter, "robot": robot}),
        load_state=fake_scene_load_state,
    )

    sim = SimpleNamespace(
        physics_sim_view=SimpleNamespace(update_articulations_kinematic=Mock()),
        step_physics=Mock(side_effect=lambda: events.append(("step_physics", book.is_asleep, clutter.is_asleep))),
        _sim_context=SimpleNamespace(_physx_fabric_interface=SimpleNamespace(force_update=Mock())),
        get_physics_dt=lambda: 1 / 120,
        current_time=1.0,
        fabric_hierarchy=SimpleNamespace(update_world_xforms=Mock()),
    )

    monkeypatch.setattr(environment.og, "sim", sim)
    monkeypatch.setattr(environment.EntityPrim, "_load_state", fake_entity_load_state)
    monkeypatch.setattr(environment, "sync_light_visibility_from_toggles", lambda s: None)
    monkeypatch.setattr(environment, "require_entry_pose", lambda r, target: None)

    mem_env = object.__new__(environment.MemoryEnvironment)
    mem_env.env = SimpleNamespace(scenes=[scene])
    mem_env.task = SimpleNamespace(
        query_activity="mb_return_book_to_original_bookcase",
        check_init=Mock(return_value=True),
        variant_object_scopes=Mock(return_value={}),
    )
    mem_env.object_scopes = {}
    mem_env.variant_scopes = {}
    mem_env.variant_ids = {}
    mem_env.successes = {0: False}
    mem_env.goal_satisfaction = Mock(return_value=[False])

    snapshot = {
        "metadata": {"task": {"activity_name": "mb_return_book_to_original_bookcase", "inst_to_name": {"book": "hardback_51"}}},
        "robot": {"name": "robot", "position": [0.0, 0.0, 0.0], "orientation": [0.0, 0.0, 0.0, 1.0]},
        "state": {
            "registry": {
                "object_registry": {
                    "hardback_51": {"is_asleep": True},
                    "lamp_0": {"is_asleep": True},
                    "robot": {"is_asleep": False},
                }
            }
        },
    }

    initial_satisfied, errors = mem_env.restore_batch({0: (snapshot, "B")})

    assert errors == {}
    assert initial_satisfied == {0: [False]}
    sim.step_physics.assert_called_once()
    assert ("step_physics", False, True) in events
    mem_env.task.check_init.assert_called_once()


def test_summarize_results_strict_completeness():
    from memory_bench.eval.utils.score_utils import summarize_results

    ok_a = {
        "status": "completed",
        "success": True,
        "task_completed": True,
        "memory_decision": {"decided": True, "correct": True, "step": 5},
        "steps": 10,
        "wall_time_s": 2.0,
        "agent_distance": {"base": 1.0, "left": 0.4},
    }
    ok_b = {
        "status": "completed",
        "success": False,
        "task_completed": False,
        "memory_decision": {"decided": True, "correct": False, "step": 12},
        "steps": 20,
        "wall_time_s": 4.0,
        "agent_distance": {"base": 3.0, "left": 0.6},
    }
    ok_c = {
        "status": "completed",
        "success": False,
        "task_completed": False,
        "memory_decision": {"decided": False, "correct": False, "step": None},
        "steps": 30,
        "wall_time_s": 6.0,
        "agent_distance": {"base": 2.0, "left": 0.5},
    }
    err = {"status": "error", "success": False, "steps": 0, "wall_time_s": None}

    complete = summarize_results([ok_a, ok_b, ok_c], expected=3)
    assert list(complete) == [
        "expected", "completed", "errors", "missing", "is_complete",
        "task_completions", "memory_decided", "memory_correct", "successes",
        "completion_rate", "mem_acc", "success_rate",
        "mean_agent_distance", "mean_steps", "mean_wall_time_s",
    ]
    assert "sr" not in complete
    assert complete["is_complete"] is True
    assert (complete["expected"], complete["completed"], complete["errors"], complete["missing"], complete["successes"]) == (
        3,
        3,
        0,
        0,
        1,
    )
    assert (complete["memory_correct"], complete["memory_decided"]) == (1, 2)
    assert complete["success_rate"] == pytest.approx(1 / 3)
    assert complete["mem_acc"] == pytest.approx(0.5)
    assert complete["task_completions"] == 1
    assert complete["completion_rate"] == pytest.approx(1 / 3)

    wrong_goal = summarize_results([dict(ok_b, task_completed=True)], expected=1)
    assert (wrong_goal["completion_rate"], wrong_goal["mem_acc"], wrong_goal["success_rate"]) == (1.0, 0.0, 0.0)

    legacy = ok_b.copy()
    legacy.pop("task_completed")
    mixed = summarize_results([ok_a, legacy], expected=2)
    assert mixed["task_completions"] is None and mixed["completion_rate"] is None
    assert mixed["mem_acc"] == mixed["success_rate"] == 0.5
    assert "q_score" not in complete
    assert complete["mean_steps"] == pytest.approx(20.0)
    assert complete["mean_wall_time_s"] == pytest.approx(4.0)
    assert complete["mean_agent_distance"] == pytest.approx({"base": 2.0, "left": 0.5})

    # Zero decisions -> mem_acc is None while completion_rate is 0.0
    zero_dec = summarize_results([ok_c], expected=1)
    assert zero_dec["mem_acc"] is None
    assert zero_dec["completion_rate"] == pytest.approx(0.0)

    for incomplete in (
        summarize_results([ok_a], expected=2),
        summarize_results([ok_a, err], expected=2),
        summarize_results([], expected=0),
    ):
        assert incomplete["is_complete"] is False
        assert incomplete["success_rate"] is None
        assert incomplete["mem_acc"] is None
        assert incomplete["completion_rate"] is None
        assert "q_score" not in incomplete
        assert incomplete["mean_steps"] is None
        assert incomplete["mean_wall_time_s"] is None
        assert "mean_agent_distance" not in incomplete


def test_query_completion_uses_candidate_bindings_and_full_goal(monkeypatch):
    from bddl.predicates import OnTop, Open, ToggledOn
    from memory_bench.tasks.mb000_retrieve_bottle_of_milk import TASK as milk
    from memory_bench.eval.environment import MemoryEnvAccessor
    from memory_bench.tasks.mb001_return_book_to_original_bookcase import TASK as book
    from memory_bench.tasks.mb003_place_radio_by_previous_state import TASK as radio
    from omnigibson.utils import bddl_utils

    def check(task, bindings, facts):
        scope = {key: SimpleNamespace(name=name) for key, name in bindings.items()}
        env = SimpleNamespace(
            task=task,
            variant_ids={0: "A"},
            variant_scopes={0: task.variant_object_scopes(scope, "A")},
            successes={0: False},
        )
        monkeypatch.setattr(
            bddl_utils, "evaluate_bddl_predicate",
            lambda predicate, *objs: (predicate, *(obj.name for obj in objs)) in facts,
        )
        return MemoryEnvAccessor(env, 0).any_query_goal_satisfied()

    # The logical role bookcase_1 is bound to a different physical shelf in B.
    bindings = {**book.variants["A"], "hardback.n.01_1": "book"}
    assert check(book, bindings, {(OnTop, "book", book.variants["B"]["bookcase.n.01_1"])})
    assert not check(book, bindings, {(OnTop, "book", book.variants["A"]["bookcase.n.01_3"])})
    bindings = radio.variants["A"]
    placed = {(OnTop, "radio", bindings["coffee_table.n.01_1"])}
    assert check(radio, bindings, placed)
    assert not check(radio, bindings, placed | {(ToggledOn, "radio")})

    bindings = {**milk.variants["A"], "bottle__of__milk.n.01_1": "milk"}
    open_door = {(Open, bindings["electric_refrigerator.n.01_1"])}
    on_table = {(OnTop, "milk", bindings["breakfast_table.n.01_1"])}
    assert not check(milk, bindings, open_door)
    assert not check(milk, bindings, open_door | on_table)
    assert check(milk, bindings, on_table)


@pytest.fixture
def decision_scene(monkeypatch):
    """Exercise the real task bindings and metrics with controllable physical sensor readings."""
    from memory_bench.eval import environment as mod
    from memory_bench.tasks import ALL_TASKS
    from omnigibson.utils import bddl_utils

    monkeypatch.setattr(mod.og, "sim", SimpleNamespace(get_rendering_dt=lambda: 1.0 / 30.0))

    def build(prefix, gt):
        task = next(t for key, t in ALL_TASKS.items() if key.startswith(prefix + "_"))
        facts, held, heights = set(), {}, {}

        def predicate(cls, *objs):
            return (cls.__name__, *(obj.name for obj in objs)) in facts

        def grasp(arm, candidate_obj):
            if held.get(arm) == candidate_obj.name:
                return mod.IsGraspingState.TRUE
            return mod.IsGraspingState.FALSE

        monkeypatch.setattr(mod, "evaluate_bddl_predicate", predicate)
        monkeypatch.setattr(bddl_utils, "evaluate_bddl_predicate", predicate)
        robot = SimpleNamespace(arm_names=("left", "right"), is_grasping=grasp)
        scene = Mock(robots=[robot])
        objects = {}
        for role in task.object_usage[task.query_activity]["used"]:
            name = task.variants[gt].get(role, role)
            objects[role] = SimpleNamespace(
                name=name, get_position_orientation=lambda n=name: ((0, 0, heights.get(n, 1.0)), None)
            )
        env = object.__new__(mod.MemoryEnvironment)
        env.task = task
        env.env = SimpleNamespace(scenes=[scene])
        env.variant_ids = {0: gt}
        env.variant_scopes = {0: task.variant_object_scopes(objects, gt)}
        env.object_scopes = {0: objects}
        env.successes = {0: False}
        metric = mod.MemoryTaskMetric(env_accessor=mod.MemoryEnvAccessor(env, 0))
        metric.reset()

        def step():
            env.goal_satisfaction(0)
            metric.step()
            return metric.aggregate()

        return SimpleNamespace(
            facts=facts, held=held, heights=heights, step=step, metric=metric, variants=task.variants,
            scopes=env.variant_scopes[0], successes=env.successes,
        )

    return build


@pytest.mark.parametrize("task", ["mb004", "mb008"])
def test_first_placement_locks_per_object(decision_scene, task):
    from memory_bench.eval.utils.score_utils import summarize_results

    scene = decision_scene(task, "A1B1")
    scene.facts.add(("OnTop", "mug.n.04_1", "bookcase_otwukr_1"))
    partial = scene.step()
    assert not partial["task_completed"]
    record = dict(status="completed", success=False, steps=1, wall_time_s=1.0, **partial)
    first = summarize_results([record], 1)
    assert (first["memory_decided"], first["memory_correct"], first["mem_acc"]) == (1, 0, 0)
    scene.facts.clear()
    scene.facts.add(("OnTop", "mug.n.04_1", "bookcase_otwukr_0"))
    scene.facts.add(("OnTop", "box__of__tissue.n.01_1", "bookcase_otwukr_2"))
    final = scene.step()
    assert final["task_completed"] and scene.successes[0]
    decisions = final["memory_decisions"]
    assert decisions["mug"]["step"] == 1 and not decisions["mug"]["correct"]
    assert decisions["tissue_box"]["step"] == 2 and decisions["tissue_box"]["correct"]
    result = summarize_results([dict(record, **final, success=True)], 1)
    assert (result["completion_rate"], result["mem_acc"], result["success_rate"]) == (1, 0.5, 1)
    scene.facts.clear()
    assert scene.step()["task_completed"]
    scene.metric.reset()
    assert not scene.step()["task_completed"]
    assert not any(d["decided"] for d in scene.step()["memory_decisions"].values())


def test_bowl_requires_grasp_and_lift_and_ketchup_is_independent(decision_scene):
    scene = decision_scene("mb005", "BS2")
    scene.facts.add(("OnTop", "bottle__of__catsup.n.01_1", "countertop_kelzer_0"))
    scene.held["right"] = "bowl_a"
    first = scene.step()["memory_decisions"]
    assert first["ketchup"]["correct"] and not first["bowl"]["decided"]
    scene.facts.clear()
    scene.heights["bowl_a"] = 1.1
    scene.facts.add(("Touching", "bowl_a", "bar_udatjt_0"))
    assert not scene.step()["memory_decisions"]["bowl"]["decided"]
    scene.facts.clear()
    scene.held.clear()
    assert not scene.step()["memory_decisions"]["bowl"]["decided"]
    scene.held["right"] = "bowl_a"
    bowl = scene.step()["memory_decisions"]["bowl"]
    assert bowl["choices"] == ["bowl_a"] and not bowl["correct"] and bowl["step"] == 4
    scene.held["right"] = "bowl_b"
    scene.heights["bowl_b"] = 1.2
    assert not scene.step()["memory_decisions"]["bowl"]["correct"]


def test_both_bowls_only_invalidate_bowl(decision_scene):
    scene = decision_scene("mb005", "AS1")
    scene.held.update(left="bowl_a", right="bowl_b")
    scene.heights.update(bowl_a=1.1, bowl_b=1.1)
    scene.facts.add(("OnTop", "bottle__of__catsup.n.01_1", "countertop_kelker_0"))
    decisions = scene.step()["memory_decisions"]
    assert decisions["bowl"]["ambiguous"] and not decisions["bowl"]["correct"]
    assert decisions["ketchup"]["correct"] and not decisions["ketchup"]["ambiguous"]


def test_shared_cabinet_is_one_choice_and_conflicting_doors_lock_wrong(decision_scene):
    scene = decision_scene("mb007", "AB")
    target = scene.variants["AB"]["cabinet.n.01_2"]
    assert target == scene.variants["CB"]["cabinet.n.01_2"]
    scene.facts.add(("Open", target))
    first = scene.step()
    assert not first["task_completed"]
    decision = first["memory_decisions"]["cabinet"]
    assert decision["correct"] and decision["choices"] == [target]
    scene.metric.reset()
    other = ("Open", scene.variants["BA"]["cabinet.n.01_2"])
    scene.facts.add(other)
    decision = scene.step()["memory_decisions"]["cabinet"]
    assert decision["decided"] and decision["ambiguous"] and not decision["correct"]
    scene.facts.remove(other)
    assert not scene.step()["memory_decisions"]["cabinet"]["correct"]


def test_all_task_physical_choices(decision_scene):
    from memory_bench.tasks import ALL_TASKS

    for task in ALL_TASKS.values():
        prefix = task.task_name[:5]
        for gt in task.variants:
            scene = decision_scene(prefix, gt)
            assert len(scene.metric.options) == (2 if prefix in {"mb004", "mb005", "mb008"} else 1)
            for options in scene.metric.options.values():
                assert len(options) == (3 if prefix == "mb007" else 2)
            for variant, scope in scene.scopes.items():
                scene.facts.clear()
                scene.heights.clear()
                scene.held.clear()
                scene.metric.reset()
                for event, *roles in task.memory_decision[variant].values():
                    names = [scope[role].name for role in roles]
                    if event == "grasp_lift":
                        scene.held["left"] = names[0]
                        scene.heights[names[0]] = 1.1
                    else:
                        scene.facts.add(({"open": "Open", "ontop": "OnTop"}[event], *names))
                observed = scene.step()["memory_decisions"]
                assert all(d["decided"] and not d["ambiguous"] for d in observed.values())
                if prefix in {"mb004", "mb008"}:
                    assert observed["mug"]["correct"] == (gt[:2] == variant[:2])
                    assert observed["tissue_box"]["correct"] == (gt[2:] == variant[2:])
                elif prefix == "mb005":
                    assert observed["bowl"]["correct"] == (gt[0] == variant[0])
                    assert observed["ketchup"]["correct"] == (gt[1:] == variant[1:])
                else:
                    same = gt[-1] == variant[-1] if prefix == "mb007" else gt == variant
                    assert next(iter(observed.values()))["correct"] == same


def test_render_stride_skips_stack_and_forces_policy_boundary_render(tmp_path, monkeypatch):
    from fractions import Fraction

    class _ChunkPolicy:
        def __init__(self, chunk_size: int):
            self.chunk_size = chunk_size
            self.remaining = 0
            self.obs_seen = []

        @property
        def has_pending_action(self) -> bool:
            return self.remaining > 0

        def reset(self, seed=0, num_envs=1):
            self.remaining = 0

        def prepare_history(self, histories):
            pass

        def act(self, obs, instruction=None):
            self.obs_seen.append(obs)
            if self.remaining == 0:
                self.remaining = self.chunk_size - 1
            else:
                self.remaining -= 1
            return np.zeros((1, ACTION_DIM), dtype=np.float32)

    episode = EvaluationEpisode(
        episode_id="ep_0",
        variant_id="A",
        query_start_frame=0,
        query_start_scene_file=tmp_path / "missing.json",
        history={},
    )
    dataset = EvaluationDataset(
        task_name="task_a",
        root=tmp_path,
        instruction="go",
        mean_query_steps=3.9,
        episodes=[episode],
    )
    policy = _ChunkPolicy(chunk_size=5)
    config = EvalConfig(output_dir=tmp_path, write_video=True, render_stride=3, step_multiplier=1.5)
    ev = evaluator.Evaluator(dataset, policy, config)

    env = Mock()
    env.num_envs = 1
    env.restore_batch.return_value = ({0: [False]}, {})
    env.initial_observations.return_value = [_dummy_obs(0.0)]
    env.create_metrics.return_value = [_FakeMetric({"done": True})]
    env.goal_satisfaction.return_value = [False]
    step_calls = []

    def fake_step(actions, *, render=True, n_render_iterations=1):
        step_calls.append((render, n_render_iterations))
        return None if not render else [_dummy_obs(float(len(step_calls)))]

    env.step.side_effect = fake_step

    created_writers = []
    written_frames = []
    monkeypatch.setattr(evaluator, "seed_everything", lambda seed: None)
    monkeypatch.setattr(
        evaluator,
        "create_video_writer",
        lambda **kwargs: created_writers.append(kwargs) or "writer",
    )
    monkeypatch.setattr(evaluator, "_write_composite_video_frame", lambda obs, w: written_frames.append(obs["observation.state"][0]))
    monkeypatch.setattr(evaluator, "_close_video_writer", lambda slot: None)

    results = ev.rollout_batch([episode], env, snapshots={"ep_0": _fake_snapshot()}, video_dir=tmp_path)
    assert results["ep_0"]["status"] == "completed"
    assert results["ep_0"]["steps"] == results["ep_0"]["max_steps"] == 6

    # Cached chunk steps (1, 2, 3, 4) skip _stack_observations; policy steps (0, 5) get full obs.
    assert "observation.state" in policy.obs_seen[0]
    for cached_idx in (1, 2, 3, 4):
        assert policy.obs_seen[cached_idx] == {"step": cached_idx}
    assert "observation.state" in policy.obs_seen[5]
    assert float(policy.obs_seen[5]["observation.state"][0, 0]) == 5.0

    # Schedule for chunk=5, stride=3 over 6 steps:
    # step 0 -> render=False; step 1 -> render=False; step 2 (stride) -> (True, 1);
    # step 3 -> render=False; step 4 (before policy step 5, prev_rendered=False) -> (True, 2);
    # step 5 (stride) -> (True, 1).
    assert step_calls == [
        (False, 1),
        (False, 1),
        (True, 1),
        (False, 1),
        (True, 2),
        (True, 1),
    ]
    assert created_writers[0]["rate"] == 10
    assert written_frames == [3.0, 6.0]

    # Non-divisible video_fps uses exact Fraction rate.
    cfg_frac = EvalConfig(output_dir=tmp_path, video_fps=30, render_stride=4)
    ev_frac = evaluator.Evaluator(dataset, _ChunkPolicy(chunk_size=1), cfg_frac)
    created_writers.clear()
    ev_frac.rollout_batch([episode], env, snapshots={"ep_0": _fake_snapshot()}, video_dir=tmp_path)
    assert created_writers[0]["rate"] == Fraction(30, 4)


def test_cli_validates_render_stride(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run", "--task-name", "t", "--render-stride", "0"])
    with pytest.raises(SystemExit):
        eval_cli.parse_args()

    monkeypatch.setattr(sys, "argv", ["run", "--task-name", "t", "--render-stride", "5"])
    args = eval_cli.parse_args()
    assert args.render_stride == 5


def test_observation_formatting_and_single_slot_stack_avoid_copies():
    from memory_bench.eval.utils.eval_utils import format_policy_observation

    raw_contig = {"robot::proprio": np.zeros((61,), dtype=np.float32)}
    raw_rgba = {"robot::proprio": np.zeros((61,), dtype=np.float32)}
    for cam, size in CAMERA_IMAGE_SIZES.items():
        raw_contig[f"robot::{cam}::rgb"] = np.zeros((size, size, 3), dtype=np.uint8)
        raw_rgba[f"robot::{cam}::rgb"] = np.zeros((size, size, 4), dtype=np.uint8)

    obs_contig = format_policy_observation(raw_contig)
    obs_rgba = format_policy_observation(raw_rgba)
    assert np.shares_memory(obs_contig["observation.state"], raw_contig["robot::proprio"])
    for cam in CAMERA_IMAGE_SIZES:
        assert obs_contig[f"observation.rgb.{cam}"].flags["C_CONTIGUOUS"]
        assert np.shares_memory(obs_contig[f"observation.rgb.{cam}"], raw_contig[f"robot::{cam}::rgb"])
        assert obs_rgba[f"observation.rgb.{cam}"].flags["C_CONTIGUOUS"]
        assert not np.shares_memory(obs_rgba[f"observation.rgb.{cam}"], raw_rgba[f"robot::{cam}::rgb"])

    slot = evaluator.EpisodeSlotState(env_idx=0, obs=obs_contig)
    batched = evaluator._stack_observations([slot], step=7)
    assert batched["step"] == 7
    for key, arr in obs_contig.items():
        assert batched[key].shape == (1, *arr.shape)
        assert np.shares_memory(batched[key], arr)
