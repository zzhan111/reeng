# 回听 L1 专项设计：工作沟通与独白/噪音场景（`meeting` / `call` / `in_person_chat` / `solo_memo` / `ambient_noise`）

- **文档状态**：专项设计稿（基于 `/plan` 确认产出，供 P1 冻结与验收）
- **日期**：2026-11-29
- **所属总设计**：[l1-l2-design.md](l1-l2-design.md)
- **配套专项**：
  - [media-consumption-design.md](media-consumption-design.md)（音视频消费降噪隔离，与本文共同拼齐全部 7 类 L1 `scene_type`）
  - [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)（说话人身份解析与屏幕上下文底座，本文直接消费其输出的 `speaker_ref` 与 `WindowSpan`）
- **上游实机摸底**：`l0-recon-20261129.md`（L0 实机摸底记录，未收入本仓库）
- **范围边界**：纯 L1 场景规则与数据契约设计，不改动 `bin/` / `qml/` 业务代码，不写 QML。

> **事实标注约定**：`[已确认]`（本仓库代码 / Codex 实机探针 / 上游 `screenpipe/screenpipe` 源码核实）、`[未验证猜测]`（工程推断，待实机复核）、`[查不到]`（需用户确认或现场实测）。

---

## 1. 为何替代 Screenpipe 会议检测（`meeting_ended = 0` 根因与 L1 原则）

### 1.1 现状与已核实的根因
- `[已确认]` 来自移动管线简报（早期工作记录，未收入本仓库）：WIN 上 Screenpipe 内置会议检测在 5 天日志中 `meeting_ended = 0`（从未成功触发）。
- `[已确认]` 核查上游 `screenpipe/screenpipe` 源码（`crates/screenpipe-audio/src/meeting_processes.rs`、`crates/screenpipe-audio/src/core/device.rs`、`docs/TESTING.md`）发现三类结构性盲区：
  1. **英文会议 App 与日历强依赖**：内置检测器主要针对 Zoom / Microsoft Teams / Google Meet 进程与海外日历匹配，对中文高频办公生态（钉钉、飞书、腾讯会议、微信语音/视频）覆盖弱或无规则。
  2. **Windows 通信音频端点分流（`eCommunications`）**：Teams / Zoom / 钉钉等通话软件在 Windows 上常将音频路由到“默认通信设备”而非“默认多媒体设备”；叠加 Codex 实测 WIN 6 天样本 `input / output = 5250 / 12` `[已确认]`，单靠系统声触发极易漏检。
  3. **线下场景完全盲区**：会议室面对面开会、工位旁 2 人交谈、手机/录音笔边缘录制均没有任何桌面会议进程。

### 1.2 L1 替代原则
1. **放弃实时事件触发黑盒，改用事后可重算的多信号融合**：L1 不依赖 Screenpipe 发射 `meeting_started` / `meeting_ended`，而是基于统一时间线上的**语音流 + 可选存活窗口轨迹 + 说话人轨迹（兼容 53% `speaker=null`）+ 条件触发 Stage 1B 语义复核**统一成景。
2. **高优先抢占媒体，严防漏检工作沟通**：当真实双向对话或活跃会议窗口与背景音视频并发时，工作沟通无条件抢占优先切出（与 [media-consumption-design.md](media-consumption-design.md) 第 2.3 节一致）。
3. **单轨 `mic` 友好**：即使 WIN `output` 漏配或来自移动端单声道麦，仍可凭多说话人 / 语篇问答轮转 / 存活会议窗准确识别线上通话与线下交谈。

---

## 2. 非媒体场景总决策树与中文会议规则库

### 2.1 场景互斥决策树（承接回声剥离与媒体分流之后）

