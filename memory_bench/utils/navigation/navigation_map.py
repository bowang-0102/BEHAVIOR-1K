import math
from collections import deque

import cv2
import numpy as np

_NEIGHBORS_8 = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))
_FLOOR_CLEARANCE_M = 0.005
_DEFAULT_CLEARANCE_MARGIN_M = 0.015
_DEFAULT_CENTERING_CLEARANCE_M = 0.15
_DEFAULT_CENTERING_ITERATIONS = 6


def erode_footprint(grid, low_xy, high_xy, resolution):
    """Reserve an asymmetric world-aligned footprint around each robot base cell."""
    low = np.floor(np.asarray(low_xy)[::-1] / resolution).astype(int)
    high = np.ceil(np.asarray(high_xy)[::-1] / resolution).astype(int)
    kernel_low = np.minimum(low, 0)
    shape = np.maximum(high, 0) - kernel_low + 1

    kernel = np.zeros(tuple(shape), dtype=np.uint8)
    start, end = low - kernel_low, high - kernel_low + 1
    kernel[start[0]:end[0], start[1]:end[1]] = 1

    anchor = (-int(kernel_low[1]), -int(kernel_low[0]))
    eroded = cv2.erode(
        np.asarray(grid, dtype=np.uint8),
        kernel,
        anchor=anchor,
        borderType=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    return eroded, {"kernel_rows_columns": shape.tolist(), "anchor_column_row": list(anchor)}


def erode_disk_footprint(grid, radius, resolution):
    """Reserve a rotation-invariant circular footprint around each robot base cell."""
    radius = max(0.0, float(radius))
    radius_cells = int(math.ceil(radius / resolution))
    if radius_cells == 0:
        return np.asarray(grid, dtype=np.uint8).copy(), {"radius_m": radius, "kernel_rows_columns": [1, 1]}

    ys, xs = np.ogrid[-radius_cells:radius_cells + 1, -radius_cells:radius_cells + 1]
    kernel = ((xs * resolution) ** 2 + (ys * resolution) ** 2 <= (radius + 1e-9) ** 2).astype(np.uint8)
    eroded = cv2.erode(
        np.asarray(grid, dtype=np.uint8),
        kernel,
        borderType=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    return eroded, {"radius_m": radius, "kernel_rows_columns": list(kernel.shape)}


def _robot_height_layers(robot, base_xy, floor_height):
    """Extract non-dominated (low_z, high_z, circumradius) layers from robot collision meshes."""
    raw_layers = []
    min_z = floor_height + _FLOOR_CLEARANCE_M

    for link in robot.links.values():
        for mesh in link.collision_meshes.values():
            if hasattr(mesh, "points_in_world_frame"):
                points = mesh.points_in_world_frame.detach().cpu().numpy()
                low_z = max(min_z, float(points[:, 2].min()))
                high_z = float(points[:, 2].max())
                radius = float(np.linalg.norm(points[:, :2] - base_xy, axis=1).max())
            else:
                low, high = (value.detach().cpu().numpy() for value in mesh.aabb)
                low_z = max(min_z, float(low[2]))
                high_z = float(high[2])
                low_xy, high_xy = low[:2] - base_xy, high[:2] - base_xy
                corners = np.asarray(
                    [
                        [low_xy[0], low_xy[1]],
                        [low_xy[0], high_xy[1]],
                        [high_xy[0], low_xy[1]],
                        [high_xy[0], high_xy[1]],
                    ]
                )
                radius = float(np.linalg.norm(corners, axis=1).max())

            if high_z > low_z:
                raw_layers.append((low_z, high_z, radius))

    # Keep only layers not vertically and radially enclosed by a wider/taller layer.
    raw_layers.sort(key=lambda layer: (layer[2], layer[1] - layer[0]), reverse=True)
    kept_layers = []
    for low_z, high_z, radius in raw_layers:
        enclosed = any(
            kept_low <= low_z + 1e-6 and kept_high >= high_z - 1e-6 and kept_radius >= radius - 1e-6
            for kept_low, kept_high, kept_radius in kept_layers
        )
        if not enclosed:
            kept_layers.append((low_z, high_z, radius))
    return kept_layers


def build_occupancy_map(scene, robot, floor, *, clearance_margin=_DEFAULT_CLEARANCE_MARGIN_M):
    """Build a rotation-invariant, height-aware occupancy map for the stowed robot."""
    from omnigibson.utils.constants import GROUND_CATEGORIES

    traversability = scene.trav_map
    if traversability.trav_map_with_objects:
        raise ValueError("Use trav_map_with_objects=False before applying current-scene occupancy")

    floor_map = traversability.floor_map[floor].cpu().numpy()
    floor_height = float(traversability.floor_heights[floor])

    obstacles = []
    for obj in scene.objects:
        if obj is robot or obj.category in GROUND_CATEGORIES or obj.category == "ceilings":
            continue
        for link in obj.links.values():
            for mesh in link.collision_meshes.values():
                low, high = (value.detach().cpu().numpy() for value in mesh.aabb)
                if high[2] > floor_height + _FLOOR_CLEARANCE_M:
                    obstacles.append([low, high])
    obstacles = np.asarray(obstacles).reshape(-1, 2, 3)

    position = robot.get_position_orientation()[0].detach().cpu().numpy()
    layers = _robot_height_layers(robot, position[:2], floor_height)

    grid = np.full_like(floor_map, 255)
    for low_z, high_z, radius in layers:
        occupancy = floor_map.copy()
        overlapping = (obstacles[:, 1, 2] > low_z) & (obstacles[:, 0, 2] < high_z)
        for obstacle_low, obstacle_high in obstacles[overlapping]:
            rasterize_mesh_bounds(
                occupancy,
                obstacle_low,
                obstacle_high,
                traversability.map_resolution,
                traversability.map_size,
                low_z,
                high_z,
            )
        part_grid, _ = erode_disk_footprint(
            occupancy,
            radius + clearance_margin,
            traversability.map_resolution,
        )
        grid = np.minimum(grid, part_grid)

    max_radius = max((radius for _, _, radius in layers), default=0.0) + clearance_margin
    return grid, {"max_radius_m": round(max_radius, 4), "layers": len(layers)}


def rasterize_mesh_bounds(grid, low_xyz, high_xyz, map_resolution, map_size, low_z, high_z):
    """Block one collision mesh only when its height overlaps the robot layer."""
    if high_xyz[2] <= low_z or low_xyz[2] >= high_z:
        return
    low = (np.asarray(low_xyz[:2])[::-1] / map_resolution + map_size / 2.0).astype(int)
    high = (np.asarray(high_xyz[:2])[::-1] / map_resolution + map_size / 2.0).astype(int)
    low = np.maximum(low, 0)
    high = np.minimum(high, np.asarray(grid.shape) - 1)
    if np.all(low <= high):
        grid[low[0]:high[0] + 1, low[1]:high[1] + 1] = 0


def find_nearest_free_cell(grid, cell, max_radius_cells, walkable_grid=None):
    """Find the nearest free cell within max_radius_cells without crossing unwalkable walls."""
    rows, cols = grid.shape
    start_row, start_col = int(cell[0]), int(cell[1])
    if not (0 <= start_row < rows and 0 <= start_col < cols):
        return None
    if grid[start_row, start_col] != 0:
        return (start_row, start_col)

    max_dist_sq = max(0, max_radius_cells) ** 2
    visited = {(start_row, start_col)}
    queue = deque([(start_row, start_col)])
    candidates = []

    while queue:
        row, col = queue.popleft()
        for delta_row, delta_col in _NEIGHBORS_8:
            next_row, next_col = row + delta_row, col + delta_col
            if not (0 <= next_row < rows and 0 <= next_col < cols) or (next_row, next_col) in visited:
                continue
            dist_sq = (next_row - start_row) ** 2 + (next_col - start_col) ** 2
            if dist_sq > max_dist_sq:
                continue
            if walkable_grid is not None and walkable_grid[next_row, next_col] == 0:
                continue

            visited.add((next_row, next_col))
            if grid[next_row, next_col] != 0:
                manhattan = abs(next_row - start_row) + abs(next_col - start_col)
                candidates.append((dist_sq, manhattan, next_row, next_col))
            else:
                queue.append((next_row, next_col))

    return min(candidates)[2:] if candidates else None


def find_straight_escape_cell(grid, cell, direction_xy, max_radius_cells, walkable_grid=None):
    """Walk straight along world direction_xy (col=x, row=y) until leaving the blocked zone."""
    rows, cols = grid.shape
    start_row, start_col = int(cell[0]), int(cell[1])
    if not (0 <= start_row < rows and 0 <= start_col < cols):
        return None
    if grid[start_row, start_col] != 0:
        return (start_row, start_col)

    dx, dy = float(direction_xy[0]), float(direction_xy[1])
    norm = math.hypot(dx, dy)
    if norm <= 1e-8 or max_radius_cells <= 0:
        return None
    dx, dy = dx / norm, dy / norm

    steps = max(1, int(max_radius_cells) * 2)
    last_cell = (start_row, start_col)

    for step in range(1, steps + 1):
        distance = step * 0.5
        if distance > max_radius_cells + 1e-9:
            break
        row = int(round(start_row + dy * distance))
        col = int(round(start_col + dx * distance))
        if (row, col) == last_cell:
            continue
        if not (0 <= row < rows and 0 <= col < cols):
            return None

        if walkable_grid is not None:
            if walkable_grid[row, col] == 0:
                return None
            last_row, last_col = last_cell
            if row != last_row and col != last_col:
                if walkable_grid[last_row, col] == 0 or walkable_grid[row, last_col] == 0:
                    return None

        if grid[row, col] != 0:
            return (row, col)
        last_cell = (row, col)

    return None


def _cell_segment_clear(grid, start_cell, end_cell):
    row0, col0 = start_cell
    row1, col1 = end_cell
    steps = max(1, max(abs(row1 - row0), abs(col1 - col0)) * 2)
    rows = np.rint(np.linspace(row0, row1, steps + 1)).astype(int)
    cols = np.rint(np.linspace(col0, col1, steps + 1)).astype(int)
    if not np.all(grid[rows, cols]):
        return False
    return bool(np.all(grid[rows[:-1], cols[1:]]) and np.all(grid[rows[1:], cols[:-1]]))


def center_path_cells(
    path_cells,
    grid,
    resolution,
    *,
    target_clearance=_DEFAULT_CENTERING_CLEARANCE_M,
    iterations=_DEFAULT_CENTERING_ITERATIONS,
):
    """Nudge interior A* cells away from obstacle edges toward corridor and doorway centerlines."""
    cells = np.asarray(path_cells, dtype=int).copy()
    dist_map = cv2.distanceTransform(np.asarray(grid, dtype=np.uint8), cv2.DIST_L2, 5) * float(resolution)
    if len(cells) <= 2:
        return cells, dist_map

    rows, cols = grid.shape
    for _ in range(iterations):
        moved = False
        for index in range(1, len(cells) - 1):
            row, col = int(cells[index, 0]), int(cells[index, 1])
            best_clearance = float(dist_map[row, col])
            if best_clearance >= target_clearance:
                continue

            best_cell = (row, col)
            prev_cell = (int(cells[index - 1, 0]), int(cells[index - 1, 1]))
            next_cell = (int(cells[index + 1, 0]), int(cells[index + 1, 1]))

            for delta_row, delta_col in _NEIGHBORS_8:
                next_row, next_col = row + delta_row, col + delta_col
                if not (0 <= next_row < rows and 0 <= next_col < cols) or grid[next_row, next_col] == 0:
                    continue
                candidate_clearance = float(dist_map[next_row, next_col])
                if candidate_clearance <= best_clearance + 1e-4:
                    continue
                candidate = (next_row, next_col)
                if _cell_segment_clear(grid, prev_cell, candidate) and _cell_segment_clear(grid, candidate, next_cell):
                    best_clearance = candidate_clearance
                    best_cell = candidate

            if best_cell != (row, col):
                cells[index, 0], cells[index, 1] = best_cell
                moved = True

        if not moved:
            break

    return cells, dist_map
