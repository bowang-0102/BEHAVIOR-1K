"""Exercise session control synchronization without launching the simulator."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import h5py
import pytest
import torch as th

from joylo.gello.robots import og_robot
from memory_bench.utils.teleop.teleop_control import ready_command_is_synced
from omnigibson.controllers import MultiFingerGripperController
from omnigibson.envs.env_wrapper import EnvironmentWrapper
from omnigibson.utils import backend_utils


@pytest.fixture
def session_server(monkeypatch):
    # Kit normally initializes the controller arithmetic backend during startup.
    for name, value in vars(backend_utils._ComputeNumpyBackend).items():
        if not name.startswith("__"):
            monkeypatch.setattr(backend_utils._compute_backend, name, value, raising=False)
    server = og_robot.OGRobotServer.__new__(og_robot.OGRobotServer)
    server._teleop_config = og_robot.ROBOT_CONFIGS["r1pro"]
    config = server._teleop_config
    joint_positions = th.zeros(28)
    joint_positions[6:10] = (config.torso_upright + config.torso_downward) / 2
    joint_positions[8] += 0.1
    joint_positions[10:24] = th.linspace(-0.2, 0.2, 14)
    joint_positions[24:] = 0.05
    low, high = -th.ones(28) * 3, th.ones(28) * 3
    low[24:], high[24:] = 0.0, 0.05
    server.robot = SimpleNamespace(
        arm_names=["left", "right"],
        action_dim=23,
        trunk_control_idx=th.arange(6, 10),
        arm_control_idx={"left": th.arange(10, 17), "right": th.arange(17, 24)},
        gripper_control_idx={"left": th.arange(24, 26), "right": th.arange(26, 28)},
        base_action_idx=th.arange(3),
        trunk_action_idx=th.arange(3, 7),
        arm_action_idx={"left": th.arange(7, 14), "right": th.arange(15, 22)},
        gripper_action_idx={"left": th.tensor([14]), "right": th.tensor([22])},
        control_limits={"position": (low, high)},
        controllers={"gripper_left": ("left", 0), "gripper_right": ("right", 0)},
        get_joint_positions=lambda: joint_positions.clone(),
        _ag_obj_in_hand={"left": None, "right": None},
    )
    grippers = {
        arm: MultiFingerGripperController(
            control_freq=30,
            motor_type="position",
            mode="smooth",
            control_limits={"position": (low, high), "has_limit": th.ones(28, dtype=th.bool)},
            dof_idx=indices,
        )
        for arm, indices in server.robot.gripper_control_idx.items()
    }
    monkeypatch.setattr(og_robot.ControllerView, "_controller_groups", grippers)
    monkeypatch.setattr(
        og_robot.ControllerView,
        "get_goal",
        lambda group, index: {"target": joint_positions[server.robot.gripper_control_idx[group]].mean().reshape(1)},
    )
    monkeypatch.setattr(og_robot.og, "sim", SimpleNamespace(get_sim_step_dt=lambda: 1 / 30))
    monkeypatch.setattr(og_robot, "USE_VERTICAL_VISUALIZERS", False)
    monkeypatch.setattr(og_robot, "SIMPLIFIED_TRUNK_CONTROL", True)
    server._session_collector = object()
    server._joint_command_lock = threading.Lock()
    server._joint_command_generation = 0
    server._control_sync_generation = 0
    server._joint_cmd = {
        "left": th.zeros(7),
        "right": th.zeros(7),
        "left_gripper": th.ones(1),
        "right_gripper": th.ones(1),
        "base": th.ones(3),
        "trunk": th.ones(2),
    }
    server._grasp_action = {arm: 1 for arm in server.robot.arm_names}
    server._gripper_action_signal_detectors = {
        arm: og_robot.utils.SignalChangeDetector() for arm in server.robot.arm_names
    }
    server._arm_shoulder_directions = {"left": -1.0, "right": 1.0}
    server._arm_joint_limits = {
        arm: {"lower": low[indices], "upper": high[indices]}
        for arm, indices in server.robot.arm_control_idx.items()
    }
    server._trunk_tilt_limits = {"lower": -3.0, "upper": 3.0}
    server._in_cooldown = False
    server._reset_max_arm_delta = 0.01
    server.is_bimanual_mobile = True
    server.ghosting = False
    return server, joint_positions


@pytest.mark.parametrize("finger_position, expected_grasp", [(0.05, 1), (1e-6, -1)])
def test_session_sync_matches_restored_pose(session_server, finger_position, expected_grasp):
    server, joint_positions = session_server
    joint_positions[24:] = finger_position

    server.sync_session_control_state()
    assert server._control_sync_generation == 1
    _, command = server.session_command_snapshot()

    assert th.equal(command["base"], th.zeros(3))
    assert th.equal(command["trunk"], th.zeros(2))
    for arm in server.robot.arm_names:
        th.testing.assert_close(command[arm], joint_positions[server.robot.arm_control_idx[arm]])
        assert command[f"{arm}_gripper"].shape == (1,)
        assert command[f"{arm}_gripper"].dtype == joint_positions.dtype
        assert command[f"{arm}_gripper"].item() == expected_grasp
        assert server._grasp_action[arm] == expected_grasp
        assert not server._gripper_action_signal_detectors[arm].process_sample(expected_grasp)
    assert ready_command_is_synced(server, command)


def test_initial_reset_maps_to_zero_gello_without_moving_robot(session_server):
    server, joint_positions = session_server
    reset = og_robot.utils.generate_robot_config("r1pro", "robot")["reset_joint_pos"]
    joint_positions.copy_(reset)

    server.sync_session_control_state()
    _, command = server.session_command_snapshot()

    for arm in server.robot.arm_names:
        th.testing.assert_close(command[arm], th.zeros(7))
    assert ready_command_is_synced(server, command)
    action = server.get_action()
    th.testing.assert_close(action[server.robot.trunk_action_idx], reset[server.robot.trunk_control_idx])
    for arm in server.robot.arm_names:
        th.testing.assert_close(action[server.robot.arm_action_idx[arm]], th.zeros(7))
    th.testing.assert_close(joint_positions, reset)


@pytest.mark.parametrize("cooldown", [False, True])
def test_first_session_action_preserves_restored_arm_pose(session_server, cooldown):
    server, joint_positions = session_server
    server._in_cooldown = cooldown
    server.sync_session_control_state()

    action = server.get_action()

    th.testing.assert_close(action[server.robot.base_action_idx], th.zeros(3))
    th.testing.assert_close(action[server.robot.trunk_action_idx], joint_positions[server.robot.trunk_control_idx])
    for arm in server.robot.arm_names:
        th.testing.assert_close(
            action[server.robot.arm_action_idx[arm]], joint_positions[server.robot.arm_control_idx[arm]]
        )
        assert action[server.robot.gripper_action_idx[arm]].item() == 1


def test_tilted_arm_targets_respect_joint_limits(session_server):
    server, _ = session_server
    server.sync_session_control_state()
    server._joint_cmd["left"][0] = 10.0
    server._joint_cmd["right"][0] = -10.0

    action = server.get_action()

    assert action[server.robot.arm_action_idx["left"]][0].item() == 3.0
    assert action[server.robot.arm_action_idx["right"]][0].item() == -3.0


@pytest.mark.parametrize("moving_part", ["trunk", "empty_gripper"])
def test_resume_can_continue_pending_targets_while_new_entry_stays_strict(session_server, moving_part):
    server, joint_positions = session_server
    server.sync_session_control_state()
    if moving_part == "trunk":
        server._current_trunk_translate += 0.2
    else:
        joint_positions[24:] = 0.025  # Frozen halfway toward the unchanged open goal.
    _, command = server.session_command_snapshot()

    assert not ready_command_is_synced(server, command)
    assert ready_command_is_synced(server, command, resume_existing=True)
    pending = server.session_neutral_targets(command)
    action = server.get_action()
    th.testing.assert_close(action[server.robot.trunk_action_idx], pending["trunk"])
    for arm in server.robot.arm_names:
        assert action[server.robot.gripper_action_idx[arm]].item() == 1
    # A resume still requires neutral base/trunk input and the matching arm pose.
    for key in ("base", "trunk", "left"):
        wrong_command = {name: value.clone() for name, value in command.items()}
        wrong_command[key][0] += 0.1
        assert not ready_command_is_synced(server, wrong_command, resume_existing=True)


@pytest.fixture
def button_server(session_server, monkeypatch):
    server, _ = session_server
    server._session_collector = SimpleNamespace(
        active_segment="key_1", waiting_for_ready=False, run_finished=False,
        start_requested=False, finish_requested=False, next_instance_requested=False, cancel_ready=Mock(),
        after_rollback=Mock(), abort=Mock(),
    )
    server._recording_path = "recording.hdf5"
    server._waiting_to_resume = False
    server._rollback_checkpoint_idx = None
    server._rollback_select_time = None
    server._session_stop_requested = False
    server.event_queue = []
    server._xray_enabled = False
    server.env = SimpleNamespace(
        checkpoint_states=[{}], update_checkpoint=Mock(), rollback_to_checkpoint=Mock()
    )
    server.refresh_status_display = Mock()
    monkeypatch.setattr(og_robot.og.sim, "render", Mock(), raising=False)
    server._button_toggled_state = {key: False for key in ("x", "y", "a", "b", "left", "right", "home")}
    for key in ("x", "y", "a", "b", "capture", "home", "left", "right"):
        server._joint_cmd[f"button_{key}"] = th.zeros(1)
    server.task_relevant_objects = []
    server.task_irrelevant_objects = []
    server.object_beacons = {}
    server.reset = Mock()
    server.stop = Mock()
    return server


@pytest.mark.parametrize("button, callback", [("left", "finish_requested"), ("right", "start_requested")])
def test_session_arrows_dispatch_once_per_press(button_server, button, callback):
    server = button_server
    server._joint_cmd[f"button_{button}"][0] = 1
    server._process_button_inputs()
    assert getattr(server._session_collector, callback)
    setattr(server._session_collector, callback, False)
    server._process_button_inputs()
    assert not getattr(server._session_collector, callback)


def test_session_joycon_checkpoint_and_rollback(button_server, monkeypatch):
    server = button_server
    monkeypatch.setattr(og_robot.utils, "optimize_sim_settings", lambda **kwargs: None)
    server._joint_cmd["button_x"][0] = 1
    server._process_button_inputs()
    server.env.update_checkpoint.assert_called_once_with()
    server._joint_cmd["button_x"][0] = 0
    server._joint_cmd["button_y"][0] = 1
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 1
    server._joint_cmd["button_y"][0] = 0
    server._joint_cmd["button_x"][0] = 1
    server._process_button_inputs()
    server.env.rollback_to_checkpoint.assert_called_once_with(index=-1)
    server.refresh_status_display.assert_called_once_with()
    og_robot.og.sim.render.assert_called_once_with()
    server._session_collector.after_rollback.assert_called_once_with()
    assert server._waiting_to_resume
    assert server._rollback_checkpoint_idx is None
    assert server._rollback_select_time is None


def test_rollback_selection_expires_after_timeout(button_server, monkeypatch):
    server = button_server
    server.env.checkpoint_states = [{}, {}]
    clock = [10.0]
    monkeypatch.setattr(og_robot.time, "time", lambda: clock[0])
    monkeypatch.setattr(og_robot.utils.time, "time", lambda: clock[0])

    # First Y press selects latest checkpoint (2/2)
    server._joint_cmd["button_y"][0] = 1
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 1
    assert server._rollback_select_time == 10.0
    assert any(event[0] == "rollback" and "2/2" in event[1] for event in server.event_queue)
    server._joint_cmd["button_y"][0] = 0
    server._process_button_inputs()

    # Second Y press before timeout advances selection and refreshes the 3s timer
    clock[0] = 12.0
    server._joint_cmd["button_y"][0] = 1
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 2
    assert server._rollback_select_time == 12.0
    assert any(event[0] == "rollback" and "1/2" in event[1] for event in server.event_queue)
    server._joint_cmd["button_y"][0] = 0
    server._process_button_inputs()

    # Still within 3s of the second Y press -> remains armed
    clock[0] = 14.9
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 2

    # Once 3s elapses without X, selection expires and X saves a checkpoint instead of rolling back
    clock[0] = 15.0
    server._joint_cmd["button_x"][0] = 1
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx is None
    assert server._rollback_select_time is None
    assert all(event[0] != "rollback" for event in server.event_queue)
    server.env.rollback_to_checkpoint.assert_not_called()
    server.env.update_checkpoint.assert_called_once_with()


def test_rollback_selection_restarts_from_latest_after_timeout(button_server, monkeypatch):
    server = button_server
    server.env.checkpoint_states = [{}, {}]
    clock = [0.0]
    monkeypatch.setattr(og_robot.time, "time", lambda: clock[0])
    monkeypatch.setattr(og_robot.utils.time, "time", lambda: clock[0])

    for _ in range(2):
        server._joint_cmd["button_y"][0] = 1
        server._process_button_inputs()
        server._joint_cmd["button_y"][0] = 0
        server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 2

    clock[0] = og_robot.ROLLBACK_CONFIRM_TIMEOUT_SECS
    server._joint_cmd["button_y"][0] = 1
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 1
    assert server._rollback_select_time == clock[0]


def test_pause_clears_pending_rollback_selection(button_server, monkeypatch):
    server = button_server
    clock = [0.0]
    monkeypatch.setattr(og_robot.time, "time", lambda: clock[0])
    monkeypatch.setattr(og_robot.utils.time, "time", lambda: clock[0])

    server._joint_cmd["button_y"][0] = 1
    server._process_button_inputs()
    server._joint_cmd["button_y"][0] = 0
    server._process_button_inputs()
    assert server._rollback_checkpoint_idx == 1
    assert any(event[0] == "rollback" for event in server.event_queue)

    server.pause()
    assert server._waiting_to_resume
    assert server._rollback_checkpoint_idx is None
    assert server._rollback_select_time is None
    assert all(event[0] != "rollback" for event in server.event_queue)

    # Pressing JoyCon X while paused should request resume, not rollback
    server._joint_cmd["button_x"][0] = 1
    server._process_button_inputs()
    assert server._session_collector.start_requested
    server.env.rollback_to_checkpoint.assert_not_called()


def test_non_session_rollback_clears_selection_and_keeps_restored_notice(button_server, monkeypatch):
    server = button_server
    server._session_collector = None
    monkeypatch.setattr(og_robot.utils, "optimize_sim_settings", lambda **kwargs: None)

    server._joint_cmd["button_y"][0] = 1
    server._process_button_inputs()
    server._joint_cmd["button_y"][0] = 0
    server._process_button_inputs()

    server._joint_cmd["button_x"][0] = 1
    server._process_button_inputs()
    server.env.rollback_to_checkpoint.assert_called_once_with(index=-1)
    assert server._waiting_to_resume
    assert server._rollback_checkpoint_idx is None
    assert server._rollback_select_time is None
    assert any(
        event[0] == "rollback" and event[1] == "Checkpoint restored. Recording is paused."
        for event in server.event_queue
    )


def test_session_joycon_a_works_with_dummy_task(button_server):
    server = button_server
    obj = SimpleNamespace(visible=True)
    server.task_irrelevant_objects = [obj]
    server._joint_cmd["button_a"][0] = 1
    server._process_button_inputs()
    assert not obj.visible


@pytest.mark.parametrize("button", ["home", "capture"])
def test_session_global_joycon_controls(button_server, button):
    server = button_server
    server._joint_cmd[f"button_{button}"][0] = 1
    server._process_button_inputs()
    if button == "home":
        assert server._session_collector.next_instance_requested
        server.reset.assert_not_called()
    else:
        server._session_collector.abort.assert_called_once_with()
        assert server._session_stop_requested


def test_holding_home_requests_only_one_instance_change(button_server):
    server = button_server
    server._joint_cmd["button_home"][0] = 1
    server._process_button_inputs()
    assert server._session_collector.next_instance_requested
    server._session_collector.next_instance_requested = False
    server._process_button_inputs()
    assert not server._session_collector.next_instance_requested
    server._joint_cmd["button_home"][0] = 0
    server._process_button_inputs()
    server._joint_cmd["button_home"][0] = 1
    server._process_button_inputs()
    assert server._session_collector.next_instance_requested


def test_home_works_after_cooldown_expires_while_paused(button_server):
    server = button_server
    server._waiting_to_resume = True
    server._in_cooldown = True
    server._resume_cooldown_time = 0
    server._joint_cmd["button_home"][0] = 1

    server._process_button_inputs()

    assert server._session_collector.next_instance_requested


def test_instance_objects_refresh_preserves_existing_beacons(button_server, monkeypatch):
    server = button_server
    old_object, new_object, removed_object = Mock(), Mock(), Mock()
    old_object.category = new_object.category = "cup"
    server.robot = Mock(category="agent")
    old_beacon, new_beacon = Mock(), Mock()
    server._session_collector.segment_ids = ["key_1", "query"]
    server._session_collector.instance = {"bindings": {
        "key_1": {"agent.n.01_1": "robot_0", "item": "new_cup"},
        "query": {"agent.n.01_1": "robot_0", "item": "new_cup"},
    }}
    server.env.scene = SimpleNamespace(
        objects=[old_object, new_object, server.robot],
        object_registry=lambda key, name: {"new_cup": new_object}.get(name),
    )
    server.object_beacons = {old_object: old_beacon, removed_object: Mock()}
    setup = Mock(return_value={new_object: new_beacon})
    monkeypatch.setattr(og_robot.utils, "setup_object_beacons", setup)

    server._refresh_session_objects()

    assert server.task_relevant_objects == [new_object]
    assert server.task_irrelevant_objects == [old_object]
    assert server.object_beacons == {old_object: old_beacon, new_object: new_beacon}
    setup.assert_called_once_with([new_object], server.env.scene)


def test_instance_objects_refresh_reports_missing_object(button_server, monkeypatch):
    server = button_server
    server._session_collector.segment_ids = ["key_1"]
    server._session_collector.instance = {"bindings": {"key_1": {"item": "missing_cup"}}}
    server.env.scene = SimpleNamespace(objects=[], object_registry=lambda key, name: None)
    setup = Mock(return_value={})
    monkeypatch.setattr(og_robot.utils, "setup_object_beacons", setup)

    with pytest.raises(ValueError, match="missing_cup"):
        server._refresh_session_objects()

    setup.assert_not_called()


def test_instance_loading_reuses_ui_and_hides_ghost(button_server, monkeypatch):
    from memory_bench.utils.teleop import teleop_control

    server = button_server
    server._xray_enabled = True
    server._toggle_task_visibility = Mock()
    server._refresh_session_objects = Mock()
    server.ghosting = True
    link = SimpleNamespace(visible=True)
    server.ghost = SimpleNamespace(links={"link": link})
    restore = Mock()
    monkeypatch.setattr(teleop_control, "restore_instance_start", restore)
    monkeypatch.setattr(og_robot.utils, "optimize_sim_settings", Mock())
    scene_file = {"instance": 2}

    server.load_collection_instance(scene_file)

    restore.assert_called_once_with(server, scene_file)
    server._toggle_task_visibility.assert_called_once_with()
    server._refresh_session_objects.assert_called_once_with()
    assert not link.visible


@pytest.mark.parametrize("session_mode", [False, True])
def test_keyboard_controls_and_repeat(button_server, monkeypatch, session_mode):
    server = button_server
    collector = server._session_collector
    collector.restart_requested = False
    if not session_mode:
        server._session_collector = None
    callbacks = []
    inputs = SimpleNamespace(R="R", X="X", P="P", ESCAPE="Esc")
    input_interface = SimpleNamespace(
        subscribe_to_keyboard_events=lambda keyboard, callback: callbacks.append(callback)
    )
    monkeypatch.setattr(og_robot, "lazy", SimpleNamespace(
        carb=SimpleNamespace(input=SimpleNamespace(
            KeyboardInput=inputs, KeyboardEventType=SimpleNamespace(KEY_PRESS="press"),
            acquire_input_interface=lambda: input_interface,
        )),
        omni=SimpleNamespace(appwindow=SimpleNamespace(
            get_default_app_window=lambda: SimpleNamespace(get_keyboard=lambda: object())
        )),
    ))
    server._setup_keyboard_handlers()
    callbacks[0](SimpleNamespace(input="R", type="repeat"))
    server.reset.assert_not_called()
    assert not collector.restart_requested
    callbacks[0](SimpleNamespace(input="R", type="press"))
    if session_mode:
        assert collector.restart_requested
        server.reset.assert_not_called()
    else:
        server.reset.assert_called_once_with()
    collector.restart_requested = False
    callbacks[0](SimpleNamespace(input="R", type="repeat"))
    assert not collector.restart_requested
    for key, kind in (("X", "press"), ("X", "repeat"), ("P", "press"), ("Esc", "press")):
        callbacks[0](SimpleNamespace(input=key, type=kind))
    if session_mode:
        server.reset.assert_not_called()
        assert collector.start_requested
        collector.abort.assert_called_once_with()
        assert server._session_stop_requested
    else:
        server.reset.assert_called_once_with()
        collector.abort.assert_not_called()
        server.stop.assert_called_once_with()
    assert server._waiting_to_resume


def test_rollback_restores_counter_and_serializes_failed_branch(monkeypatch, tmp_path):
    wrapper = og_robot.HDF5CollectionWrapper.__new__(og_robot.HDF5CollectionWrapper)
    counter = th.tensor([6])
    env = SimpleNamespace(
        scene=SimpleNamespace(restore=Mock()), _current_steps=counter, episode_steps=counter
    )
    EnvironmentWrapper.__init__(wrapper, env)
    wrapper.checkpoint_states = [{"frame": 2}]
    wrapper.checkpoint_step_idxs = [3]
    wrapper.current_traj_history = [
        {"state": th.tensor([float(i)]), "state_size": 1, **({"action": th.tensor([float(i)])} if i else {})}
        for i in range(7)
    ]
    wrapper.step_count = 6
    wrapper._recording_start_step = 0
    wrapper.current_transitions = {1: "keep", 2: "remove", 4: "remove"}
    wrapper.checkpoint_rollback_trajs = {}
    wrapper._optimize_sim_for_data_collection = Mock()
    monkeypatch.setattr(og_robot.og, "sim", SimpleNamespace(viewer_camera=SimpleNamespace(active_camera_path="camera")))

    wrapper.rollback_to_checkpoint()

    assert counter.item() == 2
    assert len(wrapper.current_traj_history) == 3
    assert wrapper.step_count == 2
    assert wrapper.current_transitions == {1: "keep"}
    assert list(wrapper.checkpoint_rollback_trajs) == [2]
    assert wrapper.checkpoint_rollback_trajs[2][0]["transitions"] == {2: "remove", 4: "remove"}
    assert "action" not in wrapper.checkpoint_rollback_trajs[2][0]["step_data"][0]

    # A second rollback without intervening actions must still be saveable.
    wrapper.rollback_to_checkpoint()
    assert len(wrapper.checkpoint_rollback_trajs[2]) == 1
    wrapper.max_state_size = 1
    wrapper.compression = {}
    wrapper.init_metadata = {}
    with h5py.File(tmp_path / "rollback.hdf5", "w") as stream:
        wrapper.hdf5_file = stream
        group = wrapper._process_traj_to_hdf5(wrapper.current_traj_history, "demo_0")
        wrapper._postprocess_traj_group(group)
        branch = group["rollbacks/step_2-0"]
        assert branch.attrs["num_samples"] == 4
        assert branch["action"][:, 0].tolist() == [3, 4, 5, 6]
        assert branch["state"][:, 0].tolist() == [2, 3, 4, 5]


def test_transition_immediately_after_checkpoint_uses_scalar_action_index():
    wrapper = og_robot.HDF5CollectionWrapper.__new__(og_robot.HDF5CollectionWrapper)
    counter = th.tensor([2])
    EnvironmentWrapper.__init__(wrapper, SimpleNamespace(episode_steps=counter))
    wrapper.checkpoint_step_idxs = [3]
    wrapper._recording_start_step = 0
    wrapper.current_transitions = {}
    wrapper.add_transition_info(SimpleNamespace(name="water"), add=True)
    counter[0] = 3
    assert list(wrapper.current_transitions) == [2]
    assert wrapper.current_transitions[2]["systems"]["add"] == ["water"]


@pytest.mark.parametrize("show_task", [False, True])
def test_persistent_task_line_is_independent_of_transient_status(monkeypatch, show_task):
    ui = MagicMock()
    ui.Label.side_effect = lambda text, **kwargs: SimpleNamespace(text=text, selected=False, **kwargs)
    monkeypatch.setattr(og_robot.utils, "lazy", SimpleNamespace(omni=SimpleNamespace(ui=ui)))
    monkeypatch.setattr(og_robot.og, "sim", SimpleNamespace(render=Mock()))
    _, status, task = og_robot.utils.setup_status_display_ui(SimpleNamespace(name="Viewport"), show_task=show_task)
    assert status.word_wrap and not status.elided_text
    assert status.height == 0
    assert (task is not None) is show_task
    if task is not None:
        task.text = "Key 1: Store the chocolate."
        task.selected = True
        assert task.style["color"] == og_robot.utils.UI_SETTINGS["goal_unsatisfied_color"]
        assert task.style[":selected"]["color"] == og_robot.utils.UI_SETTINGS["goal_satisfied_color"]

    events = [("error", "Cannot save: robot still moving. Press Left (JoyCon) to try again.", 0.0)]
    events = og_robot.utils.update_status_display(None, status, events, 0.0)
    assert status.visible and "robot still moving" in status.text
    og_robot.utils.update_status_display(None, status, events, 10.0)
    assert not status.visible
    if task is not None:
        assert task.text == "Key 1: Store the chocolate."
        assert task.selected


def test_notifications_expire_while_recording_identity_remains(capsys):
    from memory_bench.collection.collect_session import SessionCollector

    collector = SessionCollector.__new__(SessionCollector)
    collector.server = SimpleNamespace(event_queue=[])
    status = SimpleNamespace(text="", visible=False, style={})
    state = "Instance 1 | demo_001 | Key 1"
    message = "Cannot save: file write failed. Press Left (JoyCon) to try again."
    collector._notify(message, error=True, detail="Disk write failed: /recordings/key_01.hdf5")
    now = collector.server.event_queue[-1][2]
    og_robot.utils.update_status_display(None, status, collector.server.event_queue, now, state)
    assert status.text == f"{state}\n\n{message}"
    assert status.style["color"] == og_robot.utils.STATUS_DISPLAY_SETTINGS["event_colors"]["error"]
    assert "Disk write failed" in capsys.readouterr().out
    assert "/recordings" not in status.text
    events = og_robot.utils.update_status_display(None, status, collector.server.event_queue, float("inf"), state)
    assert events == []
    assert status.visible and status.text == state

    collector._notify("Recording saved.")
    events = og_robot.utils.update_status_display(None, status, collector.server.event_queue, float("inf"), state)
    assert events == []
    assert status.visible and status.text == state
    assert status.style["color"] == 0xFFFFFFFF


def test_alignment_prompts_persist_alongside_transient_notifications(monkeypatch):
    server = og_robot.OGRobotServer.__new__(og_robot.OGRobotServer)
    clock = [0.0]
    monkeypatch.setattr(og_robot.time, "time", lambda: clock[0])
    collector = SimpleNamespace(
        task_display=lambda: ("Key 1: Store the chocolate.", False),
        status_display=lambda: "Instance 1 | demo_001 | Key 1",
        start_prompt=Mock(return_value="Waiting for GELLO to align."),
        run_finished=False, active_segment=None, segments={}, waiting_for_ready=False,
    )
    server._session_collector = collector
    server._session_task_label = SimpleNamespace(text="", selected=False)
    server._waiting_to_resume = True
    server.status_window = None
    server.status_labels = SimpleNamespace(text="", visible=False, style={})
    server.event_queue = []

    server.refresh_status_display()
    assert "Waiting for GELLO to align." in server.status_labels.text
    clock[0] = 10.0
    server.refresh_status_display()
    assert "Waiting for GELLO to align." in server.status_labels.text
    assert server.event_queue == []

    collector.start_prompt.return_value = "Ready. Press Right (JoyCon) or X (keyboard) to start."
    server.refresh_status_display()
    assert "Ready. Press Right" in server.status_labels.text
    clock[0] = 20.0
    server.refresh_status_display()
    assert "Ready. Press Right" in server.status_labels.text
    assert "Waiting for GELLO" not in server.status_labels.text

    server.event_queue.append(("session", "Recording saved.", clock[0]))
    server.refresh_status_display()
    assert server.status_labels.text == (
        "Instance 1 | demo_001 | Key 1\n\n"
        "Ready. Press Right (JoyCon) or X (keyboard) to start.\n\nRecording saved."
    )
    clock[0] = 30.0
    server.refresh_status_display()
    assert "Ready. Press Right" in server.status_labels.text
    assert "Recording saved." not in server.status_labels.text
    assert server.event_queue == []

    collector.waiting_for_ready = True
    server.refresh_status_display()
    assert "Waiting for GELLO to align." in server.status_labels.text
    assert "Ready. Press Right" not in server.status_labels.text

    collector.waiting_for_ready = False
    collector.active_segment = "key_1"
    collector.start_prompt.return_value = "Paused. Press Right (JoyCon) or X (keyboard) to resume."
    server.refresh_status_display()
    clock[0] = 40.0
    server.refresh_status_display()
    assert "Paused. Press Right" in server.status_labels.text

    server._waiting_to_resume = False
    server.refresh_status_display()
    assert server.status_labels.text == "Instance 1 | demo_001 | Key 1"

    server._waiting_to_resume = True
    collector.run_finished = True
    server.refresh_status_display()
    assert server.status_labels.text == "Instance 1 | demo_001 | Key 1"


def _free_local_port():
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_zmq_server_thread_stops_without_context_terminated(monkeypatch):
    import time

    exceptions = []
    monkeypatch.setattr(threading, "excepthook", lambda args: exceptions.append(args.exc_value))
    port = _free_local_port()
    server = og_robot.ZMQRobotServer(robot=object(), host="127.0.0.1", port=port, verbose=False)
    thread = og_robot.ZMQServerThread(server)
    thread.start()
    assert server._started.wait(timeout=2.0)
    time.sleep(0.05)

    thread.terminate()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert exceptions == []


def test_zmq_server_stop_before_serve_does_not_hang():
    port = _free_local_port()
    server = og_robot.ZMQRobotServer(robot=object(), host="127.0.0.1", port=port, verbose=False)
    server.stop()


def test_serve_prints_traceback_and_aborts_with_exception_reason(capsys):
    server = og_robot.OGRobotServer.__new__(og_robot.OGRobotServer)
    server._zmq_server_thread = Mock()
    server._update_observations = Mock()
    server._process_button_inputs = Mock()
    collector = Mock(run_finished=False)
    collector.abort.side_effect = lambda reason="operator stopped collection": setattr(collector, "run_finished", True)
    collector.process.side_effect = RuntimeError("boom")
    server._session_collector = collector
    stopped = []
    server.stop = lambda: stopped.append(True)

    with pytest.raises(RuntimeError, match="boom"):
        server.serve()

    stderr = capsys.readouterr().err
    assert "RuntimeError: boom" in stderr
    assert "Traceback (most recent call last):" in stderr
    collector.abort.assert_called_once()
    assert "RuntimeError: boom" in collector.abort.call_args.args[0]
    assert stopped == [True]
