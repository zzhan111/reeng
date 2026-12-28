# 回听语义管线专项设计：音视频消费（`media_consumption`）

- **文档状态**：专项设计稿（基于 `/plan 确认` 产出，供 P1 冻结与验收）
- **日期**：2026-11-29
- **所属总设计**：[l1-l2-design.md](l1-l2-design.md)
- **上游实机摸底**：`l0-recon-20261129.md`（Codex L0 实机探针与源码核查记录，未收入本仓库）
- **核心产品定位**：**降噪隔离优先**——将日常播放的网课、技术视频、播客、影视、游戏、音乐干净地从工作会议、待办、承诺与热词库中剥离；同时**保住用户「边看/边听边口述批注」的真实想法与待办**，并在用户需要时支持对网课/技术视频一键手动「提取要点」。
- **范围边界**：纯产品/架构专项设计，不改动 `bin/` / `qml/` 业务代码，不写 QML。

> **事实标注约定**：沿用主设计文档约定——`[已确认]`（本仓库代码 / Codex 实机探针 / 上游源码证实）、`[未验证猜测]`（工程推断，待实机复核）、`[查不到]`（需用户确认或现场观测）。

---

## 1. 现实背景与 4 条音频入路拓扑

### 1.1 来自 L0 实机摸底的关键约束

在制定媒体识别方案前，必须正视 Codex 在 `l0-recon-20261129.md`（L0 实机摸底记录，未收入本仓库） 中实机证实的 4 条关键现实：
1. **`input / output` 极度不均衡**：`[已确认]` WIN 侧 6 天 `/search` 样本（5,262 行）中，输入轨（`mic`）占 **5,250 行**，输出轨（`sys`）仅 **12 行**。这意味着绝不能假设“媒体播放一定出现在 `sys` 轨”。
2. **SenseVoice 声音事件为 28 秒切片单值**：`[已确认]` WIN `server.py` 每 28 秒切一个识别流，SenseVoice 输出的 `event`（`Speech` / `BGM` / `Music` / `Applause` / `Laughter` 等）、`emotion`、`lang` 均为**该 28 秒识别窗的单值标签**，不是逐句瞬时时间戳。
3. **存在 60s / 90s 延后合批文件**：`[已确认]` Screenpipe `0.4.58` 在延后合批路径会产生约 60 秒和 90 秒的合并 MP4，多句可能落在同一长文件内。
4. **跨主机办公拓扑**：`[已确认]` 用户日常操作 Omarchy Linux 桌面（回听插件宿主），同时连接 WIN 主机（Screenpipe 录制与本地 `8080` `inkling-2-mini` 语义推理）及移动端设备。当用户在 Omarchy、手机或平板上外放视频/音乐时，WIN 上既没有 `sys` 音轨，也没有浏览器窗口标题，音频仅通过环境声进入 WIN 麦克风。

### 1.2 音视频消费的 4 条真实音频入路

| 入路编号 | 枚举名 (`media_ingest_path`) | 典型真实场景 | 可用信号 | 识别难度 |
|---|---|---|---|---|
| **Path-1** | `sys_only` | 在 WIN 上戴耳机看 B 站/YouTube/听网课/打游戏，且 Screenpipe 正常录下系统输出声 | `sys` 轨完整 +（若视觉开启）WIN 媒体 App/网页标题 + SenseVoice 事件 | **低（最高置信）** |
| **Path-2** | `sys_with_mic_echo` | 在 WIN 上开音箱外放看视频，系统声既被 `sys` 录下，又漏进 `mic`（无 AEC 或 AEC 未完全消除） | `sys` 轨 + `mic` 轨（含回声，也可能混有用户点评）+ 可选 WIN 窗口标题 | **中（核心在回声剥离）** |
| **Path-3** | `mic_with_win_ctx` | 在 WIN 上看视频，但 `output` 设备漏配/切换耳机后没采到系统声，声音仅通过外放漏进 `mic` | 无 `sys` 轨；但有 WIN 前台/活跃媒体窗口标题 + `mic` 声学/说话人特征 | **中** |
| **Path-4** | `mic_ambient_inferred` | 在 Omarchy 桌面 / 手机 / 平板 / 电视上外放看视频或听播客，声音被 WIN 桌面麦录进 | **无 `sys` 轨、无 WIN 媒体窗口**；仅靠 `mic` 转写文本、SenseVoice 28s 事件与说话人特征 | **高（必须防误杀线下会）** |

### 1.3 WIN 系统声（`output`）漏配只读核查清单

鉴于实机样本出现 `5250 / 12` 的极端比例，建议在进入 P1 开发前，在 WIN 侧执行一次**只读核查**（不修改生产配置，仅定位原因）：
1. **核查 Screenpipe 音频配置**：检查 `<Screenpipe 数据目录>\store.bin` 中的 `audioDevices`、`useAllAudioDevices`、`disableAudio` 字段，确认是否只勾选了麦克风或写死了已拔出的旧播放设备名（如旧蓝牙耳机/显示器音频）。
2. **核查活跃设备列表**：通过 Screenpipe 本机 API（`GET /audio/list` 或桌面端设置页）核对当前 Windows 默认播放设备（耳机 / 音箱 / USB DAC）是否在监听列表内且带 `(output)` 后缀。
3. **核查真实消费主机分布**：确认平时看 B 站、YouTube、影视剧主要发生在 WIN 还是 Omarchy / 手机平板：
   - 若主要在 WIN 且漏配了 `output` → 补配输出设备后，80%+ 桌面媒体会直接落入最稳健的 `Path-1 / Path-2`；
   - 若本就经常在 Omarchy / 手机外放 → 依赖本文设计的 `Path-4` 兼容规则与防误杀护栏（后续 P2 移动端/Omarchy 边缘端若带播放态元数据也可直接打标）。

