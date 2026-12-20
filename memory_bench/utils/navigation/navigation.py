import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import numpy as np
import torch as th

from memory_bench.utils.scene.state import ROBOT_POSITION_TOLERANCE

_FALLBACK_CLEARANCE_MARGIN_M = 0.005
_SHORTCUT_CLEARANCE_CAP_M = 0.12
_STRAIGHT_ENDPOINT_MAX_SPEED = 0.15
_SOURCE_RETREAT_TOLERANCE_M = 0.005
_TARGET_DOCK_TOLERANCE_M = 0.008
_TURN_TRIGGER_RAD = 0.2
_TURN_LATCH_ENTER_RAD = 2.8
_TURN_LATCH_EXIT_RAD = 2.4


class InitialTurnStallError(RuntimeError):
    """The robot stalled while rotating in place before leaving its starting pose."""


class ArmContactError(RuntimeError):
    """An arm or gripper touched an external object during joint motion."""


class JointWaypointTimeout(RuntimeError):
    """An intermediate joint waypoint could not be tracked."""


@dataclass(frozen=True)
class _PlannedRoute:
    core: np.ndarray
    full_route: np.ndarray
    plan_start: np.ndarray
    plan_goal: np.ndarray
    source_escaped: bool
    target_escaped: bool


@dataclass(frozen=True)
class _ControlLimits:
    dt: float
    linear_speed: float
    angular_speed: float
    linear_acceleration: float
    angular_acceleration: float
    lookahead_distance: float
    approach_tolerance: float
    yaw_tolerance: float
    linear_velocity_tolerance: float
    angular_velocity_tolerance: float
    max_steps_per_waypoint: int
    linear_scale: float
    angular_scale: float


@dataclass
class _MotionStats:
    steps: int = 0
    executed_length: float = 0.0
    peak_linear_velocity: float = 0.0
    peak_angular_velocity: float = 0.0

    def record_sample(self, xy, previous_xy, actual_speed, actual_rotation):
        self.executed_length += float(np.linalg.norm(xy - previous_xy))
        self.peak_linear_velocity = max(self.peak_linear_velocity, actual_speed)
        self.peak_angular_velocity = max(self.peak_angular_velocity, actual_rotation)


def _yaw(quaternion):
    from omnigibson.utils import transform_utils as T

    return float(T.quat2euler(th.as_tensor(quaternion, dtype=th.float32))[2])


def _angle_difference(target, current):
    return (target - current + math.pi) % (2 * math.pi) - math.pi


def _orientation_error(target, actual):
    target = th.as_tensor(target, dtype=th.float32).detach().cpu()
    actual = th.as_tensor(actual, dtype=th.float32).detach().cpu()
    direct = float(th.max(th.abs(target - actual)))
    flipped = float(th.max(th.abs(target + actual)))
    return min(direct, flipped)


def _gripper_command(robot, arm, joint_positions):
    """Map a desired finger position to JoyLo's smooth one-value gripper input."""
    indices = robot.gripper_control_idx[arm]
    position = joint_positions[indices].mean()
    low = robot.control_limits["position"][0][indices].mean()
    high = robot.control_limits["position"][1][indices].mean()
    if float(high - low) <= 1e-8:
        raise ValueError(f"R1Pro {arm} gripper has invalid position limits")
    return th.clamp(2.0 * (position - low) / (high - low) - 1.0, -1.0, 1.0)


def _base_action(robot, vx=0.0, vy=0.0, wz=0.0):
    action = th.zeros(robot.action_dim, dtype=th.float32)
    current = robot.get_joint_positions()
    action[robot.base_action_idx] = th.tensor([vx, vy, wz], dtype=th.float32)
    action[robot.trunk_action_idx] = current[robot.trunk_control_idx]
    for arm in robot.arm_names:
        action[robot.arm_action_idx[arm]] = current[robot.arm_control_idx[arm]]
        action[robot.gripper_action_idx[arm]] = _gripper_command(robot, arm, current)
    return action


def _deduplicate_waypoints(points):
    points = np.asarray(points, dtype=float)
    if len(points) <= 1:
        return points
    keep = np.r_[True, np.linalg.norm(np.diff(points, axis=0), axis=1) > 1e-8]
    return points[keep]


