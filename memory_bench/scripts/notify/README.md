# Feishu task notifications

`run_with_feishu.sh` wraps any command, reports whether it succeeded, and preserves the command's exit code.

Set the Feishu custom bot credentials in the environment before starting a task:

```bash
export FEISHU_WEBHOOK_URL='https://open.feishu.cn/open-apis/bot/v2/hook/...'
export FEISHU_SECRET='your-signing-secret'  # optional
```

Run a command through the wrapper:

```bash
memory_bench/scripts/notify/run_with_feishu.sh \
  --name 'build episodes mb000' \
  -- \
  bash memory_bench/scripts/parallel/build_episodes_parallel.sh
```

Useful options:

```bash
--on always       # Notify on success and failure, the default.
--on failure      # Notify only when the command fails.
--on success      # Notify only when the command succeeds.
--log-file PATH   # Save command output and include its tail on failure.
--tail-lines 40   # Include at most 40 log lines, the default is 30.
```

For a command that already has a launcher script, wrap it without changing that launcher:

```bash
memory_bench/scripts/notify/run_with_feishu.sh \
  --name 'compose episodes' \
  --log-file outputs/compose.log \
  -- \
  bash memory_bench/scripts/parallel/compose_episodes_parallel.sh
```

If `FEISHU_WEBHOOK_URL` is unset or the notification request fails, the wrapper prints a warning and still returns the original command's exit code.
