from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import numpy as np

from memory_bench.eval.utils.eval_utils import ACTION_DIM
from memory_bench.eval.utils.history_utils import TaskHistory
from memory_bench.eval.utils.network_utils import WebsocketPolicyClient


class EvaluationPolicy(Protocol):
    """Batched policy interface shared by the evaluator and the policy server."""

    def reset(self, seed: int = 0, num_envs: int = 1) -> None:
        """Clear episode memory and configure the batch size before ``prepare_history``."""
        ...

    def prepare_history(self, histories: Sequence[dict | None]) -> None:
        """Prepare per-environment state and camera streams from bundle-relative paths."""
        ...

    def act(self, obs: dict, instruction: str | None = None) -> np.ndarray:
        """Return ``(num_envs, 23)`` actions, or ``(num_envs, K, 23)`` when serving action chunks."""
        ...


class LocalPolicy:
    """Zero-action local policy for interface and smoke checks."""

    def __init__(self, history_root: str | Path) -> None:
        self.root = Path(history_root)
        self.num_envs = 1
        self.histories: list[TaskHistory | None] = []

    def reset(self, seed: int = 0, num_envs: int = 1) -> None:
        if num_envs < 1:
            raise ValueError(f"num_envs must be >= 1, got {num_envs}")
        self.num_envs = int(num_envs)
        self.histories = []

    def prepare_history(self, histories: Sequence[dict | None]) -> None:
        histories_list = list(histories)
        if len(histories_list) != self.num_envs:
            raise ValueError(f"Expected {self.num_envs} history entries, got {len(histories_list)}")
        self.histories = [TaskHistory(self.root, entry) if entry is not None else None for entry in histories_list]

    def act(self, obs: dict, instruction: str | None = None) -> np.ndarray:
        return np.zeros((self.num_envs, ACTION_DIM), dtype=np.float32)


class WebsocketPolicy:
    """High-level wrapper around :class:`WebsocketPolicyClient`."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8000, action_chunk_size: int = 1) -> None:
        self.host = host
        self.port = port
        self.action_chunk_size = int(action_chunk_size)
        self.client = WebsocketPolicyClient(host=host, port=port, action_chunk_size=self.action_chunk_size)

    def reset(self, seed: int = 0, num_envs: int = 1) -> None:
        self.client.reset(seed=seed, num_envs=num_envs)

    def prepare_history(self, histories: Sequence[dict | None]) -> None:
        self.client.prepare_history(histories)

    @property
    def has_pending_action(self) -> bool:
        return self.client.has_pending_action

    def act(self, obs: dict, instruction: str | None = None) -> np.ndarray:
        return self.client.act(obs, instruction)

    def close(self) -> None:
        self.client.close()


__all__ = [
    "EvaluationPolicy",
    "LocalPolicy",
    "WebsocketPolicy",
]