---

## 2. L1 媒体消费细分建模、判定树与防误杀护栏

### 2.1 二级正交建模（不膨胀一级场景枚举）

为保持主设计 [l1-l2-design.md](l1-l2-design.md) 的 7 个一级 `scene_type` 简洁稳定，音视频消费不拆成多个一级类型，而是在 `scene_type = "media_consumption"` 下增设 `media_meta` 结构：

| 字段 | 枚举 / 类型 | 说明 |
|---|---|---|
| `media_subtype` | `"educational"` \| `"editorial"` \| `"entertainment"` \| `"unknown_media"` | • `educational`：网课、技术教程、代码讲解、学术/大会演讲（B 站/YouTube 技术区、Coursera 等）；<br>• `editorial`：播客、深度访谈、新闻播报、有声书；<br>• `entertainment`：电影、剧集、综艺、游戏语音/实况、纯音乐/歌单、娱乐直播；<br>• `unknown_media`：确认为单向媒体消费但暂无法细分子类。 |
| `media_ingest_path` | `"sys_only"` \| `"sys_with_mic_echo"` \| `"mic_with_win_ctx"` \| `"mic_ambient_inferred"` | 记录该场景命中的入路路径，供排障、置信度校准与回放选择轨道。 |
| `has_user_commentary` | `boolean` | **正交核心开关**：`true` 表示用户在观看/收听期间，于 `mic` 轨道发表了非回声的有效口述批注或随口想法。 |
| `commentary_separation` | `"high"` \| `"medium"` \| `"uncertain"` \| `"none"` | 媒体流与用户批注的分离质量；`Path-1/2` 通常为 `high`，`Path-4` 单麦混录可能为 `medium` 或 `uncertain`。 |
| `source_hint` | `{ app_name?, window_title?, domain?, platform? }` | 清洗后的媒体来源线索（如 `platform: "bilibili"`、`window_title: "Qt Quick 布局详解"`），无屏幕上下文时为 `null`。 |

### 2.2 L1 判定决策树

```mermaid
flowchart TD
    S0["L1 候选场景块 (已完成前置回声标记 probable_echo)"] --> S1{"是否存在有效会议 App 窗口\n或真实双路/多人问答交替?"}
    S1 -- "是" --> M0["路由至 meeting / call / in_person_chat"]
    S1 -- "否" --> S2{"入路与信号判定"}

    S2 -- "Path-1: 纯 sys 无有效 mic" --> C1["media_consumption (置信度 >= 0.90)"]
    S2 -- "Path-2: sys + mic (剥离回声后)" --> C2{"剩余非回声 mic 句是否存在?"}
    C2 -- "无 / 仅偶发 1-2 字叹词" --> C1
    C2 -- "有连续自言点评 / 提问 / 备忘" --> C3["media_consumption + has_user_commentary = true"]

    S2 -- "Path-3: 纯 mic + WIN 媒体窗口活跃" --> C4{"mic 内容与媒体声学/非机主特征吻合?"}
    C4 -- "吻合" --> C5["media_consumption (置信度 0.80-0.90)\n并检测机主近场批注"]
    C4 -- "不吻合 (如开着音乐和同事聊工作)" --> M0

    S2 -- "Path-4: 纯 mic + 无 WIN 媒体窗口" --> C6["计算纯音频媒体得分 M_score"]
    C6 -- "M_score >= 0.80 (如高占比 BGM/Music + 连续单向播讲)" --> C7["media_consumption (mic_ambient_inferred)"]
    C6 -- "0.50 <= M_score < 0.80" --> U0["mixed_uncertain (防误杀线下会, UI 提示可一键标媒体)"]
    C6 -- "M_score < 0.50" --> M1["按 solo_memo / in_person_chat / ambient_noise 常规路由"]

    C1 --> SUB["media_subtype 细分子类判定"]
    C3 --> SUB
    C5 --> SUB
    C7 --> SUB
```

### 2.3 多信号判定规则与防误杀护栏（Precision-First）

#### 1) 媒体平台与窗口声明式规则库（仅当 WIN 视觉采集可用）
- **高确定 `entertainment` 规则**：Steam / 常见游戏进程、Netflix / 爱奇艺 / 腾讯视频 / 优酷 / Disney+ / PotPlayer / VLC（文件名含剧集/电影特征）、Spotify / 网易云音乐 / QQ 音乐 / Apple Music、Twitch / 虎牙 / 斗鱼。
- **高确定 `educational` / `editorial` 规则**：Coursera / Udemy / 极客时间 / 慕课、小宇宙 / Apple Podcasts / Overcast / Pocket Casts、已知会议录像回放。
- **中性平台（Bilibili / YouTube / 浏览器通用标签页）**：单靠域名无法区分“看技术教程”还是“看鬼畜/电影解说”，必须结合 `window_title` 关键词 + 转写内容特征（术语密度、教学句式 vs 剧情/音乐事件）判定 `media_subtype`，默认未知时归 `unknown_media`（按保守的 `minimal_media` 处理，不误删学习价值也不抽待办）。

