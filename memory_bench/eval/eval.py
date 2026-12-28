r"""Closed-loop Memory Bench evaluation runner.

Drives ``Evaluator`` against a policy served over WebSocket (or a local zero-action policy for smoke checks).
Supports batched multi-env execution, automatic resume/retry per episode, OmniGibson task/agent metrics,
and optional rollout MP4 video recording.

Example:
    python -m memory_bench.eval.eval \
        --task-name mb001_return_book_to_original_bookcase \
        --host 127.0.0.1 --port 8000 \
        --num-envs 4 --action-chunk-size 30 \
        --output-dir outputs/eval/mb001 --write-video
"""

import argparse
import math
import os
from pathlib import Path

from omnigibson.macros import gm

from memory_bench.eval.dataset import EvaluationDataset
from memory_bench.eval.evaluator import EvalConfig, Evaluator
from memory_bench.eval.policies import LocalPolicy, WebsocketPolicy


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)

    # Task, test instances, and results.
    parser.add_argument("--task-name", required=True, help="Task name from the published meta/tasks.jsonl.")
    parser.add_argument(
        "--eval-root",
        "--task-instances-root",
        dest="eval_root",
        type=Path,
        default=Path("outputs/datasets/memory_bench_eval"),
        help="Eval bundle root containing meta/tasks.jsonl (default: %(default)s).",
    )
    parser.add_argument(
        "--instance-indices",
        type=int,
        nargs="+",
        help="Zero-based unique positions in the task's test manifest, e.g. 0 2 5. Omit to run all instances.",
    )
    parser.add_argument("--output-dir", type=Path, help="Results directory (default: outputs/eval/<task-name>).")

    # Policy backend and WebSocket inference.
    parser.add_argument(
        "--policy",
        choices=("websocket", "local"),
        default="websocket",
        help="Policy backend (default: websocket). local sends zero actions.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Policy WebSocket server host.")
    parser.add_argument("--port", type=int, default=8000, help="Policy WebSocket server port.")
    parser.add_argument(
        "--action-chunk-size",
        type=int,
        default=30,
        help="Number of actions to request per WebSocket call (default: 30). Use 1 for per-step requests.",
    )

    # Simulator, batching, and rollout settings.
    parser.add_argument(
        "--num-envs",
        type=int,
        default=1,
        help="Number of logical environments evaluated concurrently per batch (default: 1).",
    )
    parser.add_argument(
        "--num-rollouts",
        type=int,
        default=1,
        help="Number of rollouts per episode (default: 1).",
    )
    parser.add_argument(
        "--step-multiplier",
        type=float,
        default=EvalConfig.step_multiplier,
        help="Episode limit is ceil(mean_query_steps x step_multiplier) (default multiplier: %(default)s).",
    )
    parser.add_argument("--seed", type=int, default=0, help="Random seed for simulator and policy (default: 0).")
    parser.add_argument(
        "--write-video",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Save a composite MP4 rollout video (wrists + head) per episode under <output-dir>/videos.",
    )
    parser.add_argument("--video-fps", type=int, default=30, help="Frame rate for saved rollout videos (default: 30).")
    parser.add_argument(
        "--render-stride",
        type=int,
        default=3,
        help="Render every N simulation steps (e.g. 3 for 10fps, 5 for 6fps); always renders before policy inference (default: 1).",
    )
    parser.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run OmniGibson headless (default: true).",
    )
    return parser


def parse_args(parser: argparse.ArgumentParser | None = None) -> argparse.Namespace:
    if parser is None:
        parser = _build_parser()
    args = parser.parse_args()
    if args.num_envs < 1:
        parser.error("--num-envs must be >= 1")
    if args.num_rollouts < 1:
        parser.error("--num-rollouts must be >= 1")
    if not math.isfinite(args.step_multiplier) or args.step_multiplier <= 0:
        parser.error("--step-multiplier must be finite and > 0")
    if args.action_chunk_size < 1:
        parser.error("--action-chunk-size must be >= 1")
    if args.video_fps < 1:
        parser.error("--video-fps must be >= 1")
    if args.render_stride < 1:
        parser.error("--render-stride must be >= 1")
    if args.instance_indices is not None and len(set(args.instance_indices)) != len(args.instance_indices):
        parser.error(f"--instance-indices must not contain duplicates: {args.instance_indices}")
    return args


def main() -> None:
    parser = _build_parser()
    args = parse_args(parser)

    dataset = EvaluationDataset.load(args.task_name, args.eval_root)

    if args.instance_indices is not None:
        if any(not 0 <= idx < len(dataset.episodes) for idx in args.instance_indices):
            parser.error(f"--instance-indices must be in [0, {len(dataset.episodes) - 1}] for {dataset.task_name}")

    output_dir = args.output_dir if args.output_dir is not None else Path("outputs/eval") / dataset.task_name

    # Policy images come from robot cameras. The separate viewer camera is optional in headless mode.
    gm.HEADLESS = args.headless
    if args.headless and os.getenv("OMNIGIBSON_KEEP_VIEWER_CAMERA", "0") != "1":
        gm.RENDER_VIEWER_CAMERA = False

    if args.policy == "local":
        policy = LocalPolicy(dataset.root)
    else:
        policy = WebsocketPolicy(args.host, args.port, args.action_chunk_size)

    config = EvalConfig(
        output_dir=output_dir,
        instance_indices=args.instance_indices,
        num_envs=args.num_envs,
        num_rollouts=args.num_rollouts,
        step_multiplier=args.step_multiplier,
        seed=args.seed,
        write_video=args.write_video,
        video_fps=args.video_fps,
        render_stride=args.render_stride,
    )

    with Evaluator(dataset, policy, config) as evaluator:
        if not evaluator.run():
            raise RuntimeError(f"Evaluation failed to complete the selected episodes. Results: {output_dir}")


if __name__ == "__main__":
    main()
