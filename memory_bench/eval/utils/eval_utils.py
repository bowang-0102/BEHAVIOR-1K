import os
import random
import sys
from typing import Any

import numpy as np

ACTION_DIM = 23
PROPRIOCEPTION_DIM = 61
EXPECTED_FPS = 30

CAMERA_IMAGE_SIZES = {
    "zed_link_camera_0": 720,
    "left_realsense_link_camera_0": 480,
    "right_realsense_link_camera_0": 480,
}

VIDEO_CAMERA_ROLES = {
    "head": "zed_link_camera_0",
    "left_wrist": "left_realsense_link_camera_0",
    "right_wrist": "right_realsense_link_camera_0",
}

HUMAN_STATS_KEYS = (
    "length",
    "distance_traveled",
    "left_eef_displacement",
    "right_eef_displacement",
)


def seed_process(seed: int) -> int:
    """Seed lightweight RNGs used on policy hosts without requiring OmniGibson or PyTorch."""
    seed = int(seed)
    os.environ["PYTHONHASHSEED"] = str(seed)
    random.seed(seed)
    np.random.seed(seed)

    # A NumPy-only policy host does not require PyTorch.
    if "torch" in sys.modules:
        th = sys.modules["torch"]
        th.manual_seed(seed)
        if th.cuda.is_available():
            th.cuda.manual_seed(seed)
            th.cuda.manual_seed_all(seed)
        if hasattr(th.backends, "cudnn"):
            th.backends.cudnn.benchmark = False
            th.backends.cudnn.deterministic = True

    return seed


def as_action(
    value: Any,
    *,
    batch_size: int | None = None,
    chunk_size: int | None = None,
) -> np.ndarray:
    """Validate one R1Pro action, batch, or action chunk and convert to float32."""
    action = np.asarray(value)
    dims: list[int] = []
    if batch_size is not None:
        dims.append(batch_size)
    if chunk_size is not None:
        dims.append(chunk_size)
    dims.append(ACTION_DIM)
    expected_shape = tuple(dims)

    if action.shape != expected_shape or action.dtype.kind not in "fiu":
        raise ValueError(f"Expected numeric action data with shape {expected_shape}, got {action.shape}")

    action = action.astype(np.float32, copy=False)
    if not np.isfinite(action).all():
        raise ValueError("Non-finite action")
    return action


def format_policy_observation(raw_obs: dict[str, Any]) -> dict[str, np.ndarray]:
    """Convert flattened simulator tensors to the published Memory Bench state and RGB layout."""
    obs: dict[str, np.ndarray] = {}
    for key, tensor in raw_obs.items():
        if key.endswith("::proprio"):
            state = tensor.detach().cpu().numpy() if hasattr(tensor, "detach") else np.asarray(tensor)
            if state.shape != (PROPRIOCEPTION_DIM,) or not np.isfinite(state).all():
                raise ValueError(f"Unexpected online proprioception shape={state.shape}")
            obs["observation.state"] = state.astype(np.float32)
        elif key.endswith("::rgb"):
            # Strip the robot prefix from the simulator sensor name to match the history keys.
            sensor_name = key.split("::")[-2]
            camera_name = "_".join(sensor_name.split(":")[-3:]).lower()
            image_size = CAMERA_IMAGE_SIZES[camera_name]
            rgb_src = tensor[..., :3].detach().cpu().numpy() if hasattr(tensor, "detach") else np.asarray(tensor)[..., :3]
            rgb = rgb_src.copy()
            if rgb.shape != (image_size, image_size, 3) or rgb.dtype != np.uint8:
                raise ValueError(f"Unexpected online RGB stream {camera_name}: shape={rgb.shape}, dtype={rgb.dtype}")
            obs[f"observation.rgb.{camera_name}"] = rgb

    if len(obs) != len(CAMERA_IMAGE_SIZES) + 1:
        raise ValueError(f"Incomplete online observations: {sorted(obs)}")
    return obs


__all__ = [
    "ACTION_DIM",
    "CAMERA_IMAGE_SIZES",
    "EXPECTED_FPS",
    "HUMAN_STATS_KEYS",
    "PROPRIOCEPTION_DIM",
    "VIDEO_CAMERA_ROLES",
    "as_action",
    "format_policy_observation",
    "seed_process",
]
