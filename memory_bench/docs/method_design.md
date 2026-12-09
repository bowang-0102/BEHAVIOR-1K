# Memory Bench 配套方法与评测实验方案：SEAM (Streaming Embodied Agentic Memory)

> **论文定位**：Benchmark 论文 + 配套强方法  
> **方法全称**：**SEAM**（**S**treaming **E**mbodied **A**gentic **M**emory）—— 面向具身实时性约束的极简流式记忆框架（确定性具身预处理 + **单一按需批量放大工具** + 双字段 `memory_note`）+ 训练集驱动的两阶段 **Harness & Playbook 自优化（RSI）** + 下游双条件 VLA 闭环控制。  
> **核心设计原则**：**延迟优先（Latency-First）**。将一切确定性流程下沉到零延迟 Harness 代码，彻底消灭传统 Agent 多轮来回调用的阻塞；把模型“训练”转化为在延迟预算约束下迭代优化 Harness 配置与原子经验库（Playbook）。

---

## 一、问题特征与具身延迟约束

结合 `memory_bench` 任务（`mb000`–`mb007`）与评测协议（`prepare_history` + 闭环 `Q` 执行），方案同时面向**记忆精度**与**具身实时性**五项硬约束：

1. **具身延迟敏感（核心痛点）**：传统 Agent 每段视频或每次 Query 串行调用 4–6 轮工具会造成数十秒决策卡顿，无法满足在线流式吞吐（处理速度需跟上视频流）和极低**首动作延迟（TTFA）**的要求；高频控制环（10–30 Hz）中绝不能阻塞等待 VLM。
2. **多视角 + 本体长流**：输入为 30 FPS 的三视角 RGB（头 720×720 + 双腕 480×480）及 61 维 `observation.state`，其中 85% 以上为无关导航（`B`）与跨房间间隔任务（`I`）。
3. **严格因果边界**：历史流式阶段（`prepare_history`）**严禁读取 Query 指令**；任务无关建库，收到 `Q` 后再检索。
4. **视觉保真与动作落地**：纯文本记忆在同款家具（`mb001/004/007`）和同类双物体（`mb005`）上存在指代歧义；低分拼图又易丢失微小视觉线索（`mb002/003` 开关指示灯）且不能直接喂给 VLA。
5. **瞬态保留与状态更新并存**：需同时支持 `ST` 交互前瞬态保留（`mb002/003`）、`MU` 最新位置覆写（`mb007`）与初始来源保持（`mb006`）。

---

## 二、极简低延迟架构（全系统仅保留 1 个按需工具）

为将延迟压到极限，所有确定性操作（具身过滤、默认拼图生成、Top-$K$ 相关拼图预加载、记忆落盘、原图提取）全部由 **<10ms 的 Harness 代码**完成；VLM **默认单轮直出结果**，仅在视觉细节不足时调用**唯一工具 `inspect_frame`（支持单次批量放大，硬上限 `max_tool_turns = 1`）**。

```mermaid
flowchart LR
    subgraph S1["阶段一：流式建库 (0 轮跳过 / 默认 1 轮, 最多 1 次批量放大)"]
        C["Video Chunk t<br/>(三视角 RGB + 61维本体)"] --> PRE["Harness 零延迟预处理 (<10ms)<br/>1. 具身交互过滤 (夹爪/臂动/底盘)<br/>2. 生成默认带帧号拼图"]
        PRE -->|"纯导航 / 无交互<br/>(0 次 VLM 调用)"| SKIP["直接跳过"]
        PRE -->|"含交互事件"| VLM1["快速 VLM (Fast Tier)<br/>输入: memory_note + 默认拼图"]
        VLM1 -.->|"仅看不清时触发 (≤1 轮)<br/>inspect_frame(批量原图/腕部/crop)"| RAW1[("原始 Chunk 帧")]
        RAW1 -.-> VLM1
        VLM1 -->|"单次 JSON 结构化输出<br/>{keep_frames, note_deltas}"| STORE["Harness 确定性落盘<br/>1. 存拼图卡片 → Visual Store<br/>2. 增量合并 → memory_note"]
    end

    subgraph S2["阶段二：Query 极速规划 (默认 1 轮出动作, 最多 2 轮)"]
        Q["Query 指令 + 初始观测"] --> PREQ["Harness 确定性预检 (<10ms)<br/>按 memory_note 预加载 Top-K 拼图卡片"]
        STORE --> PREQ
        PREQ --> VLM2["Query VLM<br/>输入: Q + 初始观测 + memory_note + Top-K 拼图"]
        VLM2 -.->|"仅细节存疑时触发 (≤1 轮)<br/>inspect_frame(批量原图/腕部/crop)"| RAW2[("原始 TaskHistory")]
        RAW2 -.-> VLM2
        VLM2 -->|"JSON 一次性输出全部有序步骤<br/>[(subtask_1, frame_1), ...]"| PLAN["Subtask Plan + 精确原帧号"]
    end

    subgraph S3["阶段三：VLA 闭环控制 (VLM 完全退出高频环, 0 阻塞)"]
        PLAN --> EXT["Harness 解码无损高清原图<br/>(绝不传拼图给 VLA)"]
        EXT --> VLA["双条件低层 VLA (10–30 Hz)<br/>当前观测 + Subtask + 高清原图锚点"]
        VLA --> ACT["23维双臂移动操作动作"]
    end
```