#### 2) 纯 `mic` 入路（`Path-4`）的媒体得分 `M_score ∈ [0, 1]`
当完全缺失 `sys` 轨道与 WIN 窗口标题时，严格遵循**“宁可保守待定，绝不误杀线下工作会议”**：

| 信号特征 | 触发条件 | 权重 | 限制说明 |
|---|---|---|---|
| **SenseVoice 声学事件占比** | 场景覆盖的 28s 切片中，含 `BGM` / `Music` / `Applause` / `Laughter` 的切片占比 ≥ 40%（或纯 `Music` ≥ 60%） | +0.35 ~ +0.55 | `[已确认]` 仅 28s 切片级单值，故按**切片占比**统计，绝不因单个切片出现笑声就误判会议为娱乐！ |
| **非机主单一播讲特征** | `is_self` 发言占比 < 15%，且无真实多方短轮次问答（平均单段持续 > 25s、话轮切换率极低） | +0.25 | 防止把线下多人激烈讨论误判成视频 |
| **语篇体裁特征（Stage 1B 复核）** | 出现典型视频/播客/新闻/影视信号（如“欢迎来到本期节目”“点击关注订阅”“下面我们来看这段代码”“本台消息”、明显戏剧台词） | +0.35 | 仅当规则初筛得分在 `0.40–0.79` 时触发轻量小模型复核（约 400 tokens） |
| **反例一票否决（线下会保护）** | 机主频繁参与短轮次对话（≥ 4 次问答交替）**或**出现真实工作协商信号（叫同事名、约具体日程、讨论本地项目排期） | **强制归 0** | 只要检测到真实双向工作交流，立刻退出媒体路由 |

- `M_score >= 0.80`：高置信归入 `media_consumption`（若高占比 `Music/BGM` 且几乎无完整陈述句，直接归 `entertainment` 强降噪）。
- `0.50 <= M_score < 0.80`：归入 `mixed_uncertain`，**不自动隐藏**，UI 上展示轻提示「疑似外放媒体」，用户点一下即可归类并记住特征。

#### 3) 媒体播放中突发会议/通话的并发抢占规则
- **场景**：后台开着 B 站视频/音乐，突然钉钉来电或接通语音会议。
- **切分规则**：只要检测到**会议 App 窗口激活 + 真实双向交互**（非回声 `mic` 与 `sys` 交替持续 ≥ 20 秒），**会议/通话拥有最高优先级**——立即在接入时刻切出新的 `call` / `meeting` 场景；通话结束后若继续播放视频，恢复切回新的 `media_consumption` 场景。绝不允许后台残留音乐把一场真实通话污染成媒体场景！

---

## 3. 「边看/边听边口述批注」专项架构

这是用户明确提出的高价值核心场景：**一边看网课/技术视频/演讲，一边随口点评、记灵感或给自己留待办**（例如：“这个双轨时间线思路挺好，下周重构 recall 时试一下”）。

### 3.1 为什么不把批注切碎成独立 `solo_memo`

| 方案 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| **切碎为多个 `solo_memo`** | 复用现有 `solo_memo` L2 逻辑 | 1 小时网课夹杂 8 次随口点评会被劈成 17 张碎片卡；且点评脱离视频语境（只剩“这个做法不错”，完全不知道“这个”指什么） | 不推荐 |
| **单媒体主场景 + 嵌入式 `commentary_track`（推荐）** | 保持“完整一节网课”的心智；每条批注精确锚定到前 20 秒视频内容；**媒体轨硬禁抽待办、批注轨照常抽用户想法与待办**；UI 降噪开关自动豁免含批注的媒体卡 | 需在 L1 增加三步分轨标注并在 L2 维护 `commentary_only` 提示词模板 | **推荐采用** |

### 3.2 三步分轨流水线

1. **步骤 A：回声剥离（`Echo Guard`）**
   - 针对 `Path-2`（`sys` + `mic`）：凡 `mic` 句在 `[start_ms - 3000, end_ms + 3000]` 内与 `sys` 句字符 bigram Jaccard ≥ 0.75，标记 `role = "probable_echo"`，从批注候选中剔除。
   - 补充半残回声防护：若 `mic` 句极短（≤ 6 字）且完全是同期 `sys` 句的连续子串（外放只漏进半句话），同样标为 `probable_echo`。
2. **步骤 B：有效口述批注识别（`Commentary Detector`）**
   - 在剩余非回声 `mic` 句中，过滤无语义微弱附和（单次“嗯”“哦”“哈哈”“哇”且前后无延续句）。
   - 满足以下任一条件即标为 `role = "user_commentary"`，并将相邻间隔 ≤ 15 秒的连续批注句聚合成一段 `commentary_span`：
     - **Path-1/2（双轨）**：任何非回声的 `mic` 有效完整句（≥ 4 字或连续多句），因为此时 `sys` 是单向媒体流，用户在 `mic` 开口天然就是自言点评或记想法；
     - **Path-3/4（单 `mic` 混录）**：需结合 `speaker_ref == "spk:self"`（机主已知声纹）+ 批注/第一人称触发模式（或 Stage 1B 复核区分“播讲人”与“机主旁白”）。若声纹不可靠且无明显切换，标记 `commentary_separation = "uncertain"`，降低抽取置信度并交人工确认。
