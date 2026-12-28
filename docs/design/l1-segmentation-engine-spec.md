# 回听 L1 工程规格：切分与归类算法引擎（⑤）

- **文档状态**：工程规格稿（基于 `/plan` 确认产出，可直接用于核心算法库编码与单测）
- **日期**：2026-11-30
- **所属总设计**：[l1-l2-design.md](l1-l2-design.md)
- **消费的上游专项规则**：
  - [media-consumption-design.md](media-consumption-design.md)（音视频消费 4 入路与边看边口述批注）
  - [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md)（会议/通话/交谈、背靠背切分与独自口述/噪音边界）
  - [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)（说话人解析与 53% `speaker=null` 降级、屏幕窗口压缩）
- **配套运行时规格**：[l1-runtime-storage-multidevice-spec.md](l1-runtime-storage-multidevice-spec.md)（调度、WIN SQLite 存储、人工覆盖回放与多端接入）
- **设计目标**：将 L1 切分与归类抽象为**与 IO/数据库完全解耦的纯算法引擎**，支持确定性单测、增量防抖、`scene_id` 稳定继承及本地小模型熔断降级。

> **事实标注约定**：`[已确认]`（本仓库代码 / Codex 实机探针 / 上游源码证实）、`[未验证猜测]`（工程推断，待实机校准）、`[查不到]`（需后续基准测试定参）。

---

## 0. 五阶段引擎流水线总览

```mermaid
flowchart TD
    S0["Stage 0: 装窗与预处理\n(跨午夜 +-30min 窗 / 28s 事件投影 / probable_echo 剥离 / 说话人预处理)"] --> S1A["Stage 1A: 确定性硬切 + 软边界打分\n(人工锚点 / 存活窗 8min 放宽 / 覆盖率衰减 / 突发通话抢占)"]
    S1A --> GATE{"是否命中 Stage 1B 条件?\n(0.45<=S<0.75 / >35min 长段 / 分类置信<0.80)"}
    GATE -- "否 (约 75-85%)" --> S1C
    GATE -- "是" --> LLM{"WIN 8080 可用且未熔断?"}
    LLM -- "是" --> S1B["Stage 1B: 受控 JSON 本地小模型复核\n(输入 <=800 tokens, 超时 <=15s)"]
    LLM -- "否" --> DEG["纯规则降级\n(标 l1_degraded_no_llm=true)"]
    S1B --> S1C["Stage 1C: 后处理与子窗规划\n(6-15s 短口述抢救 / 2min 口述合并 / 停顿对齐 15min sub_windows)"]
    DEG --> S1C
    S1C --> S1D["Stage 1D: 防抖与 scene_id 稳定继承\n(加权 IoU>=0.70 / 1拆N 与 N合1 重定向 / 人工覆盖回放)"]
```

---

## 1. 引擎接口签名与版本化配置（`L1Config`）

### 1.1 纯函数引擎入口

引擎核心函数**不直接读磁盘、不直接调 SSH/SQLite**，所有外部依赖（含 Stage 1B 本地小模型客户端）以接口注入，确保可在任何开发机用 JSON fixture 毫秒级跑完回归单测：

```text
run_l1_window(
  window_bounds:   { start_ms: int64, end_ms: int64, target_date: "YYYY-MM-DD" },
  utterances:      UnifiedUtterance[],     // 已按 (start_ms, channel, utterance_id) 升序
  screen_spans:    ScreenSpanBundle | null,// focused_spans + alive_special_spans
  speaker_reg:     SpeakerRegistry,        // spk:self 与 speaker_aliases 映射
  prev_scenes:     SceneRecord[],          // 本窗已有旧场景（用于防抖与 scene_id 继承）
  user_overrides:  UserOverrideEvent[],    // 按 created_at_ms 升序的不可变人工操作流
  cfg:             L1Config,               // 版本化阈值配置
  llm_client:      Stage1BClient | null    // null 或熔断时走纯 Stage 1A 降级
) -> L1WindowResult {
  scenes:          SceneRecord[],          // 新一代场景（含 L1ToL2Bundle 核心数据）
  redirects:       SceneRedirect[],        // N合1 吸收重定向记录
  l1_cache_key:    string,
  degraded_no_llm: boolean,
  diagnostics:     L1Diagnostics           // 边界得分、触发次数、耗时（绝不含转写明文）
}
```