```mermaid
flowchart TD
    IN["L1 非媒体候选语音块\n(已完成 probable_echo 标记与说话人预处理)"] --> W{"存在活跃会议/通话窗口\n或真实双路 mic+sys 交替?"}

    W -- "是" --> MC{"参与者规模 & 会话形态"}
    MC -- "主要 2 人 + 对话式短轮转\n或微信/语音单聊浮窗" --> CALL["call (一对一通话)"]
    MC -- ">= 3 人 / 独立会议室标题\n或持续议程讨论" --> MTG["meeting (多人会议)"]

    W -- "否 (纯 mic 或移动端单轨)" --> WIN_ONLY{"存在活跃会议窗口\n但 sys 轨缺失 (output 漏配)?"}
    WIN_ONLY -- "是 (单侧通话)" --> SINGLE_CALL["按窗口类型归 meeting / call\n标记 single_side_audio = true"]
    WIN_ONLY -- "否" --> SPK{"多说话人 / 对话轮转判定\n(兼容 53% speaker=null)"}

    SPK -- "明显 >= 3 人讨论或长段正式会议室讨论" --> MTG
    SPK -- "2-3 人非正式互动 / 工位交谈 / 问答交替" --> CHAT["in_person_chat (线下交谈)"]
    SPK -- "仅单人 (is_self 或单一近场说话人)" --> MEMO{"有效语音与短口述抢救门禁"}

    MEMO -- "有效语音 >= 15s 或 >= 2 句实质内容" --> SOLO["solo_memo (独自口述)"]
    MEMO -- "6-15s 单句命中任务/备忘/提醒/实体+时间规则" --> SOLO
    MEMO -- "无意图碎语 / 纯语气词 / 全 notext / 纯环境事件" --> NOISE["ambient_noise (背景噪音)"]
```

### 2.2 一等会议 / 通话软件声明式规则库（中文办公 + 跨国生态）

窗口规则以配置化表维护（消费 [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md) 输出的 `alive_meeting_windows[]`），**核心纪律是严格区分「常驻聊天主窗口」与「真正进行中的会议/通话窗口」**：

| 平台 | 进程名 / 域名匹配 | **进行中会议/通话窗口特征（强信号）** | **常驻主窗口排除（防误判！）** | 默认倾向类型 |
|---|---|---|---|---|
| **钉钉 (DingTalk)** | `DingTalk.exe` | 独立会议/通话子窗口，标题含「视频会议 / 语音通话 / 钉钉会议 / 正在通话」或独立会议窗体类名 | 仅主窗口标题「钉钉」无通话子窗 → **不算会议** | 独立会议窗 → `meeting`；语音单聊 → `call` |
| **飞书 (Feishu / Lark)** | `Feishu.exe`, `Lark.exe` | 独立会议窗「飞书会议 / 视频会议 / 语音通话」或浏览器 `vc.feishu.cn` / `meetings.feishu.cn` | 主窗口「飞书 - 消息/文档」→ **不算会议** | `meeting` / `call` |
| **腾讯会议 (Tencent Meeting)** | `wemeetapp.exe` | 独立会议进行窗（标题含会议号/会议主题/「腾讯会议 - 会议中」） | 启动大厅/首页窗 → **不算会议** | `meeting` |
| **微信 (WeChat)** | `WeChat.exe` | 语音/视频通话浮窗或独立通话子窗（标题含「语音通话 / 视频通话」） | 微信主聊天窗 → **不算会议** | 默认 `call`（群语音 ≥3 人转 `meeting`） |
| **Zoom** | `Zoom.exe`, `zoom.us` | 标题含 `Zoom Meeting` / `Zoom Workplace - 会议` | 仅大厅主界面 → **不算会议** | `meeting` |
| **Microsoft Teams** | `ms-teams.exe`, `Teams.exe` | 独立通话/会议窗口（含参会/共享提示） | 主聊天/频道页 → **不算会议** | `meeting` / `call` |
| **Slack Huddle** | `slack.exe` | Huddle 独立浮窗或含 `Huddle` 标题 | 主工作区窗 → **不算会议** | `call` / `meeting` |
| **浏览器会议页** | `chrome.exe`, `msedge.exe`, `firefox.exe` | 域名命中 `meet.google.com`、`meeting.tencent.com`、`vc.feishu.cn`、`zoom.us/wc`、`teams.microsoft.com` 且标签页活跃 | 普通浏览标签页忽略 | `meeting` |