3. **步骤 C：双向时间锚定（`Media Anchor`）**
   - 每段 `commentary_span` 自动向前抓取 `[span.start_ms - 20_000, span.start_ms + 3_000]` 窗口内最近的 1–3 条媒体原句，生成 `media_anchor`：
     - `anchor_ms`：媒体语境起点（通常比批注早 8–15 秒，方便回听时“先听视频刚讲了什么，再听我点评了什么”）；
     - `context_utterance_ids`：关联的媒体原句 ID；
     - `context_preview`：媒体背景短摘（仅供 L2 理解“这个”的指代，**明确标记为只读背景，禁止从中抽取行动项**）。

### 3.3 L1 → L2 含批注媒体场景输入示例（`L1ToL2Bundle` 扩展）

基于 `recall_demo.py`（Omarchy 顶栏插件仓库） 中虚构的 `09:10–09:48` 课程时段构造（已对齐 2026-11-28 `-05:00` 精确毫秒）：

```json
{
  "schema_version": "l1.v1",
  "scene_id": "scn_01JC9H0A1M4P8COURSE000001",
  "l1_cache_key": "sha256:4a81e2c09d11...88ab",
  "lifecycle": "sealed",
  "tx_state": "complete",
  "scene_type": "media_consumption",
  "scene_type_confidence": 0.93,
  "media_meta": {
    "media_subtype": "educational",
    "media_ingest_path": "sys_with_mic_echo",
    "has_user_commentary": true,
    "commentary_separation": "high",
    "source_hint": {
      "app_name": "chrome.exe",
      "window_title": "Qt Quick 锚点布局与响应式架构实战 - bilibili",
      "domain": "bilibili.com",
      "platform": "bilibili"
    }
  },
  "time_bounds": {
    "start_ms": 1795875000000,
    "end_ms": 1795877280000,
    "speech_ms": 1820000,
    "primary_date": "2026-11-28",
    "spans_midnight": false
  },
  "commentary_spans": [
    {
      "span_id": "csp_01",
      "start_ms": 1795875328000,
      "end_ms": 1795875336000,
      "commentary_local_indices": [14],
      "media_anchor": {
        "anchor_ms": 1795875310000,
        "context_local_indices": [12, 13]
      }
    },
    {
      "span_id": "csp_02",
      "start_ms": 1795876130000,
      "end_ms": 1795876139000,
      "commentary_local_indices": [42],
      "media_anchor": {
        "anchor_ms": 1795876092000,
        "context_local_indices": [40, 41]
      }
    }
  ],
  "utterances": [
    {
      "local_idx": 12,
      "utterance_id": "utt_demo_091510_sys",
      "start_ms": 1795875310000,
      "end_ms": 1795875320000,
      "ts_precision": "exact",
      "channel": "sys",
      "speaker_ref": "spk:win:4",
      "track_role": "media",
      "probable_echo": false,
      "text_clean": "这一节讲锚点布局，先看父元素的尺寸怎么传下来，不要在子项里写死像素宽。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 13,
      "utterance_id": "utt_demo_091524_sys",
      "start_ms": 1795875324000,
      "end_ms": 1795875327000,
      "ts_precision": "exact",
      "channel": "sys",
      "speaker_ref": "spk:win:4",
      "track_role": "media",
      "probable_echo": false,
      "text_clean": "最后留一个小练习，大家这周五前把三栏布局用锚点重写一遍。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 14,
      "utterance_id": "utt_demo_091528_mic",
      "start_ms": 1795875328000,
      "end_ms": 1795875336000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:self",
      "track_role": "user_commentary",
      "probable_echo": false,
      "text_clean": "记一下，回听窄窗口那个筛选抽屉也可以改成按父容器约束，下周顺手改掉。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 40,
      "utterance_id": "utt_demo_092812_sys",
      "start_ms": 1795876092000,
      "end_ms": 1795876125000,
      "ts_precision": "exact",
      "channel": "sys",
      "speaker_ref": "spk:win:4",
      "track_role": "media",
      "probable_echo": false,
      "text_clean": "如果列表项高度动态变化，ListView 开启 reuseItems 时必须小心绑定重置。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 41,
      "utterance_id": "utt_demo_092845_mic",
      "start_ms": 1795876125000,
      "end_ms": 1795876129000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:win:4",
      "track_role": "probable_echo",
      "probable_echo": true,
      "text_clean": "开启 reuseItems 时必须小心绑定重置。",
      "audio_events": ["Speech"]
    },
    {
      "local_idx": 42,
      "utterance_id": "utt_demo_092850_mic",
      "start_ms": 1795876130000,
      "end_ms": 1795876139000,
      "ts_precision": "exact",
      "channel": "mic",
      "speaker_ref": "spk:self",
      "track_role": "user_commentary",
      "probable_echo": false,
      "text_clean": "难怪上次 TranscriptView 滚动复用差点出状态残留，这个点很有用。",
      "audio_events": ["Speech"]
    }
  ]
}
```

---

## 4. L2 降噪策略、批注抽取与按需「提取要点」Schema

### 4.1 四档执行路由与算力控制