### 1.2 版本化参数总表（`L1Config`，进入 `l1_rule_ver` 哈希）

为避免阈值散落在代码各处导致缓存失效混乱，所有核心阈值统一收敛于 `L1Config`（序列化后参与计算 `l1_rule_ver`）：

| 参数名 | 默认值 | 单位 / 范围 | 来源规范与含义 |
|---|---|---|---|
| `rule_schema_ver` | `"l1_rules_v1.0"` | string | 规则逻辑主版本号 |
| `midnight_pad_ms` | `1_800_000` | ms (30 min) | 按天装窗时向前后各扩展 30 分钟，保障跨午夜场景不被腰斩 |
| `echo_window_ms` | `3_000` | ms | `mic` 句与 `sys` 句回声比对的双向时间容差 |
| `echo_jaccard_min` | `0.75` | `[0, 1]` | 去标点 bigram Jaccard ≥ 0.75 判为 `probable_echo` |
| `hard_gap_default_ms` | `300_000` | ms (5 min) | 默认硬静默切分阈值 |
| `hard_gap_alive_mtg_ms` | `480_000` | ms (8 min) | 存活会议窗期间放宽的硬静默切分阈值 |
| `soft_gap_scan_min_ms` | `20_000` | ms | 触发软边界扫描的最小语音间隔 |
| `soft_split_low` | `0.45` | `[0, 1]` | `S < 0.45` 直接不切；`[0.45, 0.75)` 交 Stage 1B 复核 |
| `soft_split_high` | `0.75` | `[0, 1]` | `S >= 0.75` 强软边界直接切分 |
| `long_scene_scan_ms` | `2_100_000` | ms (35 min) | 超长连续段触发背靠背会议周期探测阈值 |
| `spk_interp_max_dur_ms` | `2_000` | ms | 允许局部连续性插值的 `speaker=null` 句最大时长（对齐 `identify_gate.rs` `[已确认]`） |
| `spk_interp_max_gap_ms` | `5_000` | ms | 插值句与前后同说话人锚定句的最大间隔 |
| `spk_known_ratio_full` | `0.40` | `[0, 1]` | 说话人 Jaccard 满权重所需原始非空覆盖率 |
| `spk_known_ratio_zero` | `0.20` | `[0, 1]` | 覆盖率低于此值时说话人突变权重归 0 |
| `call_preempt_min_ms` | `20_000` | ms | 后台媒体播放期间突发通话抢占切出的最小持续交互时长 |
| `interruption_split_ms` | `60_000` | ms | 会议中途外部插曲达到此时长才切为独立 `call` |
| `short_memo_floor_ms` | `15_000` | ms | 低于此时长的单人 `mic` 段需走短口述抢救规则 |
| `solo_memo_merge_gap_ms` | `120_000` | ms (2 min) | 同机主零散口述合并为单卡的最大静默间隔（已拍板默认值） |
| `media_mic_auto_min` | `0.80` | `[0, 1]` | 纯 `mic` 无窗口入路自动归媒体的 Precision-First 高置信门槛 |
| `subwin_trigger_ms` | `1_200_000` | ms (20 min) | 超过此时长触发 L2 Map-Reduce 分段子窗 |
| `subwin_target_ms` | `900_000` | ms (15 min) | 子窗目标主时长（允许 ±60s 按停顿弹性对齐） |
| `subwin_overlap_ms` | `120_000` | ms (2 min) | 相邻子窗重叠时长，防边界处承诺/决定丢失上下文 |
| `scene_id_inherit_min` | `0.70` | `[0, 1]` | 重算时继承旧 `scene_id` 的最低加权相似度 |
| `stage1b_timeout_ms` | `15_000` | ms | 单次 Stage 1B 本地模型请求硬超时 |
| `stage1b_breaker_fails` | `3` | count | 连续失败达到此次数后自动熔断退回 Stage 1A |

---

## 2. Stage 0 & Stage 1A 精确确定性算法规格

