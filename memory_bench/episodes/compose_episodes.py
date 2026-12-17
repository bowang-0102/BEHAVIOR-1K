import argparse
import json
import os
import sys
import traceback
from copy import deepcopy

import h5py

from memory_bench.session import Session
from memory_bench.utils.episode.recipe import (
    load_instance_recipe,
    load_recipe_segments,
    recipe_segment,
    require_composed_files,
)
from memory_bench.utils.recording.reader import FrameReader, compatible_interfaces
from memory_bench.utils.recording.segments import check_frame, load_segment_boundary, require_write_scope
from memory_bench.utils.scene.instances import load_instance_scene
from memory_bench.utils.scene.state import (
    get_state_tolerances,
    merge_scene_assets,
    read_json,
    remap_robot_name,
    require_objects_match,
    require_robot_match,
    scene_objects,
    write_json,
    write_json_atomic,
)

COPY_BLOCK_FRAMES = 512


def _recorded_rows(group, field, start, end):
    """Read a bounded block at a time, yielding rows in source frame order."""
    dataset = group[field]
    for first in range(start, end, COPY_BLOCK_FRAMES):
        stop = min(first + COPY_BLOCK_FRAMES, end)
        try:
            rows = dataset[first:stop]
        except OSError:
            # A damaged later chunk must not fail an earlier, readable frame.
            rows = ()
        yield from rows
        # Scalar reads also preserve the original error at the first missing row.
        for frame in range(first + len(rows), stop):
            yield dataset[frame]