### 2.1 阶段一：超低延迟流式建库（每段平均 ~0.3–1.1 轮 API）
- **零调用直接过滤**：Harness 读取 61 维 `observation.state`（夹爪开合跳变、底盘停驻时的手臂操作），直接跳过纯导航（`B`）与无交互静止段（**0 次 VLM 调用**）。
- **确定性默认拼图**：对含交互的 Chunk，Harness 按 RSI 优化好的参数（网格大小、交互边界优先抽帧）直接生成 1 张带 `[Fxxxxx]` 帧号水印的拼图，连同最新 `memory_note` 一次性发给**快速档 VLM（Fast Tier，如 Flash/Mini 级模型）**，不继承前序对话（严格 $O(1)$ 上下文）。
- **单次批量放大护栏**：绝大多数 Chunk **1 轮直接返回 JSON `{keep_frames, note_deltas}`**；仅当微小状态看不清时，触发**最多 1 轮**批量 `inspect_frame`（一次拉取 1–2 张高清原图或腕部视角），杜绝多轮拖沓。

### 2.2 阶段二：Query 极速首动作（默认 1 轮，硬上限 ≤2 轮）
- **砍掉 `load_key_collage` 工具往返**：收到 `Q` 指令后，Harness 用 <10ms 的轻量索引匹配（基于 `memory_note` 实体/时间线），直接把 Top-$K$（如 1–3 张）最相关历史拼图卡片 + 完整 `memory_note` + `Q` 初始观测**一次性打包**送入 Query 第 1 轮请求。
- **1 轮直出 Plan（TTFA ≈ 1–2s）**：对于 `mb000 / mb001 / mb004 / mb006 / mb007` 等视觉清晰的场景，**1 次 VLM 调用**即可直接输出全部有序子任务 `[(subtask_1, keyframe_idx_1, camera_1), ...]`；仅对 `mb002/003`（确认微弱指示灯）或 `mb005`（核对碗外观）按需触发 **1 次批量 `inspect_frame`**。

### 2.3 阶段三：零阻塞双条件 VLA 执行与接口对齐（防漂移训练）
- **VLA 吃高清原图，VLM 退出控制环**：Harness 按 `keyframe_idx` 从原始视频解码无损单帧喂给双条件 VLA（当前三视角 + 本体 + 去歧义 Subtask + 独立 Role Embedding 的历史原图锚点）。
- **多步任务无缝切换**：`mb004 / mb005` 等两步任务已在阶段二一次性产出有序子任务列表，执行期仅由轻量非阻塞检查器完成步骤切换，**低层 10–30 Hz 控制全程零 VLM 阻塞**。
- **彻底解决 VLM → VLA 接口漂移（指令措辞漂移 & 关键帧选点漂移）的三重对齐训练**：
  1. **防指令措辞漂移（规范短语法 + 同义改写 + 50% 原始指令 Dropout）**：
     - 约束 VLM 输出极简祈使句（`<动词> <目标物体> <位置/动作>`，禁止长篇自由发挥）；
     - 训练 VLA 时，离线为每个变体子任务生成 20–50 种 LLM 同义改写随机采样；
     - **50% Instruction Dropout**：一半训练步喂 `(去歧义 Subtask + 历史原图)`，另一半直接喂 **`(原始模糊固定 Q 指令 + 历史原图)`**，迫使 VLA 真正学会看历史视觉锚点做跨时间视觉对应，对文本措辞抖动高度鲁棒。
  2. **防关键帧选点漂移（有效窗口随机采样 Temporal Jitter）**：
     - 训练集不死板绑定单一固定帧（如 `K` 第 0 帧），而是在 `K` 片段内标出 2–5 秒的**有效清晰视觉窗口 `[t_start, t_end]`**（目标物体与目标位置清晰可见、无遮挡），训练时每 step 在窗口内随机抽帧；Agent Prompt 同步采用相同选帧语义，使 VLA 对 ±2 秒选帧偏移完全鲁棒。
  3. **终极对齐（On-Policy Agent 输出回灌混合训练）**：
     - 待高层 `SEAM` 通过 RSI 收敛后，在训练集上跑一遍 `SEAM` 并保留预测正确的真实 `(subtask, keyframe_idx)` 输出，与上述窗口随机采样数据按比例（如 50% + 50%）混合微调 VLA，彻底抹平 Train-Test 分布差。