### 2.1 Stage 0：装窗与四步预处理
1. **跨午夜缓冲装窗**：处理目标日 `D` 时，拉取时间范围 `[day_start(D) - midnight_pad_ms, day_end(D) + midnight_pad_ms]` 内的全部 `utterances`、`screen_spans` 与 `prev_scenes`；若有旧跨日场景起始早于 `day_start(D) - 30min` 且跨入 `D`，自动将装窗起点前移至该旧场景的 `start_ms`（最多前扩 6 小时），保证跨夜通话完整装窗。
2. **合批长文件与时间单调化**：`[已确认]` `b4324d1` 后物理块可能为 60s/90s 合批 MP4，单文件含多句；Stage 0 仅信任 `utterances[].start_ms / end_ms` 绝对毫秒时间（若 `end_ms < start_ms` 钳位至 `start_ms`），按 `(start_ms, channel_order, utterance_id)` 稳定排序。
3. **SenseVoice 28s 切片事件投影**：`[已确认]` 依据 Codex `l0-recon-20261129.md`（L0 实机摸底记录，未收入本仓库），SenseVoice 的 `lang/emotion/event` 是 28 秒切片单值标签。Stage 0 保留每个切片窗口 `tag_spans[]`，计算后续候选场景内 `BGM/Music/Applause/Laughter` 的**切片时间覆盖占比**（绝不因单个切片标签一刀切整场）。
4. **回声标记 + 说话人预处理**：
   - 先执行 `Echo Guard`（[media-consumption-design.md](media-consumption-design.md) 第 3.2 节）：标记 `probable_echo = true`，所有后续静默间隔与轮转计算**仅在非回声有效句序列 `E[]` 上进行**；
   - 再执行 `speaker_aliases` 映射（将已认领/标定的原始 ID 归一化至 `spk:self` 或 `spk:person:<ulid>`）以及四条件局部连续性插值（[l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md) 第 3 节）。

### 2.2 Stage 1A：确定性硬切分 + 软边界打分

#### 1) 硬边界判定优先级（依次检查相邻有效句 `E[i-1]` 与 `E[i]`）
1. **人工显式 `split` 锚点**：若 `user_overrides` 指定在 `E[i].utterance_id` 前拆分 → **强制切分**（最高优先级，且受人工 `merge` 保护区间豁免下面 2–5 项）；
2. **物理采集源硬切换**：`E[i-1].device_id != E[i].device_id` 且两者无多端重叠归并关系 → **强制切分**；
3. **会议窗口生命周期跃迁**：`alive_special_spans`（`category == "meeting_active"`）在 `[E[i-1].end_ms, E[i].start_ms]` 之间出现“旧窗关闭 + 新窗打开”或会议主题实质变化 → **强制切分**（背靠背会议 Level 1）；
4. **突发通话抢占媒体**：前段处于纯单向媒体态，自 `E[i]` 起出现会议窗激活或真实双路交互持续 `>= call_preempt_min_ms (20s)` → **强制切分**；
5. **长静默断层**：`gap_ms = E[i].start_ms - E[i-1].end_ms`，若期间存在同一持续存活会议窗则阈值为 `480_000 ms`，否则为 `300_000 ms`；`gap_ms >= threshold` → **强制切分**。

#### 2) 软边界打分伪代码（对硬切出的每段大块内部扫描）