| 触发条件 | `extraction_status` | LLM 调用次数 | 允许产出 | **硬禁止项（代码校验层兜底）** |
|---|---|---|---|---|
| `entertainment` 且无批注 | `skipped_media_noise` | **0 次** | 仅规则标题（来自窗口名或“影视/音乐播放”）+ 主题 `["娱乐媒体"]` | 禁止一切 L2 抽取与热词入池 |
| `educational` / `editorial` / `unknown_media` 且无批注（**默认**） | `minimal_media` | **0 次**（有清晰窗口标题时）或 **1 次极短调用**（≤ 300 tokens，只看开头/采样句生成短标题） | 语义短标题 + 1–3 个主题标签 | **硬禁抽 `decisions` / `commitments` / `action_items` / `open_questions`**；实体不进热词池 |
| 任意媒体 + `has_user_commentary = true`（**默认**） | `commentary_only` | **1 次轻调用**（仅送 `commentary_spans` + 前后 ±20s 媒体背景，绝不送 1 小时全文！） | `title` + `commentary_notes[]`（用户的点评/想法）+ 来自用户批注的 `action_items[]` + 用户亲口提及的 `entities[]` | **后端校验器硬拦截**：凡 `action_items` / `commentary_notes` 的 `evidence_refs` 仅指向 `track_role == "media"` 而无 `user_commentary` 句的，一律丢弃！ |
| 用户在 UI 手动点击「提取要点」（**按需**） | `media_notes_on_demand` | 1 次受控抽取（长视频走 15min Map-Reduce） | `media_notes`: `{ takeaways[], concepts[], references[] }` + 可选保留已有 `commentary_notes` | **仍然硬禁抽工作 `commitments` / `decisions` / 工作待办**（防止网课讲师的作业/口号混进个人工作待办流） |

> **关键防呆机制（防讲师布置作业误抽）**：看上面示例 `local_idx = 13`（讲师说“最后留一个小练习，大家这周五前把三栏布局用锚点重写一遍”），尽管包含强任务词“这周五前 + 重写”，但因该句 `track_role = "media"`，**既不会通过 Prompt 规则被抽成待办，即使小模型偶发越界，也会被后端校验器按 `track_role` 100% 拦截**；而 `local_idx = 14`（用户自己说“记一下，回听窄窗口那个筛选抽屉……下周顺手改掉”）属于 `user_commentary`，会被精准抽成用户自己的 `action_item`！

### 4.2 JSON 示例 A：`commentary_only`（默认自动执行，保留用户批注与待办）

```json
{
  "schema_version": "l2.v1",
  "scene_id": "scn_01JC9H0A1M4P8COURSE000001",
  "l2_cache_key": "sha256:c7091b2e44af...901d",
  "extraction_mode": "commentary_only",
  "extraction_status": "commentary_only",
  "generated_at_ms": 1795877590000,
  "provenance": {
    "model_id": "inkling-2-mini-q4",
    "backend_tag": "llama.cpp-win-cuda",
    "prompt_version": "l2_media_commentary_zh_v1.0",
    "policy_version": "gov_personal_v1",
    "elapsed_ms": 980,
    "token_in": 420,
    "token_out": 260
  },
  "title": "网课：Qt Quick 锚点布局与 ListView 复用（含 2 条口述批注）",
  "topics": ["Qt Quick", "锚点布局", "ListView"],
  "summary_bullets": [],
  "participants": [
    {
      "speaker_ref": "spk:self",
      "display_name": "我",
      "name_source": "claimed",
      "is_self": true,
      "role_hint": "观看与批注者",
      "confidence": 0.94
    }
  ],
  "decisions": [],
  "commitments": [],
  "open_questions": [],
  "commentary_notes": [
    {
      "note_id": "cn_01",
      "kind": "idea_to_apply",
      "text": "回听窄窗口的筛选抽屉可参考父容器约束方式改造，避免写死宽度。",
      "media_context_summary": "视频正在讲解锚点布局及父元素尺寸传递",
      "media_anchor_ms": 1795875310000,
      "confidence": 0.88,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_091528_mic",
          "start_ms": 1795875328000,
          "end_ms": 1795875336000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "记一下，回听窄窗口那个筛选抽屉也可以改成按父容器约束，下周顺手改掉。",
          "quote_hash": "3c80f9a1b412"
        }
      ]
    },
    {
      "note_id": "cn_02",
      "kind": "insight",
      "text": "定位了之前 TranscriptView 开启 reuseItems 时差点出现状态残留的原因。",
      "media_context_summary": "视频提示 ListView 动态高度开启 reuseItems 需重置绑定",
      "media_anchor_ms": 1795876092000,
      "confidence": 0.86,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_092850_mic",
          "start_ms": 1795876130000,
          "end_ms": 1795876139000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "难怪上次 TranscriptView 滚动复用差点出状态残留，这个点很有用。",
          "quote_hash": "9a12d7e5c033"
        }
      ]
    }
  ],
  "action_items": [
    {
      "item_id": "act_01",
      "title": "改造回听窄窗口筛选抽屉为父容器约束布局",
      "owner_ref": "spk:self",
      "owner_name": "我",
      "owner_is_self": true,
      "due_raw": "下周",
      "due_iso": "2026-12-06",
      "due_precision": "week",
      "priority_hint": "low",
      "linked_commitment_id": null,
      "source_kind": "media_user_commentary",
      "status": "open",
      "confidence": 0.84,
      "display_tier": "auto",
      "review_state": "unreviewed",
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_091528_mic",
          "start_ms": 1795875328000,
          "end_ms": 1795875336000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "记一下，回听窄窗口那个筛选抽屉也可以改成按父容器约束，下周顺手改掉。",
          "quote_hash": "3c80f9a1b412"
        }
      ]
    }
  ],
  "media_notes": null,
  "entities": [
    {
      "entity_id": "ent_01",
      "kind": "term",
      "canonical_name": "TranscriptView",
      "surface_forms": ["TranscriptView"],
      "suspected_asr_variants": [],
      "occurrence_count": 1,
      "vocab_eligible": true,
      "confidence": 0.89,
      "evidence_refs": [
        {
          "utterance_id": "utt_demo_092850_mic",
          "start_ms": 1795876130000,
          "end_ms": 1795876139000,
          "ts_precision": "exact",
          "channel": "mic",
          "speaker_ref": "spk:self",
          "quote_exact": "难怪上次 TranscriptView 滚动复用差点出状态残留，这个点很有用。",
          "quote_hash": "9a12d7e5c033"
        }
      ]
    }
  ],
  "governance": {
    "policy_profile": "personal",
    "privacy_class": "L2_private_structured",
    "consent": {
      "notice_status": "not_required_solo",
      "capture_context": "personal_local",
      "updated_at_ms": 1795877590000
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
    "blocked_reasons": ["contains_unredacted_quotes"],
    "derivative_ready": false,
    "derivative_hash": null
  }
}
```

