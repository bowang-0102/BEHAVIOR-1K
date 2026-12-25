#!/usr/bin/env bash
set -euo pipefail

# Example: bash memory_bench/scripts/pack_release.sh /tmp/mb-mini --sample-count 2
REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
cd "$REPO"
SPLITS=memory_bench/tools/splits
python -m memory_bench.episodes.pack_release "$@" \
    --source outputs/memory_bench_mb000_final "$SPLITS/mb000_v1.json" \
    --source outputs/memory_bench_mb001_fix_20 "$SPLITS/mb001_v1.json" \
    --source outputs/memory_bench_mb002_final "$SPLITS/mb002_v1.json" \
    --source outputs/memory_bench_mb003_final "$SPLITS/mb003_v1.json" \
    --source outputs/memory_bench_mb004_final "$SPLITS/mb004_v1.json" \
    --source outputs/memory_bench_mb006_final "$SPLITS/mb006_v1.json"