> **关键防误判校验（双锁机制）**：即使命中了某会议/通话子窗口（例如开完会忘了关掉钉钉空闲会议室窗），也**必须叠加有效语音密度门禁**（窗口存活期间内至少有有效语音句或双路交互），否则不生成虚假 `meeting` 场景；若会议窗存活且持续有有效语音，则**即使前台焦点切到了 VSCode / 浏览器 / Word 文档，会议状态依然持续不断开**。

### 2.3 `meeting` vs `call` vs `in_person_chat` 精确分界矩阵

| 判定维度 | `meeting`（多人会议） | `call`（一对一通话） | `in_person_chat`（线下交谈） |
|---|---|---|---|
| **典型通道** | 双路 `mic+sys`（线上多方）；或纯 `mic`/移动端（线下会议室） | 双路 `mic+sys`（线上 1v1）；或单侧 `mic` + 语音通话窗（`output` 漏配兼容） | 纯 `mic`（WIN 近场麦 / 手机 / 录音笔） |
| **参与者数量** | 已识别独立 `speaker_ref >= 3`；或虽仅 2 个可辨声纹但命中会议室窗口/明确多人称呼（“各位/大家”） | 稳定为 **2 方**（`mic` 我 + `sys` 单一对方；或微信/电话 1v1 浮窗） | 2–3 人（含机主本人 + 身边同事） |
| **时长与节奏** | 通常 ≥ 5 分钟，常有开场议程、轮流汇报、较长单人阐述（30s–3min） | 1 分钟 – 60 分钟均可，快节奏一问一答短轮转（“喂您好/对/行/好”） | 30 秒 – 30 分钟，自然口语交错、无正式议程与开场白 |
| **无 `sys` 单轨兼容** | ① 存在存活会议窗 + `mic` 有规律发言（标 `single_side_audio = true`，提示“疑似仅录到我方声音”）；或 ② 线下纯 `mic` ≥ 3 说话人 | ① 存在微信/钉钉 1v1 通话窗 + `mic` 有断续回应句（如“嗯/明白/行，我来改”，标 `single_side_audio = true`） | 纯 `mic` 无会议窗、存在 ≥ 2 个说话人或明显问答轮转（经 Stage 1B 确认非独白、非外放媒体） |
| **L2 路由差异** | 全量 L2（强调多方决定、议题归属、未决问题、参与者列表） | 全量 L2（高优捕捉双方承诺 `i_owe` / `owed_to_me` 与明确截止时间） | 全量 L2（高优捕捉口头临时待办与非正式约定） |

> **单侧通话（`single_side_audio = true`）特别说明**：结合 Codex 实测 `input/output = 5250/12`，如果用户戴着未被 Screenpipe 捕获的蓝牙耳机在 WIN 上接钉钉/微信语音，`sys` 轨是空的，但 `mic` 轨录下了用户的单侧回答（“喂……好的……行，下午发你”）且 Win32 窗口探针看到了通话浮窗。L1 识别为 `call` / `meeting` 并打标 `single_side_audio = true`，告知 L2 与 UI“对方声音未录到，抽取仅基于我方发言，涉及对方承诺时降置信并提醒人工核对”。

---

## 3. 背靠背会议切分、长静默容忍与短插曲规则

### 3.1 背靠背会议（Back-to-Back，间隔 < 60 秒）四级切分机制

传统静默切分在“10:00–10:30 评审会结束，10:30:20 立刻进下一场 1v1 对齐会”场景下必然失败。L1 采用**四级递增切分信号**：