def compose_trajectory(session, scene, assembled, protected, episode_id, instance, *, initial_robot_name=None):
    """Decode raw tasks and bridges into one checked cumulative-world episode."""
    robot_name = initial_robot_name if initial_robot_name is not None else scene["robot"]["name"]
    interface = assembled[0]["interface"]
    tolerance = get_state_tolerances()

    episode_dir = session.paths.episodes_dir
    episode_dir.mkdir(parents=True, exist_ok=True)
    episode_path = episode_dir / f"{episode_id}.hdf5"
    scene_path = episode_dir / f"{episode_id}_scene.json"
    query_path = episode_dir / f"{episode_id}_query_start.json"
    for path in (episode_path, scene_path, query_path):
        if path.exists():
            raise FileExistsError(f"Refusing to overwrite {path}")

    # Carry one cumulative world across segments, preserving objects they do not write.
    segments = []
    query_snapshot = None
    query_frame = None
    total = sum(item["source"]["frames"][1] - item["source"]["frames"][0] for item in assembled)

    # Publish the episode only after all raw sources and handoffs pass validation.
    temporary = episode_path.with_suffix(".hdf5.tmp")
    with h5py.File(temporary, "w") as stream:
        data = stream.create_group("data")
        first_source = assembled[0]["source"]
        with h5py.File(session.paths.resolve(first_source["hdf5"]), "r") as source_file:
            config = json.loads(source_file["data"].attrs["config"])
        config["robots"][0]["name"] = robot_name
        data.attrs["config"] = json.dumps(config)
        data.attrs["format"] = "memory_bench.state_json.v1"
        data.attrs["n_episodes"] = 1
        data.attrs["n_steps"] = total

        group = data.create_group("demo_0")
        group.attrs["num_samples"] = total
        group.attrs["transitions"] = "{}"

        # N actions have N pre-action states and one final post-action state.
        states = group.create_dataset("state_json", (total + 1,), dtype=h5py.string_dtype())
        actions = group.create_dataset("action", (total, interface["action_dim"]), dtype="float32", compression="lzf")
        instructions = group.create_dataset("instruction", (total,), dtype=h5py.string_dtype())
        outcomes = {
            field: group.create_dataset(field, (total,), dtype=dtype)
            for field, dtype in (("reward", "float32"), ("terminated", "bool"), ("truncated", "bool"))
        }

        cursor = 0
        for segment_index, item in enumerate(assembled):
            source = item["source"]
            terminal = None
            if "states" in item:
                terminal = session.paths.resolve(item["states"]["directory"]) / item["states"]["exit"]
            source_path = session.paths.resolve(source["hdf5"])
            reader = FrameReader(source_path, source["demo"], terminal=terminal)
            start, end = source["frames"]
            affected = set(item["objects"]["write"])
            is_bridge = item["task"]["role"] == "bridge_task"
            boundary_objects = set(item["objects"]["used"]) | {robot_name}
            before = cursor
            task_bindings = {
                key: robot_name if key.startswith("agent.n.") else name
                for key, name in instance["bindings"].get(item["identity"]["id"], {}).items()
            }

            try:
                if not compatible_interfaces(item["interface"], reader.metadata["interface"]):
                    raise ValueError(f"Raw source interface differs from recipe: {item['identity']['id']}")
                if is_bridge:
                    stored = reader.stream["data"].attrs.get("memory_bench_bridge")
                    validated_writes = set(json.loads(stored)["objects"]["write"]) if stored is not None else set()
                    if affected != validated_writes:
                        raise ValueError(f"Bridge write list differs from its validated recording: {item['identity']['id']}")
                    boundary_objects.update(validated_writes)

                # Collected K/Q and external recordings must match their provenance and retain their action end.
                key = item["identity"]["id"]
                if key in [*session.key_ids, session.query_id, *session.external_ids]:
                    source_data = reader.stream["data"]
                    if not source_data.attrs.get("collection_complete", False):
                        raise ValueError(f"Incomplete collected source: {key}")
                    prov = item.get("source_provenance")
                    exp_session = prov["session_id"] if prov else session.session_id
                    exp_instance = prov["instance_id"] if prov else instance["instance_id"]
                    exp_variant = prov["variant_id"] if prov else instance["variant_id"]
                    exp_run = prov["run_id"] if prov else source_path.parent.name
                    exp_segment = prov["segment_id"] if prov else key
                    for name, expected in (
                        ("session_id", exp_session), ("instance_id", exp_instance),
                        ("variant_id", exp_variant), ("run_id", exp_run),
                    ):
                        if source_data.attrs[name] != expected:
                            raise ValueError(f"Collected source {name} differs from its demo: {key}")
                    if source_data.attrs["segment_id"] != exp_segment:
                        raise ValueError(f"Collected source segment_id differs from its demo: {key}")
                    if not 0 <= start < end == len(reader.group["action"]):
                        raise ValueError(f"Collected source must retain its original action end: {key}")
                    if key == session.query_id and start != 0:
                        raise ValueError("Query must use its entire local action range")

                # Normalize robot names before checking recorded boundaries and the inherited world.
                native_robot = item["interface"]["robot_name"]
                native_entry = reader.snapshot(start)
                entry = remap_robot_name(native_entry, native_robot, robot_name)
                # A saved entry JSON describes frame zero. A trimmed segment starts at its raw snapshot.
                expected_entry = entry
                if "states" in item:
                    if start <= 0:
                        expected_entry = load_segment_boundary(session, item, "entry", robot_name)
                    require_objects_match(entry, expected_entry, boundary_objects, tolerance, "Raw entry")

                if segment_index == 0:
                    if initial_robot_name is not None:
                        scene = merge_scene_assets(scene, expected_entry, (robot_name,))
                        scene["robot"] = deepcopy(expected_entry["robot"])
                    data.attrs["scene_file"] = json.dumps(scene)
                    current = deepcopy(scene["state"])
                    current_objects = scene_objects(current)
                    target_objects = set(scene["objects_info"]["init_info"])
                    previous_exit = scene

                # Bridges must preserve the entire nonrobot world at entry.
                read_objects = (
                    set(current_objects) - {robot_name}
                    if is_bridge else item["objects"]["read"]
                )
                require_objects_match(current, entry, read_objects, tolerance, f"{item['identity']['id']} preconditions")
                require_robot_match(previous_exit, entry, robot_name, tolerance, f"{item['identity']['id']} handoff")

                # Only interior frames share both the entry baseline and the same comparison tolerances.
                object_checks = {}
                recorded = {field: _recorded_rows(reader.group, field, start, end) for field in ("action", *outcomes)}
                for frame in range(start, end + 1):
                    if frame == start and frame < reader.metadata["frames"]:
                        native_state = native_entry["state"]
                    else:
                        native_state = reader.state(frame)
                    interior = start < frame < end
                    changed = check_frame(
                        item, native_state, native_entry, protected, is_intermediate=interior,
                        object_checks=object_checks if interior else None,
                    )
                    new_writes = changed - affected
                    if frame == start or new_writes:
                        require_write_scope(item, new_writes, target_objects, include_declared=frame == start)
                        affected.update(new_writes)
                    if frame == end and "states" in item:
                        expected = load_segment_boundary(session, item, "exit", robot_name)
                        incoming = remap_robot_name(native_state, native_robot, robot_name)
                        require_objects_match(incoming, expected, boundary_objects, tolerance, "Raw exit")

                    # Apply validated writes and robot motion while keeping all other inherited states.
                    native_objects = scene_objects(native_state)
                    for name in affected | {robot_name}:
                        source_name = native_robot if name == robot_name else name
                        current_objects[name] = native_objects[source_name]
                    if frame == end:
                        continue

                    # Capture the cumulative world immediately before the Query's first action.
                    if item["task"]["role"] == "query_task" and frame == start:
                        query_snapshot = deepcopy(scene)
                        query_snapshot["state"] = deepcopy(current)
                        query_snapshot["robot"] = deepcopy(entry["robot"])
                        query_snapshot["metadata"]["task"]["inst_to_name"] = deepcopy(task_bindings)
                        query_snapshot["metadata"]["task"].pop("robot_poses", None)
                        query_snapshot["metadata"]["task"]["activity_name"] = item["task"]["activity"]
                        query_frame = cursor

                    states[cursor] = json.dumps(current, separators=(",", ":"))
                    actions[cursor] = next(recorded["action"])
                    instructions[cursor] = item["task"]["instruction"]
                    for field, dataset in outcomes.items():
                        dataset[cursor] = next(recorded[field])
                    cursor += 1

                previous_exit = remap_robot_name(reader.snapshot(end), native_robot, robot_name)
            finally:
                reader.close()

            segment = recipe_segment(item)
            segment["objects"]["write"] = sorted(affected)
            segment["frames"] = [before, cursor]
            segments.append(segment)

        states[total] = json.dumps(current, separators=(",", ":"))

    write_json(scene_path, scene)
    if query_snapshot is not None:
        write_json(query_path, query_snapshot)
    temporary.replace(episode_path)

    return {
        "segments": segments,
        "output": {
            "hdf5": str(episode_path.relative_to(session.paths.output_root)),
            "replay_scene": str(scene_path.relative_to(session.paths.output_root)),
            "query_start": str(query_path.relative_to(session.paths.output_root)) if query_snapshot is not None else None,
            "query_start_frame": query_frame,
            "fps": interface["fps"],
            "total_frames": total,
        },
    }