def _grid_segment_clear(grid, traversability, start, end, *, dist_map=None, min_clearance=0.0):
    """Check a swept base-center segment on the footprint-inflated grid, including cell corners."""
    start, end = np.asarray(start), np.asarray(end)
    count = max(1, math.ceil(float(np.max(np.abs(end - start))) / traversability.map_resolution * 2))
    points = np.linspace(start, end, count + 1)
    cells = points[:, ::-1] / traversability.map_resolution + traversability.map_size / 2.0
    if np.any(cells < 0) or np.any(cells >= np.asarray(grid.shape)):
        return False

    cells = np.floor(cells).astype(int)
    if not np.all(grid[cells[:, 0], cells[:, 1]]):
        return False

    # Diagonal transitions must not slip between two blocked side cells.
    before, after = cells[:-1], cells[1:]
    if not (np.all(grid[before[:, 0], after[:, 1]]) and np.all(grid[after[:, 0], before[:, 1]])):
        return False
    if dist_map is not None and min_clearance > 0.0:
        if float(dist_map[cells[:, 0], cells[:, 1]].min()) < min_clearance - 1e-4:
            return False
    return True


def _shortcut_route(points, grid, traversability, *, dist_map=None, clearance_cap=_SHORTCUT_CLEARANCE_CAP_M):
    """Remove grid stair steps without cutting closer to obstacles than the centered path."""
    point_clearance = None
    if dist_map is not None:
        cells = np.floor(
            np.asarray(points)[:, ::-1] / traversability.map_resolution + traversability.map_size / 2.0
        ).astype(int)
        cells = np.clip(cells, 0, np.asarray(grid.shape) - 1)
        point_clearance = dist_map[cells[:, 0], cells[:, 1]]

    route = [points[0]]
    index = 0
    while index < len(points) - 1:
        for following in range(len(points) - 1, index, -1):
            required_clearance = 0.0
            if point_clearance is not None and following > index + 1:
                required_clearance = min(clearance_cap, float(point_clearance[index:following + 1].min()))
            if _grid_segment_clear(
                grid,
                traversability,
                points[index],
                points[following],
                dist_map=dist_map,
                min_clearance=required_clearance,
            ):
                break
        else:
            raise RuntimeError("Navigation route contains a blocked segment")
        route.append(points[following])
        index = following
    return np.asarray(route)


def _project_escape_point(grid, traversability, cell, anchor, yaw):
    """Project an escaped cell onto the robot's heading axis so straight motion has zero lateral offset."""
    center = traversability.map_to_world(th.tensor(cell, dtype=th.float64) + 0.5).detach().cpu().numpy()
    heading = np.asarray([math.cos(yaw), math.sin(yaw)])
    projected = anchor + float(np.dot(center - anchor, heading)) * heading
    projected_cell = tuple(traversability.world_to_map(th.as_tensor(projected)).tolist())
    return projected if grid[projected_cell] != 0 else center


def _plan_route(
    grid,
    traversability,
    floor,
    *,
    start,
    goal,
    source_cell,
    target_cell,
    travel_yaw,
    target_yaw,
    within_goal,
    endpoint_escape_radius,
    astar,
):
    """Plan straight endpoint escapes and a centered, shortcutted core path on grid."""
    from memory_bench.utils.navigation.navigation_map import center_path_cells, find_straight_escape_cell

    plan_source_cell, plan_target_cell = source_cell, target_cell
    if endpoint_escape_radius > 0 and (grid[source_cell] == 0 or (not within_goal and grid[target_cell] == 0)):
        max_escape_cells = math.ceil(endpoint_escape_radius / traversability.map_resolution)
        floor_grid = traversability.floor_map[floor].cpu().numpy()

        if grid[source_cell] == 0:
            escaped = find_straight_escape_cell(
                grid,
                source_cell,
                (-math.cos(travel_yaw), -math.sin(travel_yaw)),
                max_escape_cells,
                floor_grid,
            )
            plan_source_cell = escaped or source_cell

        if not within_goal and grid[target_cell] == 0:
            escaped = find_straight_escape_cell(
                grid,
                target_cell,
                (-math.cos(target_yaw), -math.sin(target_yaw)),
                max_escape_cells,
                floor_grid,
            )
            plan_target_cell = escaped or target_cell

    if grid[plan_source_cell] == 0 or (not within_goal and grid[plan_target_cell] == 0):
        return None, (
            "Navigation endpoint is blocked on the base planning map: "
            f"source_free={bool(grid[source_cell])}, target_free={bool(grid[target_cell])}"
        )

    source_escaped = plan_source_cell != source_cell
    target_escaped = plan_target_cell != target_cell
    plan_start = (
        _project_escape_point(grid, traversability, plan_source_cell, start, travel_yaw)
        if source_escaped else start
    )
    plan_goal = (
        _project_escape_point(grid, traversability, plan_target_cell, goal, target_yaw)
        if target_escaped else goal
    )

    if within_goal:
        core = np.vstack((start, goal))
    else:
        dist_map = None
        if plan_source_cell == plan_target_cell or _grid_segment_clear(grid, traversability, plan_start, plan_goal):
            core = np.vstack((plan_start, plan_goal))
        else:
            path_cells = astar(grid, plan_source_cell, plan_target_cell, allow_corner_cutting=False)
            if path_cells is None:
                return None, f"No traversable route to target pose {goal.tolist()}"
            centered_cells, dist_map = center_path_cells(
                path_cells.detach().cpu().numpy(),
                grid,
                traversability.map_resolution,
            )
            # Retain endpoint cell centers so exact poses cannot cut blocked neighbors.
            path = traversability.map_to_world(th.as_tensor(centered_cells, dtype=th.float64) + 0.5)
            core = np.vstack((plan_start, path.detach().cpu().numpy(), plan_goal))
        core = _deduplicate_waypoints(core)
        if len(core) > 1:
            core = _shortcut_route(core, grid, traversability, dist_map=dist_map)

    full_route = core
    if source_escaped:
        full_route = np.vstack((start, full_route))
    if target_escaped:
        full_route = np.vstack((full_route, goal))
    full_route = _deduplicate_waypoints(full_route)

    return _PlannedRoute(
        core=core,
        full_route=full_route,
        plan_start=plan_start,
        plan_goal=plan_goal,
        source_escaped=source_escaped,
        target_escaped=target_escaped,
    ), None