---

## 三、极简接口：唯一按需工具 + 双字段 Memory Note

### 3.1 唯一工具与确定性接口

| 组件 | 类型 | 接口与约束 | 延迟优势 |
|---|---|---|---|
| **前置过滤 + 拼图生成** | Harness 确定性代码 | 根据 `harness_config` 执行运动过滤与交互边界抽帧拼图（带 `[Fxxxxx]` 水印） | <10ms，省去每段 2 轮工具调用 |
| **Top-$K$ 拼图预加载** | Harness 确定性代码 | Query 入口自动按 `memory_note` 挂载最相关 1–3 张拼图卡片 | <10ms，砍掉 `load_key_collage` 往返 |
| **`inspect_frame(requests)`** | **唯一按需工具** | `requests=[{frame_idx, cameras, crop_box}, ...]`，支持**单次批量**拉取高清原图/双腕/局部放大；硬上限 **`max_tool_turns = 1`** | 看不清时 1 轮补齐全部细节，封死延迟上限 |
| **Structured JSON Output** | 统一返回协议 | Chunk 期输出 `{keep_frames, note_deltas}`；Query 期输出 `{steps: [{subtask, keyframe_idx, camera}, ...]}` | 无需额外 `save/update/submit` 工具调用 |

### 3.2 双字段 `memory_note`（增量 Delta 更新，防 Context Collapse）
维护轻量 JSON 实体表（由 Harness 根据 VLM 返回的 `note_deltas` 做增量合并，**禁止每段整篇重写**）：
- **`origin_state / initial_location`（只写不覆写，附 `origin_frame_idx`）**：锁定 `mb002/003` 初始开关状态与 `mb001/004/006` 最初来源；
- **`current_state / latest_location`（随新事件更新，附 `latest_frame_idx`）**：跟踪 `mb000/007` 最新藏放位置；
- **`chunk_ids`**：绑定外部 Visual Memory Store 中的拼图卡片编号，供 Query 入口零延迟预加载。

---

## 四、延迟感知的两阶段 Harness & Playbook 自优化（RSI）

借鉴 `Meta-Harness`（按需读原始 Trace）、`ACE`（原子 Playbook Delta 更新防坍缩）与 `GEPA`（Pareto 前沿演化），对高层代理的“训练”通过**内外双循环**在训练集上优化 **配置参数 + 原子经验条目**，**不重写大段工程代码、不更新 VLM 权重**。

### 4.1 三层资产与两阶段解耦优化（防信用分配混乱与走捷径）

| 阶段 | 优化资产 | 内容与边界 | 生效时机 |
|---|---|---|---|
| **Stage A**<br/>产出 `SEAM-General` | **Layer 1：Harness 配置与策略参数**<br/>**Layer 2：General Playbook（原子条目）** | **L1**：chunk 长度、运动过滤阈值、拼图网格与抽帧权重、Top-$K$ 预加载数、放大触发预算；<br/>**L2**：带 ID 的通用经验条目（`[G01]...`，何时放大/切双腕、如何区分 `origin/current`），**静态拦截所有任务/物体/房间词** | **全流程（Phase 1 + Phase 2）**；100% 通用，直接用于 **LOTO 未见任务泛化** |
| **Stage B**<br/>产出 `SEAM-Adapted` | **Layer 3：Per-Task Playbook（原子条目）**<br/>*(冻结 Layer 1 + 2)* | 针对具体 Query 指令蒸馏的 2–4 条精炼速查经验（减少试错与无效放大，进一步压低 TTFA） | **仅限 Phase 2（收到 Query 后）**检索加载，严禁在 Phase 1 偷看 |

