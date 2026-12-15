import json
import os
import traceback
from copy import deepcopy
from functools import partial
from pathlib import Path

import torch as th

from memory_bench.utils.recording.segments import bridge_frame_tolerances, changed_objects
from memory_bench.utils.scene.state import (
    get_state_tolerances,
    require_objects_match,
    require_robot_match,
    robot_metadata,
    scene_objects,
    scene_systems,
    state_matches,
    write_json,
)


def _nonrobot_snapshot(snapshot):
    objects = scene_objects(snapshot)
    robot_name = snapshot["robot"]["name"]
    return (
        {name: state for name, state in objects.items() if name != robot_name},
        scene_systems(snapshot),
    )


def _assert_world_preserved(before, after):
    before_objects, before_systems = _nonrobot_snapshot(before)
    after_objects, after_systems = _nonrobot_snapshot(after)
    if set(before_objects) != set(after_objects) or set(before_systems) != set(after_systems):
        raise RuntimeError("Bridge changed the nonrobot scene topology")

    tolerance = get_state_tolerances()
    # Compare inherited fields; current versions may dump additional derived states.
    changed = [
        name
        for name in before_objects
        if not state_matches(after_objects[name], before_objects[name], tolerance, f"objects.{name}")
    ]
    if changed or not state_matches(after_systems, before_systems, tolerance, "systems"):
        raise RuntimeError(f"Bridge changed nonrobot world state: {changed or ['particle systems']}")


def _satisfied_intervent_goals(scene, robot, completed_intervents):
    """Keep the completed activities' satisfied goal conditions in the live world."""
    if not completed_intervents:
        return []

    from bddl.activity import Conditions, get_goal_conditions
    from omnigibson.utils.bddl_utils import evaluate_bddl_predicate

    def evaluate(entities, predicate, *instances):
        return evaluate_bddl_predicate(predicate, *(entities.get(instance) for instance in instances))

    satisfied = []
    for activity, definition_id, bindings in completed_intervents:
        conditions = Conditions(activity, definition_id, "behavior-1k")
        for synset, instances in conditions.parsed_objects.items():
            if f"{synset}_*" in instances:
                # Wildcards are already expanded in the source recording's frozen bindings.
                conditions.parsed_objects[synset] = sorted(
                    {instance for instance in instances if not instance.endswith("_*")}
                    | {instance for instance in bindings if instance.rsplit("_", 1)[0] == synset}
                )
        entities = {
            instance: robot if instance.startswith("agent.n.") else scene.object_registry("name", name)
            for instance, name in bindings.items()
        }
        evaluate_goal = partial(evaluate, entities)
        goals = get_goal_conditions(conditions, set(entities), generate_ground_options=False)
        for raw, goal in zip(conditions.parsed_goal_conditions, goals or ()):
            if goal.evaluate(evaluate_goal):
                satisfied.append((activity, raw, goal, evaluate_goal))
    return satisfied


def _recorded_bridge_writes(history, start_snapshot, end_snapshot, protected):
    """Collect motion from every sparse update, including objects that return to their entry pose."""
    import omnigibson as og
    from omnigibson.utils.python_utils import recursively_convert_from_torch

    original = scene_objects(start_snapshot)
    original_systems = scene_systems(start_snapshot)
    robot = start_snapshot["robot"]["name"]
    tolerance = get_state_tolerances()
    frame_tolerance = bridge_frame_tolerances()
    nonmotion_tolerance = deepcopy(frame_tolerance)
    nonmotion_tolerance["ignored_fields"].extend(("pos", "ori", "joint_pos"))
    writes = set()

    def record_changes(current_state, location, object_tolerance):
        current = scene_objects(current_state)
        if current.keys() - original.keys():
            raise RuntimeError(f"Bridge changed the nonrobot scene topology at {location}")
        systems = scene_systems(current_state)
        if not state_matches(systems, original_systems, tolerance) or not state_matches(
            original_systems, systems, tolerance
        ):
            raise RuntimeError(f"Bridge changed particle systems at {location}")
        changed = changed_objects(current, original, robot, object_tolerance)
        moved_protected = changed & protected
        if moved_protected:
            raise RuntimeError(f"Bridge changed nonrobot world state of {sorted(moved_protected)} at {location}")
        nonmotion = changed_objects({name: current[name] for name in changed}, original, robot, nonmotion_tolerance)
        if nonmotion:
            raise RuntimeError(f"Bridge changed a non-motion object state of {sorted(nonmotion)} at {location}")
        writes.update(changed)

    for frame_index, frame in enumerate(history):
        flat = frame["state"][:frame["state_size"]]
        decoded, consumed = og.sim.deserialize(flat)
        if consumed != len(flat):
            raise ValueError(f"Bridge state schema mismatch at frame {frame_index}")
        object_tolerance = frame_tolerance if frame_index > 0 else tolerance
        record_changes(recursively_convert_from_torch(decoded[0]), f"frame {frame_index}", object_tolerance)

    if scene_objects(end_snapshot).keys() != original.keys():
        raise RuntimeError("Bridge changed the nonrobot scene topology at exit")
    record_changes(end_snapshot, "exit", tolerance)
    return writes


