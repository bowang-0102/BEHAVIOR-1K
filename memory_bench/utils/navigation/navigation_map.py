from collections import deque

import cv2
import numpy as np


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


def build_occupancy_map(scene, robot, floor):
    """Plan for the stowed robot's height-aware footprint in the current scene."""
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
                if high[2] > floor_height + 0.005:
                    obstacles.append([low, high])
    obstacles = np.asarray(obstacles).reshape(-1, 2, 3)
    grid = np.full_like(floor_map, 255)
    position = robot.get_position_orientation()[0].detach().cpu().numpy()
    footprints = []
    for link in robot.links.values():
        for mesh in link.collision_meshes.values():
            low, high = (value.detach().cpu().numpy() for value in mesh.aabb)
            low_z = max(floor_height + 0.005, low[2])
            occupancy = floor_map.copy()
            overlapping = (obstacles[:, 1, 2] > low_z) & (obstacles[:, 0, 2] < high[2])
            for obstacle_low, obstacle_high in obstacles[overlapping]:
                rasterize_mesh_bounds(
                    occupancy, obstacle_low, obstacle_high, traversability.map_resolution,
                    traversability.map_size, low_z, high[2],
                )
            part_grid, footprint = erode_footprint(
                occupancy, low[:2] - position[:2], high[:2] - position[:2], traversability.map_resolution,
            )
            grid = np.minimum(grid, part_grid)
            footprints.append(footprint)
    return grid, footprints


def rasterize_mesh_bounds(grid, low_xyz, high_xyz, map_resolution, map_size, low_z, high_z):
    """Block one collision mesh only when its height overlaps the base component."""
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
    start_r, start_c = int(cell[0]), int(cell[1])
    if not (0 <= start_r < rows and 0 <= start_c < cols):
        return None
    if grid[start_r, start_c] != 0:
        return (start_r, start_c)

    max_dist_sq = max(0, max_radius_cells) ** 2
    visited = {(start_r, start_c)}
    queue = deque([(start_r, start_c)])
    candidates = []

    while queue:
        r, c = queue.popleft()
        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)):
            nr, nc = r + dr, c + dc
            if not (0 <= nr < rows and 0 <= nc < cols) or (nr, nc) in visited:
                continue
            dist_sq = (nr - start_r) ** 2 + (nc - start_c) ** 2
            if dist_sq > max_dist_sq:
                continue
            if walkable_grid is not None and walkable_grid[nr, nc] == 0:
                continue
            visited.add((nr, nc))
            if grid[nr, nc] != 0:
                candidates.append((dist_sq, abs(nr - start_r) + abs(nc - start_c), nr, nc))
            else:
                queue.append((nr, nc))
    return min(candidates)[2:] if candidates else None