| 优先级 | 切分信号 | 触发条件 | 切分决策 |
|---|---|---|---|
| **Level 1（强确定）** | **会议窗口生命周期跃迁** | `alive_meeting_windows` 出现“旧会议窗关闭 + 新会议窗打开”，或同一进程内会议室标题发生实质变更（如 `Q4路线图评审` → `接口联调同步`） | **直接硬切**（权重 `1.0`），不受 < 60s 静默限制 |
| **Level 2（强软信号）** | **说话人集合突变** | 满足说话人覆盖率门禁（`speaker_known_ratio >= 0.40`，见 [l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)）且前后 2 分钟窗口 `speaker_ref` 集合（剔除 `spk:self` 后）Jaccard < 0.25 | 软边界加 `+0.35`，叠加短停顿（≥ 10s）即触发 Stage 1B 复核 |
| **Level 3（语篇仪式信号）** | **散会 / 开场仪式语锚点** | 规则匹配相邻 30 秒内出现「结束仪式语」（“先这样/今天就到这/拜拜/辛苦了/散会”）紧接「开场仪式语」（“喂能听到吗/大家好/我们开始过一下/哈喽”） | 软边界加 `+0.40`，即使窗口标题未变（如同一腾讯会议室换下一波人）也能送 Stage 1B 精准切开 |
| **Level 4（超长兜底）** | **> 35 分钟连续段周期扫描** | 任意未触发切分的会议段持续 > 35 分钟时，每 10 分钟取 1 个局部边界窗送 Stage 1B 判断是否存在无缝话题/参与人断层 | Stage 1B 返回 `split_at_local_idx` + `confidence >= 0.75` 时执行切分 |

### 3.2 会议中长静默容忍（防过度切碎）
- **痛点**：一场 1 小时评审会里，大家集体默看文档或等某人调试演示 3–4 分钟。
- **规则**：
  - 当 `alive_meeting_windows` 中同一会议窗口持续存活时，硬静默阈值 `T_HARD_GAP` 由默认的 **5 分钟（300s）放宽至 8 分钟（480s）**；
  - 期间 60s–300s 的软静默权重统一打 **0.6 折**，避免因中途安静看文档把一场会劈成两半；
  - 若会议窗口已关闭，则恢复标准阈值（`>= 60s` 叠加窗口关闭 `+0.40` 即可果断封口）。

### 3.3 会议中途短插曲处理（Interruption Handling）
- **短暂内部/外部插曲（`< 60s`）**：例如开钉钉会中途接 20 秒快递电话、或同事推门插一句“中午吃啥”、或顺手点开 15 秒语音消息：
  - **不劈碎主会议**，保持单张 `meeting` 卡完整；
  - 若插曲产生在 `mic` 侧且明显与会议主题无关，L2 Prompt 显式指示忽略无关杂音/快递对话，不污染会议纪要。
- **长外部独立通话（`>= 60s`）**：若主会议 `sys` 停声且用户在 `mic`（或新通话窗）持续沟通 `>= 60s`，则切出独立 `call` 场景；若结束后回到原会议窗继续开会，形成前后两段会议（UI 可通过相同 `meeting_title` 视觉关联，避免时间线错乱）。

---

## 4. 独自口述（`solo_memo`）与背景噪音（`ambient_noise`）精确边界

### 4.1 核心挑战
全天桌面麦克风录音中，大量片段既不是会议也不是视频，而是：
- **高价值短口述**（6–12 秒）：“记一下，下午两点前把报价对比表发给钱总。”
- **中长独自思考/复盘**（1–5 分钟）：边走边想设计方案、口头起草周报。
- **零价值自言自语与环境噪**：“哎怎么又编译失败了”“嗯……”“喂喂测试”“敲键盘/咳嗽/翻纸/纯底噪”。

如果一刀切按“< 15 秒当噪音丢弃”，会错杀最珍贵的 8 秒随口备忘；如果把每句嘟囔都成卡，左侧列表会被几十张废卡淹没。

### 4.2 高价值短口述抢救规则（6–15s 单句豁免）

当一段单人 `mic` 语音有效时长 `< 15s`（且句数 `1–2` 句）时，按**两级门禁**判定是否抢救为 `solo_memo`：

