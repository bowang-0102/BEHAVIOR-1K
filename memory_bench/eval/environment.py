from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch as th
import yaml

from bddl.predicates import OnTop, Open, Touching

import omnigibson as og
from omnigibson.controllers import IsGraspingState
from omnigibson.envs.data_wrapper import _add_recorded_non_kin_states_to_scene_file
from omnigibson.eval.utils.eval_utils import PROPRIOCEPTION_INDICES
from omnigibson.macros import gm
from omnigibson.metrics import AgentMetric, MetricBase, TaskMetric
from omnigibson.prims.entity_prim import EntityPrim
from omnigibson.utils import transform_utils as T
from omnigibson.utils.bddl_utils import evaluate_bddl_predicate
from omnigibson.utils.python_utils import recursively_convert_to_torch

from memory_bench.eval.utils.eval_utils import ACTION_DIM, format_policy_observation
from memory_bench.tasks import get_task
from memory_bench.utils.scene.light_utils import sync_light_visibility_from_toggles
from memory_bench.utils.teleop.teleop_control import require_entry_pose


def scene_topology_signature(snapshot: dict) -> tuple[tuple[str, Any, Any, Any, Any], ...]:
    """Return a canonical signature of non-robot scene objects to check multi-env compatibility."""
    robot_name = snapshot["robot"]["name"]
    init_info = snapshot["objects_info"]["init_info"]
    entries = []
    for name in sorted(init_info):
        if name == robot_name:
            continue
        args = init_info[name].get("args", {})
        scale = args.get("scale")
        scale_key = tuple(round(float(x), 6) for x in scale) if scale is not None else None
        entries.append((name, args.get("category"), args.get("model"), scale_key, args.get("fixed_base")))
    return tuple(entries)


@dataclass(frozen=True)
class MemoryEnvAccessor:
    """Read-only view of one logical environment inside a batched MemoryEnvironment."""

    memory_env: "MemoryEnvironment"
    env_idx: int

    @property
    def scene(self):
        return self.memory_env.env.scenes[self.env_idx]

    @property
    def robot(self):
        (robot,) = self.scene.robots
        return robot

    @property
    def object_scope(self) -> dict[str, Any]:
        return self.memory_env.object_scopes[self.env_idx]

    @property
    def success(self) -> bool:
        return bool(self.memory_env.successes[self.env_idx])

    @property
    def variant_id(self) -> str:
        return self.memory_env.variant_ids[self.env_idx]

    def get_goal_option_satisfaction(self) -> list[list[bool]]:
        return [self.memory_env.goal_satisfaction(self.env_idx)]

    def any_query_goal_satisfied(self) -> bool:
        """Test complete candidate goals on the same live state, without changing success."""
        # The evaluator has already checked the true variant on this step.
        return self.success or any(
            self.memory_env.task.check_goal("query", scope, candidate)
            for candidate, scope in self.memory_env.variant_scopes[self.env_idx].items()
            if candidate != self.variant_id
        )

    def decision_options(self):
        """Bind once per episode. Histories sharing a physical choice share one option."""
        task = self.memory_env.task
        options = {}
        targets = {}
        for variant, scope in self.memory_env.variant_scopes[self.env_idx].items():
            for name, (event, *roles) in task.memory_decision.get(variant, {}).items():
                objects = tuple(scope[role] for role in roles)
                choice = objects[0].name if event == "grasp_lift" else objects[-1].name
                choices = options.setdefault(name, {})
                if choice not in choices:
                    choices[choice] = _DecisionOption(event, objects)
                if variant == self.variant_id:
                    targets[name] = choice
        return options, targets


class _DecisionOption:
    """One observable choice for an independent decision in the current scene."""

    def __init__(self, event: str, objects: tuple[Any, ...]):
        self.event = event
        self.objects = objects
        if event == "grasp_lift":
            self.initial_z = float(objects[0].get_position_orientation()[0][2])

    def matches(self, env: MemoryEnvAccessor) -> bool:
        if self.event == "grasp_lift":
            obj, support = self.objects
            robot = env.robot
            return (
                any(robot.is_grasping(arm=arm, candidate_obj=obj) == IsGraspingState.TRUE for arm in robot.arm_names)
                and float(obj.get_position_orientation()[0][2]) > self.initial_z
                and not evaluate_bddl_predicate(Touching, obj, support)
            )
        predicate = {"open": Open, "ontop": OnTop}[self.event]
        return evaluate_bddl_predicate(predicate, *self.objects)