### 4.2 内外双循环 RSI 流程（带原始 Trace 钻取与延迟惩罚）

```mermaid
flowchart TB
    subgraph INNER["内循环：Rollout Worker（严格 O(1) 上下文打断，与测试 100% 一致）"]
        MB["Mini-Batch 训练轨迹 (B = 8~16 条)"] --> R["并发独立跑 O(1) 流式推理"]
        R --> LOG["输出: 1. 批量概览表 (胜负/TTFA/Token)<br/>2. 原始失败日志 (实际抽帧/本体值/原始输出)"]
    end

    subgraph OUTER["外循环：Meta-Optimizer（跨轨迹全局可见 + 原子 Delta 更新）"]
        LOG --> OPT["Meta-Optimizer Agent<br/>先看概览表 + 演化账本，按需读原始失败日志定位根因"]
        LEDGER[("Evolution Ledger + Pareto Archive<br/>记录 v0→vk 改动与 精度-延迟 前沿")] --> OPT
        OPT --> PATCH["输出受限原子 Patch<br/>Stage A: harness_config + L2 Delta (ADD/REFINE/DEL)<br/>Stage B: L3 Task Playbook Delta (冻结 L1+L2)"]
        PATCH --> GUARD["静态反作弊检查 (L1/L2 禁任务词)"]
        GUARD --> VAL["独立 Validation Split 离线 Proxy 评估<br/>Acc + KeyframeHit - β·TTFA - γ·StreamLatency"]
        VAL -->|"进入 Pareto 前沿 / 提分: Accept"| COMMIT["提交并写入账本"]
        VAL -->|"未提升: Revert"| REVERT["回滚并记录教训"]
        COMMIT & REVERT --> LEDGER
    end
```

- **延迟是一等公民**：离线代理目标函数直接惩罚 **TTFA** 与 **流式总耗时**，迫使 RSI 自动学会“在安全的前提下尽量少调 `inspect_frame`、尽量跳过无关 Chunk”，而不是靠堆算力刷分：
  $$\text{ProxyScore} = \text{MemoryAnswerAcc} + \alpha \cdot \text{KeyframeHitRate@K} - \beta \cdot \text{TTFA} - \gamma \cdot \text{StreamingLatency}$$
- **防 Context Collapse**：Playbook 严格采用 `ACE` 风格的原子条目 Delta（`ADD / REFINE / DELETE`），绝不整篇重写。
- **可追溯根因**：借鉴 `Meta-Harness`，外循环不仅看批量失败概览，还可按需打开具体失败轨迹的原始采样帧清单与本体数值日志，精准定位是“过滤阈值过高漏帧”还是“未放大导致误判”。
- **闭环验证**：RSI 全程在离线 Proxy 上秒级迭代，收敛后仅对关键版本（`v0`、`SEAM-General`、`SEAM-Adapted`）跑完整 **Isaac Sim + VLA 闭环仿真**。

---

## 五、方法与 `mb000`–`mb007` 任务难点及延迟开销映射

| 任务编号 | 类别 | 核心难点 | 本方案机制 | Query 预期轮数 |
|---|---|---|---|---|
| `mb000` | `SP · L1` | 冰箱/微波炉隐藏存放 | 交互过滤锁存奶 Chunk，`current_location` 直出电器 | **1 轮** |
| `mb001` | `SP · L1` | 同排四同款书架归还 | 预加载拼图锁帧，提取高清原图喂 VLA 定位 | **1 轮** |
| `mb002` | `ST · L1` | 手电筒原开关态（搬后关） | `origin_state` 保初态，必要时 1 次批量 `inspect_frame` 确认 | **1–2 轮** |
| `mb003` | `ST · L1` | 收音机原开关态 + 条件路由 | 批量 `inspect_frame` 放大开关指示标记，`origin_state` 决策 | **1–2 轮** |
| `mb004` | `MI · L2` | 杯子/纸巾盒双来源整合 | 单轮输出 2 步有序计划，执行期 VLA 零阻塞切换 | **1 轮** |
| `mb005` | `MI · L2` | 吧台双碗外观 + 砧板来源 | 批量 `inspect_frame` 查腕部原图辨碗，高清锚点喂 VLA | **1–2 轮** |
| `mb006` | `MU · L2` | 搬盒后归还最初床头柜 | 双字段保留 $t_1$ `origin_location`，不被 $t_2$ 搬盒覆盖 | **1 轮** |
| `mb007` | `MU · L2` | 三同款吊柜两次转移取最新 | `current_location` 覆写至 $t_2$，输出最新柜高清原图 | **1 轮** |