1. **规则直通抢救（零 LLM，命中即保留为 `solo_memo`）**：
   - **显式备忘触发词**：句首或句中含「记一下 / 备忘 / 提醒我 / 别忘了 / 待会儿要 / 回头要 / 明天要 / 下周要 / TODO / 待办」；
   - **命题完整性启发式**：有效汉字 ≥ 8 字（或英文 ≥ 6 词），且同时包含「动作动词（发/改/查/约/买/写/确认/提交/回复/联系）」+「时间词或实体对象（人名/项目/文档/日期）」。
2. **明确降噪归 `ambient_noise`（零 LLM）**：
   - 有效汉字 `< 5` 字且非触发词（如“喂喂”“好的”“嗯”“卧槽”“奇怪了”）；
   - 仅含情绪宣泄/调试嘀咕词表（“怎么又报错了”“卡死了”“啥玩意”“等一下”）且无任务/时间/对象；
   - SenseVoice 28s 切片事件全为非语音（`Music`/`BGM`/`Cough`/`Sneeze`/`Applause`）且无实质语义词。
3. **灰色地带（有效字数 5–15 字但未命中直通/降噪规则）**：
   - 若紧邻某工作场景（前后 ≤ 45s）→ 暂不单立废卡，归入相邻场景边缘或折叠；
   - 否则归为 `solo_memo (low_priority)`，送 L2 轻量口述模板；若 L2 判定无任何想法/待办价值，则自动标记 `extraction_status = "skipped_noise"` 并折叠降噪。

### 4.3 连续零散口述的合并与拆分策略（已确认默认值）

- **时间合并窗 = 120 秒（2 分钟）**：
  - 同一机主在工位 10 分钟内每隔 60–90 秒自言自语记下 3 条短想法 → 静音间隔 `<= 120s` 时，**合并为 1 张 `solo_memo` 场景卡**，防止左侧列表出现碎片爆炸；
  - 静音间隔 `> 120s` → 拆分为独立 `solo_memo` 场景卡；
  - **L2 协同拆分**：L2 的 `solo_memo` 专用 Prompt 明确允许“单张口述卡内包含多个不相关主题”，分别抽出独立的 `summary_bullets` 与 `action_items`（每条精确锚定回各自原句时间戳），既保左侧列表清爽，又不丢多主题待办！

### 4.4 物理异常块（`notext` / `pending` / `broken` / `recording`）在 L1 的成景规范

对齐 `recall_bridge.py`（Omarchy 顶栏插件仓库） 现有块状态`[已确认]`：

| 底层物理块状态 | L1 成景归属 | `lifecycle` / `tx_state` | L2 触发策略 |
|---|---|---|---|
| **全段 `notext`**（有音频但 ASR 返回空文本） | 合并为 `ambient_noise`（标记 `tx_state = "notext"`），跨度 ≤ 5 分钟合并 | `sealed` / `notext` | **跳过 L2**（`skipped_noise`）；UI 默认随降噪开关折叠，展开后仍可点击播放原声 |
| **含 `pending` / `recording`**（最近 5 分钟写入或待转写） | 若紧接现有 `open` 场景（< 5 分钟）则挂接其尾部；否则暂立临时 `mixed_uncertain` 占位卡 | `open` / `pending` | **暂缓 L2**；待转写落库、`l0_input_hash` 变更且静默封口后再自动重算 L1→L2 |
| **纯 `broken`**（< 2KB 损坏块） | 不单独成场景卡（避免噪音），仅在物理时间线保留红虚线故障提示 | 不入场景表 | 不触发 |
| **纯 `textonly`**（原声已按保留期清理，仅剩文字） | 正常参与全部 L1 场景分类与切分 | `sealed` / `complete`（`audio_available = false`） | 正常跑 L2，证据锚点保留文字高亮与时间显示 |

---

## 5. 完整合法 JSON 示例（`L1ToL2Bundle`）

以下 3 份示例采用统一时间基点（2026-11-28 `-05:00` 精确毫秒），覆盖背靠背钉钉会、53% `speaker=null` 纯 `mic` 线下交谈与 8 秒短口述抢救：

### 示例 A：背靠背钉钉会切分后的第二场（切屏 VSCode 不误断）