def _drive_straight(
    robot,
    target_xy,
    hold_yaw,
    checked_step: Callable,
    hold_action,
    limits: _ControlLimits,
    stats: _MotionStats,
    *,
    stop_tolerance,
    label,
):
    """Drive straight forward or backward (vy=0) to target_xy while holding hold_yaw."""
    heading = np.asarray([math.cos(hold_yaw), math.sin(hold_yaw)], dtype=float)
    measured_linear = robot.get_linear_velocity()[:2].detach().cpu().numpy()
    cmd_vx = float(np.dot(measured_linear, heading)) / limits.linear_scale
    cmd_wz = float(robot.get_angular_velocity()[2]) / limits.angular_scale

    previous_xy = robot.get_position_orientation()[0][:2].detach().cpu().numpy()
    checkpoint = abs(float(np.dot(target_xy - previous_xy, heading)))
    last_progress_step = 0
    max_speed = min(limits.linear_speed, _STRAIGHT_ENDPOINT_MAX_SPEED)
    min_travel_steps = math.ceil(checkpoint / max(0.05, max_speed * limits.linear_scale) / limits.dt)
    step_budget = max(limits.max_steps_per_waypoint, min_travel_steps + limits.max_steps_per_waypoint)

    for step_index in range(step_budget):
        current_position, current_orientation = robot.get_position_orientation()
        xy = current_position[:2].detach().cpu().numpy()
        yaw = _yaw(current_orientation)
        actual_speed = float(np.linalg.norm(robot.get_linear_velocity().detach().cpu().numpy()))
        actual_rotation = float(np.linalg.norm(robot.get_angular_velocity().detach().cpu().numpy()))
        stats.record_sample(xy, previous_xy, actual_speed, actual_rotation)
        previous_xy = xy

        signed_along = float(np.dot(target_xy - xy, np.asarray([math.cos(yaw), math.sin(yaw)])))
        remaining = abs(signed_along)
        yaw_error = _angle_difference(hold_yaw, yaw)

        if (
            remaining <= stop_tolerance
            and abs(yaw_error) <= limits.yaw_tolerance
            and actual_speed <= limits.linear_velocity_tolerance
            and actual_rotation <= limits.angular_velocity_tolerance
            and abs(cmd_vx) < 1e-8
            and abs(cmd_wz) < 1e-8
        ):
            return

        if checkpoint - remaining >= stop_tolerance / 4:
            checkpoint = remaining
            last_progress_step = step_index
        elif step_index - last_progress_step >= limits.max_steps_per_waypoint:
            raise RuntimeError(
                f"Navigation stopped making progress during {label} "
                f"(remaining={remaining:.3f}m, yaw_error={yaw_error:.3f}rad, "
                f"actual_speed={actual_speed:.3f}m/s, actual_rotation={actual_rotation:.3f}rad/s)"
            )

        if remaining <= stop_tolerance:
            desired_vx = 0.0
        else:
            speed_magnitude = min(max_speed, math.sqrt(2 * limits.linear_acceleration * remaining))
            crawl_floor = min(0.04, remaining * 3.0)
            speed_magnitude = min(speed_magnitude, max(crawl_floor, remaining * 1.2))
            desired_vx = math.copysign(speed_magnitude, signed_along)

        desired_wz = (
            0.0 if abs(yaw_error) <= limits.yaw_tolerance / 2
            else float(np.clip(1.5 * yaw_error, -limits.angular_speed, limits.angular_speed))
        )

        max_dv = limits.linear_acceleration * limits.dt
        max_dw = limits.angular_acceleration * limits.dt
        cmd_vx += float(np.clip(desired_vx - cmd_vx, -max_dv, max_dv))
        cmd_wz += float(np.clip(desired_wz - cmd_wz, -max_dw, max_dw))

        action = hold_action.clone()
        action[robot.base_action_idx] = th.tensor([cmd_vx, 0.0, cmd_wz], dtype=action.dtype)
        checked_step(action)
        stats.steps += 1

    raise RuntimeError(f"R1Pro failed to finish {label}")