---

## 六、诊断型 Baseline 阶梯与核心消融设计

### 6.1 主对比实验（固定同一 VLM 与同一低层 VLA）

| 级别 | 方法 | 说明 | 诊断意义 |
|---|---|---|---|
| 1 | **Memoryless VLA** | 仅当前观测 + 原始模糊 `Q` 指令 | **下界与捷径检验**：验证 Bench 无泄漏 |
| 2 | **Frontier VLM (Uniform Frames) + VLA** | 整段历史均匀抽 $N$ 帧一次性输入 | **被动长视频基线**：暴露被 `I/B` 稀释、漏瞬态与长程 TTFA 爆炸 |
| 3 | **Generic Coding / ReAct Harness (Same VLM) + VLA** | 通用操作/编程 Agent Harness（如 Codex / 开源 Python ReAct）调同一前沿模型 | **通用 Harness 强基线**：直接证明在**同一底座模型**下，本方法在准确率与延迟（TTFA/RTF）上全面超越通用 Harness |
| 4 | **SEAM (Text-Only Note) + VLA** | 保留流式 Note，去掉拼图与原图锚点 | **暴露语言瓶颈**：`mb001/004/005/007` 视觉定位与双碗区分掉点 |
| 5 | **SEAM (Hand-crafted `v0`) + VLA** | 人工初版配置 + 拼图 + 批量放大 + Note | 验证极简低延迟流式架构本身的有效性 |
| 6a | **SEAM-General (Stage A: L1+L2) + VLA** | 零任务专项经验（同时报 **In-Task** 与 **Unseen-Task LOTO**） | **核心通用方法**：证明延迟感知 RSI 学到通用具身记忆策略 |
| 6b | **SEAM-Adapted (Stage B: L1+L2+L3) + VLA** | 冻结 L1+L2 后在 Query 期叠加分任务经验库 | **完全适配版**：量化专项经验对准确率与 TTFA 的额外收益 |
| 7 | **Oracle Memory VLA** | 真值去歧义指令 + 真值高清原图 | **上界与误差解耦**：区分“记忆失败”与“底层操控失败” |

> **核心可视化图**：在固定同一 Frontier VLM 下绘制 **Accuracy vs. TTFA / Total Latency 散点图**（对比 `Uniform Frames`、`Generic Coding/ReAct Harness`、`SEAM v0`、`SEAM-General`、`SEAM-Adapted`），直观呈现本方法占据左上角“又快又准”的 Pareto 优势。

### 6.2 核心消融实验

| 消融项 | 改动方式 | 验证结论 |
|---|---|---|
| **w/o `inspect_frame` 放大工具** | 仅看拼图，禁止拉高清原图/双腕图 | 验证单次按需放大对 `mb002/003/005` 的精度收益与极低延迟代价 |
| **w/o 视觉原图锚点（传 VLA）** | VLA 仅收文本，或直接喂拼图裁剪图 | 验证高清原图锚点对底层 VLA 空间与物体匹配的必要性 |
| **w/o 具身零延迟过滤** | 关闭 `observation.state` 过滤，每段全送 VLM | 量化具身前置过滤在流式延迟与 API 成本上的大幅收益 |
| **w/o 双字段 Note Schema** | 改为自由文本重写 `memory_note` | 验证增量双字段对 `mb006/007` 抗遗忘与覆写冲突的作用 |
| **多工具多轮 vs. 极简 1 工具** | 将前置拼图/预加载/落盘改为 Agent 多轮工具调用 | 直接对比**总延迟、TTFA 与成功率**，验证延迟优先架构的优势 |
| **RSI 解耦消融（v0 / L1 / L1+L2 / L1+L2+L3）** | 逐层叠加配置、通用经验、专项经验及延迟惩罚项 | 拆解每层优化的贡献，并给出**精度-延迟 Pareto 曲线** |

---

## 七、三维评测指标、Scaling 实验与落地路线