```json
{
  "schema_version": "l1.v1",
  "scene_id": "scn_01JC9M200DINGTALKMTG00002",
  "l1_cache_key": "sha256:88a1c4f019be...3d21",
  "lifecycle": "sealed",
  "tx_state": "complete",
  "scene_type": "meeting",
  "scene_type_confidence": 0.94,
  "work_scene_meta": {
    "split_reason_start": "back_to_back_window_title_change",
    "split_from_prev_gap_ms": 35000,
    "single_side_audio": false,
    "had_focus_away_during_meeting": true,
    "max_internal_silence_ms": 185000
  },
  "time_bounds": {
    "start_ms": 1795879815000,
    "end_ms": 1795882500000,
    "speech_ms": 2120000,
    "primary_date": "2026-11-28",
    "spans_midnight": false
  },
  "tracks": [
    { "device_id": "win-desktop-01", "channels": ["mic", "sys"], "role": "primary" }
  ],
  "sub_windows": [
    { "win_idx": 0, "start_ms": 1795879815000, "end_ms": 1795880715000, "utt_idx_range": [1, 48] },
    { "win_idx": 1, "start_ms": 1795880595000, "end_ms": 1795881615000, "utt_idx_range": [43, 96] },
    { "win_idx": 2, "start_ms": 1795881495000, "end_ms": 1795882500000, "utt_idx_range": [91, 142] }
  ],
  "utterances": [
    {
      "local_idx": 1,
      "utterance_id": "utt_demo_103015_sys",
      "start_ms": 1795879815000,
      "end_ms": 1795879822000,
      "ts_precision": "exact",
      "channel": "sys",
      "speaker_ref": "spk:win:3",
      "speaker_interpolated": false,
      "probable_echo": false,
      "text_clean": "哈喽，大家都进来了吧？我们快速过一下接口联调的排期。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 18,
      "utterance_id": "utt_demo_103510_mic",
      "start_ms": 1795880110000,
      "end_ms": 1795880118000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:self",
      "speaker_interpolated": false,
      "probable_echo": false,
      "text_clean": "我这边刚切到代码里看了一下，桥接协议字段周三前就能对齐。",
      "audio_events": ["Speech"]
    }
  ],
  "speaker_directory": {
    "spk:self": { "display_name": "我", "is_self": true, "confidence": 0.93, "provisional": false },
    "spk:win:3": { "display_name": "说话人 3", "is_self": false, "confidence": 0.84, "provisional": false },
    "spk:win:7": { "display_name": "说话人 7", "is_self": false, "confidence": 0.79, "provisional": false }
  },
  "screen_context_summary": {
    "available": true,
    "adapter": "win32_window_hook",
    "dominant_focused_apps": ["Code.exe", "DingTalk.exe"],
    "alive_meeting_windows": [
      { "app_name": "DingTalk.exe", "title": "钉钉会议 - 接口联调排期", "alive_ratio": 0.98 }
    ],
    "media_apps_detected": []
  },
  "governance_seed": {
    "capture_context": "work_internal",
    "consent_notice_status": "unknown",
    "retention_policy_id": "personal_default"
  },
  "l1_content_hash": "sha256:1b9d72e840aa...990c"
}
```

### 示例 B：纯 `mic` 线下 2 人交谈（含短应答 `speaker=null` 局部插值）

