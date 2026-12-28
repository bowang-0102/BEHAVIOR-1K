import fcntl
import logging
import math
import os
import platform
import sys
import time
import traceback
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from signal import SIGINT, signal
from typing import Any

import cv2
import numpy as np
import torch as th

import omnigibson as og
from omnigibson.eval.utils.eval_utils import seed_everything
from omnigibson.eval.utils.obs_utils import create_video_writer, write_video
from omnigibson.metrics import MetricBase
from omnigibson.utils.ui_utils import create_module_logger

from memory_bench.eval.dataset import EvaluationDataset, EvaluationEpisode
from memory_bench.eval.environment import MemoryEnvironment, scene_topology_signature
from memory_bench.eval.policies import EvaluationPolicy, WebsocketPolicy
from memory_bench.eval.utils.eval_utils import ACTION_DIM, VIDEO_CAMERA_ROLES, as_action
from memory_bench.eval.utils.score_utils import summarize_results
from memory_bench.utils.scene.state import read_json, write_json_atomic

logger = create_module_logger(module_name=__name__)
logger.setLevel(logging.INFO)


@dataclass
class EvalConfig:
    """Explicit evaluation run settings decoupled from CLI argument parsing."""

    output_dir: Path
    instance_indices: list[int] | None = None
    num_envs: int = 1
    num_rollouts: int = 1
    seed: int = 0
    write_video: bool = False
    video_fps: int = 30
    render_stride: int = 1
    step_multiplier: float = 2.0

    def __post_init__(self) -> None:
        self.output_dir = Path(self.output_dir)
        if self.num_envs < 1:
            raise ValueError(f"num_envs must be >= 1, got {self.num_envs}")
        if self.num_rollouts < 1:
            raise ValueError(f"num_rollouts must be >= 1, got {self.num_rollouts}")
        if not math.isfinite(self.step_multiplier) or self.step_multiplier <= 0:
            raise ValueError(f"step_multiplier must be finite and > 0, got {self.step_multiplier}")
        if self.video_fps < 1:
            raise ValueError(f"video_fps must be >= 1, got {self.video_fps}")
        if self.render_stride < 1:
            raise ValueError(f"render_stride must be >= 1, got {self.render_stride}")