### 7.1 三维诊断指标（零新遥操成本）
1. **闭环任务指标**：成功率（`SR`）与进度分（`Q-score`）；
2. **记忆决策准确率（Memory Choice Accuracy）**：首次开电器/开柜/选碗/前往目标家具的正确率，防止穷举试错；
3. **具身实时性与成本指标**：**Query 首动作延迟（TTFA）**、**流式处理实时率（RTF = Chunk 处理耗时 / Chunk 真实时长）**、执行期阻塞时间（目标为 0）与单条 Episode 总 Token 成本。

### 7.2 长程扩展曲线（Horizon Scaling Curve）
复用现有拼接管线构造 `0I → 1I → 2I → 4I+`（15–30 分钟+）序列，对比 `Uniform Frames` 与 `SEAM-General / Adapted` 的 **SR、TTFA 与 RTF 曲线**，验证在超长历史下本方案依然保持近乎恒定的低 TTFA 与高成功率。

### 7.3 分阶段实施路线
1. **阶段 1（基线与上下界）**：跑通 `Memoryless VLA`、`Generic Coding/ReAct Harness (Same VLM)` 与 `Oracle Memory VLA`，在评测器中接入 `Memory Choice Accuracy`、`TTFA`、`RTF` 与 Token 统计。
2. **阶段 2（2 任务接口冒烟验证 —— 先跑通再全量铺开）**：
   - 先挑 2 个代表性任务（**视觉歧义**：`mb001` 或 `mb005`；**状态分支**：`mb002`）微调双条件 VLA（带窗口随机采样 + 改写增强 + 50% Instruction Dropout）；
   - 固定同一 VLA 对比三组输入：① `Oracle 固定帧 + 规范指令`、② `Oracle 窗口随机帧 + 改写指令`、③ `SEAM 实际输出`，确认 VLM→VLA 接口损耗可控后再扩至全部 8 任务。
3. **阶段 3（极简低延迟 Harness `v0` 与两阶段 RSI 优化）**：搭建隔离内循环 + 原始日志钻取外循环 + 静态反作弊检查，先跑 Stage A 产出 `SEAM-General`（含 LOTO 验证），再冻结 L1+L2 跑 Stage B 产出 `SEAM-Adapted`；并用收敛版 `SEAM` 在训练集上的输出回灌微调全量双条件 VLA。
4. **阶段 4（全量闭环消融与长程 Scaling）**：补齐全部主对比（含 Accuracy-TTFA 散点图）、多工具 vs. 极简 1 工具延迟消融及 `0I → 4I+` 扩展曲线。

---

## 八、核心参考文献与开源参考仓库

### 1. Harness 自优化（Meta-Harness / RSI）
- **Meta-Harness**：*Meta-Harness: End-to-End Optimization of Model Harnesses*（Yoonho Lee, Omar Khattab, Chelsea Finn 等，Stanford / MIT，arXiv:2603.28052）｜Repo: `stanford-iris-lab/meta-harness`
- **Agent Harness Optimizer (AHO)**｜Repo: `airbnb/agent-harness-optimizer`
- **Self-Harness**：*Self-Harness: Harnesses That Improve Themselves*（Hangfan Zhang 等，arXiv:2606.09498）
- **Harness²**（Google Research）｜Repo: `google-research/harness2`
- **奠基工作**：ADAS（`ShengranHu/ADAS`, arXiv:2408.08435）、AFlow（`FoundationAgents/AFlow`, ICLR Oral）、Darwin Gödel Machine（`jennyzzt/dgm`）

### 2. 反思式 Prompt / 原子 Playbook 演化
- **ACE**：*Agentic Context Engineering: Evolving Contexts for Self-Improving Language Models*（Qizheng Zhang, James Zou 等，Stanford，ICLR 2026）｜Repo: `ace-agent/ace`
- **GEPA**：*GEPA: Reflective Prompt Evolution Can Outperform Reinforcement Learning*（Lakshya A. Agrawal 等，ICLR 2026 Oral）｜Repo: `gepa-ai/gepa`（已集成至 `dspy.GEPA`）
- **OpenEvolve**｜Repo: `algorithmicsuperintelligence/openevolve`

### 3. 流式长视频与 Agentic 视觉工具记忆
- **Visual Agentic Memory (VAM)**：*Enabling Online Long Video Understanding via Online Indexing, Hierarchical Memory, and Agentic Retrieval*｜Repo: `yiliu-li/Visual-Agentic-Memory`
- **LongVT**：*LongVT: Incentivizing "Thinking with Long Videos" via Native Tool Calling*（arXiv:2511.20785）｜Repo: `EvolvingLMMs-Lab/LongVT`
