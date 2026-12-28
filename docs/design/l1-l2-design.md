# 回听语义管线：L1 场景分段与 L2 结构化抽取设计

- **文档状态**：设计草案（待拍板 / 供 P1 验收对齐）
- **日期**：2026-11-29
- **适用仓库**：Omarchy 顶栏插件仓库（独立仓库，不在本仓内）
- **上游输入**：移动管线简报（早期工作记录，未收入本仓库）、Omarchy 顶栏插件仓库 `bin/` 与 `qml/` 现实现状、上游 `screenpipe/screenpipe` 接口核查、Codex L0 实机摸底（`l0-recon-20261129.md`）
- **配套专项设计（L1 全线闭环）**：
  - [media-consumption-design.md](media-consumption-design.md)（音视频消费降噪隔离、4 条入路与边看边口述批注）
  - [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md)（会议/通话/线下交谈、背靠背切分与独自口述/背景噪音边界）
  - [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)（说话人解析与 53% `speaker=null` 降级、屏幕上下文双适配器与隐私脱敏）
  - [l1-segmentation-engine-spec.md](l1-segmentation-engine-spec.md)（切分与归类 5 阶段引擎算法、Stage 1B 协议、防抖与 `scene_id` IoU 继承）
  - [l1-runtime-storage-multidevice-spec.md](l1-runtime-storage-multidevice-spec.md)（状态机、WIN SQLite DDL、算力让路、人工覆盖回放、读写分离桥接与 P2 多端预留）
- **范围边界**：
  - **本轮聚焦**：L1 场景分段、L2 结构化抽取、L1↔L2 数据合同与缓存键、回听 UI 最小交互原则、L2→热词闭环、公司级合规对 Schema 的影响、方案对比与拍板项。
  - **显式排除**：不深挖 L0 转写清洗的 `server.py` 内部实现（另由 Codex 摸底，本文仅定义 L0→L1 所需最小输入合同）；不展开 L3 跨天聚合实现（本文仅预留输出边界与脱敏门禁）；不改业务代码、不写 QML。

> **事实标注约定**：本文所有关键前提与接口事实均标注来源等级：
> - **`[已确认]`**：已在插件仓库代码、移动管线简报（未收入本仓库）或上游 `screenpipe/screenpipe` 源码中直接核实。
> - **`[未验证猜测]`**：基于工程经验或间接线索的推断，需 Codex L0 摸底或 WIN 实机探测验证。
> - **`[查不到]`**：当前代码与公开资料中不存在，必须由业务/用户拍板或现场实测确认。

---

## 0. 端到端分层定位总览

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ 多端采集（Screenpipe WIN / 笔记本 / 手机 / 录音笔 / 会议导入）                │
└──────────────────────────────────┬─────────────────────────────────────────┘
                                   ▼（统一时间线自建，不写回 Screenpipe DB）
┌────────────────────────────────────────────────────────────────────────────┐
│ L0 统一时间线与转写清洗（Codex 摸底范围）                                     │
│ 产出：规范化句流 Utterance（句级时间戳、通道、设备、说话人引用、情绪/事件/语种）  │
└──────────────────────────────────┬─────────────────────────────────────────┘
                                   ▼（WIN 本地计算，按需/封口增量触发）
┌────────────────────────────────────────────────────────────────────────────┐
│ L1 场景分段（本文重点）                                                      │
│ 职责：回声去噪 → 硬/软边界切分 → 场景归类 → 生命周期管理（open / sealed）      │
│ 产出：Scene（独立于底层物理 run/chunk，保留回放映射）                         │
└──────────────────────────────────┬─────────────────────────────────────────┘
                                   ▼（L1→L2 数据合同 + 单场景版本化缓存键）
┌────────────────────────────────────────────────────────────────────────────┐
│ L2 结构化抽取（本文重点）                                                    │
│ 职责：按场景类型分流 → 受控 JSON 抽取 → 确定性证据回填 → 复合置信度 → 人工覆盖  │
│ 产出：可查询结构（标题/要点/参与者/决定/承诺/待办/未决问题/实体）               │
└──────────────┬───────────────────────────┬───────────────────────┬─────────┘
               │                           │                       │
               ▼                           ▼                       ▼
     回听 UI（Omarchy 只读缓存）   热词反馈闭环（分级审批）    L3 跨天聚合接口边界
     场景卡 / 要点抽屉 / 点证跳播  L0 可逆词典 + vocabularyWords 仅导出脱敏派生物