@contextmanager
def _locked_output_dir(output_dir: Path):
    """Briefly lock an output directory while reading/writing shared run.json or results.json."""
    lock_fd = os.open(output_dir, os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


@dataclass
class EpisodeSlotState:
    """Mutable rollout state for one logical environment inside a batch."""

    env_idx: int
    episode: EvaluationEpisode | None = None
    obs: dict[str, np.ndarray] | None = None
    metrics: list[MetricBase] = field(default_factory=list)
    video_writer: Any = None
    active: bool = False


def _close_video_writer(slot: EpisodeSlotState) -> None:
    if slot.video_writer is not None:
        container, stream = slot.video_writer
        for packet in stream.encode():
            container.mux(packet)
        container.close()
        slot.video_writer = None


def _write_composite_video_frame(obs: dict[str, np.ndarray], video_writer: Any) -> None:
    """Write a 448x672 RGB frame matching OmniGibson eval layout (left/right wrists + head)."""
    head_key = f"observation.rgb.{VIDEO_CAMERA_ROLES['head']}"
    left_key = f"observation.rgb.{VIDEO_CAMERA_ROLES['left_wrist']}"
    right_key = f"observation.rgb.{VIDEO_CAMERA_ROLES['right_wrist']}"
    if head_key not in obs or left_key not in obs or right_key not in obs:
        return

    left_wrist_rgb = cv2.resize(obs[left_key], (224, 224))
    right_wrist_rgb = cv2.resize(obs[right_key], (224, 224))
    head_rgb = cv2.resize(obs[head_key], (448, 448))
    frame = np.hstack([np.vstack([left_wrist_rgb, right_wrist_rgb]), head_rgb])
    write_video(np.expand_dims(frame, 0), video_writer=video_writer, batch_size=1, mode="rgb")


def _stack_observations(slots: Sequence[EpisodeSlotState], step: int) -> dict[str, Any]:
    """Stack per-slot observations along batch dimension 0, preserving fixed batch shape."""
    reference = next(slot.obs for slot in slots if slot.obs is not None)
    batched: dict[str, Any] = {"step": step}
    if len(slots) == 1:
        slot_obs = slots[0].obs
        for key in reference:
            batched[key] = slot_obs[key][None]
        return batched
    for key in reference:
        batched[key] = np.stack([slot.obs[key] for slot in slots], axis=0)
    return batched


def _group_episodes_by_topology(
    episodes: Sequence[EvaluationEpisode],
) -> list[tuple[list[EvaluationEpisode], dict[str, dict]]]:
    """Group episodes sharing identical non-robot scene topology so they can share one og.Environment."""
    groups: dict[tuple, tuple[list[EvaluationEpisode], dict[str, dict]]] = {}
    for episode in episodes:
        snapshot = read_json(episode.query_start_scene_file)
        sig = scene_topology_signature(snapshot)
        if sig not in groups:
            groups[sig] = ([], {})
        group_episodes, group_snapshots = groups[sig]
        group_episodes.append(episode)
        group_snapshots[episode.episode_id] = snapshot
    return list(groups.values())


class Evaluator:
    """Batched closed-loop evaluator for Memory Bench Query episodes."""

    def __init__(self, dataset: EvaluationDataset, policy: EvaluationPolicy, config: EvalConfig) -> None:
        self.dataset = dataset
        self.policy = policy
        self.config = config
        self._env: MemoryEnvironment | None = None
        self._active_slots: list[EpisodeSlotState] = []
        self._closed = False
        self._previous_sigint_handler = None

    @property
    def max_steps(self) -> int:
        return math.ceil(self.dataset.mean_query_steps * self.config.step_multiplier)

    def __enter__(self) -> "Evaluator":
        self._previous_sigint_handler = signal(SIGINT, self._sigint_handler)
        return self

    def __exit__(self, exc_type, exc_value, exc_tb) -> None:
        if exc_type is not None:
            traceback.print_exception(exc_type, exc_value, exc_tb)
        self.close()
        if self._previous_sigint_handler is not None:
            signal(SIGINT, self._previous_sigint_handler)
            self._previous_sigint_handler = None

    def _sigint_handler(self, signal_received, frame) -> None:
        logger.warning("SIGINT detected; shutting down evaluator cleanly.")
        self.close()
        sys.exit(0)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for slot in self._active_slots:
            _close_video_writer(slot)
        self._active_slots = []
        if self._env is not None:
            self._env.close()
            self._env = None
        if isinstance(self.policy, WebsocketPolicy):
            self.policy.close()
        if og.app is not None:
            og.shutdown()

    def _build_run_config(self) -> dict[str, Any]:
        run_config: dict[str, Any] = {
            "task_name": self.dataset.task_name,
            "completion_rule": "any_query_goal",
            "memory_rule": "first_physical_choice_per_decision",
            "seed": self.config.seed,
            "num_rollouts": self.config.num_rollouts,
            "mean_query_steps": self.dataset.mean_query_steps,
            "step_multiplier": self.config.step_multiplier,
            "max_steps": self.max_steps,
            "instruction": self.dataset.instruction,
            "episodes": {episode.episode_id: episode.query_start_frame for episode in self.dataset.episodes},
            "omnigibson": og.__version__,
            "machine": platform.node(),
            "gpu": th.cuda.get_device_name() if th.cuda.is_available() else None,
            "transport": "websocket" if isinstance(self.policy, WebsocketPolicy) else "local",
        }
        if isinstance(self.policy, WebsocketPolicy) and self.policy.action_chunk_size > 1:
            run_config["action_chunk_size"] = self.policy.action_chunk_size
        if self.config.render_stride > 1:
            run_config["render_stride"] = self.config.render_stride
        return run_config

    def _result_stem(self, episode_id: str, rollout_id: int) -> str:
        if self.config.num_rollouts == 1:
            return episode_id
        return f"{episode_id}_r{rollout_id}"

    def _make_base_result(self, episode: EvaluationEpisode, rollout_id: int = 0) -> dict[str, Any]:
        return {
            "task_name": self.dataset.task_name,
            "episode_id": episode.episode_id,
            "rollout_id": rollout_id,
            "seed": self.config.seed + rollout_id,
            "max_steps": self.max_steps,
            "steps": 0,
            "wall_time_s": None,
        }

    def run(self) -> bool:
        """Evaluate all selected incomplete episodes in parallel batches and write results.json."""
        dataset = self.dataset
        output_dir = self.config.output_dir
        episodes = dataset.episodes
        if self.config.instance_indices is not None:
            episodes = [episodes[index] for index in self.config.instance_indices]

        run_config = self._build_run_config()
        results_dir = output_dir / "episodes"
        video_dir = output_dir / "videos"

        # Lock only shared metadata setup so multiple GPUs with disjoint instance indices can share output_dir.
        output_dir.mkdir(parents=True, exist_ok=True)
        with _locked_output_dir(output_dir):
            config_path = output_dir / "run.json"
            if config_path.exists():
                if read_json(config_path) != run_config:
                    raise ValueError(f"Run settings changed; use a distinct output directory: {output_dir}")
            else:
                if any(output_dir.iterdir()):
                    raise ValueError(f"Expected an empty output directory for a new run: {output_dir}")
                write_json_atomic(config_path, run_config)
            results_dir.mkdir(parents=True, exist_ok=True)
            if self.config.write_video:
                video_dir.mkdir(parents=True, exist_ok=True)

        # Retry error records on the next run; a completed rollout counts even if the task failed.
        pending_by_rollout: dict[int, list[EvaluationEpisode]] = {}
        episodes_needed: list[EvaluationEpisode] = []
        seen_episode_ids: set[str] = set()
        for rollout_id in range(self.config.num_rollouts):
            pending_for_rollout = []
            for episode in episodes:
                result_path = results_dir / f"{self._result_stem(episode.episode_id, rollout_id)}.json"
                if result_path.exists() and read_json(result_path)["status"] == "completed":
                    continue
                pending_for_rollout.append(episode)
                if episode.episode_id not in seen_episode_ids:
                    seen_episode_ids.add(episode.episode_id)
                    episodes_needed.append(episode)
            if pending_for_rollout:
                pending_by_rollout[rollout_id] = pending_for_rollout

        for group_episodes, group_snapshots in _group_episodes_by_topology(episodes_needed):
            group_ids = {episode.episode_id for episode in group_episodes}
            max_group_batch = max(
                sum(1 for episode in rollout_eps if episode.episode_id in group_ids)
                for rollout_eps in pending_by_rollout.values()
            )
            batch_size = min(self.config.num_envs, max_group_batch)
            if self._env is not None:
                self._env.close()
                self._env = None
            if og.sim is not None:
                og.clear()

            self._env = MemoryEnvironment(dataset.task_name, num_envs=batch_size)
            self._env.load([group_snapshots[ep.episode_id] for ep in group_episodes])

            for rollout_id, rollout_eps in sorted(pending_by_rollout.items()):
                group_pending = [ep for ep in rollout_eps if ep.episode_id in group_ids]
                for start in range(0, len(group_pending), batch_size):
                    batch = group_pending[start : start + batch_size]
                    batch_results = self.rollout_batch(
                        batch,
                        self._env,
                        snapshots=group_snapshots,
                        video_dir=video_dir if self.config.write_video else None,
                        rollout_id=rollout_id,
                    )
                    for episode in batch:
                        result = batch_results[episode.episode_id]
                        stem = self._result_stem(episode.episode_id, rollout_id)
                        write_json_atomic(results_dir / f"{stem}.json", result)
                        labels = []
                        for name, decision in result.get("memory_decisions", {}).items():
                            label = "undecided"
                            if decision["decided"]:
                                label = "correct" if decision["correct"] else "wrong"
                                if decision["ambiguous"]:
                                    label = "ambiguous"
                                label += f"@{decision['step']}"
                            labels.append(f"{name}={label}")
                        mem_tag = ", ".join(labels) or "n/a"
                        logger.info(
                            "%s (rollout %d): %s (%d steps, mem=%s)",
                            episode.episode_id,
                            rollout_id,
                            result["end_reason"],
                            result["steps"],
                            mem_tag,
                        )

        # Summarize across the full test split and all rollouts, including results from peer GPUs or earlier runs.
        with _locked_output_dir(output_dir):
            result_paths = [
                results_dir / f"{self._result_stem(episode.episode_id, rollout_id)}.json"
                for rollout_id in range(self.config.num_rollouts)
                for episode in dataset.episodes
            ]
            records = [read_json(path) for path in result_paths if path.is_file()]
            results = summarize_results(records, len(dataset.episodes) * self.config.num_rollouts)
            write_json_atomic(output_dir / "results.json", results)

        logger.info(
            "%s: %d/%d rollouts, %d successes, %d errors, %d missing | completion_rate=%s mem_acc=%s (%d/%d) "
            "success_rate=%s | results=%s",
            dataset.task_name,
            results["completed"],
            results["expected"],
            results["successes"],
            results["errors"],
            results["missing"],
            f"{results['completion_rate']:.3f}" if results["completion_rate"] is not None else "n/a",
            f"{results['mem_acc']:.3f}" if results["mem_acc"] is not None else "n/a",
            results["memory_correct"],
            results["memory_decided"],
            f"{results['success_rate']:.3f}" if results["success_rate"] is not None else "n/a",
            output_dir,
        )

        completed_keys = {
            (record["episode_id"], int(record.get("rollout_id", 0)))
            for record in records
            if record["status"] == "completed"
        }
        return all(
            (episode.episode_id, rollout_id) in completed_keys
            for rollout_id in range(self.config.num_rollouts)
            for episode in episodes
        )

    def rollout_batch(
        self,
        episodes: Sequence[EvaluationEpisode],
        env: MemoryEnvironment,
        *,
        snapshots: Mapping[str, dict] | None = None,
        video_dir: Path | None = None,
        rollout_id: int = 0,
    ) -> dict[str, dict[str, Any]]:
        """Run a parallel batch of up to ``env.num_envs`` Query episodes, timing from step 0."""
        num_envs = env.num_envs
        if not 1 <= len(episodes) <= num_envs:
            raise ValueError(f"Expected 1..{num_envs} episodes in a batch, got {len(episodes)}")

        max_steps = self.max_steps
        rollout_seed = self.config.seed + rollout_id
        results = {
            episode.episode_id: self._make_base_result(episode, rollout_id=rollout_id)
            for episode in episodes
        }
        slots = [
            EpisodeSlotState(env_idx=env_idx, episode=episodes[env_idx] if env_idx < len(episodes) else None)
            for env_idx in range(num_envs)
        ]
        self._active_slots = slots

        start_time: float | None = None
        stage = "prepare_history"
        try:
            seed_everything(rollout_seed)
            self.policy.reset(seed=rollout_seed, num_envs=num_envs)
            histories = [slot.episode.history if slot.episode is not None else None for slot in slots]
            self.policy.prepare_history(histories)

            stage = "restore"
            restore_inputs: dict[int, tuple[dict, str]] = {}
            for slot in slots:
                if slot.episode is None:
                    continue
                snapshot = (
                    snapshots[slot.episode.episode_id]
                    if snapshots is not None and slot.episode.episode_id in snapshots
                    else read_json(slot.episode.query_start_scene_file)
                )
                restore_inputs[slot.env_idx] = (snapshot, slot.episode.variant_id)

            initial_satisfied_map, restore_errors = env.restore_batch(restore_inputs)
            for env_idx, error in restore_errors.items():
                episode = slots[env_idx].episode
                assert episode is not None
                results[episode.episode_id].update(
                    status="error",
                    end_reason="restore",
                    error=f"{type(error).__name__}: {error}",
                )
                logger.exception("Failed to restore %s", episode.episode_id, exc_info=error)

            active_env_indices = sorted(initial_satisfied_map)
            if not active_env_indices:
                return results

            initial_obs = env.initial_observations()
            for slot in slots:
                slot.obs = initial_obs[slot.env_idx]
                if slot.env_idx not in initial_satisfied_map:
                    continue
                slot.active = True
                slot.metrics = env.create_metrics(slot.env_idx)
                for metric in slot.metrics:
                    metric.reset()
                if video_dir is not None and slot.episode is not None:
                    video_stem = self._result_stem(slot.episode.episode_id, rollout_id)
                    video_path = str(video_dir / f"{video_stem}.mp4")
                    effective_video_fps = (
                        self.config.video_fps // self.config.render_stride
                        if self.config.video_fps % self.config.render_stride == 0
                        else Fraction(self.config.video_fps, self.config.render_stride)
                    )
                    slot.video_writer = create_video_writer(
                        fpath=video_path,
                        resolution=(448, 672),
                        rate=effective_video_fps,
                    )

            # History preparation and scene restoration are outside the measured policy interaction.
            start_time = time.monotonic()
            prev_rendered = True
            for step in range(max_steps):
                active_slots = [slot for slot in slots if slot.active]
                if not active_slots:
                    break

                stage = "act"
                needs_policy_obs = not getattr(self.policy, "has_pending_action", False)
                batched_obs = _stack_observations(slots, step) if needs_policy_obs else {"step": step}
                raw_actions = self.policy.act(batched_obs, self.dataset.instruction)
                actions = as_action(raw_actions, batch_size=num_envs)

                # Inactive/finished slots receive zero actions so only active slots are driven.
                step_actions = np.zeros((num_envs, ACTION_DIM), dtype=np.float32)
                for slot in active_slots:
                    step_actions[slot.env_idx] = actions[slot.env_idx]

                next_needs_policy_obs = not getattr(self.policy, "has_pending_action", False)
                hit_stride = (step + 1) % self.config.render_stride == 0
                should_render = self.config.render_stride == 1 or hit_stride or next_needs_policy_obs
                step_render_iters = 2 if (self.config.render_stride > 1 and next_needs_policy_obs and not prev_rendered) else 1

                stage = "step"
                if not should_render:
                    obs_list = env.step(step_actions, render=False)
                elif step_render_iters != 1:
                    obs_list = env.step(step_actions, n_render_iterations=step_render_iters)
                else:
                    obs_list = env.step(step_actions)
                prev_rendered = should_render

                for slot in active_slots:
                    if obs_list is not None:
                        slot.obs = obs_list[slot.env_idx]
                    now_satisfied = env.goal_satisfaction(slot.env_idx)
                    success = all(now_satisfied)
                    reached_limit = step + 1 >= max_steps

                    for metric in slot.metrics:
                        metric.step(
                            action=th.as_tensor(step_actions[slot.env_idx], dtype=th.float32),
                            obs=slot.obs,
                            reward=0.0,
                            terminated=success,
                            truncated=reached_limit and not success,
                            info={},
                        )
                    if slot.video_writer is not None and hit_stride and obs_list is not None:
                        _write_composite_video_frame(slot.obs, slot.video_writer)

                    assert slot.episode is not None
                    record = results[slot.episode.episode_id]
                    record["steps"] = step + 1

                    if success or reached_limit:
                        slot.active = False
                        _close_video_writer(slot)
                        metric_summary: dict[str, Any] = {}
                        for metric in slot.metrics:
                            metric_summary.update(metric.aggregate())
                        record.update(
                            wall_time_s=time.monotonic() - start_time,
                            status="completed",
                            success=success,
                            end_reason="success" if success else "step_limit",
                            **metric_summary,
                        )
        except Exception as error:
            elapsed = None if start_time is None else time.monotonic() - start_time
            logger.exception("Batch rollout failed during stage %r", stage)
            for slot in slots:
                if slot.episode is None:
                    continue
                record = results[slot.episode.episode_id]
                if record.get("status") not in ("completed", "error"):
                    record.update(
                        status="error",
                        end_reason=stage,
                        error=f"{type(error).__name__}: {error}",
                        wall_time_s=elapsed,
                    )
            if isinstance(self.policy, WebsocketPolicy):
                self.policy.close()
        finally:
            for slot in slots:
                _close_video_writer(slot)
            self._active_slots = []

        return results


BatchedEvaluator = Evaluator

__all__ = [
    "BatchedEvaluator",
    "EpisodeSlotState",
    "EvalConfig",
    "Evaluator",
]