```python
def score_soft_boundary(E, i, screen_spans, cfg) -> tuple[float, list[str]]:
    """计算有效句 E[i-1] 与 E[i] 之间的候选软边界分 S ∈ [0, 1] 与触发原因。"""
    gap_ms = max(0, E[i].start_ms - E[i - 1].end_ms)
    alive_mtg = has_same_alive_meeting(screen_spans, E[i - 1].end_ms, E[i].start_ms)
    score, reasons = 0.0, []

    # 1. 语音静默贡献（存活会议窗打 0.6 折防切碎）
    if gap_ms >= cfg.soft_gap_scan_min_ms:
        g_w = 0.45 if gap_ms >= 210_000 else (0.30 if gap_ms >= 120_000 else (0.15 if gap_ms >= 60_000 else 0.0))
        if g_w > 0:
            score += g_w * (0.6 if alive_mtg else 1.0)
            reasons.append(f"gap:{gap_ms}ms")

    # 2. 交互模式跃迁（前后 >= 60s 稳定窗：two_way <-> sys_only <-> mic_only）
    if stable_mode_transition(E, i, min_stable_ms=60_000):
        score += 0.35
        reasons.append("mode_transition")

    # 3. 会议/媒体窗口关闭或新开（忽略单纯切屏失焦）
    if meeting_or_media_window_ended_or_started(screen_spans, E[i - 1].end_ms, E[i].start_ms, min_sys_quiet_ms=60_000):
        score += 0.40
        reasons.append("window_lifecycle")

    # 4. 说话人集合突变（覆盖率感知衰减，兼容 53% speaker=null）
    known_ratio, avg_conf, jaccard = speaker_window_jaccard(E, i, half_win_ms=120_000, exclude_self=True)
    if known_ratio > cfg.spk_known_ratio_zero and avg_conf >= 0.60 and jaccard < 0.25:
        scale = min(1.0, (known_ratio - cfg.spk_known_ratio_zero) / (cfg.spk_known_ratio_full - cfg.spk_known_ratio_zero))
        score += 0.30 * scale
        reasons.append(f"speaker_shift:j={jaccard:.2f},r={known_ratio:.2f}")

    # 5. 散会 + 开场仪式语锚点（背靠背同房换人）
    if gap_ms <= 60_000 and has_closing_then_opening_ritual(E, i, radius_ms=30_000):
        score += 0.40
        reasons.append("ritual_boundary")

    # 6. 持续语种/声学跃迁（排除媒体+中文批注场景防误切）
    if not is_media_with_commentary_context(E, i, screen_spans):
        if stable_lang_or_bgm_transition(E, i, min_stable_ms=60_000):
            score += 0.20
            reasons.append("acoustic_or_lang_shift")

    return min(1.0, score), reasons
```

- 决策：`S >= 0.75` → 直接切分；`0.45 <= S < 0.75` → 记为 `CandidateBoundary`，提交 Stage 1B；`S < 0.45` → 不切。
- 对每个切出的候选段执行规则归类（融合 [media-consumption-design.md](media-consumption-design.md) 与 [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md) 决策树），产出 `(scene_type, media_subtype?, rule_confidence)`；凡 `rule_confidence < 0.80` 或段长 `> 35 min` 的段，加入 Stage 1B 任务队列。

---

## 3. Stage 1B 本地小模型受控协议（WIN `8080` `inkling-2-mini`）

### 3.1 严格约束原则
1. **条件触发、低成本**：仅处理 3 类微任务（`boundary_judge`、`long_scene_scan`、`type_disambiguate`），日常约 **75%–85%** 场景完全不进 Stage 1B。
2. **上下文极简裁剪**：每项任务仅送精简短行号（`[1]..[16]`）与窗口摘要，单次输入硬上限 **≤ 800 tokens**，输出硬上限 **≤ 120 tokens**，配合 `temperature = 0` 与 JSON Schema 约束解码（若本地服务不支持 grammar，则用严格正则提取 + 失败即回退）。
3. **硬超时与熔断降级**：单次请求超时 `15s`；连续 `3` 次超时 / HTTP 5xx / 非法 JSON 触发熔断（冷却 5 分钟），引擎立刻无缝退回纯 Stage 1A 结果并标记 `l1_degraded_no_llm = true`，**绝不阻塞场景生成与 UI 查看**。

### 3.2 示例 A：Stage 1B `boundary_judge` 请求 JSON（精简规范化输入）

```json
{
  "task": "boundary_judge",
  "prompt_version": "l1_stage1b_boundary_v1.0",
  "max_output_tokens": 96,
  "candidate": {
    "gap_ms": 42000,
    "soft_score": 0.62,
    "reasons": ["ritual_boundary", "speaker_shift:j=0.18,r=0.52"],
    "window_before": "腾讯会议 - 项目同步",
    "window_after": "腾讯会议 - 项目同步"
  },
  "before_lines": [
    { "idx": 1, "t": "10:29:12", "ch": "sys", "sp": "说话人 3", "text": "行，那接口文档的问题就按这个方案推进。" },
    { "idx": 2, "t": "10:29:28", "ch": "mic", "sp": "我", "text": "好的没问题，今天就先到这，辛苦各位。" },
    { "idx": 3, "t": "10:29:36", "ch": "sys", "sp": "说话人 3", "text": "好，拜拜。" }
  ],
  "after_lines": [
    { "idx": 4, "t": "10:30:18", "ch": "sys", "sp": "说话人 7", "text": "哈喽能听到吗？咱们开始过一下下周的客户演示。" },
    { "idx": 5, "t": "10:30:25", "ch": "mic", "sp": "我", "text": "能听到，我先把屏幕共享一下。" }
  ]
}
```