class MemoryAgentMetric(AgentMetric):
    """AgentMetric adapter that reports raw agent distances."""

    def __init__(self, env_accessor: MemoryEnvAccessor | None = None):
        MetricBase.__init__(self, env_idx=0, env_accessor=env_accessor)
        self.initialized = False
        self.delta_agent_distance: dict[str, list[float]] = {}

    def _compute_episode_metrics(self, env, episode_info):
        all_distances = episode_info.get("delta_agent_distance", self.delta_agent_distance)
        return {
            "agent_distance": {k: sum(v) for k, v in all_distances.items()},
        }


class MemoryTaskMetric(TaskMetric):
    """Lock the first event per decision, independently of full Query completion."""

    def __init__(self, env_accessor: MemoryEnvAccessor | None = None):
        MetricBase.__init__(self, env_idx=0, env_accessor=env_accessor)
        self.timesteps = 0

    def reset(self, env=None):
        super().reset(env)
        self.task_completed = False
        self.options, self.targets = self._resolve_env(env).decision_options()
        self.decisions = {
            name: {"decided": False, "correct": False, "step": None, "choices": [], "ambiguous": False}
            for name in self.options
        }

    def _compute_step_metrics(self, env, action, obs, reward, terminated, truncated, info):
        result = super()._compute_step_metrics(env, action, obs, reward, terminated, truncated, info)
        # A wrong-variant completion counts for CR but never ends a rollout.
        if not self.task_completed:
            self.task_completed = env.any_query_goal_satisfied()
        for name, options in self.options.items():
            record = self.decisions[name]
            if record["decided"]:
                continue
            matches = [choice for choice, option in options.items() if option.matches(env)]
            if matches:
                # Simultaneous conflicting choices consume one decision and cannot earn credit later.
                record.update(
                    decided=True,
                    correct=matches == [self.targets[name]],
                    step=self.timesteps,
                    choices=matches,
                    ambiguous=len(matches) > 1,
                )
        return result

    def _compute_episode_metrics(self, env, episode_info):
        timesteps = episode_info.get("timesteps", [])[-1] if episode_info.get("timesteps") else self.timesteps
        return {
            "task_completed": self.task_completed,
            "memory_decisions": self.decisions,
            "time": {
                "simulator_steps": timesteps,
                "simulator_time": timesteps * self.render_timestep,
            },
        }