```json
{
  "schema_version": "l1.v1",
  "scene_id": "scn_01JC9N100INPERSONCHAT0001",
  "l1_cache_key": "sha256:6c22f9a103de...11fa",
  "lifecycle": "sealed",
  "tx_state": "complete",
  "scene_type": "in_person_chat",
  "scene_type_confidence": 0.85,
  "work_scene_meta": {
    "single_side_audio": false,
    "speaker_known_ratio": 0.48,
    "turn_alternation_count": 7
  },
  "time_bounds": {
    "start_ms": 1795889100000,
    "end_ms": 1795889880000,
    "speech_ms": 520000,
    "primary_date": "2026-11-28",
    "spans_midnight": false
  },
  "tracks": [
    { "device_id": "win-desktop-01", "channels": ["mic"], "role": "primary" }
  ],
  "sub_windows": [
    { "win_idx": 0, "start_ms": 1795889100000, "end_ms": 1795889880000, "utt_idx_range": [1, 24] }
  ],
  "utterances": [
    {
      "local_idx": 1,
      "utterance_id": "utt_demo_130512_mic",
      "start_ms": 1795889112000,
      "end_ms": 1795889116000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:self",
      "speaker_interpolated": false,
      "probable_echo": false,
      "text_clean": "图标的回绕箭头再收一点，竖条三根就够了，不要更多。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 2,
      "utterance_id": "utt_demo_130516_mic",
      "start_ms": 1795889116000,
      "end_ms": 1795889117200,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:unknown",
      "speaker_interpolated": false,
      "speaker_skip_reason": "duration_lt_1s",
      "probable_echo": false,
      "text_clean": "行。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 3,
      "utterance_id": "utt_demo_130518_mic",
      "start_ms": 1795889118000,
      "end_ms": 1795889121000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:win:9",
      "speaker_interpolated": false,
      "probable_echo": false,
      "text_clean": "深色主题下线条要再细一点，这个空档的斜纹会不会太花？",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 4,
      "utterance_id": "utt_demo_130521_mic",
      "start_ms": 1795889121000,
      "end_ms": 1795889129000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:self",
      "speaker_interpolated": false,
      "probable_echo": false,
      "text_clean": "对，暗色下对比度我下午一起调一下，改完发你一眼。",
      "audio_events": ["Speech"]
    }
  ],
  "speaker_directory": {
    "spk:self": { "display_name": "我", "is_self": true, "confidence": 0.91, "provisional": false },
    "spk:win:9": { "display_name": "说话人 9", "is_self": false, "confidence": 0.76, "provisional": true }
  },
  "screen_context_summary": {
    "available": true,
    "adapter": "win32_window_hook",
    "dominant_focused_apps": ["Figma.exe"],
    "alive_meeting_windows": [],
    "media_apps_detected": []
  },
  "governance_seed": {
    "capture_context": "work_internal",
    "consent_notice_status": "unknown",
    "retention_policy_id": "personal_default"
  },
  "l1_content_hash": "sha256:5e04b771ac90...02ef"
}
```

### 示例 C：8 秒高价值短口述抢救为 `solo_memo`

```json
{
  "schema_version": "l1.v1",
  "scene_id": "scn_01JC9P008SOLOMEMO00000001",
  "l1_cache_key": "sha256:9d401e8b712a...60a4",
  "lifecycle": "sealed",
  "tx_state": "complete",
  "scene_type": "solo_memo",
  "scene_type_confidence": 0.90,
  "solo_memo_meta": {
    "rescued_short_memo": true,
    "rescue_trigger": "action_verb_plus_object_and_time",
    "merged_utterance_gap_max_ms": 0
  },
  "time_bounds": {
    "start_ms": 1795873450000,
    "end_ms": 1795873458000,
    "speech_ms": 6200,
    "primary_date": "2026-11-28",
    "spans_midnight": false
  },
  "tracks": [
    { "device_id": "win-desktop-01", "channels": ["mic"], "role": "primary" }
  ],
  "sub_windows": [
    { "win_idx": 0, "start_ms": 1795873450000, "end_ms": 1795873458000, "utt_idx_range": [1, 1] }
  ],
  "utterances": [
    {
      "local_idx": 1,
      "utterance_id": "utt_demo_084410_mic",
      "start_ms": 1795873450000,
      "end_ms": 1795873458000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:self",
      "speaker_interpolated": false,
      "probable_echo": false,
      "text_clean": "上午先把昨天的报价对比表整理出来。",
      "audio_events": ["Speech"]
    }
  ],
  "speaker_directory": {
    "spk:self": { "display_name": "我", "is_self": true, "confidence": 0.92, "provisional": false }
  },
  "screen_context_summary": {
    "available": true,
    "adapter": "win32_window_hook",
    "dominant_focused_apps": ["Code.exe"],
    "alive_meeting_windows": [],
    "media_apps_detected": []
  },
  "governance_seed": {
    "capture_context": "personal_local",
    "consent_notice_status": "not_required_solo",
    "retention_policy_id": "personal_default"
  },
  "l1_content_hash": "sha256:2f78c103b4da...71ee"
}
```