```

**核心架构原则**：
1. **语义场景与物理播放解耦**：`bin/recall_bridge.py` 现有 `run` / `chunk` / `plan_mix` 保留给音频解码与两路混播`[已确认]`；L1 `Scene` 是叠加在统一时间线上的语义索引层，通过时间区间与 `source_refs` 映射回可播音轨，不破坏现有混播与离线缓存机制。
2. **Screenpipe 仅为采集适配器之一**：L1/L2 的全部表结构与主键不绑定 Screenpipe 内部自增 `chunk_id` 或 mp4 文件名格式，确保 P2 接入移动端 `recall-ingest`（经 Tailscale 回传）时零表结构重写。
3. **WIN 本地算力护栏**：原始音频与转写全文仅在 WIN 本地跑 L0/L1/L2`[已确认]`，推理任务必须异步低优先级排队，禁止与 Screenpipe 实时录音/转写争抢资源导致录音中断（参考最近修复 `10b8dc6` 暴露的编码卡死风险`[已确认]`）。

---

## 1. 阻塞项与未决假设

### 1.1 强阻塞项（P1 编码启动前必须消解）

| 编号 | 阻塞项 | 现状与依据 | 阻塞影响 | 解除方式 |
|---|---|---|---|---|
| **B1** | **L0 → L1 句级输入合同待冻结** | `[已确认]` Codex L0 摸底（`l0-recon-20261129.md`）已证实：WIN Screenpipe 为 `0.4.58`，SenseVoice `server.py` 每 28s 切片产出 token 起点与切片单值 `lang/emotion/event`，但 `server.py` 与 Screenpipe `openai-compatible` 两处丢弃；且实测存在 60s/90s 延后合批 MP4，样本轨比 `input/output = 5250/12`。`[未验证猜测]` L0 落地路径（sidecar vs 改 Screenpipe）尚待用户拍板。 | 影响 L1 真实语音静默间隔、28s 切片事件聚合、以及 L2 证据精确跳播与长文件定位。 | 见第 4.1 节「L0→L1 最小预期合同」；L0 未就绪时按 `ts_precision = "chunk_approx"` 降级启动，音频入路按 [media-consumption-design.md](media-consumption-design.md) 兼容 `mic` 独占。 |
| **B2** | **WIN 本地语义模型吞吐与约束解码未实测** | `[已确认]` Codex 探针证实 WIN 8080 端口运行 `inkling-2-mini` 且带 API key 鉴权。`[查不到]` 实际有效上下文长度、JSON Schema / GBNF 约束解码支持度、与 SenseVoice 同机共存时的显存占用与吞吐。 | 决定 L2 单次上下文窗口上限、长会切窗大小、以及是否需要重试修复逻辑。 | 在 WIN 上带合法凭证用 3 段真实/模拟录音文本做 10 分钟基准摸底（测显存峰值、JSON 合法率、单小时文本耗时）。 |
| **B3** | **WIN 侧屏幕上下文适配器待部署确认** | `[已确认]` Screenpipe 上游 `frames` 表提供 `(timestamp, app_name, window_name, browser_url, focused)`，但依赖视觉录制开关且无法检测失焦后的存活会议窗。已确定优先采用「独立超轻量 Win32 窗口探针（零截图/零 OCR，支持后台存活会议窗检测）」为主路径、Screenpipe `frames` 元数据为备选路径（详见 [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)）。 | 决定 P1 是否引入轻量 Win32 窗口探针以精准检测钉钉/飞书切屏存活与媒体来源。 | 已完成双适配器与脱敏规范设计；**且设计保证零屏幕信号时 L1 完整降级可用**。 |
| **B4** | **WIN 侧 Recall 语义存储与调度入口（已定案）** | `[已确认]` 方向明确「不往 Screenpipe DB 塞外来音频」；已定案在 WIN 独立维护 `<数据目录>\recall.db`（SQLite WAL 模式）+ 单槽位低优先级异步 worker，并与只读 `recall_win.js` 物理分离写入口 `recall_win_mutate.js`（详见 [l1-runtime-storage-multidevice-spec.md](l1-runtime-storage-multidevice-spec.md)）。 | 决定 L1/L2 缓存落盘位置、`recall_win.js` 扩展协议、以及 P2 移动端写入接口。 | 已拍板并落完 SQLite DDL 与运行时规格（第 9 节问题 1 已决）。 |

### 1.2 未决假设清单（附标注与降级策略）

| 编号 | 假设内容 | 状态标注 | 本设计采用的默认值 | 若假设不成立的降级方案 |
|---|---|---|---|---|
| A1 | `mic` 通道多数时间为机主本人，但线下会议室或外放场景会混入他人声音或系统声回声；且上游 `identify_gate.rs` 存在 `<1s Skip / 1-2s MatchOnly` 门禁（实测 53% 行 `speaker=null`），Windows 通信设备 `eCommunications` 分流可导致单侧通话 | `[已确认]`（上游源码与实机样本） | 不将 `lane == "mic"` 写死为“我”；采用统一 `speaker_ref` + `spk:self` 冷启动标定 + 三级 `speaker=null` 降级与覆盖率衰减（详见 [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)） | 若声纹不可用，仅在单声道 `mic` + 单说话人模式下弱标 `is_self = true (conf=0.7)`；L2 涉及空/插值说话人归责强制降为 `confirm` |
| A2 | Screenpipe `vocabularyWords` 在 `OpenAICompatible` 引擎下会通过 multipart `prompt`/`context` 传给 `server.py`，且会在客户端做字面子串替换 | `[已确认]`（上游源码）/`[未验证猜测]`（WIN `server.py` 是否消费 `prompt`） | 同步适配器支持 Screenpipe `vocabularyWords`，但默认不依赖 `server.py` 必须消费 `prompt`，同时在 L0 建可逆纠错词典 | 若 `server.py` 忽略 `prompt`，热词在 L0 可逆纠错层仍生效；待 L0 改造后叠加生效 |
| A3 | 修改 Screenpipe `store.bin` 中的 `vocabularyWords` 后可能需要重启 Screenpipe 或通过特定接口才能热生效 | `[未验证猜测]` | 热词写回适配器默认采用“生成建议包 / 原子安全写 + 标记 `pending_restart`”，不强杀运行中的 Screenpipe | 实测若支持热重载则直接切为即时生效 |
| A4 | 现有 `recall_bridge.py` 仅查近 30 天本地缓存、单次 SSH 不复用 ControlMaster（0.3–1s） | `[已确认]`（代码与注释） | L1/L2 结果随 `op: "day"` 批量打包返回（按天一次往返），不按每个场景单独发 SSH 请求 | 若单天 JSON 过大（>2MB），将 `day` 拆成 `day_index`（含 L1 场景卡与 L2 摘要）和按需加载完整 L2 证据 |
| A5 | 公司级合规要求（告知口径、分级保留天数、批准云模型清单）尚未提供正式条款 | `[查不到]` | P1 即在 Schema 中完整建模治理字段，运行时默认 `personal` 档（本地无阻、外发硬锁） | 明确公司制度后仅改策略配置文件，无需迁移历史数据库 |
| A6 | 移动端（P2/P3）回传音频无 Screenpipe 屏幕上下文，且可能与 WIN 桌面同时录到同一场会议 | `[未验证猜测]` | L1 将屏幕上下文设为可选信号，并引入跨设备重叠归并（主轨+辅轨）机制 | P1 先单设备运行，数据结构预留 `device_id` 与 `track_role` |

---

## 2. L1 场景分段设计

### 2.1 为什么现有 `run` / `item` 不足以充当场景

`[已确认]` `bin/recall_bridge.py` 当前分段纯属**物理时间拼接**：单路音频块间隔 ≤ `MERGE_MS`（60 秒）连成 `run`，两路时间重叠的 `run` 经 `merge_items()` 合并为一张卡（`item`），卡片标题取第一句 `len >= 2` 的转写前 80 字。这种机制在真实办公场景下有三类硬伤：
1. **过度合并**：`mic` 持续采集办公室环境噪或背靠背连开两场会（中间仅停顿 30 秒），会被揉成一张跨越多小时的大卡。
2. **过度切碎**：一场 45 分钟会议中途大家静默看共享文档 90 秒，因超过 `60s` 被劈成多张毫无关联的卡片。
3. **语义盲区**：播客、网课、新闻、电影（参考 `bin/recall_demo.py` 中已有演示语料类型`[已确认]`）与真实会议/通话外观无异；若直接送入 L2，会把播客主播或课程讲师的话错抽成用户的“待办/承诺”。

因此，L1 的目标是：**基于多源弱信号把连续时间线切分为人类心智里的“一件事（Scene）”，并分类路由给 L2**。

### 2.2 输入信号体系（分级与降级）

L1 采用三层信号输入，保证**仅靠第 1 层（纯音频转写）也能独立工作**，第 2、3 层用于显著提高边界精度与分类准确度：

| 信号层 | 信号项 | 字段/特征来源 | 适用采集端 | 缺失时降级行为 |
|---|---|---|---|---|
| **L1-Core（必需）** | 句级语音流与真实静默间隔 | L0 `utterances[]`：`start_ms, end_ms, text_clean, channel (mic/sys/mixed/imported), device_id`；真实语音间隔 `gap_ms = next.start_ms - prev.end_ms` | 全端（WIN / 手机 / 录音笔） | 无（L0 未就绪时暂退化为 30s 块时间戳） |
| **L1-Core（必需）** | 双路交互与回声特征 | `mic` 与 `sys` 交替发言率 `turn_rate`、单路占比、时间重叠度、以及 `mic`↔`sys` 文本相似度（回声检测） | WIN 双路（单路端跳过交互比） | 单路设备（如手机/线下麦）降级为说话人交替 + 声学特征 |
| **L1-Core（推荐）** | 声学事件与语种 | L0 保留的 SenseVoice 标签：`audio_events`（`Music/BGM/Applause/Laughter`）、`emotion`、`lang` | SenseVoice 管线 | 缺失时跳过声学加权，不影响切分主流程 |
| **L1-Enrich（增强）** | 说话人聚类轨迹 | `speaker_ref`（稳定聚类 ID，非显示名）、`speaker_confidence`、`speaker_provisional`、前后滑窗说话人集合 Jaccard 重叠度 | Screenpipe / 带 diarization 的 L0 | 缺失或低置信（<0.5）时权重自动降为 0 |
| **L1-Enrich（增强）** | 轻量屏幕上下文轨迹 | 桌面窗口焦点段：`(start_ms, end_ms, app_name, window_title, browser_domain, is_focused)`，**不拉全屏 OCR 正文** | WIN Screenpipe（仅当视觉开启） | 移动端或视觉关闭时 `screen_context = null`，置信度微降 0.05–0.10 |
| **L1-Prior（可选预留）** | 设备切换 / 日程 / 手动锚点 | `device_id` 切换、用户手动 split/merge、未来日历事件（P3） | 全端 / P3 扩展 | 无则忽略 |

### 2.3 切分规则（前置去噪 + 硬边界 + 软边界打分 + 轻量语义复核）

#### 步骤 0：回声与媒体前置去噪（Echo Guard）
- **问题**：桌面未开启或失效 AEC 时，音箱播放的视频/播客/对方语音（`sys`）会漏进麦克风（`mic`），造成“伪双路对话”。
- **规则**：对任意 `mic` 句，扫描 `[start_ms - 3000, end_ms + 3000]` 内的 `sys` 句；若去标点后的字符级 bigram Jaccard 相似度（或归一化编辑相似度）`>= 0.75`，将该 `mic` 句标记为 `flags: ["probable_echo"]`。
- **效果**：该句在 L1 的交互计算、字数统计与 L2 抽取输入中默认忽略，但仍保留在 L0 原文里供回放排查。

#### 步骤 1：确定性硬边界（Hard Split，无条件切分）
满足以下任一条件立即切分：
1. **长静默断层**：相邻两条非回声有效语音的间隔 `gap_ms >= T_HARD_GAP`。
   - 默认 `T_HARD_GAP = 300_000 ms`（5 分钟）；
   - 若屏幕上下文显示同一会议 App 窗口仍存活（即使不在最前台），放宽至 `480_000 ms`（8 分钟），容忍中场静默看文档或短暂休息。
2. **物理采集源硬切换**：无时间重叠的不同 `device_id` 之间（如从 WIN 桌面切到手机录音）。
3. **人工显式分割点**：用户在 UI 手动执行过“从此处拆分为新场景”（优先级最高，不可被自动重算抹掉）。

> **明确不作为硬边界的条件**：
> - **不按 00:00 跨自然日硬切**（夜谈/跨日线上会保持完整，见 2.5 节）。
> - **不按 Screenpipe `MERGE_MS = 60s` 硬切**（消除短停顿碎片）。
> - **不按前台焦点切离会议软件硬切**（开会时切到 IDE/文档/浏览器属常态）。

#### 步骤 2：多信号软边界打分（Soft Boundary Scoring）
对硬边界切出的每个大块，扫描内部满足 `gap_ms >= 20_000 ms`（或事件变化点）的位置，计算候选边界分 `S ∈ [0, 1]`（累加截断至 1.0）：

| 信号维度 | 触发条件 | 权重贡献 | 防误判保护（Hysteresis） |
|---|---|---|---|
| **静默时长** | `60s <= gap < 120s` → +0.15；`120s <= gap < 210s` → +0.30；`210s <= gap < 300s` → +0.45 | 0.15–0.45 | 活跃会议窗口存活时，静默权重统一打 0.6 折 |
| **交互模式跃迁** | 前后 ≥60s 窗口内，模式在「双路交替 (`mic+sys`)」「纯 `sys`」「纯 `mic`」三者间切换 | +0.35 | 新模式必须稳定持续 ≥60s，防止听播客时自言自语 5 秒或开会中对方长篇发言 2 分钟被误切 |
| **会议/媒体窗口生命周期** | 会议 App 窗口出现/标题变化/彻底关闭（非仅失焦）；或媒体播放窗口起止 | +0.40 | 仅看“窗口/进程存在性变化或会议标题变更”，**忽略单纯切屏失焦**；关闭后需伴随 `sys` 停声 ≥60s 才计结束 |
| **说话人集合突变** | 前后各 2 分钟滑窗的 `speaker_ref` 集合 Jaccard < 0.25，且两侧平均 `speaker_confidence >= 0.6` | +0.30 | 说话人置信度不足或均为 `provisional` 时不计分 |
| **语种 / 声学突变** | 语种从全中文切全英文（或反之）且持续 ≥60s；或持续 `Music/BGM` 与人声段切换 | +0.20 | 忽略单句中英夹杂（code-switching） |

- `S < 0.45`：不切。
- `0.45 <= S < 0.75`：记为**候选软边界**，交 Stage 1B 本地小模型做语义复核。
- `S >= 0.75`：强软边界，直接切分（仅当切分后某侧不足 30 秒时再做反碎片复核）。
- **背靠背会议兜底扫描**：若某连续段持续超过 **35 分钟** 且内部未触发任何切分，按每 10 分钟窗口检查话题/窗口标题变化，送 Stage 1B 判断是否存在无缝衔接的背靠背会议切点。

#### 步骤 3：Stage 1B 轻量本地 LLM 边界精修与分类复核
- **触发原则（条件触发，非全量扫）**：仅对以下 3 种情况调用 WIN 本地小模型（每次仅送边界前后各 6–8 句精简上下文，约 400–800 tokens）：
  1. 存在 `0.45 <= S < 0.75` 的候选软边界 → 判定 `same_scene: bool`（是否同一场活动/会话）；
  2. 超长连续段（>35 分钟）的背靠背会议探测 → 给出最可能的切点行号或 `none`；
  3. 规则分类置信度 `< 0.80`（典型如单路 `mic` 无法确定是独自口述还是线下两人交谈）→ 判定 `scene_type`。
- **反碎片吸收规则**：
  - 有效语音时长 `< 15s` 且句数 `< 2` 的碎片：
    - 若不含明确意图词（提醒/待办/日期/人名）且紧邻主场景（< 60s）→ 吸收或归为 `ambient_noise`；
    - 若是高价值短口述（如 8 秒：“记一下周五前把报价单发赵总”）→ 保留为独立 `solo_memo`。

### 2.4 场景类型枚举（`scene_type`）与 L2 路由策略

共定义 **7 个互斥枚举**（对齐 brief 四大类并补齐真实办公中的媒体消费与线下交谈场景，覆盖 `bin/recall_demo.py` 中出现的全部语料形态`[已确认]`；详细判定树与边界见 [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md) 与 [media-consumption-design.md](media-consumption-design.md)）：

| `scene_type` | 中文名 | 典型信号画像 | 默认 L2 路由策略 |
|---|---|---|---|
| `meeting` | 多人会议 | 线上会议 App 存在 + `mic+sys` 多人交替；或单路 `mic`/移动端含 ≥3 说话人的正式议程讨论 | **全量 L2**（标题/要点/参与者/决定/承诺/待办/问题/实体） |
| `call` | 一对一通话 | `mic+sys` 双向高频交替且主要为 2 个说话人（钉钉/微信语音/电话/客户沟通） | **全量 L2**（重点捕捉双方承诺与截止时间） |
| `in_person_chat` | 线下交谈 | 单路 `mic` 或移动端录制，2–3 人非正式对话（工位交流、面对面碰头），无会议软件 | **全量 L2**（口头约定与临时待办高发区） |
| `solo_memo` | 独自口述 | 仅单说话人（`is_self`）主动口述想法、总结、备忘、待办草稿；无 `sys` 交互 | **轻量 L2**（标题/要点/待办/实体；不强抽多人决定与对外承诺） |
| `media_consumption` | 音视频消费 | 纯 `sys` 单路、外放回声双路、或跨设备外放进 `mic`（播客/网课/视频/电影/游戏/音乐）；二级字段细分为 `media_subtype`（`educational` / `editorial` / `entertainment` / `unknown_media`）、`media_ingest_path` 与正交标志 `has_user_commentary`（详见 [media-consumption-design.md](media-consumption-design.md)） | **降噪隔离优先**：纯娱乐零 LLM（`skipped_media_noise`）；网课/播客默认仅留标题（`minimal_media`）；**含用户口述批注时仅抽批注轨**（`commentary_only`）；网课支持手动按需点「提取要点」（`media_notes_on_demand`），**全路径硬禁从媒体原声抽工作待办/承诺** |
| `ambient_noise` | 背景噪音 | 无有效转写（`notext`）、纯环境音/纯音乐、或无语义零碎拟声词（“嗯”“喂”“咳”） | **跳过 L2**（`extraction_status = "skipped_noise"`），UI 默认弱化可折叠 |
| `mixed_uncertain` | 混合/待定 | 信号严重冲突（强回声难剥离、同时开会又放视频、转写严重残缺） | **保守 L2**：仅抽标题/要点/低置信实体，任何行动项强制降级为 `needs_confirm` |

### 2.5 边界情况（Edge Cases）处理规范

| 边界情况 | 处理规范 |
|---|---|
| **1. 跨午夜场景（如 23:40–00:25）** | **不切断**，保持单个 `scene_id`。`primary_date` 取 `date_of(start_ms)`；次日拉取当天数据时按区间相交 `scene.start_ms < day_end && scene.end_ms > day_start` 返回同一场景引用，并标 `spans_midnight: true`，避免次日时间线留白。 |
| **2. 背靠背会议（间隔 < 60s）** | 依赖三信号联合切开：① 会议窗口标题变化或会议室退出重进；② 说话人集合显著变化；③ 超长段触发 Stage 1B 语义断层检查。 |
| **3. 超长会议（90 分钟 – 3 小时）** | L1 仍保持 **1 个逻辑 Scene**（符合用户心智“上午的产品评审会”），不强行切碎成多张卡；但在 L1 输出内附加 `sub_windows[]`（每 15 分钟一窗，相邻重叠 2 分钟），供 L2 做 Map-Reduce 分段抽取并归并。 |
| **4. 正在进行的场景（`lifecycle = "open"`）** | 末句距 `now` < 5 分钟或包含 `pending`/`recording` 块时标 `open`。默认等静默 ≥ 5 分钟且无 `pending` 块转为 `sealed` 后再跑 L2，避免边录边反复重算烧 GPU；若会议已进行 ≥ 15 分钟且用户主动在回听界面打开该场景，允许按需触发一次 `provisional` 草稿抽取。 |
| **5. 会议中短暂插曲（接 20s 快递电话/播放 15s 语音）** | 插曲时长 `< 60s` 且前后主会议延续：不把主会议劈成两段，维持单场景（L2 提示词明确忽略无关插话）；若外部通话持续 `>= 60s` 且主会议 `sys` 声中断，则独立成 `call` 场景。 |
| **6. 多端重叠录音（WIN + 手机同录一场会，P2 预留）** | 同一时间窗内不同 `device_id` 若文本相似度 ≥ 0.65，在 L1 归入**同一个 Scene**，标记主辅音轨（`primary_source_device` 优先选双路或信噪比更高源），L2 仅消费主轨规范化句流，防止同一场会重复抽两遍待办。 |
| **7. 转写延迟补齐 / 仅剩文字（`textonly`）** | `pending` 场景暂缓 L2，待转写补齐触发 `l0_input_hash` 变更后自动补跑；原声已清理但转写仍在（`textonly`）的场景正常完成 L1/L2，仅把 `audio_available` 标为 `false`。 |

### 2.6 与屏幕上下文及说话人的耦合边界

> 完整适配器契约、53% `speaker=null` 降级算法与入库前敏感标题脱敏规范见 [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)；工作会议/通话/交谈与独自口述/噪音的细化规则见 [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md)。

- **屏幕上下文：松耦合、零 OCR、双适配器与切屏存活追踪**
  - **绝不把屏幕上下文做成必填项**：移动端、录音笔、锁屏通话、或无探针环境均可优雅降级运行。
  - **最小采集面**：主路径采用独立超轻量 Win32 窗口探针（记录前台 `focused_spans` + 后台存活 `alive_special_spans`），备选经 Screenpipe `/raw_sql` 仅查 `frames` 元数据列；**禁止采集全屏 OCR 正文、剪贴板或击键**，并在落盘前完成敏感标题脱敏。
  - **规则隔离**：窗口规则集中在声明式规则表（覆盖钉钉、飞书、腾讯会议、Zoom、Teams、WeChat、Slack Huddle、浏览器会议域名与主流音视频站点），严格排除常驻聊天主窗口；会议结束以“存活会议窗消失 + 音频停声”为准，不以“失焦”为准。
- **说话人：引用与展示解耦、兼容 `speaker=null` 门禁、分层可信**
  - L1/L2 全程以稳定内部标识 `speaker_ref`（`spk:self`、`spk:person:<ulid>`、`spk:win:<id>`、`spk:mobile:<dev>:<local>`、`spk:unknown`）关联发言者，不把易变显示名当主键。
  - 兼容 Screenpipe `<1s Skip / 1-2s MatchOnly` 门禁产生的大量 `speaker=null`：L1 支持严格四条件的局部连续性插值与 `speaker_known_ratio` 覆盖率平滑衰减；L2 禁止对 `unknown` / `interpolated` 句做高置信自动归责（强制降为 `confirm`）。

---

## 3. L2 结构化抽取设计

### 3.1 设计目标与抽取范围

L2 的产出必须**既是“可读的场景简报”，更是“可查询、可核验的结构化记录”**，为回听 UI 与未来 L3（「我答应过谁什么」「某项目决定历史」「日报周报」）提供单一事实源。

关键设计纪律：
1. **四类行动项语义严格区分**：
   - **`decision`（决定）**：已达成的结论、方案选择、排期拍板或明确否决；
   - **`commitment`（承诺）**：明确的“承诺人 → 承诺对象 → 事项 → 时间点”（带方向 `i_owe` / `owed_to_me` / `third_party`），是 L3 兑现追踪的核心；
   - **`action_item`（待办）**：可执行任务（可由承诺衍生，也可来自独自口述或会上指派）；
   - **`open_question`（未决问题）**：已提出但尚未敲定、需会后核查或下次再议的问题。
2. **无证据不入库（Evidence-Gated）**：除 `topics` 之外，所有要点、决定、承诺、待办、未决问题、实体都**必须携带至少 1 条有效证据引用**；任何无法锚定回原句的抽取项在后处理校验阶段直接拦截。

### 3.2 L2 完整 Schema 定义（`schema_version: "l2.v1"`）

#### 3.2.1 顶层结构 `SceneExtraction`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | 固定 `"l2.v1"` |
| `scene_id` | `string` | 是 | 对应 L1 `Scene.scene_id` |
| `l2_cache_key` | `string` | 是 | 本次抽取的完整缓存键（见第 4.3 节） |
| `extraction_status` | `enum` | 是 | `"ok"` \| `"provisional"` \| `"minimal_media"` \| `"skipped_media_noise"` \| `"commentary_only"` \| `"media_notes_on_demand"` \| `"skipped_noise"` \| `"skipped_policy"` \| `"partial"` \| `"failed"` |
| `generated_at_ms` | `int64` | 是 | 生成时间（UTC 毫秒） |
| `provenance` | `object` | 是 | `{ model_id, backend_tag, prompt_version, policy_version, elapsed_ms, token_in, token_out }` |
| `title` | `string` | 是 | 场景语义短标题（≤ 32 汉字 / 64 字符），替代首句截断 |
| `topics` | `string[]` | 是 | 1–5 个规范主题词（`skipped_*` 可为空数组） |
| `summary_bullets` | `Bullet[]` | 是 | 2–5 条结构化要点（`minimal_media`/`skipped_*` 可为空） |
| `participants` | `Participant[]` | 是 | 场景内识别到的参与者及其角色线索 |
| `decisions` | `Decision[]` | 是 | 本场景拍板的决定（无则 `[]`） |
| `commitments` | `Commitment[]` | 是 | 本场景产生的明确承诺（无则 `[]`） |
| `action_items` | `ActionItem[]` | 是 | 本场景产生的可执行待办（无则 `[]`） |
| `open_questions` | `OpenQuestion[]` | 是 | 本场景留下的未决问题（无则 `[]`） |
| `entities` | `Entity[]` | 是 | 抽取的人名、项目名、组织/客户、术语（直连热词闭环） |
| `governance` | `GovernanceMeta` | 是 | 告知、保留期、分级与 L3 外发门禁（详见第 7 节） |
| `l3_handoff` | `L3HandoffStub` | 是 | 预留给 L3 跨天聚合的边界结构（`{ exportable, derivative_ready, derivative_hash }`） |

#### 3.2.2 子对象字段规范

- **`EvidenceRef`**（证据引用，所有结构化条目通用）：
  - `utterance_id` (`string`, 必填)：L0 稳定句 ID
  - `start_ms` (`int64`, 必填) / `end_ms` (`int64`, 必填)：绝对 UTC 毫秒时间戳
  - `ts_precision` (`"exact"` \| `"chunk_approx"`, 必填)：句级精确或 30s 块级近似
  - `channel` (`"mic"` \| `"sys"` \| `"mixed"` \| `"imported"`, 必填)
  - `speaker_ref` (`string`, 必填)
  - `quote_exact` (`string | null`, 必填)：原句或 ≤ 60 字精确片段；**当原文按保留期清理后置 `null`**
  - `quote_hash` (`string`, 必填)：原句规范化后 SHA-256 前 12 位，用于脱敏后完整性校验

- **`Bullet`**：`{ bullet_id: string, text: string (≤80字), evidence_refs: EvidenceRef[1..3] }`

- **`Participant`**：
  - `speaker_ref` (`string`, 必填)
  - `display_name` (`string`, 必填)：优先取已认领姓名，否则 `说话人 N` 或上下文推断称呼（如“对方销售”）
  - `name_source` (`"claimed"` \| `"context_inferred"` \| `"diarization_label"`, 必填)
  - `is_self` (`boolean`, 必填)
  - `role_hint` (`string | null`, 选填)：如 `"报价方对接人"`、`"产品经理"`
  - `confidence` (`number [0,1]`, 必填)
  - `evidence_refs` (`EvidenceRef[]`, 选填)

- **`Decision`**：
  - `item_id` (`string`, 必填，场景内稳定短 ID 如 `dec_01`)
  - `statement` (`string`, 必填)：决定内容（清晰主谓宾）
  - `rationale` (`string | null`, 选填)：理由或约束条件
  - `decided_by` (`string[]`, 选填)：涉及的 `speaker_ref` 或人名
  - `scope` (`string | null`, 选填)：关联项目/主题
  - `confidence` (`number [0,1]`, 必填)、`display_tier` (`"auto"` \| `"confirm"` \| `"suppressed"`, 必填)
  - `review_state` (`"unreviewed"` \| `"confirmed"` \| `"edited"` \| `"dismissed"`, 必填)
  - `evidence_refs` (`EvidenceRef[1..N]`, 必填)

- **`Commitment`**：
  - `item_id` (`string`, 必填)
  - `promisor` (`string`, 必填)：承诺人（`speaker_ref` 或明确人名）
  - `promisee` (`string | null`, 选填)：承诺对象
  - `direction` (`"i_owe"` \| `"owed_to_me"` \| `"third_party"`, 必填)：**支撑 L3“我答应过谁什么”的核心过滤键**
  - `what` (`string`, 必填)：承诺事项
  - `due_raw` (`string | null`, 选填)：原话时间表述（如“周五前”“下周三下午”）
  - `due_iso` (`string | null`, 选填)：基于 `scene.start_ms` 换算的标准日期/时间（如 `"2026-12-04"`）
  - `due_precision` (`"datetime"` \| `"date"` \| `"week"` \| `"fuzzy"` \| `"none"`, 必填)
  - `status` (`"open"` \| `"done"` \| `"superseded"` \| `"dismissed"`, 必填)
  - `confidence`, `display_tier`, `review_state`, `evidence_refs`（均必填）

- **`ActionItem`**：
  - `item_id` (`string`, 必填)
  - `title` (`string`, 必填)：可执行动词开头任务描述
  - `owner_ref` (`string | null`, 选填)、`owner_name` (`string | null`, 选填)、`owner_is_self` (`boolean | null`, 选填)
  - `due_raw` / `due_iso` / `due_precision`（同上）
  - `priority_hint` (`"high"` \| `"normal"` \| `"low"`, 选填)
  - `linked_commitment_id` (`string | null`, 选填)：与承诺关联，避免 UI/L3 重复计数
  - `status` (`"open"` \| `"done"` \| `"dismissed"`, 必填)
  - `confidence`, `display_tier`, `review_state`, `evidence_refs`（均必填）

- **`OpenQuestion`**：
  - `item_id`, `question` (`string`, 必填), `owner_ref` (选填), `status` (`"open"` \| `"resolved"` \| `"dismissed"`), `confidence`, `display_tier`, `review_state`, `evidence_refs`（均必填）

- **`Entity`**：
  - `entity_id` (`string`, 必填)
  - `kind` (`"person"` \| `"project"` \| `"org"` \| `"term"`, 必填)
  - `canonical_name` (`string`, 必填)：规范写法
  - `surface_forms` (`string[]`, 必填)：原句中出现的字面形式
  - `suspected_asr_variants` (`string[]`, 选填)：上下文疑似同音误识别写法（供第 6 节热词闭环参考）
  - `occurrence_count` (`int`, 必填)
  - `confidence` (`number [0,1]`, 必填)
  - `evidence_refs` (`EvidenceRef[1..3]`, 必填)

#### 3.2.3 完整示例（基于 `bin/recall_demo.py` 中虚构的报价单通话语料）

```json
{
  "schema_version": "l2.v1",
  "scene_id": "scn_01JC9K4M2B8Q7WXYZ123456789",
  "l2_cache_key": "sha256:9f3c7e1a8d04...b210",
  "extraction_status": "ok",
  "generated_at_ms": 1795895400000,
  "provenance": {
    "model_id": "inkling-2-mini-q4",
    "backend_tag": "llama.cpp-win-cuda",
    "prompt_version": "l2_call_zh_v1.2",
    "policy_version": "gov_personal_v1",
    "elapsed_ms": 2840,
    "token_in": 1120,
    "token_out": 540
  },
  "title": "确认第二档报价单与下周三安装交付",
  "topics": ["报价单", "安装交付", "颜色样板"],
  "summary_bullets": [
    {
      "bullet_id": "bul_01",
      "text": "确认第二档方案安装费含税、运输费另算（约 200 元）。",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_141039_sys",
          "start_ms": 1795893039000,
          "end_ms": 1795893042000,
          "ts_precision": "exact",
          "channel": "sys",
          "speaker_ref": "spk:win:2",
          "quote_exact": "含税的，运输费另算。",
          "quote_hash": "7c2a9e01f31b"
        },
        {
          "utterance_id": "utt_demo_143102_sys",
          "start_ms": 1795894262000,
          "end_ms": 1795894265000,
          "ts_precision": "exact",
          "channel": "sys",
          "speaker_ref": "spk:win:2",
          "quote_exact": "运输那边我再确认一次，大概两百左右。",
          "quote_hash": "4d19b0a8e221"
        }
      ]
    },
    {
      "bullet_id": "bul_02",
      "text": "双方敲定按第二档执行，下周三下午排期安装，并同步寄送颜色样板。",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_143140_sys",
          "start_ms": 1795894300000,
          "end_ms": 1795894303000,
          "ts_precision": "exact",
          "channel": "sys",
          "speaker_ref": "spk:win:2",
          "quote_exact": "交付时间我这边先按下周三下午排。",
          "quote_hash": "0a88c5d91b44"
        }
      ]
    }
  ],
  "participants": [
    {
      "speaker_ref": "spk:self",
      "display_name": "我",
      "name_source": "claimed",
      "is_self": true,
      "role_hint": "采购确认方",
      "confidence": 0.92
    },
    {
      "speaker_ref": "spk:win:2",
      "display_name": "说话人 2",
      "name_source": "diarization_label",
      "is_self": false,
      "role_hint": "报价/交付对接人",
      "confidence": 0.72
    }
  ],
  "decisions": [
    {
      "item_id": "dec_01",
      "statement": "采用报价单第二档方案，交付安装暂排下周三下午",
      "rationale": "安装费已含税，周五前可完成书面确认",
      "decided_by": ["spk:self", "spk:win:2"],
      "scope": "报价单确认",
      "confidence": 0.86,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_143208_mic",
          "start_ms": 1795894328000,
          "end_ms": 1795894331000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "那就按第二档来，报价单麻烦周五前发我邮箱。",
          "quote_hash": "8f31d219ac07"
        }
      ]
    }
  ],
  "commitments": [
    {
      "item_id": "cmt_01",
      "promisor": "spk:win:2",
      "promisee": "spk:self",
      "direction": "owed_to_me",
      "what": "发出修改版报价单到邮箱",
      "due_raw": "下午四点前",
      "due_iso": "2026-11-28T16:00:00-05:00",
      "due_precision": "datetime",
      "status": "open",
      "confidence": 0.88,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_144650_sys",
          "start_ms": 1795895210000,
          "end_ms": 1795895213000,
          "ts_precision": "exact",
          "channel": "sys",
          "speaker_ref": "spk:win:2",
          "quote_exact": "报价单修改版下午四点前发出。",
          "quote_hash": "1e6f0c94d512"
        }
      ]
    },
    {
      "item_id": "cmt_02",
      "promisor": "spk:self",
      "promisee": "spk:win:2",
      "direction": "i_owe",
      "what": "收到修改版报价单与样板后确认颜色",
      "due_raw": "收到后",
      "due_iso": null,
      "due_precision": "fuzzy",
      "status": "open",
      "confidence": 0.78,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_143230_mic",
          "start_ms": 1795894350000,
          "end_ms": 1795894353000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "好，收到后我再确认一下颜色。",
          "quote_hash": "9b40e71a2c88"
        }
      ]
    }
  ],
  "action_items": [
    {
      "item_id": "act_01",
      "title": "查收修改版报价单并在收到样板后确认颜色",
      "owner_ref": "spk:self",
      "owner_name": "我",
      "owner_is_self": true,
      "due_raw": "收到后 / 周五前",
      "due_iso": "2026-12-04",
      "due_precision": "date",
      "priority_hint": "normal",
      "linked_commitment_id": "cmt_02",
      "status": "open",
      "confidence": 0.78,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_143230_mic",
          "start_ms": 1795894350000,
          "end_ms": 1795894353000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "好，收到后我再确认一下颜色。",
          "quote_hash": "9b40e71a2c88"
        }
      ]
    }
  ],
  "open_questions": [
    {
      "item_id": "qst_01",
      "question": "最终运输费精确金额待对方再次确认（预估约 200 元）",
      "owner_ref": "spk:win:2",
      "status": "open",
      "confidence": 0.74,
      "display_tier": "confirm",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_143102_sys",
          "start_ms": 1795894262000,
          "end_ms": 1795894265000,
          "ts_precision": "exact",
          "channel": "sys",
          "speaker_ref": "spk:win:2",
          "quote_exact": "运输那边我再确认一次，大概两百左右。",
          "quote_hash": "4d19b0a8e221"
        }
      ]
    }
  ],
  "entities": [
    {
      "entity_id": "ent_01",
      "kind": "term",
      "canonical_name": "颜色样板",
      "surface_forms": ["颜色样板"],
      "suspected_asr_variants": [],
      "occurrence_count": 2,
      "confidence": 0.85,
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_143251_sys",
          "start_ms": 1795894371000,
          "end_ms": 1795894374000,
          "ts_precision": "exact",
          "channel": "sys",
          "speaker_ref": "spk:win:2",
          "quote_exact": "颜色样板也一起寄，周四能到。",
          "quote_hash": "2f91a0bc771e"
        }
      ]
    }
  ],
  "governance": {
    "policy_profile": "personal",
    "privacy_class": "L2_private_structured",
    "consent": {
      "notice_status": "unknown",
      "capture_context": "personal_local",
      "updated_at_ms": 1795895400000
    },
    "retention": {
      "policy_id": "personal_default",
      "audio_expires_at_ms": null,
      "transcript_expires_at_ms": null,
      "l2_expires_at_ms": null,
      "tombstone_state": "active"
    }
  },
  "l3_handoff": {
    "exportable": false,
    "blocked_reasons": ["consent_unknown", "contains_unredacted_quotes"],
    "derivative_ready": false,
    "derivative_hash": null
  }
}
```

### 3.3 证据引用机制（防本地小模型幻觉 + 防时间漂移）

本地小模型（如 `inkling-2-mini`）直接输出 13 位 epoch 毫秒或长 UUID 极易编造错误数字，因此采用**“短索引输入 + 确定性回填 + 双锚点回放”**设计：
1. **Prompt 侧短整数行号**：送入 LLM 前，WIN 后端把场景内的有效句按时间顺序编号为 `[1] [14:32:08 我] 那就按第二档来…`；模型只需输出整数数组 `evidence_indices: [11]`，**禁止模型自行生成时间戳或转写原句**。
2. **后端确定性校验与回填**：
   - 校验器检查每个 `idx ∈ [1, N]` 是否合法；越界索引直接剔除；
   - 若某条目（`decision`/`commitment`/`action_item`/`open_question`）剔除后剩余 0 条证据，直接丢弃该幻觉项并记入诊断计数；
   - 合法索引由后端查表确定性填充 `utterance_id`、`start_ms`、`end_ms`、`ts_precision`、`channel`、`speaker_ref`、`quote_exact`、`quote_hash`。
3. **回放与防漂移兜底**：
   - UI 点选证据胶囊时，直接调用现有 `Recall.play(date, Math.max(scene.s, ref.start_ms - 2000), ...)`（复用已有 2 秒预卷体验`[已确认]`）；
   - 若 `ts_precision == "chunk_approx"`（L0 未升级前的兼容期），UI 在时间前显示 `≈`（与现有 `TranscriptView.qml` 的 `ax` 视觉习惯完全一致`[已确认]`）；
   - 若未来 L0 重切分导致旧 `utterance_id` 失效但尚未重算 L2，UI 自动退回“在 `start_ms ± 5000ms` 范围内用 `quote_exact` 子串匹配”高亮定位。

### 3.4 复合置信度校准与人工确认点

本地小模型普遍存在自报概率过度自信的问题，因此最终置信度不直接信任模型小数，而采用**离散自评 × 客观信号校准**：

$$\text{confidence} = \text{base\_tier}(\text{model\_grade}) \times \text{evidence\_factor} \times \text{upstream\_factor}$$

- `base_tier`：模型仅输出 3 档离散值（`high = 0.90`、`medium = 0.68`、`low = 0.40`）。
- `evidence_factor`：证据句完整且清晰为 `1.0`；原句极短（< 6 字）或仅 1 句近似时间戳（`chunk_approx`）乘 `0.88`。
- `upstream_factor`：场景为 `mixed_uncertain` 乘 `0.75`；行动项依赖未命名或 `speaker_provisional = true` 的责任人时乘 `0.85`。

**三档展示与流转门禁**：
- `>= 0.75` → `display_tier = "auto"`：主视图直接展示（初始 `review_state = "unreviewed"`）。
- `0.45 – 0.74` → `display_tier = "confirm"`：带“待确认”视觉弱标展示，**不自动进入 L3 承诺账本**。
- `< 0.45` → `display_tier = "suppressed"`：默认折叠，仅在用户展开“低置信候选”时可见。

**四个高杠杆人工确认点**（克制设计，避免弹窗疲劳）：
1. **对外承诺与个人待办（`direction == "i_owe"` / `owner_is_self == true`）**：支持一键 `确认` / `完成` / `忽略` / `改截止日`。
2. **关键决定（`decisions`）**：确认后才允许归档进未来 L3 项目决定历史。
3. **热词写回与替换词审批（第 6 节）**：带 `replace_with` 的字面替换规则**强制人工确认**。
4. **上游纠偏（说话人认领 + 场景边界/类型修正）**：认领 `说话人 2` → 真名、拆分/合并错切场景、或把误判为 `media_consumption` 的线上培训改为 `meeting` 并触发重抽。

**人工覆盖层原则（User Overlay Immutable）**：所有人工确认、编辑、驳回、拆合均写入独立 `user_overrides` 表，**模型或提示词升级重算 L1/L2 时不覆盖人工裁决**（仅在底层转写文本本身变动时，标记 `stale_after_transcript_update = true` 提醒复核）。

---

## 4. L1 ↔ L2 数据合同、缓存键与跨层边界

### 4.1 上游 L0 → L1 最小预期合同（供 Codex L0 摸底对齐）

为避免与 L0 摸底脱节，本文仅提出 L1 消费所需的**最小只读合同**（`UnifiedUtterance`）：

```json
{
  "utterance_id": "utt_20261128_061012_win_mic_0042",
  "source_adapter": "screenpipe_win",
  "device_id": "win-desktop-01",
  "channel": "mic",
  "start_ms": 1795894328000,
  "end_ms": 1795894331200,
  "ts_precision": "exact",
  "text_raw": "呃 那就按第二档来 报价单麻烦周五前发我邮箱",
  "text_clean": "那就按第二档来，报价单麻烦周五前发我邮箱。",
  "speaker_ref": "spk:self",
  "speaker_name": "我",
  "speaker_confidence": 0.92,
  "speaker_provisional": false,
  "lang": "zh",
  "emotion": "neutral",
  "audio_events": [],
  "audio_ref": {
    "kind": "screenpipe_chunk",
    "chunk_name": "Demo Mic (input)_2026-11-28_19-32-00.mp4",
    "offset_ms": 8000,
    "available": true
  }
}
```
- **若 L0 初期尚未支持情绪/事件/精确句级时间戳**：`lang/emotion` 可为 `null`，`audio_events` 为 `[]`，`ts_precision` 填 `"chunk_approx"`，`text_clean` 可暂等于 `text_raw`。L1/L2 均可无阻塞运行并在 L0 升级后借缓存键自动增量重算。

### 4.2 L1 → L2 正式数据合同（`L1ToL2Bundle`）

```json
{
  "schema_version": "l1.v1",
  "scene_id": "scn_01JC9K4M2B8Q7WXYZ123456789",
  "l1_cache_key": "sha256:...",
  "lifecycle": "sealed",
  "tx_state": "complete",
  "scene_type": "call",
  "scene_type_confidence": 0.89,
  "time_bounds": {
    "start_ms": 1795893000000,
    "end_ms": 1795895220000,
    "speech_ms": 640000,
    "primary_date": "2026-11-28",
    "spans_midnight": false
  },
  "tracks": [
    { "device_id": "win-desktop-01", "channels": ["mic", "sys"], "role": "primary" }
  ],
  "sub_windows": [
    { "win_idx": 0, "start_ms": 1795893000000, "end_ms": 1795895220000, "utt_idx_range": [1, 16] }
  ],
  "utterances": [
    { "local_idx": 1, "utterance_id": "...", "start_ms": 1795893012000, "end_ms": 1795893015000, "ts_precision": "exact", "channel": "mic", "speaker_ref": "spk:self", "text_clean": "...", "probable_echo": false, "audio_events": [] }
  ],
  "speaker_directory": {
    "spk:self": { "display_name": "我", "is_self": true, "confidence": 0.92, "provisional": false },
    "spk:win:2": { "display_name": "说话人 2", "is_self": false, "confidence": 0.72, "provisional": false }
  },
  "screen_context_summary": {
    "available": true,
    "dominant_apps": ["DingTalk.exe"],
    "meeting_titles": ["报价与交付确认"],
    "media_apps_detected": []
  },
  "governance_seed": {
    "capture_context": "personal_local",
    "consent_notice_status": "unknown",
    "retention_policy_id": "personal_default"
  },
  "l1_content_hash": "sha256:..."
}
```
- **媒体消费扩展字段（可选）**：当 `scene_type == "media_consumption"` 时，附加 `media_meta`（`media_subtype`, `media_ingest_path`, `has_user_commentary`, `commentary_separation`, `source_hint`）与 `commentary_spans[]`（`utterances[]` 内附 `track_role: "media" | "user_commentary" | "probable_echo"`），完整示例见 [media-consumption-design.md](media-consumption-design.md) 第 3.3 节。

### 4.3 缓存键、版本化与增量重算矩阵

#### 关键设计：稳定性与零无效重算
1. **`scene_id` 稳定继承规则**：`scene_id` 使用 ULID/UUIDv7 生成，**不把起止毫秒写进 ID**。当 L1 重跑（例如补齐延迟转写或升级规则）时，若新场景与旧场景的加权重叠分（`0.6 * utt_jaccard + 0.4 * time_iou`）`>= 0.70`，继承原 `scene_id`；1 拆 N 记 `split_from_scene_id`，N 合 1 写 `l1_scene_redirects` 重定向，确保用户确认态、深链与 L3 外键不断裂（算法细则见 [l1-segmentation-engine-spec.md](l1-segmentation-engine-spec.md) 第 5 节）。
2. **L1 缓存键（按“自然日 + 前后 30 分钟跨日缓冲窗”粒度）**：
   ```text
   l1_cache_key = sha256(
     schema       = "l1.v1",
     l0_sig       = sha256(canonical[(utterance_id, start_ms, end_ms, channel, device_id, text_clean, speaker_ref, audio_events)]),
     screen_sig   = sha256(canonical[(start_ms, end_ms, app_name, window_title, browser_domain)]),
     manual_sig   = sha256(manual_split_merge_overrides),
     l1_rule_ver  = "l1_rules_v1.0",
     l1_llm_ver   = "<model_id>@<prompt_ver>"   // 仅在调用了 Stage 1B 时非空
   )
   ```
   - 注意：`l0_sig` **故意不包含** `speaker_name`（显示名）和 `audio_ref.available`（原声是否已被清理），因此改名和清理旧 mp4 都不会导致场景重新切分！
3. **L2 缓存键（按单场景粒度，绝不按整天失效）**：
   ```text
   l2_input_digest = sha256(
     scene_type,
     sub_windows,
     canonical[(local_idx, channel, speaker_ref, text_clean, audio_events) where not probable_echo],
     screen_context_summary.meeting_titles
   )

   l2_cache_key = sha256(
     schema          = "l2.v1",
     extraction_mode = "<default|commentary_only|media_notes_on_demand>", // 隔离默认降噪档与按需深抽档
     l2_input_digest = l2_input_digest,
     model_id        = "<model_id>",           // 如 inkling-2-mini-q4
     backend_tag     = "<engine+quant>",       // 如 llama.cpp-q4_k_m-grammar_v1
     prompt_ver      = "<scene_type_prompt>",  // 按场景类型独立版本，改 meeting 不波及 solo_memo
     policy_ver      = "<gov_policy_ver>"      // 合规分类/过滤规则版本
   )
   ```
   - **热词版本不放入 `l2_cache_key`**：热词更新只作用于增量新录音的转写，绝不触发历史 30 天场景全量重跑。
   - **版本并存支持 A/B 验收**：WIN 端数据库以 `(scene_id, l2_cache_key)` 为唯一键存储，额外维护 `is_active` 标志；评测新模型或新 prompt 时可同场并存对比而不破坏线上结果。

#### 变更 → 重算影响矩阵

| 上游变更事件 | 触发 L1 重算？ | 触发 L2 重算？ | 说明 |
|---|---|---|---|
| 新 30s 录音块落盘（场景仍 `open`） | 仅增量更新 `open` 场景 | **否**（待 `sealed`） | 防止每 30 秒烧一次 GPU |
| 延迟转写补齐（`pending -> ok`） | 是（仅影响当天窗） | 是（仅影响内容变化的单场景） | 通过 `l2_input_digest` 精确命中 |
| 说话人改显示名（`说话人 2` → `赵六`） | **否** | **否（投影刷新）** | 读取层按最新 `speaker_directory` 映射展示名；不重跑 LLM |
| 说话人合并/拆分（声纹归属纠错） | 仅若影响软边界则重算 | 是（仅影响涉及场景） | 角色归属改变需重新核定承诺/待办归属 |
| 仅修改某类场景 Prompt（如 `meeting`） | **否** | 仅重跑受影响 `scene_type`（可按需惰性或限流回填） | 按 `prompt_ver` 隔离影响面 |
| 升级本地模型（`model_id` 变更） | 仅重跑需要 Stage 1B 的窗 | 仅对新场景生效 + 后台低优先级按需回填近 N 天 | 不一次性阻塞 WIN GPU |
| 原声 mp4 按保留期清理（变 `textonly`） | **否** | **否** | 仅更新 `audio_available = false` |
| 热词库 `vocabularyWords` 新增词条 | **否** | **否** | 仅作用于未来转写；支持单场手动点“重跑” |
| 用户确认/编辑/忽略一条待办 | **否** | **否** | 写 `user_overrides`，与 L2 缓存解耦 |

### 4.4 WIN 与 Omarchy 桥接传输与 L3 边界预留

> 完整状态机、SQLite 12 表 DDL、算力让路退避、读写分离桥接与 P2 多端重叠归并详见 [l1-runtime-storage-multidevice-spec.md](l1-runtime-storage-multidevice-spec.md)。

- **WIN 侧执行与并发护栏**：
  - 语义 worker 单槽位串行消费 `sealed` 场景队列（默认并发 = 1，低进程优先级），检测到 Screenpipe 转写队列堆积（`pending-transcriptions` 非空且持续增长）时自动让路退避。
- **Omarchy `recall_bridge.py` 扩展方向（保持单次 SSH 批量拉取）**：
  - `recall_win.js` 新增只读操作（或合并进 `op: "day"` 的可选字段 `includeSemantic: true`），一次性返回该日 `scenes[]`（L1）与 `extractions{}`（L2 精简投影），避免逐场景发 SSH 请求（当前单次 SSH 耗时 0.3–1s`[已确认]`）；
  - Omarchy 本地缓存目录 `~/.cache/<插件 ID>/semantic/YYYY-MM-DD.json` 沿用 `0700/0600` 权限`[已确认]`，WIN 离线时直接读缓存展示场景卡、要点、待办；
  - 人工确认/编辑等写操作需通过显式白名单命令（独立于现有只读拉取脚本，最小权限校验）同步回 WIN `user_overrides`，离线时本地暂存待连上 WIN 后同步。
- **L3 跨天聚合接口边界（本轮仅留契约）**：
  - L3 消费只读视图 `v_l3_eligible_scenes`（仅包含 `lifecycle = 'sealed'`、`extraction_status = 'ok'` 且 `l3_handoff.exportable = true` 的记录），按天/周/实体/承诺方向查询，不直接读 L0 原文或未脱敏 L2。

---

## 5. 与回听 UI 的最小展示（交互原则，不写 QML）

现有回听 UI 已具备成熟克制的布局与键盘体验：三档响应（`wide >= 1100` / `medium 600–1099` / `narrow < 600`）、8 个 Tab 焦点区域、紧凑面板（380×560）、以及 `RECALL_REDACT=1` 截图脱敏`[已确认]`。L1/L2 接入必须遵循**“原声为本、渐进增强、零布局膨胀、无缝回退”**原则。

### 5.1 核心交互原则
1. **每一条语义信息都是通往原声的快捷入口**：要点、决定、承诺、待办、未决问题均带时间戳证据胶囊；**单击**在下方转写区滚动高亮对应原句，**双击 / 回车**直接从该句前 2 秒开始播放（对齐现有搜索命中与点句跳播的肌肉记忆`[已确认]`）。
2. **无缝降级**：WIN 离线无语义缓存、场景尚在 `open`/`pending`、或本地模型停用时，卡片自动回退为现有物理片段 `item` + 首句标题 + 纯转写列表，绝不出现空白或阻塞播放。
3. **保持 8 个键盘焦点区域骨架不变**：不在外层强塞第 9 个区域或新独立侧栏；语义内容自然融入「区域 6（左侧列表）」和「区域 7（右侧详情/转写）」内部，维持全键盘可达。
4. **隐私脱敏全覆盖**：`recall_bridge.py` 的 `REDACT_KEYS`（现状仅 `t, title, sp` `[已确认]`）必须同步扩展覆盖 L1/L2 的所有可读文本字段（`summary_bullets[].text`, `statement`, `what`, `question`, `canonical_name`, `surface_forms`, `display_name`, `quote_exact`, `meeting_titles`），确保 `RECALL_REDACT=1` 截图验收无信息泄漏。

### 5.2 四个最小展示承接面

| 界面位置 | 现状`[已确认]` | 最小语义升级设计（交互原则） |
|---|---|---|
| **1. 左侧列表 → 场景卡**（`ItemList` 对应区域） | 物理重叠片段卡（58px 高）：两路图标 + 起止时间 + 时长 + 首句前 80 字 | 升级为**场景卡**（提供轻量视图切换：`场景 / 原始片段` 供验收核对）：<br>• 顶行：时间范围 + 时长 + 来源图标 + **类型微徽章**（会议/通话/交谈/口述）；<br>• 主行：**L2 语义短标题**（未就绪回退首句）；<br>• 底行微标（有才显示，无则不占高）：`2 待办 · 1 决定`（若含 `needs_confirm` 显示小圆点）；<br>• 媒体消费与背景噪音视觉退居次要灰淡，并在筛选条新增「隐藏噪音与媒体」一键开关。 |
| **2. 右侧详情顶部 → 要点与待办折叠区**（`TranscriptView` 头部下方、逐句转写上方） | 44px 头部（时间+标题+统计+跟随开关）+ 逐句转写列表 | 在头部下方插入**可折叠「场景简报」区块**（宽屏默认展开但不超过面板高度 35%，超出内部滚动或一键收起；中屏/窄屏可复用现有标签页思路，切「简报 / 转写」）：<br>• **参与者行**：展示 `display_name` 胶囊，未命名说话人可点选就地重命名认领；<br>• **要点（2–4 条）**：每条末尾附时间戳胶囊（如 `14:31`），点击定位原句；<br>• **决定 / 承诺 / 待办清单**：按分组紧凑排列，标注方向（「我答应」「对方答应」）与截止日；默认仅显 `auto` 与 `confirm`（带淡标），低置信项折叠；每条提供轻量行内操作 `✓ 确认 / 完成` 与 `✕ 忽略`（无重型弹窗）；<br>• **低存在感操作条**：`修正类型` / `重抽` / `本地私密锁`。 |
| **3. 紧凑面板**（`CompactPanel`, 380×560） | 今日两路条 + 搜索近 7 天 + 最近 5 条片段 + 迷你播放条 | **极致克制，不塞待办管理器**：<br>• 「最近片段」升为「最近场景」：显示类型小标 + L2 短标题（一眼区分通话与播客），点击行为仍为就地播放；<br>• 仅当今天存在待办/待确认项时，在列表上方显示 1 行轻量提示（`今日 3 条待办 / 1 条待确认 →`），点击深链打开完整窗口并自动定位。 |
| **4. 时间线与搜索联动**（`LaneTrack` & `SearchResults`） | 双路块状态条（空心/虚线/缺口/斜纹）+ 句级关键词搜索 | • 放大时间线上沿加 3px 极淡场景顶边线与分隔刻痕，标出场景范围但不遮挡块状态与双路混播表达；悬停提示（tooltip）把原首句预览替换为「类型 · L2 标题 · 待办数」；<br>• 搜索框同步命中 L2 标题、待办、决定与实体，结果行前置小标签区分命中源（`待办` / `决定` / `标题` / `原句`），选中仍直跳对应时刻。 |

---

## 6. 闭环：L2 → 热词 `vocabularyWords` 的反馈路径

### 6.1 上游 Screenpipe 机制核查与高危约束

`[已确认]` 经核查 `screenpipe/screenpipe` 源码（`crates/screenpipe-config/src/recording.rs`、`crates/screenpipe-audio/src/transcription/engine.rs` 与 `openai_compatible/batch.rs`）：
1. **配置格式**：`store.bin`（及 `config.toml`）中的 `vocabularyWords` 为 `VocabEntry { word: string, replace_with?: string }`（兼容旧版纯字符串数组）。
2. **自定义 STT 传参**：对 `OpenAICompatible` 引擎，Screenpipe 将词表以逗号拼接，同时通过 multipart 表单的 `prompt` 和 `context` 字段发给 `/v1/audio/transcriptions`。（`[未验证猜测]` WIN 上当前 `server.py` 是否读取并利用 `prompt`/`context` 需 Codex L0 摸底确认。）
3. **高危字面替换机制**：`engine.rs` 在拿到转写结果后，对所有含 `replace_with`（内部映射为 `replacement`）的词条执行**全局字面子串替换** `text.replace(&entry.word, replacement)`——**无分词、无词边界校验、区分大小写**！若自动塞入短词或歧义词（如 `word: "海"` → `"海鸥"`），会大面积污染所有历史与未来转写！
4. **词条上限**：上游 UI 与部分引擎存在 `VOCAB_LIMIT = 100` 上限，且过长 `prompt` 会稀释 ASR 偏置效果。

### 6.2 三段式安全反馈闭环

```text
L2 实体抽取 (entities[]) + 用户人工纠错
        │
        ▼  [1] 候选入池 & 统计（跨场景去重、频次×近因度打分）