class MemoryEnvironment:
    """Restore one or more Query snapshots in parallel and evaluate task predicates after each step."""

    def __init__(self, task_name: str, num_envs: int = 1) -> None:
        if num_envs < 1:
            raise ValueError(f"num_envs must be >= 1, got {num_envs}")
        self.task_name = task_name
        self.num_envs = int(num_envs)
        self.task = get_task(task_name)
        config_path = Path(__file__).resolve().parents[1] / "configs" / f"{task_name}.yaml"
        self.render_config = yaml.safe_load(config_path.read_text())["export"]

        self.env = None
        self.accessors: list[MemoryEnvAccessor] = []
        self.object_scopes: dict[int, dict[str, Any]] = {}
        self.variant_ids: dict[int, str] = {}
        self.successes: dict[int, bool] = {}

    def load(self, snapshots: Sequence[dict]) -> None:
        """Build a shared OmniGibson environment compatible with all snapshots in this group."""
        if not snapshots:
            raise ValueError("Expected at least one scene snapshot to build MemoryEnvironment")

        expected_sig = scene_topology_signature(snapshots[0])
        for snapshot in snapshots[1:]:
            if scene_topology_signature(snapshot) != expected_sig:
                raise ValueError("All snapshots sharing one MemoryEnvironment must have identical scene topology")

        template = deepcopy(snapshots[0])
        robot_name = template["robot"]["name"]
        robot_args = template["objects_info"]["init_info"][robot_name]["args"]
        if robot_args["model"] != "r1pro" or robot_args["action_normalize"]:
            raise ValueError("Expected the recorded R1Pro action interface")
        robot_args.update(
            obs_modalities=["rgb", "proprio"],
            sensor_config=self.render_config["sensor_config"],
            proprio_obs=list(PROPRIOCEPTION_INDICES["R1Pro"]),
        )
        _add_recorded_non_kin_states_to_scene_file(template, list(snapshots))

        with gm.unlocked():
            gm.VISUAL_ONLY = False
            gm.ENABLE_OBJECT_STATES = True
            gm.USE_GPU_DYNAMICS = False
            gm.ENABLE_TRANSITION_RULES = False

        config = {
            "env": {
                "num_envs": self.num_envs,
                "action_frequency": 30,
                "rendering_frequency": 30,
                "physics_frequency": 120,
                "automatic_reset": False,
                "flatten_obs_space": True,
            },
            "scene": {
                "type": "InteractiveTraversableScene",
                "scene_model": self.task.scene_model,
                "scene_file": template,
                "include_robots": True,
                "trav_map_with_objects": False,
            },
            "task": {"type": "DummyTask", "include_obs": False},
        }
        self.env = og.Environment(configs=config)
        og.sim.update_handles()

        self.accessors = [MemoryEnvAccessor(self, env_idx) for env_idx in range(self.num_envs)]
        self.object_scopes = {}
        self.variant_scopes = {}
        self.variant_ids = {}
        self.successes = {env_idx: False for env_idx in range(self.num_envs)}

    def create_metrics(self, env_idx: int) -> list[MetricBase]:
        """Create per-slot OmniGibson metrics bound to this environment slot."""
        accessor = self.accessors[env_idx]
        return [
            MemoryAgentMetric(env_accessor=accessor),
            MemoryTaskMetric(env_accessor=accessor),
        ]

    def _restore_slot_state(self, env_idx: int, snapshot: dict) -> tuple[dict[str, Any], dict[str, Any]]:
        """Restore scene/object/robot state for one slot and return (robot_target, object_scope)."""
        scene = self.env.scenes[env_idx]
        (robot,) = scene.robots
        if robot.action_dim != ACTION_DIM or not robot.control_enabled:
            raise ValueError("Expected an active 23-dimensional R1Pro controller")
        task_metadata = snapshot["metadata"]["task"]
        if task_metadata["activity_name"] != self.task.query_activity:
            raise ValueError(f"Unexpected snapshot activity: {task_metadata['activity_name']}")

        # Clear any leftover grasp or controller state from a previous batch before restoring.
        robot.reset()

        objects_by_name = scene.object_registry.get_dict("name")
        awake_before = {name for name, obj in objects_by_name.items() if not obj.is_asleep}

        state = recursively_convert_to_torch(snapshot["state"])
        scene.load_state(state, serialized=False)

        registry_state = state.get("registry", state)
        robot_target = snapshot["robot"].copy()
        if "pos" in state:
            rec_pos, rec_ori = state["pos"].reshape(3), state["ori"].reshape(4)
            cur_pos, cur_ori = scene.get_position_orientation()
            if not (th.equal(rec_pos, cur_pos) and th.equal(rec_ori, cur_ori)):
                offset = T.pose_transform(cur_pos, cur_ori, *T.invert_pose_transform(rec_pos, rec_ori))
                registry_state = scene._rebase_registry_state_poses(registry_state, *offset)

            # The recording stores the robot pose in the original scene's world coordinates.
            rel_pose = T.relative_pose_transform(
                th.as_tensor(robot_target["position"], dtype=th.float32),
                th.as_tensor(robot_target["orientation"], dtype=th.float32),
                rec_pos,
                rec_ori,
            )
            world_pose = scene.convert_scene_relative_pose_to_world(*rel_pose)
            robot_target["position"], robot_target["orientation"] = world_pose

        # Creating attachment joints can move objects. Reapply their recorded kinematics without
        # putting moved/awake objects back to sleep before step_physics() refreshes contacts.
        for name, object_state in registry_state["object_registry"].items():
            obj = objects_by_name[name]
            was_awake = name in awake_before or not obj.is_asleep
            EntityPrim._load_state(obj, object_state)
            if was_awake:
                obj.wake()

        for obj in scene.objects:
            obj.update_visuals()
        sync_light_visibility_from_toggles(scene)

        object_scope = {instance: objects_by_name[name] for instance, name in task_metadata["inst_to_name"].items()}
        return robot_target, object_scope

    def _sync_physics_and_fabric(self) -> None:
        """Advance one physics substep and refresh Fabric caches so contacts and poses match the restored state."""
        og.sim.physics_sim_view.update_articulations_kinematic()
        og.sim.step_physics()
        og.sim.physics_sim_view.update_articulations_kinematic()
        og.sim._sim_context._physx_fabric_interface.force_update(og.sim.get_physics_dt(), og.sim.current_time)
        og.sim.fabric_hierarchy.update_world_xforms()

    def restore_batch(
        self, slots: Mapping[int, tuple[dict, str]]
    ) -> tuple[dict[int, list[bool]], dict[int, Exception]]:
        """Restore all assigned slots in parallel and validate their Query entry states."""
        pending_validation: dict[int, tuple[dict[str, Any], dict[str, Any], str]] = {}
        errors: dict[int, Exception] = {}

        for env_idx, (snapshot, variant_id) in sorted(slots.items()):
            self.successes[env_idx] = False
            try:
                robot_target, object_scope = self._restore_slot_state(env_idx, snapshot)
                pending_validation[env_idx] = (robot_target, object_scope, variant_id)
            except Exception as error:
                errors[env_idx] = error

        if pending_validation:
            self._sync_physics_and_fabric()

        initial_satisfied: dict[int, list[bool]] = {}
        for env_idx, (robot_target, object_scope, variant_id) in pending_validation.items():
            try:
                (robot,) = self.env.scenes[env_idx].robots
                require_entry_pose(robot, robot_target)
                if not self.task.check_init("query", object_scope, variant_id):
                    raise ValueError("Failed to restore the Query entry state")
                self.object_scopes[env_idx] = object_scope
                self.variant_ids[env_idx] = variant_id
                self.variant_scopes[env_idx] = self.task.variant_object_scopes(object_scope, variant_id)

                satisfied = self.goal_satisfaction(env_idx)
                if all(satisfied):
                    raise ValueError("Query already satisfied at entry")
                initial_satisfied[env_idx] = satisfied
            except Exception as error:
                errors[env_idx] = error

        return initial_satisfied, errors

    def initial_observations(self) -> list[dict[str, np.ndarray]]:
        """Render after every scene is restored without advancing physics and return formatted obs."""
        for _ in range(self.render_config["n_render_iterations"]):
            og.sim.render()
        obs_list, _ = self.env.get_obs()
        return [format_policy_observation(obs) for obs in obs_list]

    def step(
        self,
        actions: np.ndarray | th.Tensor,
        *,
        render: bool = True,
        n_render_iterations: int = 1,
    ) -> list[dict[str, np.ndarray]] | None:
        """Step all logical environments together with a ``(num_envs, 23)`` action batch."""
        action_tensor = th.as_tensor(actions, dtype=th.float32)
        if not render:
            for env_idx, scene in enumerate(self.env.scenes):
                (robot,) = scene.robots
                robot.apply_action(action_tensor[env_idx])
            prev_render_on_step = og.sim._render_on_step
            og.sim._render_on_step = False
            try:
                og.sim.step()
            finally:
                og.sim._render_on_step = prev_render_on_step
            return None

        og.sim._render_on_step = True
        obs_list, _, _, _, _ = self.env.step(
            action_tensor,
            n_render_iterations=n_render_iterations,
        )
        return [format_policy_observation(obs) for obs in obs_list]

    def goal_satisfaction(self, env_idx: int) -> list[bool]:
        """Evaluate the Query BDDL goal predicates for one logical environment."""
        object_scope = self.object_scopes[env_idx]
        goal_conditions = self.task._compile_conditions("goal", "query", object_scope, self.variant_ids[env_idx])

        def evaluate(predicate, *names):
            return evaluate_bddl_predicate(predicate, *(object_scope[name] for name in names))

        satisfied = [bool(condition.evaluate(evaluate)) for condition in goal_conditions]
        self.successes[env_idx] = all(satisfied)
        return satisfied

    def close(self) -> None:
        if self.env is not None:
            self.env.close()
            self.env = None


__all__ = [
    "MemoryAgentMetric",
    "MemoryEnvAccessor",
    "MemoryEnvironment",
    "MemoryTaskMetric",
    "scene_topology_signature",
]