def _follow_core_route(
    robot,
    route: _PlannedRoute,
    start,
    target_yaw,
    checked_step: Callable,
    hold_action,
    limits: _ControlLimits,
    stats: _MotionStats,
    *,
    goal_tolerance,
):
    """Follow the rotation-safe core waypoints forward-only and settle at (plan_goal, target_yaw)."""
    core = route.core
    current_position, current_orientation = robot.get_position_orientation()
    phase_start = current_position[:2].detach().cpu().numpy()
    within_goal = float(np.linalg.norm(route.plan_goal - phase_start)) <= goal_tolerance

    speed = max(0.0, float(robot.get_linear_velocity()[:2].norm())) / limits.linear_scale
    angular_velocity = float(robot.get_angular_velocity()[2]) / limits.angular_scale
    previous_command_yaw = _yaw(current_orientation)
    previous_xy = phase_start

    waypoint_index = min(1, len(core) - 1)
    final_align = within_goal
    entered_final_align = within_goal
    turning = True
    latched_turn_sign = None

    last_progress_step = 0
    checkpoint_distance = float(np.linalg.norm(core[waypoint_index] - phase_start))
    checkpoint_yaw_error = math.pi
    final_yaw_checkpoint = math.pi

    core_distances = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(core, axis=0), axis=1))]
    step_budget = limits.max_steps_per_waypoint * max(1, len(core), math.ceil(core_distances[-1]))

    for step_index in range(step_budget):
        current_position, current_orientation = robot.get_position_orientation()
        xy = current_position[:2].detach().cpu().numpy()
        yaw = _yaw(current_orientation)
        goal_distance = float(np.linalg.norm(route.plan_goal - xy))
        actual_speed = float(np.linalg.norm(robot.get_linear_velocity().detach().cpu().numpy()))
        actual_rotation = float(np.linalg.norm(robot.get_angular_velocity().detach().cpu().numpy()))
        stats.record_sample(xy, previous_xy, actual_speed, actual_rotation)
        previous_xy = xy

        delta = core[waypoint_index] - xy
        distance = float(np.linalg.norm(delta))

        gentle_corner = False
        if waypoint_index < len(core) - 1:
            next_delta = core[waypoint_index + 1] - xy
            next_yaw = math.atan2(next_delta[1], next_delta[0])
            gentle_corner = abs(_angle_difference(next_yaw, yaw)) <= _TURN_TRIGGER_RAD

        at_last_waypoint = waypoint_index == len(core) - 1
        waypoint_tolerance = (
            goal_tolerance if (route.target_escaped and at_last_waypoint) else limits.approach_tolerance
        )

        if (
            not final_align
            and distance <= waypoint_tolerance
            and (gentle_corner or (speed < 1e-8 and actual_speed <= limits.linear_velocity_tolerance))
        ):
            if at_last_waypoint:
                final_align = True
                if not entered_final_align:
                    entered_final_align = True
                    last_progress_step = step_index
            else:
                waypoint_index += 1
                delta = core[waypoint_index] - xy
                distance = float(np.linalg.norm(delta))
            turning = not gentle_corner
            latched_turn_sign = None
            if not final_align:
                checkpoint_distance = distance
                checkpoint_yaw_error = math.pi
                last_progress_step = step_index
        elif final_align and goal_distance > goal_tolerance:
            final_align = False
            turning = True
            latched_turn_sign = None

        desired_yaw = target_yaw if final_align else math.atan2(delta[1], delta[0])
        yaw_error = _angle_difference(desired_yaw, yaw)

        if (
            final_align
            and goal_distance <= goal_tolerance
            and abs(yaw_error) <= limits.yaw_tolerance
            and actual_speed <= limits.linear_velocity_tolerance
            and actual_rotation <= limits.angular_velocity_tolerance
            and speed < 1e-8
            and abs(angular_velocity) < 1e-8
        ):
            return

        if not turning and abs(yaw_error) > _TURN_TRIGGER_RAD:
            turning = True
            latched_turn_sign = None
        if (
            turning
            and not final_align
            and abs(yaw_error) <= limits.yaw_tolerance
            and actual_rotation <= limits.angular_velocity_tolerance
            and abs(angular_velocity) < 1e-8
        ):
            turning = False
            latched_turn_sign = None

        # Latch turn direction near +-pi so angular jitter cannot reverse the turn.
        if turning:
            if latched_turn_sign is None and abs(yaw_error) > _TURN_LATCH_ENTER_RAD:
                latched_turn_sign = 1.0 if yaw_error >= 0 else -1.0
            elif latched_turn_sign is not None and abs(yaw_error) < _TURN_LATCH_EXIT_RAD:
                latched_turn_sign = None
        else:
            latched_turn_sign = None

        command_yaw_error = (
            latched_turn_sign * abs(yaw_error)
            if latched_turn_sign is not None and abs(yaw_error) > _TURN_LATCH_EXIT_RAD
            else yaw_error
        )

        desired_speed = 0.0
        desired_rotation = float(np.clip(1.5 * command_yaw_error, -limits.angular_speed, limits.angular_speed))
        if turning:
            if (
                speed > 1e-8
                or actual_speed > limits.linear_velocity_tolerance
                or abs(yaw_error) <= limits.yaw_tolerance
            ):
                desired_rotation = 0.0
        else:
            desired_speed = min(limits.linear_speed, math.sqrt(2 * limits.linear_acceleration * distance))
            if distance <= limits.lookahead_distance:
                crawl_floor = min(0.05, distance * 3.0)
                desired_speed = min(desired_speed, max(crawl_floor, distance * 1.2))
            if distance <= waypoint_tolerance:
                desired_speed = 0.0
                desired_rotation = 0.0
            desired_speed *= max(0.0, math.cos(yaw_error))

        # Keep independent best errors; revisiting a phase does not erase stalled progress.
        abs_yaw_error = abs(yaw_error)
        distance_progress = checkpoint_distance - distance >= limits.approach_tolerance / 4
        yaw_checkpoint = final_yaw_checkpoint if final_align else checkpoint_yaw_error
        yaw_progress = turning and yaw_checkpoint - abs_yaw_error >= limits.yaw_tolerance / 4

        if distance_progress:
            checkpoint_distance = distance
        if yaw_progress:
            if final_align:
                final_yaw_checkpoint = abs_yaw_error
            else:
                checkpoint_yaw_error = abs_yaw_error
        if distance_progress or yaw_progress:
            last_progress_step = step_index
        elif step_index - last_progress_step >= limits.max_steps_per_waypoint:
            displacement = float(np.linalg.norm(xy - start))
            error_cls = (
                InitialTurnStallError
                if (
                    not route.source_escaped
                    and waypoint_index == 1
                    and turning
                    and not final_align
                    and displacement < 0.15
                )
                else RuntimeError
            )
            raise error_cls(
                "Navigation stopped making progress toward the target pose "
                f"(waypoint={waypoint_index}/{len(core) - 1}, final_align={final_align}, "
                f"turning={turning}, distance={distance:.3f}m, disp={displacement:.3f}m, "
                f"yaw_error={yaw_error:.3f}rad, actual_speed={actual_speed:.3f}m/s, "
                f"actual_rotation={actual_rotation:.3f}rad/s)"
            )

        # Limit world-frame input changes without introducing a sideways command.
        heading_change = _angle_difference(yaw, previous_command_yaw)
        along = speed * math.cos(heading_change)
        lateral = speed * math.sin(heading_change)
        change_budget = math.sqrt(max(0.0, (limits.linear_acceleration * limits.dt) ** 2 - lateral ** 2))
        speed = float(np.clip(desired_speed, max(0.0, along - change_budget), max(0.0, along + change_budget)))
        angular_velocity += float(
            np.clip(
                desired_rotation - angular_velocity,
                -limits.angular_acceleration * limits.dt,
                limits.angular_acceleration * limits.dt,
            )
        )

        action = hold_action.clone()
        action[robot.base_action_idx] = th.tensor([speed, 0.0, angular_velocity], dtype=action.dtype)
        checked_step(action)
        previous_command_yaw = yaw
        stats.steps += 1

    raise RuntimeError("R1Pro failed to follow and settle at the navigation target")