┌──────────────────────────────┐
│  热词候选池 vocab_candidates  │
│  - 偏置词 (bias_only)         │
│  - 纠错对 (replace_rule)      │
└──────────────┬───────────────┘
               │
               ▼  [2] 静态安全护栏 + 过去 7 天语料 Dry-Run + 分级审批
               │      • 偏置词：去停用词/长度≥2，可批量确认（或受控自动晋升）
               │      • 替换词：强制人工逐条确认 + 误伤率检查
               ├─────────────────────────────────────────────┐
               ▼                                             ▼
  目标 A：Recall 自有词典（全端生效）            目标 B：Screenpipe vocabularyWords
  `recall_vocab.json`（供 L0 可逆纠错 +        仅写安全子集（上限 ≤80，留 20 手动槽位）
  移动端转写 + SenseVoice server.py 热词）      默认优先下发纯偏置词（不滥用 replace_with）
```

### 6.3 晋升、安全护栏与淘汰策略

1. **候选准入门槛**：
   - `entities[].kind ∈ {person, project, org, term}`；
   - **媒体防污染排除**：所有 `skipped_media_noise` / `minimal_media` 场景实体一律禁止入池（`vocab_eligible = false`）；媒体场景下仅「用户口述批注中亲口提及的词」与「手动点击提取要点的网课技术概念」可进入待审池（详见 [media-consumption-design.md](media-consumption-design.md) 第 5.2 节）；
   - 中文长度 `>= 2` 字，纯英文长度 `>= 3` 字母（排除纯数字、日期、通用高频停用词）；
   - 触发晋升资格：在 **≥ 2 个不同场景**出现（避免偶发口误污染词库），**或**在 1 个经用户确认的场景中出现，**或**来自用户手动编辑纠错。
2. **两类词条分治策略（核心防误伤）**：
   - **纯偏置词（`replace_with = None`）**：风险极低，仅帮助 ASR 提升召回。进入候选队列按 `score = freq * decay(age_days) * kind_weight`（人名/项目名权重 1.5，术语 1.0）排序，支持在界面一键批量批准入库。
   - **替换纠错词（`replace_with != None`）**：**强制人工逐条确认**，入库前自动执行两道检查：
     - 静态禁令：禁止单字中文、禁止 `< 3` 字符英文、禁止命中常用词词典；
     - 历史语料 Dry-Run：在过去 7 天转写里模拟替换，展示命中示例与命中次数给用户核对；
     - **架构优先落点**：纠错替换**优先放在 Recall L0 后处理层**（支持上下文/词边界正则，且永远保留 `text_raw` 可逆回溯），仅对零歧义的固定误识别词才允许同步到 Screenpipe 的 `replace_with`。
3. **容量预算与生命周期**：
   - 同步给 Screenpipe 的有效池设置硬上限 **80 条**（为 Screenpipe 100 上限预留 20 条用户手动空间）；
   - 分为 `pinned`（用户手动锁定，永不自动淘汰）与 `managed`（Recall 托管，按 30 天衰减分淘汰不活跃词条归档至冷表）；
   - 写入 `store.bin` 前先备份 `.bak`、校验合法 JSON，并避免与运行中的 Screenpipe 写冲突（若未验证支持热重载，则标 `sync_state = "pending_restart"` 由用户择机重启或通过后续官方 API 写入）。
4. **防震荡规则**：词库更新**绝不自动触发历史录音重转写或历史 L2 重算**；仅作用于增量新录音，或用户对单场重要会议手动点“重跑”。

---

## 7. 公司级约束如何影响 Schema

虽然 P1 先服务个人工作流，但 brief 已定调未来演进到 P3 公司级合规（告知、保留期、可控共享、去敏派生物才可上云做 L3）`[已确认]`。若在 P1 忽略治理字段，P3 改造将面临历史数据无法定权、无法批量清理、原句随派生物泄露三类事故。因此，治理能力**从 P1 起作为一等 Schema 字段内建**，通过策略档位（`personal` / `enterprise`）控制开关强度。

### 7.1 告知标记（Consent & Notice）

在 L1 `Scene` 与 L2 `SceneExtraction.governance.consent` 中显式建模：

| 字段 | 枚举 / 类型 | 语义与管线硬门禁 |
|---|---|---|
| `notice_status` | `"not_required_solo"` \| `"unknown"` \| `"disclosed_verbal"` \| `"disclosed_system"` \| `"explicit_consent"` \| `"declined_must_purge"` | • `declined_must_purge`：**硬阻断 L2**，进入原始音频与转写强制清除队列（仅保留脱敏审计墓碑）；<br>• `unknown`：`personal` 档允许本人本地 L1/L2，但**硬阻断一切跨人共享与云端 L3 导出**；`enterprise` 档对外部通话可配置为挂起 L2 待补录告知；<br>• `disclosed_*` / `explicit_consent` / `not_required_solo`：满足告知前置条件。 |
| `capture_context` | `"personal_local"` \| `"work_internal"` \| `"work_external_client"` \| `"regulated_restricted"` | 结合会议软件/参与者/手动规则打标；`regulated_restricted` 默认永久锁在本地，不可导出。 |
| `notice_evidence` | `string \| null` | 轻量说明（如“检测到钉钉录屏/录制提示”“用户手动确认已口头告知”）。 |

### 7.2 分级保留期与级联清理（Tiered Retention & Tombstone）

公司制度通常要求**原始音频短留、全文转写中留、结构化决策与待办长留**。Schema 中通过 `governance.retention` 支持三层独立 TTL：

```json
{
  "retention": {
    "policy_id": "corp_std_a7_t30_l2_365",
    "audio_expires_at_ms": 1796495400000,
    "transcript_expires_at_ms": 1798482600000,
    "l2_expires_at_ms": 1827426600000,
    "legal_hold": false,
    "tombstone_state": "active"
  }
}
```

- **四阶段状态机与关键级联规则**：
  1. `active`：音频、转写、L2 均可用。
  2. `audio_purged`：原始音频到期删除，保留转写与 L2（与现有 UI `textonly` 状态无缝兼容`[已确认]`）。
  3. `transcript_purged`：完整转写到期删除，仅保留 L2 结构化结论。**关键安全联动**：进入此状态时，清理任务**必须同步将 L2 所有 `evidence_refs[].quote_exact` 置为 `null`**（仅保留 `start_ms`、`utterance_id`、`quote_hash`），彻底杜绝转写原句借证据引用绕过保留期！
  4. `purged`：L2 到期删除，仅留不可逆墓碑记录（`scene_id`, `purged_at_ms`, `policy_id`），下一次同步到 Omarchy 时触发本地 `~/.cache/<插件 ID>/` 同步清除，防止缓存残留。

### 7.3 可共享派生物与上云门禁（Shareable Derivative）

严格划定四级数据边界（`privacy_class`）：
1. `L0_raw_audio`：禁止离端（仅 WIN 与本人 Omarchy 受控 0600 缓存）。
2. `L1_verbatim_transcript`：仅 WIN 本地模型推理与本人缓存，**禁止上云**。
3. `L2_private_structured`：含真实人名与 `quote_exact`，仅本人本地查询。
4. `L2_shareable_derivative`：**唯一允许导出给 L3 云端/公司批准模型或团队共享的形态**。

**生成 `L2_shareable_derivative` 的强制白名单门禁**：
- **前置校验全部通过**才允许将 `l3_handoff.exportable` 置为 `true`：
  1. `consent.notice_status ∈ {not_required_solo, disclosed_verbal, disclosed_system, explicit_consent}`；
  2. `capture_context != "regulated_restricted"` 且用户未勾选“本地私密锁”；
  3. 仅导出处于 `confirmed` 或经策略放行的 `auto` 级别结构化项（过滤掉 `dismissed` 与低置信幻觉项）。
- **白名单投影 + 去敏变换**（绝不用黑名单删字段，防止新字段漏脱敏）：
  - 仅包含：`scene_id`, `scene_type`, `time_bucket`（可按策略粗化到半小时/天）, `title`, `topics`, `summary_bullets.text`, `decisions`, `commitments`, `action_items`, `open_questions`, `sanitized_entities`；
  - **彻底剥离**所有 `quote_exact`、`text_raw`、`text_clean`、`audio_ref`、`window_title` 细节；
  - 可配置 PII/敏感实体替换器（手机号、邮箱、证件号、报价敏感金额、外部客户真名 → 稳定匿名代号如 `[EXT_ORG_1]`），还原映射表仅留在 WIN 本地。

---

## 8. 方案对比与推荐（含 P1 验收标准）

### 8.1 L1 场景分段策略对比

| 维度 | 方案 A：纯规则启发式 | 方案 B：全量 LLM 滑窗切分 | **方案 C：两阶段混合（规则粗切 + 条件触发小模型精修）【推荐】** |
|---|---|---|---|
| **核心做法** | 静音间隔 + 声道切换 + 说话人突变 + 窗口白名单确定性切分与分类 | 全天转写按滑动窗口送本地 LLM 端到端切边界与定类型 | Stage 1A 确定性去回声/硬切/噪音媒体快速预判/软边界打分；Stage 1B 仅在模糊软边界、>35min 长段、低置信分类时调本地小模型复核 |
| **WIN 本地算力成本** | 极低（CPU 毫秒级） | 高（整天含大量噪音/播客全量过 LLM，易与 SenseVoice 抢 GPU） | **低**（约 70%–85% 场景无需 LLM 介入，单次复核仅 400–800 tokens） |
| **背靠背会议切分能力** | 差（无长静默时极易误合并） | 好 | **好**（窗口标题变更 + 说话人突变 + 超长段语义探测三保险） |
| **边界稳定性（对 L2 缓存影响）** | 极高（确定性） | 低（小模型边界微抖会连带击穿下游 L2 缓存） | **高**（硬边界确定性锁定，仅模糊点复核且配 IoU≥0.70 `scene_id` 继承） |
| **移动端（零屏幕信号）适配度** | 中（缺窗口信号时分类易偏） | 好 | **好**（无屏幕时自动将不确定场景交 Stage 1B 分类复核） |

### 8.2 L2 结构化抽取策略对比

| 维度 | 方案 1：朴素单次全量 Prompt | 方案 2：多阶段拆分 Prompt（3–4 Pass） | **方案 3：分流单次受控 JSON + 确定性证据回填 + 长会 Map-Reduce【推荐】** |
|---|---|---|---|
| **核心做法** | 所有场景统一单次调 LLM 输出全部 JSON 字段 | 每个场景分别跑：摘要/角色 → 行动项 → 实体 → 证据自检 | 按 `scene_type` 路由不同轻重 Prompt（噪音跳过、媒体极简）；用短行号 `[1..N]` + JSON Schema 约束单次抽取；后端确定性回填时间戳并拦截无证据项；>20 分钟场景 15min 重叠窗 Map-Reduce |
| **本地小模型（`inkling-2-mini` 级）适配度** | 差（长会超上下文、数字时间戳易幻觉、播客误抽待办） | 中（单任务压力小，但 3–4 倍耗时易积压队列，且承诺与待办跨 Pass 易重复） | **最优**（行号索引消除时间戳幻觉；按类型分流省算力；单次调用保字段间一致性） |
| **吞吐与延迟** | 快 | 慢（3–4×） | **快**（仅超长会或偶发校验失败才多 1 次调用） |
| **工程复杂度** | 低 | 高（多 Prompt 编排 + 跨 Pass 去重） | **中**（清晰的确定性校验器 + 1 套 Map-Reduce 归并） |

### 8.3 推荐落地方案与 P1 验收标准

**推荐组合**：**L1 方案 C（两阶段混合） + L2 方案 3（分流受控单次抽取 + 确定性回填 + 长会 Map-Reduce）**。

为确保设计可直接验收，建议在 P1 上线前用 **3–5 天真实脱敏语料 + `recall_demo.py` 扩展场景集** 做基准验收：

| 验收维度 | 目标指标（P1 验收线） | 检验方式 |
|---|---|---|
| **L1 媒体/噪音防误抽** | 播客/网课/新闻/电影/环境噪被误判为会议/通话并产生待办的假阳性率 **< 5%** | 人工抽检含媒体播放的典型工作日 |
| **L1 场景完整度** | 单场 30–60 分钟会议中途 1–2 分钟静默不被切碎；背靠背会议切分召回率 **≥ 80%** | 黄金标注集（≥ 20 个真实/构造场景） |
| **L2 证据可溯源性** | 展示出的决定/承诺/待办 **100%** 携带合法 `EvidenceRef` 且点击跳播偏差在 `ts_precision` 允许误差内 | 自动化校验器 + UI 点选跳播回归 |
| **L2 幻觉与结构合法性** | 经确定性校验后无证据编造项拦截率 **100%**；端到端有效 JSON 产出率 **≥ 98%** | 批量跑黄金集统计失败率与重试率 |
| **WIN 资源与稳定性** | 跑 L1/L2 批处理期间，Screenpipe 录音连续零中断（`stalledMin` 不触发）、实时转写不积压；1 小时会议 L1+L2 总耗时 **≤ 90 秒**（待 B2 实测校准） | WIN 实机压测 + 监控日志 |
| **回听 UI 降级与隐私** | WIN 离线/模型不可用时无缝回退物理片段播放；`RECALL_REDACT=1` 截图检查语义文本零明文外泄 | `--demo` 模式全场景 + 脱敏截图回归 |

---

## 9. 需要用户拍板的问题（共 4 项）

以下 4 项无法由技术推断单方面决定，拍板后即可冻结接口并衔接 Codex 的 L0 摸底进入 P1 开发：

### 问题 1：WIN 侧语义数据的 P1 主存储形态【已拍板：选项 A】
- **已确认方案（选项 A）**：P1 起在 WIN 上建立独立 SQLite（`<数据目录>\recall.db`，WAL 模式，零侵入 Screenpipe DB）+ 单槽位低优先级异步 worker，并采用读写物理分离的 SSH 桥接（`recall_win.js` 只读 + `recall_win_mutate.js` 白名单只写 `user_overrides`）。完整 DDL、算力护栏与 P2 多端预留见 [l1-runtime-storage-multidevice-spec.md](l1-runtime-storage-multidevice-spec.md)。

### 问题 2：音视频消费场景（播客 / 网课 / 视频 / 影视）的 L2 默认行为【已拍板：降噪隔离优先】
- **已确认方向（对应原选项 A 深化）**：**降噪隔离优先**——纯娱乐/音乐零 LLM 跳过（`skipped_media_noise`），网课/视频默认仅留标题且硬禁抽待办（`minimal_media`），含用户边看边口述批注时仅抽批注轨想法/待办（`commentary_only`），需要整理课程笔记时手动点「提取要点」（`media_notes_on_demand`）。细化规则、4 条音频入路及防误杀护栏详见 [media-consumption-design.md](media-consumption-design.md)。

### 问题 3：L2 → 热词（`vocabularyWords`）闭环的自动化程度
- **选项 A（推荐）**：**分层审批**——纯偏置词（仅用于 ASR prompt 偏置，不改写原文）跨 2 个场景自动进待审列表，支持一键批量入库（或由用户开关控制自动晋升）；**带字面替换（`replace_with`）的词条强制逐条人工确认**，且纠错替换优先落在 Recall 自有 L0 可逆词典中，避免触发 Screenpipe 无词边界字面替换误伤。
- **选项 B**：所有热词（含纯偏置词与替换词）全部严格人工逐条审批后再写入。
- **选项 C**：高频实体自动写回 Screenpipe `vocabularyWords`（不推荐：替换风险与词表噪音难以控死）。

### 问题 4：P1 的合规治理运行档位
- **选项 A（推荐）**：P1 即在 Schema 中完整落位 `consent`、`retention`、`privacy_class` 与 `l3_handoff`，运行时默认启用 **`personal` 宽松档**（未知告知状态不阻塞本人本地查看与 L2 抽取，但**硬阻断任何外发上云/共享**），待 P3 公司制度明确后零迁移切换 `enterprise` 档。
- **选项 B**：P1 即按 **`enterprise` 严格档**运行（未标记告知的会议/外部通话默认挂起 L2 或强制人工确认后处理，并立刻设定音频/转写/L2 三层自动过期天数）。

---

*L1 全线专项设计已封板；请拍板剩余两项 L2 相关问题（例如 `3A 4A`），待与 Codex L0 摸底对齐 `UnifiedUtterance` 字段后即可冻结 P1 实施合同。*