### 3.3 示例 B：Stage 1B `boundary_judge` 受控输出 JSON

```json
{
  "schema_version": "l1_1b.v1",
  "task": "boundary_judge",
  "decision": "split",
  "confidence_grade": "high",
  "reason_code": "new_meeting_same_room",
  "brief_note": "前段已完成散会道别，后段由新说话人开启客户演示议题。"
}
```

- **后端采纳阈值**：仅当 `decision == "split"` 且 `confidence_grade ∈ {"high", "medium"}` 时采纳切分（`long_scene_scan` 要求 `confidence_grade == "high"` 且 `split_after_idx` 落在合法行号范围内）；其余情况保持 Stage 1A 默认决策。

---

## 4. Stage 1C 后处理与按停顿对齐的 `sub_windows` 切分

1. **短口述抢救与微碎片清理**（执行顺序严格固定）：
   - 对有效语音 `< 15s` 的单人 `mic` 段执行短口述抢救门禁（[l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md) 第 4.2 节）：命中即保留为 `solo_memo`，否则归入 `ambient_noise` 或吸收进紧邻 `< 45s` 的同类型主场景。
2. **零散 `solo_memo` 合并**：
   - 相邻两段 `solo_memo` 若语音间隔 `<= solo_memo_merge_gap_ms (120s)` 且无人工 `split` 阻隔、无其他有效场景穿插 → 合并为 1 个 `solo_memo` 场景（L2 仍按主题拆出独立要点/待办）。
3. **超长场景按自然停顿对齐的 `sub_windows[]` 生成**：
   - 若单场景时长 `<= 20 min`（或有效总字数 `<= 3,500` 字）→ 仅生成 1 个覆盖全场的 `sub_window`；
   - 若超过 `20 min`（如 90 分钟 – 3 小时评审会）：
     - 从 `cur_start = scene.start_ms` 起步，设定目标切点 `target_end = cur_start + 15 min`；
     - 在 `[target_end - 60s, target_end + 60s]` 弹性窗口内搜索**最优自然切点**（优先级：① 最大静默间隔 `gap_ms` ≥ 2s → ② 说话人/声道切换处 → ③ 句尾标点处），**绝不在一句话中间劈断**；
     - 下一子窗起点回退 `2 min`（`next_start = actual_end - 120s`，同样对齐到该时刻附近完整句首），保障跨窗承诺/决定上下文完整；
     - 末窗剩余不足 `4 min` 时直接并入上一个子窗，不留短尾巴。

---

## 5. Stage 1D 防边界抖动（Debounce）与 `scene_id` 稳定继承

### 5.1 为什么需要防抖与 ID 继承
每次新句补齐、延迟转写落库或窗口重算时，若轻微边界漂移就给场景发新 `scene_id`，会导致：① 用户在 UI 点过的待办确认、人工改类型、收藏深链全部失联；② 下游 L2 缓存大面积击穿重烧 GPU。

### 5.2 增量防抖纪律
- **已 `sealed` 场景局部冻结**：若某旧场景已处于 `sealed` 或 `edited` 状态，且本次重算中其内部有效句指纹 `utterances_sig` 未变化、也未落入迟到音频影响区间，则**直接原样复用该旧场景**，不因当天远处出现新录音而重切它。

### 5.3 加权相似度与 `scene_id` 继承矩阵

对需要重算区间内产生的新场景集合 `N[]` 与旧场景集合 `O[]`，计算两两加权重叠分：

$$\text{sim}(n, o) = \begin{cases} 0.6 \cdot \text{Jaccard}(U_n, U_o) + 0.4 \cdot \text{IoU}_{\text{time}}(n, o), & |U_n \cup U_o| > 0 \\ \text{IoU}_{\text{time}}(n, o), & |U_n \cup U_o| = 0 \end{cases}$$