def drive_to_pose(
    env,
    robot,
    target_pose: Mapping,
    step: Callable,
    *,
    linear_speed=0.25,
    angular_speed=0.45,
    max_steps_per_waypoint=600,
    collision_check=True,
    frame_count: Callable[[], int] | None = None,
    position_tolerance=ROBOT_POSITION_TOLERANCE,
    yaw_tolerance=0.05,
    linear_velocity_tolerance=0.03,
    angular_velocity_tolerance=0.05,
    world_guard: Callable[[], None] | None = None,
    lookahead_distance=0.25,
    linear_acceleration=0.4,
    angular_acceleration=1.0,
    endpoint_escape_radius=0.0,
):
    """Plan over the current traversability map and execute the route in closed loop.

    The function only issues base velocity actions (forward/reverse + yaw, never lateral vy).
    It never sets a robot pose directly and never opens doors. Speed limits use the same
    controller input units as teleoperation (JoyLo scales linear by 0.75 and yaw by 1.0).
    """
    from omnigibson.controllers.controller_view import ControllerView
    from omnigibson.utils.motion_planning_utils import astar, detect_robot_collision_in_sim

    from memory_bench.utils.navigation.navigation_map import build_occupancy_map

    if min(linear_speed, angular_speed, lookahead_distance, linear_acceleration, angular_acceleration) <= 0:
        raise ValueError("Navigation speeds, lookahead, and acceleration limits must be positive")

    planning_start = time.perf_counter()
    position = th.as_tensor(target_pose["position"], dtype=th.float32)
    orientation = th.as_tensor(target_pose["orientation"], dtype=th.float32)
    target_yaw = _yaw(orientation)
    current_position, current_orientation = robot.get_position_orientation()
    travel_yaw = _yaw(current_orientation)

    floors = robot.scene.trav_map.floor_heights
    if isinstance(floors, th.Tensor):
        floors = floors.detach().cpu().numpy()
    floor = int(np.argmin(np.abs(np.asarray(floors) - float(position[2]))))

    traversability = env.scene.trav_map
    start = current_position[:2].detach().cpu().numpy()
    goal = position[:2].cpu().numpy()
    # The base only translates horizontally; reserve tolerance for the existing height offset.
    planar_tolerance = math.sqrt(max(0.0, position_tolerance ** 2 - float(position[2] - current_position[2]) ** 2))
    within_goal = float(np.linalg.norm(goal - start)) <= planar_tolerance
    source_cell = tuple(traversability.world_to_map(current_position[:2]).tolist())
    target_cell = tuple(traversability.world_to_map(position[:2]).tolist())

    grid, footprint = build_occupancy_map(env.scene, robot, floor)
    if any(cell[axis] < 0 or cell[axis] >= grid.shape[axis] for cell in (source_cell, target_cell) for axis in (0, 1)):
        raise RuntimeError("Navigation endpoint is outside the traversability map")

    plan_kwargs = dict(
        start=start,
        goal=goal,
        source_cell=source_cell,
        target_cell=target_cell,
        travel_yaw=travel_yaw,
        target_yaw=target_yaw,
        within_goal=within_goal,
        endpoint_escape_radius=endpoint_escape_radius,
        astar=astar,
    )
    route, plan_error = _plan_route(grid, traversability, floor, **plan_kwargs)
    if route is None and hasattr(env.scene, "objects"):
        # Tight doorways can require reducing the extra safety margin while keeping the true swept disk.
        grid, footprint = build_occupancy_map(env.scene, robot, floor, clearance_margin=_FALLBACK_CLEARANCE_MARGIN_M)
        route, plan_error = _plan_route(grid, traversability, floor, **plan_kwargs)
    if route is None:
        raise RuntimeError(plan_error)

    if route.source_escaped or route.target_escaped:
        print(
            "Escaped blocked navigation endpoint(s): "
            f"source={route.source_escaped} ({float(np.linalg.norm(route.plan_start - start)):.3f}m), "
            f"target={route.target_escaped} ({float(np.linalg.norm(route.plan_goal - goal)):.3f}m)",
            flush=True,
        )

    planning_seconds = time.perf_counter() - planning_start
    print(
        f"Planned navigation route with {len(route.full_route)} waypoints at "
        f"{traversability.map_resolution}m map resolution",
        flush=True,
    )

    start_actions = frame_count() if frame_count is not None else None

    def checked_step(action):
        step(action)
        if world_guard is not None:
            world_guard()
        if collision_check and detect_robot_collision_in_sim(robot):
            raise RuntimeError("Robot collision detected while following a bridge route")

    dt = 1.0 / env.config["env"]["action_frequency"]
    base_scale = ControllerView.preprocess_command(robot.controllers["base"][0], th.ones(3)).cpu().numpy()
    approach_tolerance = min(0.02, planar_tolerance * 2 / 3)
    limits = _ControlLimits(
        dt=dt,
        linear_speed=linear_speed,
        angular_speed=angular_speed,
        linear_acceleration=linear_acceleration,
        angular_acceleration=angular_acceleration,
        lookahead_distance=lookahead_distance,
        approach_tolerance=approach_tolerance,
        yaw_tolerance=yaw_tolerance,
        linear_velocity_tolerance=linear_velocity_tolerance,
        angular_velocity_tolerance=angular_velocity_tolerance,
        max_steps_per_waypoint=max_steps_per_waypoint,
        linear_scale=float(base_scale[0]),
        angular_scale=float(base_scale[2]),
    )
    hold_action = _base_action(robot)
    stats = _MotionStats()
    execution_start = time.perf_counter()

    # Phase 1: back straight out of a rotation-constrained start pose before turning.
    if route.source_escaped:
        _drive_straight(
            robot,
            route.plan_start,
            travel_yaw,
            checked_step,
            hold_action,
            limits,
            stats,
            stop_tolerance=min(_SOURCE_RETREAT_TOLERANCE_M, approach_tolerance),
            label="source retreat",
        )

    # Phase 2: drive forward-only across the rotation-safe core route and align to target_yaw.
    phase2_tolerance = min(_TARGET_DOCK_TOLERANCE_M, approach_tolerance) if route.target_escaped else planar_tolerance
    _follow_core_route(
        robot,
        route,
        start,
        target_yaw,
        checked_step,
        hold_action,
        limits,
        stats,
        goal_tolerance=phase2_tolerance,
    )

    # Phase 3: drive straight forward into a rotation-constrained target pose at target_yaw.
    if route.target_escaped:
        _drive_straight(
            robot,
            goal,
            target_yaw,
            checked_step,
            hold_action,
            limits,
            stats,
            stop_tolerance=min(_TARGET_DOCK_TOLERANCE_M, approach_tolerance),
            label="target approach",
        )

    # Check the actual final pose before reporting success.
    final_position, final_orientation = robot.get_position_orientation()
    final_position = th.as_tensor(final_position).cpu().numpy()
    position_error = float(np.linalg.norm(final_position[:3] - position[:3].cpu().numpy()))
    yaw_error = abs(_angle_difference(target_yaw, _yaw(final_orientation)))
    orientation_error = _orientation_error(orientation, final_orientation)
    if position_error > position_tolerance or yaw_error > yaw_tolerance or orientation_error > yaw_tolerance:
        raise RuntimeError(
            f"R1Pro missed target pose: position error={position_error:.3f}m, "
            f"yaw error={yaw_error:.3f}rad, orientation error={orientation_error:.3f}"
        )

    distances = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(route.full_route, axis=0), axis=1))]
    result = {
        "planned_waypoints": [waypoint.tolist() for waypoint in route.full_route],
        "map_resolution": float(traversability.map_resolution),
        "travel_yaw": travel_yaw,
        "forward_only": not route.source_escaped,
        "footprint": footprint,
        "position_error": position_error,
        "yaw_error": yaw_error,
        "orientation_error": orientation_error,
        "route_length": float(distances[-1]),
        "executed_length": stats.executed_length,
        "steps": stats.steps,
        "duration_seconds": stats.steps * dt,
        "planning_seconds": planning_seconds,
        "execution_seconds": time.perf_counter() - execution_start,
        "peak_linear_velocity": stats.peak_linear_velocity,
        "peak_angular_velocity": stats.peak_angular_velocity,
    }
    if start_actions is not None:
        result["frames"] = [start_actions, frame_count()]
    return result