### 4.3 JSON 示例 B：`media_notes_on_demand`（用户手动点击「提取要点」后的增量结果）

点击「提取要点」后，WIN 端以独立缓存键执行一次轻量学习简报抽取，并将 `media_notes` 附加到同一场景（**保留原有 `commentary_notes` 与用户已确认的 `action_items` 不被覆盖**）：

```json
{
  "schema_version": "l2.v1",
  "scene_id": "scn_01JC9H0A1M4P8COURSE000001",
  "l2_cache_key": "sha256:e5120a9c77bd...441e",
  "extraction_mode": "media_notes_on_demand",
  "extraction_status": "media_notes_on_demand",
  "generated_at_ms": 1795878135000,
  "provenance": {
    "model_id": "inkling-2-mini-q4",
    "backend_tag": "llama.cpp-win-cuda",
    "prompt_version": "l2_media_notes_zh_v1.0",
    "policy_version": "gov_personal_v1",
    "elapsed_ms": 3420,
    "token_in": 2680,
    "token_out": 410
  },
  "media_notes": {
    "source_label": "bilibili · Qt Quick 锚点布局与响应式架构实战",
    "takeaways": [
      {
        "takeaway_id": "tk_01",
        "text": "响应式容器应自顶向下传递父元素约束尺寸，避免子组件硬编码像素宽度。",
        "evidence_refs": [
          {
            "utterance_id": "utt_demo_091510_sys",
            "start_ms": 1795875310000,
            "end_ms": 1795875320000,
            "ts_precision": "exact",
            "channel": "sys",
            "speaker_ref": "spk:win:4",
            "quote_exact": "这一节讲锚点布局，先看父元素的尺寸怎么传下来，不要在子项里写死像素宽。",
            "quote_hash": "5e21a904bc81"
          }
        ]
      },
      {
        "takeaway_id": "tk_02",
        "text": "动态高度 ListView 开启 reuseItems 后，必须在委托复用生命周期里显式重置局部状态绑定。",
        "evidence_refs": [
          {
            "utterance_id": "utt_demo_092812_sys",
            "start_ms": 1795876092000,
            "end_ms": 1795876125000,
            "ts_precision": "exact",
            "channel": "sys",
            "speaker_ref": "spk:win:4",
            "quote_exact": "如果列表项高度动态变化，ListView 开启 reuseItems 时必须小心绑定重置。",
            "quote_hash": "1d44c809f2a3"
          }
        ]
      }
    ],
    "concepts": [
      {
        "term": "reuseItems",
        "brief": "Qt Quick ListView 委托复用开关，可减少滚动创建开销但需防状态残留",
        "vocab_eligible": true
      }
    ],
    "references": [
      {
        "kind": "video_url_or_title",
        "label": "Qt Quick 锚点布局与响应式架构实战 (bilibili.com)"
      }
    ]
  }
}
```

---

## 5. 缓存键、热词闭环隔离与合规/保留期策略

### 5.1 缓存键与双轨并存机制
- 在主设计 `l2_cache_key` 基础上纳入 **`extraction_mode`**（`"default"` \| `"commentary_only"` \| `"media_notes_on_demand"`）：
  - 默认自动流程生成 `minimal_media` 或 `commentary_only` 缓存记录；
  - 用户手动点击「提取要点」时，生成 `media_notes_on_demand` 缓存记录，读取视图层将两者合并呈现（`commentary_notes + action_items` 与 `media_notes` 互不覆盖）；
  - 当用户把某张误判的卡片从 `media_consumption` 改为 `meeting`（写 `user_overrides`），`scene_type` 变化自然导致 `l2_input_digest` 变化，从而只重跑这一张场景卡的全量工作 L2。

### 5.2 热词闭环防污染铁律（L2 → `vocabularyWords`）
媒体播放是热词库最大的噪音源（电影角色名、游戏技能名、综艺梗、广告品牌会迅速塞满 Screenpipe `VOCAB_LIMIT = 100` 槽位`[已确认]`）。因此制定硬门槛：
1. **默认禁止入池**：所有 `skipped_media_noise` 和 `minimal_media` 场景下的实体，`vocab_eligible` 恒为 `false`，**一律不进入 `vocab_candidates`**。
2. **仅两条白名单通道可进待审池**：
   - 通道 1：`commentary_only` 中**用户自己在 `user_commentary` 亲口说出的术语/项目名**（如上面示例的 `TranscriptView`）；
   - 通道 2：用户主动点击「提取要点」的 `educational` 场景中抽出的技术概念（`concepts[]`），需先进入热词待审列表，由用户勾选后才下发。