| 拓扑情形 | 判定条件 | `scene_id` 继承与重定向规则 | 下游影响 |
|---|---|---|---|
| **1 对 1（常规微调）** | 互为最大匹配且 `sim >= 0.70` | **直接继承 `o.scene_id`** | 若 `l2_input_digest` 未变，L2 缓存 100% 命中零重算 |
| **1 拆 N（旧大卡被切开）** | 多个 `n_k` 落在同一旧场景 `o` 内（各 `n_k` 与 `o` 覆盖率均 `>= 0.70`） | **唯一胜出者继承 `o.scene_id`**（优先级：含人工编辑 `user_overrides` 者 > 有效语音时长最长者）；其余新段分配新 ULID，并写 `split_from_scene_id = o.scene_id` | 胜出段自动保留历史人工标注并标记 `stale_after_split` 提醒复核 |
| **N 合 1（碎卡被合并）** | 多个旧场景 `o_k` 被并入同一新场景 `n` | 含人工编辑或有效语音最长的 `o_win` 胜出，**`n` 继承 `o_win.scene_id`**；其余被吸收的 `o_other` 写入 `l1_scene_redirects(from_id=o_other, to_id=o_win)` 并置 `tombstoned` | 旧深链/旧 L3 外键查 `o_other` 时自动透明重定向至 `o_win`，零 404 |
| **全新场景** | 与所有旧场景 `sim < 0.70` | 分配新 ULID（时间有序） | 正常入队等待封口与 L2 |

---

## 6. 纯算法单元测试矩阵（15 类本地 Fixture 用例）

所有用例均脱离 WIN SSH、SQLite 与真实 GPU，可在本地用构造 JSON 夹具 + Mock `Stage1BClient` 毫秒级跑通：

| # | 测试用例 | 验证断言 |
|---|---|---|
| T01 | 跨午夜 23:45–00:20 通话（以次日 `D+1` 装窗运行） | 产出单个 `scene_id`，`spans_midnight = true`，`primary_date = D` |
| T02 | 45 分钟会议中途切屏 VSCode + 4 分钟静默（`alive_meeting_windows` 存活） | 保持 1 个 `meeting`，不被 300s 默认阈值切断 |
| T03 | 同场景但会议窗已关闭 + 90s 静默 | 正常封口切开 |
| T04 | 背靠背钉钉会间隔 30s（窗口标题变化） | 硬切为 2 个 `meeting`，无需调 Stage 1B |
| T05 | 背靠背同房腾讯会议间隔 40s（靠散会/开场语 + Stage 1B Mock） | 软边界命中 `0.45–0.75`，Mock 返回 `split` 后精准切开 |
| T06 | `Path-2` 外放看 B 站 + 回声进 `mic` + 2 条机主批注 | 回声 100% 标 `probable_echo`，产出 `media_consumption` + `has_user_commentary = true` |
| T07 | 后台播视频第 10 分钟突然接入 3 分钟钉钉语音 | 突发通话抢占，切出 `[媒体1, 通话, 媒体2]` 3 段 |
| T08 | 55% 短句（<2s）`speaker=null` 的线下 2 人交谈 | 局部插值不误判换人，覆盖率衰减平滑生效，归 `in_person_chat` |
| T09 | 8 秒短口述（“记一下周五前发报价表”）vs 6 秒写代码嘀咕（“怎么又报错了”） | 前者抢救为 `solo_memo`，后者归 `ambient_noise` |
| T10 | 10 分钟内 3 条间隔 90s 的口述 | 合并为 1 张 `solo_memo` 卡 |
| T11 | 95 分钟评审会 `sub_windows` 切分 | 产出 6–7 个 15min 子窗（2min overlap），所有切点落在句间停顿，零腰斩句 |
| T12 | 增量补齐 2 句延迟转写（1 对 1，`sim = 0.88`） | 严格继承原 `scene_id`，远处已 `sealed` 场景零抖动 |
| T13 | 人工 `split` 把 1 场旧会一分为二（1 拆 N） | 较长/含标注子段继承旧 `scene_id`，另一段发新 ULID 并带 `split_from_scene_id` |
| T14 | 人工 `merge` 把 2 张碎卡合二为一（N 合 1） | 胜出段继承旧 ID，被吸收 ID 写入 `l1_scene_redirects` |
| T15 | Stage 1B 连续 3 次超时触发熔断 | 自动降级纯 Stage 1A，产出合法场景且 `degraded_no_llm = true`，不抛异常 |