def retreat_before_stow(robot, step, action_frequency):
    """Back away up to 22 cm with the entry arm posture held throughout."""
    from omnigibson.utils.motion_planning_utils import detect_robot_collision_in_sim

    start = robot.get_position_orientation()[0][:2].clone()
    hold_action = _base_action(robot)
    for index in range(9 * action_frequency):
        distance = float((robot.get_position_orientation()[0][:2] - start).norm())
        remaining = 0.22 - distance
        # Brake just inside the limit, allowing the physical base to settle.
        speed = 0.0
        if remaining > 0.002:
            speed = min(0.12, (index + 1) * 0.3 / action_frequency, max(0.025, 2 * remaining))
        # The collector retains each action until the trajectory is saved.
        action = hold_action.clone()
        action[robot.base_action_idx[0]] = -speed
        step(action)
        if detect_robot_collision_in_sim(robot):
            raise RuntimeError("Robot collision during retreat before stowing")
        if speed == 0 and float(robot.get_linear_velocity().norm()) < 0.01:
            return
    raise RuntimeError("Robot did not finish retreat before stowing")


def move_joints(
    robot,
    step: Callable,
    target_positions,
    *,
    max_joint_delta=0.025,
    joint_tolerance=0.03,
    max_steps_per_waypoint=60,
    control_grippers=False,
    joint_velocity_tolerance=0.05,
    linear_velocity_tolerance=0.03,
    angular_velocity_tolerance=0.05,
    world_guard: Callable[[], None] | None = None,
):
    """Move through checked joint targets and settle at the final target."""
    from omnigibson.utils.motion_planning_utils import detect_robot_collision_in_sim

    current = robot.get_joint_positions().clone()
    target = th.as_tensor(target_positions, dtype=current.dtype, device=current.device)
    indices = th.cat([robot.trunk_control_idx, *[robot.arm_control_idx[arm] for arm in robot.arm_names]])
    moving_indices = th.cat([indices, *[robot.gripper_control_idx[arm] for arm in robot.arm_names]])
    if control_grippers:
        indices = moving_indices
    max_delta = float(th.max(th.abs(target[indices] - current[indices])))
    n_steps = max(1, math.ceil(max_delta / max_joint_delta))

    for index, fraction in enumerate(th.linspace(1.0 / n_steps, 1.0, n_steps, device=current.device)):
        waypoint = current + fraction * (target - current)
        action = th.zeros(robot.action_dim, dtype=th.float32)
        action[robot.base_action_idx] = 0.0
        action[robot.trunk_action_idx] = waypoint[robot.trunk_control_idx]
        for arm in robot.arm_names:
            action[robot.arm_action_idx[arm]] = waypoint[robot.arm_control_idx[arm]]
            gripper_target = waypoint if control_grippers else current
            action[robot.gripper_action_idx[arm]] = _gripper_command(robot, arm, gripper_target)
        for _ in range(max_steps_per_waypoint):
            step(action)
            if world_guard is not None:
                world_guard()
            if detect_robot_collision_in_sim(robot):
                from omnigibson.utils.constants import GROUND_CATEGORIES
                from omnigibson.utils.usd_utils import RigidContactAPI

                arm_links = [
                    link for arm in robot.arm_names
                    for link in (*robot.arm_links[arm], *robot.gripper_links[arm], *robot.finger_links[arm])
                ]
                obstacles = [
                    obj for obj in robot.scene.objects if obj is not robot and obj.category not in GROUND_CATEGORIES
                ]
                contacts = RigidContactAPI.get_contact_pairs(robot.scene.idx, arm_links, obstacles, current_only=False)
                if contacts:
                    raise ArmContactError(f"Arm contact at joint waypoint {index + 1}/{n_steps}: {sorted(contacts)}")
                raise RuntimeError("Robot collision detected while stowing or extending the arms")
            errors = th.abs(robot.get_joint_positions()[indices] - waypoint[indices])
            settled = index < n_steps - 1 or (
                float(th.max(th.abs(robot.get_joint_velocities()[moving_indices]))) <= joint_velocity_tolerance
                and float(robot.get_linear_velocity().norm()) <= linear_velocity_tolerance
                and float(robot.get_angular_velocity().norm()) <= angular_velocity_tolerance
            )
            if float(errors.max()) <= joint_tolerance and settled:
                break
        else:
            joint = list(robot.joints)[int(indices[errors.argmax()])]
            detail = f"joint waypoint {index + 1}/{n_steps}, largest error {joint}={float(errors.max()):.5f}"
            if index < n_steps - 1:
                raise JointWaypointTimeout(f"Timed out tracking {detail} (tolerance {joint_tolerance})")
            raise RuntimeError(f"R1Pro did not reach and settle at the final {detail}")