---

## 6. 对抗边界矩阵与专项验收标准

### 6.1 典型对抗边界

| 对抗场景 | 常见错误 | 本设计防线 |
|---|---|---|
| **钉钉/微信主聊天窗挂后台 8 小时** | 把整天办公误判为 1 场 8 小时会议 | 仅独立通话/会议子窗入 `alive_meeting_windows`，主聊天窗明确排除；且叠加有效语音密度校验 |
| **开钉钉会期间切到 VSCode / 浏览器看文档 15 分钟** | 失焦即判会议结束，一场会切碎成 5 段 | 会议存活看 `alive_meeting_windows`（进程/顶层子窗存在性），不看 `focused` |
| **线下工位 2 人聊工作，但 60% 短应答 `speaker=null`** | 误判成单人独白 `solo_memo` | 说话人覆盖率不足时降级启用对话问答轮转特征 + Stage 1B 复核 |
| **写代码时连说三句“怎么又挂了 / 奇怪 / 再试一次”** | 误成 `solo_memo` 污染列表 | 命中调试嘀咕/无对象任务降噪规则，归入 `ambient_noise` 折叠 |
| **8 秒自言备忘“记一下周五前发合同”** | 被最小 15 秒反碎片规则吞掉 | 短口述抢救规则直通保留为独立 `solo_memo` |
| **两场腾讯会议间隔 20 秒无缝切换** | 合并成一场大杂烩会议 | 四级背靠背切分（窗标题变化 → 说话人突变 → 散会/开场仪式语 → Stage 1B） |

### 6.2 专项量化验收门槛与黄金样本集（10 类）

| 验收维度 | P1 验收线 |
|---|---|
| **中文线上会议召回率**（钉钉/飞书/腾讯会议/微信语音） | **≥ 95%**（彻底替代 `meeting_ended = 0` 盲区） |
| **常驻聊天窗误报会议率** | **= 0%** |
| **背靠背会议（间隔 < 60s）切分召回率** | **≥ 85%** |
| **6–15s 高价值短口述抢救召回率** | **≥ 90%**（同时无意义写代码嘀咕误晋升为待办率 **< 5%**） |
| **长会切屏抗碎裂率**（中途切 IDE/看文档静默 3 分钟） | **100%** 保持单场完整 |

**必测 10 类黄金样本**：
1. 钉钉 45 分钟会议，期间切屏 VSCode 3 次 + 默看文档静默 3.5 分钟 → 单场 `meeting`。
2. 背靠背两场钉钉会间隔 30 秒（不同会议标题）→ 精准切为 2 场 `meeting`。
3. 同一个腾讯会议室不退房、前后换波人（靠散会/开场语 + 说话人变化）→ 精准切为 2 场 `meeting`。
4. 微信语音 1v1 客户通话（双路 `mic+sys`）→ 归 `call`。
5. 戴未录 `output` 蓝牙耳机的单侧钉钉通话（仅 `mic` + 钉钉会议窗）→ 归 `call`/`meeting` 且 `single_side_audio = true`。
6. 纯 `mic` 线下工位 2 人讨论设计（55% 行 `speaker=null`）→ 归 `in_person_chat`。
7. 8 秒单句备忘（“记一下明天九点给钱总发合同”）→ 抢救为独立 `solo_memo`。
8. 10 分钟内间隔 90 秒的 3 条随口想法 → 合并为 1 张 `solo_memo` 卡。
9. 写代码嘀咕（“哎又报错了 / 等一下”）+ 咳嗽/纯底噪 → 归 `ambient_noise` 默认折叠。
10. 会议中途接 25 秒快递电话 → 不劈碎主会议；对比会议中途接 90 秒外部客户电话 → 独立切出 `call`。
