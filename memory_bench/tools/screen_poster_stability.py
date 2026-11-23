"""Screen task-34 recordings for poster pose drift during the first three recorded seconds."""

import argparse
import json
import math
from pathlib import Path

import h5py
import numpy as np

from memory_bench.tools.screen_shoe_navigation import recorded_root
from memory_bench.utils.recording.reader import read_recording_metadata
from memory_bench.utils.scene.state import get_state_tolerances, scene_objects, state_matches, write_json_atomic


def screen_recording(path):
    with h5py.File(path, "r") as stream:
        data = stream["data"]
        # scan_sources assigns the last demo containing actions in each file.
        demos = [
            int(name.removeprefix("demo_")) for name, group in data.items()
            if name.startswith("demo_") and "action" in group and len(group["action"])
        ]
        if not demos:
            raise ValueError("No demo contains actions")
        demo = max(demos)
        group = data[f"demo_{demo}"]
        metadata = read_recording_metadata(path, demo)
        if metadata["activity"] != "hanging_pictures":
            raise ValueError(f"Unexpected activity {metadata['activity']}")
        scene = metadata["scene"]
        poster, = [
            name for role, name in scene["metadata"]["task"]["inst_to_name"].items() if role.startswith("poster.")
        ]
        fps = metadata["interface"]["fps"]
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError(f"Invalid frame rate {fps}")
        last_frame = math.ceil(3 * fps)
        if metadata["states"] <= last_frame:
            raise ValueError("Recording does not cover the first three seconds")

        initial = None
        tolerances = get_state_tolerances()
        for frame in range(last_frame + 1):
            if "state_json" in group:
                pose = scene_objects(json.loads(group["state_json"][frame]))[poster]["root_link"]
            else:
                row = group["state"][frame, :int(group["state_size"][frame])]
                root = recorded_root(row, poster, allow_missing=True)
                if root is None:
                    if frame:
                        continue  # The previous pose was already checked.
                    pose = scene_objects(scene)[poster]["root_link"]
                else:
                    position, rotation, _ = root
                    pose = {"pos": position, "ori": rotation.as_quat()}

            if frame == 0:
                initial = {key: np.asarray(pose[key]) for key in ("pos", "ori")}
            for key, reference in initial.items():
                if not state_matches(pose[key], reference, tolerances, key):
                    raise ValueError(f"demo_{demo} frame {frame} ({frame / fps:.2f}s): {poster} {key} drift")
    return demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recordings", type=Path, help="Directory containing task-0034 episode HDF5 files")
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("task34_stable_poster_sources.json"))
    args = parser.parse_args()
    paths = sorted(args.recordings.glob("episode_*.hdf5"))
    if not paths:
        parser.error(f"No episode recordings found in {args.recordings}")
    accepted = {}
    for path in paths:
        try:
            accepted[path.name] = screen_recording(path)
        except (KeyError, ValueError, OSError) as error:
            print(f"Rejected {path.name}: {error}", flush=True)
    if not accepted:
        parser.error("No recordings passed screening")
    write_json_atomic(args.output, accepted)
    print(f"Accepted {len(accepted)}/{len(paths)} recordings: {args.output}")


if __name__ == "__main__":
    main()
