#!/usr/bin/env bash
set -euo pipefail

# 运行前先激活 behavior 环境。
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd -- "$SCRIPT_DIR/../../.." && pwd)

# 从此目录读取已拼接的 episode，渲染结果写入 replay_shards/<会话 ID>/<episode>/。
OUTPUT_ROOT=${OUTPUT_ROOT:-"$REPO/outputs/memory_bench_mb001_final"}
# 会话 ID，对应 sessions/ 下的目录名。回放只渲染 RGB，并保留机器人状态。
SESSION_ID=${SESSION_ID:-mb001_return_book_to_original_bookcase}
# 起始实例编号（含），从 1 开始。
FIRST_INSTANCE=${FIRST_INSTANCE:-82}
# 结束实例编号（含）。
LAST_INSTANCE=${LAST_INSTANCE:-125}
# 物理 GPU 编号。每张卡只启动一个 worker，一次回放一个实例。
GPUS=(1 4)
# 相邻 GPU 启动的间隔（秒），设为 0 可同时启动。
START_DELAY=${START_DELAY:-5}

OUTPUT_ROOT=$(cd -- "$OUTPUT_ROOT" && pwd)
SOURCE_CONFIG="$OUTPUT_ROOT/sessions/$SESSION_ID/config.yaml"
if [[ ! -f "$SOURCE_CONFIG" ]]; then
    printf 'Session config not found: %s\n' "$SOURCE_CONFIG" >&2
    exit 1
fi
if (( FIRST_INSTANCE < 1 || LAST_INSTANCE < FIRST_INSTANCE || ${#GPUS[@]} == 0 )); then
    printf 'Set a valid instance range and GPU list.\n' >&2
    exit 2
fi

cd "$REPO"
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONBREAKPOINT=0 PYTHONUNBUFFERED=1 OMNIGIBSON_HEADLESS=1
REPORT_DIR="$OUTPUT_ROOT/reports/$SESSION_ID/replay"
SHARD_DIR="$OUTPUT_ROOT/replay_shards/$SESSION_ID"
mkdir -p -- "$REPORT_DIR" "$SHARD_DIR"
exec {run_lock}<"$SHARD_DIR"
flock -n "$run_lock" || { printf 'Parallel replay already running: %s\n' "$SHARD_DIR" >&2; exit 1; }
BATCH_LOG=$(mktemp "$REPORT_DIR/replay_episodes_$(date +%Y%m%d_%H%M%S)_XXXXXX.log")
printf 'Replay log: %s\n' "$BATCH_LOG" | tee -a -- "$BATCH_LOG"

source "$SCRIPT_DIR/runtime_cache.sh"
init_parallel_runtime
# 临时分片和最终分片位于同一文件系统，实例成功后才能发布。
STAGING=$(mktemp -d "$SHARD_DIR/.run.XXXXXX")
trap 'rm -rf -- "$STAGING"; finish_parallel_runtime' EXIT
printf '%s\n' "$FIRST_INSTANCE" > "$RUN_STATE/next_instance"
pids=()
trap 'trap "" INT TERM; kill -TERM "${pids[@]}" 2>/dev/null || true; wait || true; exit 130' INT TERM

worker() {
    local gpu="$1" work="$STAGING/gpu_$1" instance episode log status child_pid="" failed=0
    trap 'if [[ -n "$child_pid" ]]; then
        kill -TERM -- "-$child_pid" 2>/dev/null || true
        wait "$child_pid" || true
    fi; exit 130' INT TERM

    configure_parallel_worker
    export CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES="$gpu"
    export OMNIGIBSON_GPU_ID="$gpu" OMNIGIBSON_PHYSICS_GPU_ID=0

    # 共享输入；每张卡有自己的 output_root，避免并发写同一份 LeRobot 索引。
    mkdir -p -- "$work"
    ln -s -- "$OUTPUT_ROOT"/{sessions,recipes,episodes} "$work/"
    REPLAY_WORK="$work" awk '
        /^  output_root:/ {print "  output_root: " ENVIRON["REPLAY_WORK"]; replaced++; next}
        {print}
        END {if (replaced != 1) {print "Expected paths.output_root in session config" > "/dev/stderr"; exit 1}}
    ' "$SOURCE_CONFIG" > "$work/config.yaml"
    local dataset="$work/lerobot_shards/$SESSION_ID"

    exec 9>"$RUN_STATE/queue.lock"
    while true; do
        flock -x 9
        read -r instance < "$RUN_STATE/next_instance"
        if (( instance > LAST_INSTANCE )); then
            flock -u 9
            break
        fi
        printf '%s\n' "$((instance + 1))" > "$RUN_STATE/next_instance"
        flock -u 9

        printf -v episode 'episode_%08d' "$((instance - 1))"
        printf -v log '%s/replay_instance_%04d.log' "$REPORT_DIR" "$instance"
        if [[ -f "$SHARD_DIR/$episode/complete.json" && -f "$SHARD_DIR/$episode/annotations/$episode.json" ]]; then
            status='SKIP: already replayed'
        elif [[ -e "$SHARD_DIR/$episode" ]]; then
            status="FAILED: incomplete output at $SHARD_DIR/$episode"
            failed=1
        elif [[ ! -f "$work/recipes/$SESSION_ID/$episode.json" || ! -f "$work/episodes/$SESSION_ID/$episode.hdf5" ]]; then
            status='SKIP: no composed episode'
        else
            printf '[START] replay on GPU %s, instance %s\n' "$gpu" "$instance" | tee -a -- "$BATCH_LOG"
            # 只渲染rgb，不渲染depth
            setsid python -m memory_bench.episodes.replay_episodes "$work/config.yaml" \
                --instance-id "$instance" --rgb >> "$log" 2>&1 &
            child_pid=$!
            if wait "$child_pid" && [[ -f "$dataset/complete.json" && -f "$dataset/annotations/$episode.json" ]]; then
                mv -T -- "$dataset" "$SHARD_DIR/$episode"

                # 【回放后清理】结果保存成功后，删除本条 episode 的源 HDF5 文件。
                # rm -- "$OUTPUT_ROOT/episodes/$SESSION_ID/$episode.hdf5"
                # status='DONE: removed source HDF5'
            else
                status="FAILED: see $log"
                failed=1
                # 只清理本次运行的临时输出，下一实例从空分片开始。
                rm -rf -- "$dataset"
            fi
            child_pid=""
        fi
        printf '[%s] instance %s\n' "$status" "$instance" | tee -a -- "$BATCH_LOG"
    done
    return "$failed"
}

for gpu in "${GPUS[@]}"; do
    if (( ${#pids[@]} >= LAST_INSTANCE - FIRST_INSTANCE + 1 )); then break; fi
    if (( ${#pids[@]} )); then sleep "$START_DELAY"; fi
    worker "$gpu" &
    pids+=("$!")
done

failed=0
for pid in "${pids[@]}"; do
    if ! wait "$pid"; then failed=1; fi
done

exit "$failed"