def _build_config(session, action_frequency, scene_file):
    import omnigibson as og
    from omnigibson.envs.data_wrapper import _add_recorded_non_kin_states_to_scene_file
    from omnigibson.macros import gm

    scene_model = session.scene_model
    robot_name = scene_file["robot"]["name"]
    robot_args = scene_file["objects_info"]["init_info"][robot_name]["args"]
    map_resolution = float(session.bridge.get("map_resolution", 0.02))
    scene_file = deepcopy(scene_file)
    scene_file["objects_info"]["init_info"][robot_name]["args"]["obs_modalities"] = []
    _add_recorded_non_kin_states_to_scene_file(scene_file, [scene_file])
    config = {
        "env": dict(
            action_frequency=action_frequency,
            rendering_frequency=action_frequency,
            physics_frequency=action_frequency * 4,
            automatic_reset=False,
            flatten_action_space=False,
            flatten_obs_space=False,
            external_sensors=None,
        )
    }
    config["scene"] = {
        "type": "InteractiveTraversableScene",
        "scene_model": scene_model,
        "scene_file": scene_file,
        "load_room_types": None,
        "load_room_instances": None,
        "include_robots": True,
        "trav_map_with_objects": False,
        "trav_map_resolution": map_resolution,
        # Keep the full grid path; drive_to_pose preserves turns when merging straight runs.
        "waypoint_resolution": map_resolution,
    }
    config["robots"] = [
        {
            "type": robot_args["model"],
            "name": robot_name,
            "controller_config": deepcopy(robot_args["controller_config"]),
            "action_normalize": robot_args["action_normalize"],
            "obs_modalities": [],
        }
    ]
    config["render"] = {
        "viewer_width": og.sim.viewer_width if og.sim is not None else gm.DEFAULT_VIEWER_WIDTH,
        "viewer_height": og.sim.viewer_height if og.sim is not None else gm.DEFAULT_VIEWER_HEIGHT,
    }
    config["objects"] = []
    config["task"] = {"type": "DummyTask"}
    return config


def _scene_snapshot(scene):
    from omnigibson.object_states.tensorized_state import TensorizedState
    from omnigibson.utils.config_utils import TorchEncoder

    TensorizedState.maybe_refresh_caches()
    snapshot = json.loads(json.dumps(scene.save(as_dict=True), cls=TorchEncoder))
    if len(scene.robots) != 1:
        raise RuntimeError(f"Bridge boundaries require one R1Pro, found {len(scene.robots)} robots")
    snapshot["robot"] = robot_metadata(scene.robots[0])
    return snapshot


def generate_bridge(
    session,
    scene_file: dict,
    previous_exit: dict,
    next_entry: dict,
    output_path: Path,
    *,
    completed_intervents=(),
    protected=(),
    next_segment=None,
) -> dict:
    """Create a bridge from a full-scene exit state to a target entry pose.

    Actions are recorded with SparseHDF5CollectionWrapper. The entry/exit snapshots
    are full scene saves, so the final state after the last action is available even when a
    consumer uses an HDF5 version that omits the last serialized frame.
    """
    record = partial(
        _record_bridge, session, scene_file, previous_exit, next_entry, output_path,
        completed_intervents=completed_intervents, protected=protected, next_segment=next_segment,
    )
    result = record(stow_recovery=None)
    if isinstance(result, str):
        # The failed attempt has already closed its collector and discarded its files.
        print(f"[Bridge]: retrying from the inherited entry with {result}", flush=True)
        return record(stow_recovery=result)
    return result