def compose_episode(session, recipe):
    """Consumes a complete recipe; it never creates bridges or intermediate recordings."""
    # Restore the prepared instance and verify the recipe's identity.
    episode_id = recipe["episode_id"]
    tro_path = session.paths.resolve(recipe["instance"])
    instance, scene = load_instance_scene(session, tro_path)
    if (
        recipe["session_id"] != session.session_id
        or recipe["instance_id"] != instance["instance_id"]
        or episode_id != f"episode_{instance['instance_id'] - 1:08d}"
    ):
        raise ValueError("Recipe identity differs from its instance")

    # Keep each intervention tied to the source frozen before collection.
    segments = load_recipe_segments(session, recipe)
    for key, source in instance["intervents"].items():
        actual = segments[key]["source"]
        if any(actual[name] != source[name] for name in ("hdf5", "demo")):
            raise ValueError(f"I source differs from the instance's fixed allocation: {key}")

    # Composition restores the collected robot when it opens the first segment.
    assembled = list(segments.values())
    robot = segments[session.key_ids[0]]["interface"]["robot_name"]

    assets = read_json(session.paths.session_dir / "assets.json")
    result = compose_trajectory(
        session, scene, assembled, set(assets["protected"]), episode_id, instance, initial_robot_name=robot,
    )

    output = session.paths.recipes_dir / f"{episode_id}.json"
    write_json_atomic(output, {
        **{key: recipe[key] for key in ("session_id", "episode_id", "instance_id", "instance")},
        **result,
    })
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--instance-id", type=int, help="Override composition.instance_id")
    selection.add_argument("--instance-range", metavar="FIRST-LAST", help="Select inclusive instance IDs")
    args = parser.parse_args()

    session = Session.load(args.config)
    os.environ["OMNIGIBSON_DATA_PATH"] = str(session.paths.omnigibson_data_root)
    count = session.instance_count
    if args.instance_range is None:
        selected = args.instance_id if args.instance_id is not None else session.composition["instance_id"]
        for instance_id in range(1, count + 1):
            if selected is None or instance_id == selected:
                path = session.paths.recipes_dir / f"episode_{instance_id - 1:08d}.json"
                print(compose_episode(session, read_json(path)))
        return

    try:
        first, last = map(int, args.instance_range.split("-"))
    except ValueError:
        parser.error("--instance-range expects FIRST-LAST, for example 1-50")
    if not 1 <= first <= last <= count:
        parser.error(f"--instance-range must be within 1-{count} in ascending order")

    for instance_id in range(first, last + 1):
        print(f"[START] instance {instance_id}", flush=True)
        recipe = load_instance_recipe(session, instance_id)
        if recipe is not None:
            if "output" in recipe:
                require_composed_files(session, recipe)
            else:
                print(compose_episode(session, recipe), flush=True)
        print(f"[END] instance {instance_id}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Kit fast shutdown can exit before Python displays the unhandled exception.
        traceback.print_exc()
        sys.stderr.flush()
        # Kit fast shutdown must preserve a failing CLI exit status.
        og = sys.modules.get("omnigibson")
        if og is not None and og.app is not None:
            og.app._app.post_quit(1)
        raise
    finally:
        og = sys.modules.get("omnigibson")
        if og is not None and og.app is not None:
            og.shutdown()
