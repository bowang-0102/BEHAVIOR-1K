from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pyarrow.parquet as pq

from memory_bench.eval.utils.eval_utils import CAMERA_IMAGE_SIZES, EXPECTED_FPS


class TaskHistory:
    """Read synchronized state and RGB observations from one episode on the policy host."""

    def __init__(self, root: str | Path, entry: dict) -> None:
        self.root = Path(root).resolve()
        self.entry = entry
        if (
            self.entry["num_frames"] <= 0
            or self.entry["fps"] != EXPECTED_FPS
            or self.entry["videos"].keys() != CAMERA_IMAGE_SIZES.keys()
        ):
            raise ValueError(f"Unexpected R1Pro observation streams: {entry['observations']}")

        states = Path(self.entry["observations"])
        videos = {camera: Path(video["path"]) for camera, video in self.entry["videos"].items()}
        for relative_path in (states, *videos.values()):
            path = self.root / relative_path
            if relative_path.is_absolute() or not path.resolve().is_relative_to(self.root):
                raise ValueError(f"Expected a bundle-relative path: {relative_path}")
            if not path.is_file():
                raise FileNotFoundError(path)

        self.states = self.root / states
        self.videos = {camera: self.root / path for camera, path in videos.items()}
        self._state_table = None

    @property
    def num_frames(self) -> int:
        return int(self.entry["num_frames"])

    @property
    def fps(self) -> int:
        return int(self.entry["fps"])

    def read_frame(self, index: int, cameras: Sequence[str] | None = None) -> dict[str, np.ndarray]:
        """Read the robot state and selected camera images at the requested frame index."""
        if not 0 <= index < self.num_frames:
            raise IndexError(index)

        if self._state_table is None:
            self._state_table = pq.read_table(self.states, columns=["frame_index", "observation.state"])
        if self._state_table["frame_index"][index].as_py() != index:
            raise ValueError(f"Misaligned state at frame {index}")

        state = self._state_table["observation.state"][index].as_py()
        obs = {"observation.state": np.asarray(state, dtype=np.float32)}

        # A seek lands on a keyframe. Decode forward to the timestamp shared with the state row.
        timestamp = Fraction(index, self.fps)
        camera_names = self.videos if cameras is None else cameras
        for camera_name in camera_names:
            with av.open(str(self.videos[camera_name])) as container:
                stream = container.streams.video[0]
                container.seek(int(timestamp / stream.time_base), stream=stream)
                for frame in container.decode(stream):
                    if frame.pts * stream.time_base >= timestamp:
                        break
                else:
                    raise ValueError(f"Missing frame {index} in {camera_name}")
                if frame.pts * stream.time_base != timestamp:
                    raise ValueError(f"Misaligned video frame {index} in {camera_name}")
                obs[f"observation.rgb.{camera_name}"] = frame.to_ndarray(format="rgb24")

        return obs


__all__ = ["TaskHistory"]