def _record_bridge(
    session, scene_file, previous_exit, next_entry, output_path, *, completed_intervents, protected,
    next_segment, stow_recovery,
):
    """Record one attempt. Only an initial stow failure may request another attempt."""
    os.environ.setdefault("OMNIGIBSON_HEADLESS", "1")

    import omnigibson as og
    from omnigibson.envs import Environment
    from omnigibson.envs.data_wrapper import _align_scene_object_states_with_recorded_schema
    from omnigibson.macros import gm
    from omnigibson.utils.python_utils import recursively_convert_to_torch

    from memory_bench.utils.navigation.navigation import (
        ArmContactError, InitialTurnStallError, JointWaypointTimeout, drive_to_pose, move_joints, retreat_before_stow,
    )
    from memory_bench.utils.recording.wrappers import SparseHDF5CollectionWrapper

    with gm.unlocked():
        gm.VISUAL_ONLY = False
        gm.ENABLE_TRANSITION_RULES = False

    output_path = Path(output_path).resolve()
    entry_path = output_path.with_name(f"{output_path.stem}_entry.json")
    exit_path = output_path.with_name(f"{output_path.stem}_exit.json")
    if output_path.exists() or entry_path.exists() or exit_path.exists():
        raise FileExistsError(f"Bridge output already exists: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if set(scene_objects(scene_file)) != set(scene_objects(previous_exit)):
        raise ValueError("scene_file and previous_exit must contain the same full-scene object set")
    if set(scene_systems(scene_file)) != set(scene_systems(previous_exit)):
        raise ValueError("scene_file and previous_exit must contain the same systems")
    if not isinstance(previous_exit.get("robot"), dict):
        raise ValueError("Bridge start is missing actual robot boundary metadata")
    if not isinstance(next_entry.get("robot"), dict):
        raise ValueError("Bridge target is missing actual robot boundary metadata")

    action_frequency = session.action_frequency
    wrapper = None
    succeeded = False

    try:
        # Restore the inherited world and prepare its recording environment.
        env = Environment(configs=_build_config(session, action_frequency, previous_exit))
        # Scene.restore converts lists to tensors in place; keep the JSON baseline intact.
        env.scene.restore(deepcopy(previous_exit), update_initial_file=True)
        robot = env.robots[0][0]
        if robot.model != "r1pro":
            raise ValueError(f"Bridge synthesis requires R1Pro, got {robot.model}")
        if any(obj is not None for obj in robot._ag_obj_in_hand.values()):
            raise ValueError("Bridge entry requires an empty-handed robot")

        from omnigibson.utils.motion_planning_utils import detect_robot_collision_in_sim

        wrapper = SparseHDF5CollectionWrapper(
            env=env,
            output_path=str(output_path),
            overwrite=False,
            only_successes=False,
            flush_every_n_traj=1,
            keep_checkpoint_rollback_data=False,
        )
        wrapper.reset()

        # reset advances physics before recording. Seed the defined inherited entry
        # after that bookkeeping, before any Bridge action is issued.
        env.scene.load_state(recursively_convert_to_torch(deepcopy(previous_exit["state"])), serialized=False)
        og.sim.physics_sim_view.update_articulations_kinematic()
        og.sim.sync_physx_to_fabric()
        og.sim._refresh_state_caches(dt=0.0)
        initial_state = og.sim.dump_state(serialized=True)
        wrapper.current_traj_history = [{"state": initial_state, "state_size": len(initial_state)}]
        wrapper.max_state_size = max(wrapper.max_state_size, len(initial_state))

        data = wrapper.hdf5_file["data"]
        data.attrs["fps"] = wrapper.fps
        data.attrs["control_frequency"] = action_frequency
        data.attrs["action_frequency"] = action_frequency
        data.attrs["robot_model"] = robot.model
        data.attrs["action_dim"] = robot.action_dim

        print("[Bridge]: checking the inherited entry state", flush=True)
        start_snapshot = _scene_snapshot(env.scene)
        # The new recording includes live states that legacy inputs may have omitted.
        _align_scene_object_states_with_recorded_schema(env.scene, start_snapshot)
        tolerance = get_state_tolerances()
        _assert_world_preserved(previous_exit, start_snapshot)
        require_robot_match(start_snapshot, previous_exit, robot.name, tolerance, "Bridge entry")
        if any(obj is not None for obj in robot._ag_obj_in_hand.values()):
            raise RuntimeError("Bridge entry requires an empty-handed robot")
        if detect_robot_collision_in_sim(robot):
            raise RuntimeError("Robot collision detected at bridge entry")

        goals = _satisfied_intervent_goals(env.scene, robot, completed_intervents)
        write_json(entry_path, start_snapshot)

        rest = robot.reset_joint_pos
        pose = next_entry["robot"]

        # Reset the torso, arms, and both grippers before moving the base.
        print("[Bridge]: resetting arms and opening grippers", flush=True)
        if stow_recovery == "retreat":
            retreat_before_stow(robot, wrapper.step, action_frequency)
        elif stow_recovery == "torso-first":
            torso_pose = robot.get_joint_positions().clone()
            torso_pose[robot.trunk_control_idx] = rest[robot.trunk_control_idx]
            move_joints(robot, wrapper.step, torso_pose, control_grippers=True)
        try:
            move_joints(robot, wrapper.step, rest, control_grippers=True)
        except (ArmContactError, JointWaypointTimeout) as error:
            if stow_recovery is not None:
                raise
            print(f"[Bridge]: initial stow failed: {error}", flush=True)
            return "retreat" if isinstance(error, ArmContactError) else "torso-first"

        # Drive the base to the next task's position and orientation.
        print(f"[Bridge]: navigating to {pose['position']}", flush=True)
        try:
            nav_report = drive_to_pose(
                env,
                robot,
                pose,
                wrapper.step,
                linear_speed=float(session.bridge.get("max_base_linear_velocity", 0.2)),
                angular_speed=float(session.bridge.get("max_base_angular_velocity", 0.5)),
                collision_check=False,
                endpoint_escape_radius=0.35,
                frame_count=lambda: len(wrapper.current_traj_history) - 1,
            )
        except InitialTurnStallError as error:
            if stow_recovery is not None:
                raise
            print(f"[Bridge]: initial turn stalled: {error}", flush=True)
            return "retreat"

        # Restore the next task's torso, arm, and gripper joint positions.
        print("[Bridge]: restoring the next task's joint pose", flush=True)
        move_joints(
            robot,
            wrapper.step,
            pose["joint_positions"],
            joint_tolerance=0.02,
            control_grippers=True,
        )

        # Require a safe, settled endpoint matching the next task's robot pose.
        if detect_robot_collision_in_sim(robot):
            raise RuntimeError("Robot collision detected at bridge exit")
        if any(obj is not None for obj in robot._ag_obj_in_hand.values()):
            raise RuntimeError("Robot is not empty-handed at bridge exit")

        end_snapshot = _scene_snapshot(env.scene)
        for activity, raw, goal, evaluate_goal in goals:
            if not goal.evaluate(evaluate_goal):
                raise RuntimeError(f"Bridge broke {activity} goal: {raw}")
        writes = _recorded_bridge_writes(wrapper.current_traj_history, start_snapshot, end_snapshot, set(protected))
        if next_segment is not None:
            read_objects = next_segment["objects"]["read"]
            context = f"{next_segment['identity']['id']} preconditions after Bridge"
            require_objects_match(end_snapshot, next_entry, read_objects, tolerance, context)
            # Composition inherits the entry state for objects that were not written.
            require_objects_match(
                previous_exit, next_entry, set(read_objects) - writes - {robot.name}, tolerance, context,
            )
        require_robot_match(end_snapshot, next_entry, robot.name, tolerance, "Bridge endpoint")
        write_json(exit_path, end_snapshot)

        velocities = robot.get_joint_velocities()
        moving_indices = th.cat(
            [
                robot.trunk_control_idx,
                *[robot.arm_control_idx[arm] for arm in robot.arm_names],
                *[robot.gripper_control_idx[arm] for arm in robot.arm_names],
            ]
        )
        stable = (
            float(th.max(th.abs(velocities[moving_indices]))) <= 0.05
            and float(robot.get_linear_velocity().norm()) <= 0.03
            and float(robot.get_angular_velocity().norm()) <= 0.05
        )
        if not stable:
            raise RuntimeError("R1Pro was moving too quickly at bridge exit")

        # Save the accepted trajectory and return its recipe segment description.
        actions = len(wrapper.current_traj_history) - 1
        wrapper.save_data()
        wrapper = None

        from memory_bench.utils.recording.reader import read_recording_metadata

        interface = read_recording_metadata(output_path, demo=0)["interface"]

        bridge_id = output_path.stem
        manifest = {
            "identity": {"id": bridge_id, "instance_id": None},
            "task": {
                "role": "bridge_task",
                "activity": "bridge_navigation",
                "room_id": None,
                "instruction": "",
                "depends_on": [],
            },
            "source": {
                "hdf5": str(output_path.relative_to(session.paths.output_root)),
                "demo": 0,
                "frames": [0, actions],
            },
            "states": {
                "directory": str(output_path.parent.relative_to(session.paths.output_root)),
                "entry": entry_path.name,
                "exit": exit_path.name,
            },
            "objects": {"used": [], "read": [], "write": sorted(writes), "memory_bindings": {}},
            "interface": interface,
            "validation": {
                "entry": True,
                "exit": True,
                "empty_hands": True,
                "stable": stable,
                "collision_free": True,
                "protected_state_preserved": True,
            },
            "motion": nav_report,
        }
        succeeded = True
        return manifest

    except Exception:
        # Full-scene teardown can take minutes; expose the cause before cleanup.
        traceback.print_exc()
        raise

    finally:
        # Release the environment and remove incomplete Bridge files.
        try:
            if wrapper is not None:
                wrapper.hdf5_file.close()
        finally:
            og.clear()
            if not succeeded:
                output_path.unlink(missing_ok=True)
                entry_path.unlink(missing_ok=True)
                exit_path.unlink(missing_ok=True)