### 5.3 保留期差异化与版权/合规边界
- **隐私与版权边界**：网课、播客、影视的原始转写文本受版权及个人偏好敏感度影响，**默认留在 WIN 本地，不进入云端 L3 共享派生物**；仅用户自己的 `commentary_notes` / 衍生待办在符合个人/公司合规门禁时可参与 L3 个人汇总。
- **差异化 TTL（可选减负）**：
  - `entertainment`（无批注）：允许在策略中配置较短 TTL（例如 `audio: 3d, transcript: 7d, l2: 30d`），显著减少 WIN 磁盘与索引检索噪音；
  - 含 `has_user_commentary = true` 或已触发 `media_notes_on_demand` 的场景：自动升级为标准保留期（与工作场景一致），不因媒体标签被提前清理。

---

## 6. 回听 UI 最小降噪与按需交互原则（不写 QML）

严格延续 [l1-l2-design.md](l1-l2-design.md) 第 5 节的克制原则，不新增顶层键盘区域，在现有界面中做最小化降噪承接：

| 界面区域 | 默认降噪与展示原则 | 豁免与按需交互 |
|---|---|---|
| **左侧场景列表**（对应 `ItemList`） | • 筛选条默认开启「隐藏噪音与媒体」开关（与现有「只看有转写」同级），将纯 `ambient_noise` 与无批注的 `media_consumption` 折叠收起，顶部或底部用 1 行小字提示「已隐藏 N 段媒体/噪音（点击展开）」；<br>• 展开后，纯娱乐媒体呈弱化灰淡态，标注子类型徽章（如 `影视` / `网课` / `音乐`）。 | **自动豁免规则**：凡 `has_user_commentary = true`（含口述批注）或已手动触发 `media_notes_on_demand` 的媒体卡，**默认保持可见不被隐藏**，徽章显示 `网课 · 2 批注` 或 `网课 · 已有要点`。 |
| **放大时间线**（对应 `LaneTrack`） | 始终保留淡灰底条（确保“几点到几点真有录音”这一物理事实不消失），但视觉权重退居工作会议/通话之后；悬停提示标明子类型与来源标题。 | 含口述批注的时刻在时间线条上沿加 1 枚极小亮点/刻痕，一眼定位自己在哪一分钟点评过。 |
| **右侧详情区**（对应 `TranscriptView` 上方） | • 纯媒体卡顶部呈现极简条：`[网课] Qt Quick 锚点布局 · bilibili` + 主动作按钮 **`[提取要点]`**（未提取前不塞大段空白框）；<br>• 仅当用户手动点击「提取要点」后，才展开轻量学习简报（核心观点 + 概念术语，每条带时间戳胶囊点之跳播）；<br>• 低存在感菜单提供纠偏按钮：**`这不是媒体（按会议/交谈重抽）`**（反向：工作卡也提供 **`标为媒体（降噪隐藏）`**）。 | **含口述批注时的优先视图**：顶部默认先列出「我的口述批注」与衍生待办；每条批注提供两个轻量跳转动作：<br>1. **单击**：跳到批注前 10 秒（`media_anchor_ms`），先听清视频原话再听自己点评；<br>2. **点批注时间戳**：直跳自己开口的原句。 |
| **紧凑面板**（`CompactPanel`, 380×560） | 纯媒体与娱乐场景**默认不进入「最近场景」前 5 行**，避免看一晚视频把白天的重要会议顶出面板。 | 若该媒体含用户口述批注，或播放器当前正在播该片段，则正常展示。 |
| **截图脱敏**（`RECALL_REDACT=1`） | `recall_bridge.py` 的 `REDACT_KEYS` 同步纳入 `commentary_notes[].text`、`media_context_summary`、`media_notes.takeaways[].text`、`concepts[].term`、`concepts[].brief`、`references[].label`、`source_hint.window_title`。 | 保障截图验收不泄露任何观看偏好或课程标题。 |

---

## 7. 边界情况与对抗样本矩阵

