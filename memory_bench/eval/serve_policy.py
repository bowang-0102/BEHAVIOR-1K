r"""Serve the reference Memory Bench zero-action policy over WebSocket for interface checks.

Example:
    python -m memory_bench.eval.serve_policy \
        --eval-root outputs/datasets/memory_bench_eval \
        --host 127.0.0.1 --port 8000
"""

import argparse
import logging
from pathlib import Path

from memory_bench.eval.policies import LocalPolicy
from memory_bench.eval.utils.network_utils import serve_policy


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--eval-root",
        "--history-root",
        dest="eval_root",
        type=Path,
        required=True,
        help="Eval bundle root containing histories/.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: %(default)s).")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: %(default)s).")
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parse_args()
    serve_policy(host=args.host, port=args.port, new_session=lambda: LocalPolicy(args.eval_root))


if __name__ == "__main__":
    main()
