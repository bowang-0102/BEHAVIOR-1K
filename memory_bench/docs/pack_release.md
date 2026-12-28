# MemoryBench-v1 六任务数据

联合训练使用 `memory_bench_6tasks_lerobot/`。它和六个单任务目录使用相同的训练样本，共 600 条、13,180,501 帧，约 122 小时。训练时只加载联合目录即可。每个任务的 20 条独立测试数据放在 `memory_bench_eval/`，其中的历史观测截止到 Query 首帧之前。

## 加载训练集

在包含 LeRobot 0.5.2 和 PyAV 的环境中运行。数据集使用 LeRobot v3 格式、30 FPS、23 维动作和 61 维状态。头部相机为 720 × 720，双腕相机各为 480 × 480。

```python
from pathlib import Path

from lerobot.datasets import LeRobotDataset
from torch.utils.data import DataLoader

root = Path("/public_dataset/b1k_mem/MemoryBench-v1/memory_bench_6tasks_lerobot")
dataset = LeRobotDataset("memory-bench/joint", root=root, video_backend="pyav")
batch = next(iter(DataLoader(dataset, batch_size=2)))
print(len(dataset), dataset.num_episodes, batch["action"].shape)
```

## 编号与划分

| 联合 task_index | 任务 | 联合 episode_index（含首尾） | 训练各变体条数 | 测试各变体条数 | 备用 |
|---:|---|---|---|---|---:|
| 0 | MB000 | 0–99 | 48 / 52 | 10 / 10 | 3 |
| 1 | MB001 | 100–199 | 48 / 52 | 10 / 10 | 5 |
| 2 | MB002 | 200–299 | 52 / 48 | 10 / 10 | 2 |
| 3 | MB003 | 300–399 | 50 / 50 | 10 / 10 | 10 |
| 4 | MB004 | 400–499 | 25 / 22 / 25 / 28 | 5 / 5 / 5 / 5 | 3 |
| 5 | MB006 | 500–599 | 48 / 52 | 10 / 10 | 2 |

MB004 的变体顺序为 A1B1、A1B2、A2B1、A2B2，其他任务为 A、B。各单任务包内部的 task_index 均为 0。

- `splits/mbXXX_v1.json` 保存原始的零基 episode 编号，原始 instance 编号等于该编号加 1。每个任务内按变体分层，测试集尽量平衡任务顺序。MB001 使用既有划分，训练和测试来自 `memory_bench_mb001_fix_20`，其备用编号来自原版。
- `meta/source_episodes.json` 按训练包中的 episode_index 排列，保存原始编号、变体、片段顺序和模拟器版本。按任务名和原始编号一起追踪样本。
- `meta/stats.json` 使用 LeRobot 的分片聚合规则。联合包的均值和方差按训练帧数加权。分位数是分片分位数的加权估计。
- `meta/tasks.jsonl` 保存任务名和 Query 指令。分段指令和记忆区间见 `annotations/task-XXXX/episode_XXXXXXXX.json`，文件名使用包内 episode_index，帧区间左闭右开。
- 测试包目录结构为 `memory_bench_eval/{meta,annotations,scenes,histories}/`：
  - `meta/info.json` 记录格式版本、FPS、机器人类型、本体状态维度和相机列表。
  - `meta/tasks.jsonl` 保存任务编号、任务名、Query 指令和 `mean_query_steps`。
  - `meta/episodes/<任务名>.json` 合并每个测试 episode 的注释、场景和历史路径（相对路径以 `memory_bench_eval/` 为根）。
  - `annotations/<任务名>/episode_XXXXXXXX.json` 与训练集 `annotations/` schema 完全同构，包含完整分段（含 `query` 段）与 `memory_spans`，`episode_index` 从 100 开始，`task_index` 与 `meta/tasks.jsonl` 一致。
  - `scenes/<任务名>/episode_XXXXXXXX_{replay_start,query_start}.json` 保存回放起点和 Query 起点场景。
  - `histories/<任务名>/episode_XXXXXXXX/{states.parquet,videos/*.mp4}` 保存截止到 Query 首帧之前的状态和视频。

## 评测步数

评测包的 `meta/tasks.jsonl` 为每个任务保存 `mean_query_steps`。它是训练示范中 Query 片段的平均动作步数，保留小数，不含历史和过渡片段。评测器按 `ceil(mean_query_steps × step_multiplier)` 计算每个 episode 的步数上限。参数 `--step-multiplier` 默认为 `2.0`，可指定正数，例如 `--step-multiplier 1.5`。`run.json` 记录均值、倍数和计算出的 `max_steps`。更换倍数时请使用独立的结果目录。

没有训练集的组合任务优先沿用主任务均值。如果主任务尚未打包，则使用该组合任务自身 Query 示范的平均步数。评测时必须提供有效的 `mean_query_steps`。

## 复现打包

在仓库根目录激活 `behavior_memory` 环境，确保 ffmpeg 可用。两个命令指定不同的新目录。小包只取每个任务的前两条训练样本，正式发布另含单任务训练集和评测数据。

```bash
bash memory_bench/scripts/pack_release.sh /tmp/mb-mini --sample-count 2
bash memory_bench/scripts/pack_release.sh /public_dataset/b1k_mem/MemoryBench-v1
```

联合包直接读取各任务冻结清单指定的 replay 分片，重新编号并聚合 LeRobot 统计量。训练视频直接复制。单任务包与联合包保留独立副本，移动联合训练目录时无需复制原始 replay。