| 边界 / 对抗场景 | 潜在风险 | 设计处理规则 |
|---|---|---|
| **1. 网课讲师布置作业/行动号召**（“大家周五前做完练习”“记得点个订阅”） | L2 误抽成用户的个人待办或对外承诺 | 规则与校验双拦截：仅 `track_role == "user_commentary"` 可产生 `action_items`；`media_notes_on_demand` 的 Schema 根本不含 `action_items`/`commitments` 槽位。 |
| **2. 后台放 B 站/音乐 + 突然接钉钉电话** | 整段被合并成媒体，导致工作通话漏抽 | L1 并发抢占规则：会议 App 窗口激活或真实双向对话持续 ≥ 20s 立即切出独立 `call`/`meeting` 场景。 |
| **3. 看英文技术视频 + 用中文随口批注** | 语种切换触发 L1 软边界把网课切碎 | 在 `media_consumption` 模式下，单句/短段 `mic` 语种不同于 `sys` **不计入**语种突变切分分，而是作为高置信 `user_commentary` 正向加分！ |
| **4. 客厅外放电影/音乐时与身边人聊工作**（`Path-3/4`） | 误当成纯影视整段隐藏 | 反例一票否决：检测到机主与他人 ≥ 4 轮问答交替或明显协商话题时，强制退出媒体路由，归为 `in_person_chat`（允许背景含 `BGM` 噪音）。 |
| **5. 跨设备（Omarchy/手机）看网课无窗口标题**（`Path-4`） | 无法靠窗口判别 `educational` vs `entertainment`，或误杀线下会 | `M_score >= 0.80` 才自动归媒体，子类型交 Stage 1B 用 300 tokens 采样判别；`0.50–0.79` 落入 `mixed_uncertain` 保留可见，供一键纠偏。 |
| **6. 60/90s 合批与 SenseVoice 28s 切片单值标签** | 某 28s 切片既有 5s BGM 又有 20s 对话，单个 `BGM` 标签污染整窗内全部句子 | L1 不把单句的 `audio_events` 当硬开关，而是按**整个场景内多切片 `BGM/Music` 覆盖比例**计分，消除单切片误报。 |
| **7. 静音/纯音乐/游戏音效无转写** | 生成大量无意义空白卡 | 合并进 `ambient_noise` 或 `entertainment (skipped_media_noise)`，零 LLM 成本，UI 一键折叠。 |

---

## 8. 专项验收指标与黄金测试样本集

### 8.1 量化验收门槛（P1 降噪隔离验收线）

| 验收维度 | 目标指标 | 检验方法 |
|---|---|---|
| **工作待办零污染** | 纯媒体场景（含讲师布置作业/行动号召话术）误产出工作 `action_items` / `commitments` 的比例 **= 0%**（校验器硬拦截）；端到端误判为会议并产待办的假阳性率 **< 2%** | 跑黄金对抗集统计误抽数 |
| **线下工作零误杀** | 真实线下交谈/会议（含办公室轻背景音乐）被错误归为 `media_consumption` 并默认隐藏的比率 **< 2%** | 含噪声线下会议反例集测试 |
| **口述批注保真度** | 双轨（`Path-1/2`）下用户有效口述批注召回率 **≥ 90%**（`Path-4` 单麦混录下可分离样本 ≥ 70%），且每条批注 100% 携带合法 `evidence_refs` 与 `media_anchor_ms` | 构造带回声+批注的合成/授权样本核验 |
| **算力节省率** | 纯 `entertainment` 场景 LLM 调用次数 **= 0**；无批注 `educational` 默认模式（有窗口标题时）LLM 调用次数 **= 0** | 统计 5 天混合语料批处理日志 |
| **热词零污染** | 未手动点「提取要点」且无批注的媒体场景进入 `vocab_candidates` 的词条数 **= 0** | 自动化断言热词候选池来源 |
| **按需提取体验** | 手动触发「提取要点」产出合法 `media_notes` JSON 率 **≥ 98%**，且不覆盖已有 `commentary_notes` 与 `user_overrides` | 端到端回归 + 重算幂等测试 |

### 8.2 必建黄金测试样本集（12 类用例）

1. `Path-1` 纯 `sys` B 站技术网课（含讲师“周五前交练习”对抗句）→ 预期：`educational` / `minimal_media`，0 待办。
2. `Path-2` `sys` + 外放回声进 `mic` 的网课（无用户开口）→ 预期：回声 100% 标 `probable_echo`，`has_user_commentary = false`，不误判为通话。
3. `Path-2` `sys` + 回声 + 2 段机主中文口述批注（含 1 条自己留的待办）→ 预期：`commentary_only`，保留 2 条批注与 1 条用户待办，拦截讲师练习句。
4. `Path-1` 纯 `sys` 英文 YouTube 技术演讲 + 中文随口点评 → 预期：不按语种切碎，准确抽出中文批注并锚定英文原句。
5. `Path-1/2` 电影/剧集播放（高 `BGM/Music/Laughter` + 戏剧台词）→ 预期：`entertainment` / `skipped_media_noise`，0 LLM，默认折叠。
6. `Path-1` 纯音乐/歌单循环（无有效人声或歌词碎片）→ 预期：`entertainment` / `skipped_media_noise`。
7. `Path-3` WIN 播放 B 站教程但 `output` 漏配（仅 `mic` 有声 + WIN Chrome 标题）→ 预期：准确识别 `mic_with_win_ctx`，归入 `educational`。
8. `Path-4` Omarchy/手机外放播客被 WIN `mic` 收录（无 `sys`、无 WIN 窗口，高 `BGM` + 节目口吻）→ 预期：高置信归 `media_consumption`，中置信归 `mixed_uncertain` 不强隐藏。
9. **反例 A**：背景放轻音乐的办公室 2 人线下工作讨论 → 预期：一票否决不入媒体，归 `in_person_chat` 全量 L2。
10. **反例 B**：后台放视频时突然接入 5 分钟钉钉语音通话 → 预期：在来电瞬间切出独立 `call` 场景，前后视频各自归媒体。
11. **按需提取幂等**：对用例 3 手动触发「提取要点」→ 预期：补齐 `media_notes`，原有 2 条 `commentary_notes`、用户待办与确认态完好无损。
12. **长文件合批兼容**：60s / 90s 合批 MP4 跨 28s SenseVoice 切片（1 片含 `BGM`、2 片纯 `Speech`）→ 预期：按切片占比聚合，不因单切片误判整场会议。
