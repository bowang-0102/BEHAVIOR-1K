#!/usr/bin/env bash
set -u -o pipefail

# Wrap any command and send its result to a Feishu custom bot.
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# 导入webhook url
export FEISHU_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/4c771d20-d7c8-41a2-9df8-0045636028dd"

# 可以直接在这里配置默认命令，例如：command=(python train.py --config config.yaml)
# 命令中的每个参数都应单独作为数组元素填写，避免空格导致参数被错误拆分。
command=(bash memory_bench/scripts/parallel/compose_episodes_parallel.sh)
name="compose_mb000_50"
notify_on="always"
log_file=""
tail_lines=30

usage() {
    cat >&2 <<'EOF'
Usage:
  run_with_feishu.sh [options] [-- command [args ...]]

The command can also be configured in the command array near the top of this script.

Options:
  --name NAME          Display name for the task.
  --on MODE            always, success, or failure. Defaults to always.
  --log-file PATH      Append command output to PATH and include its tail on failure.
  --tail-lines COUNT   Number of log lines to include. Defaults to 30.
EOF
}

while (( $# )); do
    case "$1" in
        --name)
            (( $# >= 2 )) || { usage; exit 2; }
            name="$2"
            shift 2
            ;;
        --on)
            (( $# >= 2 )) || { usage; exit 2; }
            notify_on="$2"
            shift 2
            ;;
        --log-file)
            (( $# >= 2 )) || { usage; exit 2; }
            log_file="$2"
            shift 2
            ;;
        --tail-lines)
            (( $# >= 2 )) || { usage; exit 2; }
            tail_lines="$2"
            shift 2
            ;;
        --)
            shift
            break
            ;;
        -h|--help)
            usage >&1
            exit 0
            ;;
        *)
            printf 'Unknown option: %s\n' "$1" >&2
            usage
            exit 2
            ;;
    esac
done

# 命令行传入的命令优先级更高，可临时覆盖文件顶部的默认配置。
command_args=("${command[@]}")
if (( $# > 0 )); then
    command_args=("$@")
fi

if (( ${#command_args[@]} == 0 )); then
    printf 'A command is required. Configure command near the top or pass it after --.\n' >&2
    usage
    exit 2
fi
if [[ "$notify_on" != always && "$notify_on" != success && "$notify_on" != failure ]]; then
    printf 'Invalid --on value: %s\n' "$notify_on" >&2
    exit 2
fi
if [[ ! "$tail_lines" =~ ^[0-9]+$ ]]; then
    printf '%s\n' '--tail-lines must be a non-negative integer.' >&2
    exit 2
fi

if [[ -z "$name" ]]; then
    name="${command_args[0]}"
fi
printf -v command_text '%q ' "${command_args[@]}"
command_text=${command_text% }
started_at=$(date --iso-8601=seconds)
start_seconds=$(date +%s)

status=0
if [[ -n "$log_file" ]]; then
    # 同时显示并保存日志，便于排查失败原因。
    mkdir -p -- "$(dirname -- "$log_file")"
    "${command_args[@]}" 2>&1 | tee -a -- "$log_file"
    status=${PIPESTATUS[0]}
else
    "${command_args[@]}"
    status=$?
fi

finished_at=$(date --iso-8601=seconds)
end_seconds=$(date +%s)
duration=$((end_seconds - start_seconds))
result_status=success
if (( status != 0 )); then
    result_status=failure
fi

should_notify=1
if [[ "$notify_on" == success && "$result_status" != success ]]; then
    should_notify=0
elif [[ "$notify_on" == failure && "$result_status" != failure ]]; then
    should_notify=0
fi

if (( should_notify )); then
    # 仅在符合 --on 条件时发送飞书通知。
    notify_args=(
        --name "$name"
        --status "$result_status"
        --exit-code "$status"
        --duration "$duration"
        --command "$command_text"
        --started-at "$started_at"
        --finished-at "$finished_at"
        --tail-lines "$tail_lines"
    )
    if [[ -n "$log_file" && "$result_status" == failure ]]; then
        notify_args+=(--log-file "$log_file")
    fi
    if ! python "$SCRIPT_DIR/feishu_notify.py" "${notify_args[@]}"; then
        printf 'Warning: Feishu notification was not sent.\n' >&2
    fi
fi

exit "$status"
