# 回听 L1 专项设计：说话人身份解析与屏幕上下文信号底座（③ + ④）

- **文档状态**：专项设计稿（基于 `/plan` 确认产出，供 P1 冻结与验收）
- **日期**：2026-11-29
- **所属总设计**：[l1-l2-design.md](l1-l2-design.md)
- **服务的上层场景规范**：
  - [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md)（会议/通话/线下交谈/独自口述/背景噪音）
  - [media-consumption-design.md](media-consumption-design.md)（音视频消费与边看边口述批注）
- **上游实机摸底**：`l0-recon-20261129.md`（L0 实机摸底记录，未收入本仓库）
- **范围边界**：纯信号接入、降级算法与隐私边界设计，不改动 `bin/` / `qml/` 业务代码，不写 QML。

> **事实标注约定**：`[已确认]`（本仓库代码 / Codex 实机探针 / 上游 `screenpipe/screenpipe` 源码核实）、`[未验证猜测]`（工程推断，待实机复核）、`[查不到]`（需用户确认或现场实测）。

---

## 0. 双信号底座总览

```mermaid
flowchart LR
    subgraph SPK["③ 说话人信号底座"]
        S1["Screenpipe AudioContent\n(实测约 53% speaker=null)"] --> S2["标准化 speaker_ref\n+ 时长门禁标注 (<1s/1-2s/>=2s)"]
        S2 --> S3["L1 局部连续性插值\n(仅同通道 <=5s 短夹句)"]
        S3 --> S4["覆盖率感知衰减\n(known_ratio < 0.40 权重归 0)"]
        S5["spk:self 冷启动标定\n& speaker_aliases 映射层"] --> S2
    end

    subgraph SCR["④ 屏幕上下文底座"]
        W1["推荐主选: 轻量 Win32 窗口探针\n(前台 + 存活会议/媒体窗, 零 OCR)"] --> W3["入库前隐私清洗\n(敏感进程/标题剥离)"]
        W2["零额外进程备选: Screenpipe frames\n(/raw_sql 仅取元数据, 零 OCR)"] --> W3
        W3 --> W4["窗口时间片压缩\nWindowSpan[]"]
        W5["P2 预留: Omarchy Hyprland\n/ 移动端 null 优雅降级"] --> W4
    end

    S4 --> L1["L1 切分与归类引擎"]
    W4 --> L1
```

**核心设计原则**：两大外部信号均为**“可观测增强层（Optional Enrichment）”**——存在时显著提升切分与归类精度，缺失或质量不足时按确定性公式平滑降级，绝不阻塞主时间线，也绝不扩大隐私采集面。

---

## Part A：说话人身份解析与 53% `speaker=null` 降级（③）

### 1. 实机现状与上游源码根因

- `[已确认]` Codex 在 `l0-recon-20261129.md`（L0 实机摸底记录，未收入本仓库） 中实机核查 WIN 6 天 `/search` 样本（5,262 行）：有 `speaker` 对象 **2,473 行（47%）**，其余 **2,789 行（53%）为 `null`**。
- `[已确认]` 核查上游 `screenpipe/screenpipe` 源码 `crates/screenpipe-audio/src/speaker/identify_gate.rs` 证实了直接根因——Screenpipe 内置严格的三档声纹时长门禁（为防止对 0.1s 零填充短片段错误新建大量垃圾说话人）：
  - **有效语音 `< 1.0s`**（`MIN_SPEAKER_IDENTIFY_SECS = 1.0`）→ **`Skip`**：放弃识别，不匹配、不新建，`speaker_id` 恒为 `NULL`；
  - **有效语音 `1.0s – 2.0s`**（`MIN_SPEAKER_PROFILE_UPDATE_SECS = 2.0`）→ **`MatchOnly`**：仅尝试匹配已有声纹库，若低于相似度阈值则不新建，结果亦为 `NULL`；
  - **有效语音 `>= 2.0s`** → **`MatchAndLearn`**：允许匹配、新建说话人并更新中心向量。
- **架构启示**：中文日常沟通中大量高频短应答（“好”“对的”“行，没问题”“嗯，我记一下”）天然落在 0.4s–1.8s 区间，因此 **53% `speaker=null` 属于上游有意为之的正常行为，而非故障**。L1 必须把它当作一等常态来建模，而不能假设每句话都有说话人标签。

### 2. 统一说话人抽象层（跨端稳定 `speaker_ref`）

为兼容 WIN Screenpipe、未来移动端/录音笔以及用户改名/合并操作，Recall 在 L0→L1 边界建立统一的说话人抽象，**绝不把显示名当主键**：

| 命名空间模式 | 含义 | 适用场景 |
|---|---|---|
| `spk:self` | 机主本人（逻辑自然人主身份） | 经标定绑定到机主的全部 WIN/移动端声纹 ID 统一归口 |
| `spk:win:<id>` | WIN Screenpipe 原始聚类 ID（如 `spk:win:14`） | 未归并到自然人实体前的稳定底层引用 |
| `spk:person:<ulid>` | Recall 内部跨端自然人实体（如张三、赵六） | 用户在 Recall 或 Screenpipe 认领后建立，可挂载多个声纹 ID（如同一同事在办公室麦与钉钉 `sys` 声纹不同！） |
| `spk:mobile:<dev>:<local>` | P2 移动端/录音笔本地 diarization 聚类 | 跨端接入预留 |
| `spk:unknown` | 明确无说话人（`<1s` 门禁跳过或无声纹） | 附带 `speaker_skip_reason`: `"duration_lt_1s"` \| `"match_only_miss"` \| `"no_diarization"` |

**多声纹绑定同一自然人（`speaker_aliases`）**：同一位同事在“线下工位 `mic`”与“钉钉压缩语音 `sys`”下，声纹向量往往不同，会被 Screenpipe 聚成两个 ID（如 `spk:win:3` 和 `spk:win:19`）。通过 Recall 侧 `speaker_aliases` 映射表把两者指向同一 `spk:person:<ulid>`，无需破坏 Screenpipe 原始聚类即可实现跨轨道身份统一。

### 3. `speaker = null` 三级稳健降级策略

禁止把 `speaker=null` 当作“换人”，也禁止在信息不足时胡乱编造责任人。采取严格分层的三级处理：

#### 第 1 级：L1 局部连续性插值（仅用于防误切，严守四条件）
对单条 `speaker_ref == "spk:unknown"` 的句子，**仅当同时满足以下 4 项条件**时，L1 在内部计算中将其插值为相邻说话人（并显式标记 `speaker_interpolated = true`）：
1. 与前后锚定句处于**同一 `channel`**（同为 `mic` 或同为 `sys`）；
2. 当前句时长 `< 2.0s`（符合 Screenpipe `Skip` / `MatchOnly` 区间）；
3. 前一句与后一句均为**同一个非空已确认 `speaker_ref`**（如同为 `spk:win:3`），且当前句距前句尾 ≤ `5,000 ms`、距后句首 ≤ `5,000 ms`；
4. 文本不含明显换人问答冲突特征（例如前句刚说完完整问句、当前句立即回答“好/可以”，则大概率是另一方应答而非同一人继续说，**禁止插值**！）。

- **效果**：避免说话人中间夹了一句 0.8 秒的“嗯对的”就打断连续发言流或破坏说话人集合统计。

#### 第 2 级：L1 覆盖率感知衰减（防低覆盖率触发假边界）
在 L1 软边界打分中计算前后各 2 分钟滑窗的说话人突变（Jaccard < 0.25）时，先计算两窗内的**原始非空覆盖率** `speaker_known_ratio`（不含插值句）：
- 当 `speaker_known_ratio >= 0.40` 且非空句平均 `speaker_confidence >= 0.60` → 正常启用说话人突变分（满权重 `0.30`）；
- 当 `0.20 <= speaker_known_ratio < 0.40` → 权重按线性比例衰减（`0.30 × (ratio - 0.20) / 0.20`）；
- 当 `speaker_known_ratio < 0.20` → **说话人突变权重直接归 0**，L1 自动无缝退回「静默间隔 + 存活会议窗口 + 交互通道切换 + Stage 1B 语篇复核」主导切分。

#### 第 3 级：L2 防错归属硬约束（不可编造责任人）
- 凡传给 L2 的句子若带 `speaker_interpolated = true` 或 `speaker_ref == "spk:unknown"`，Prompt 行前缀必须如实标为 `[说话人待定]`（或 `[疑似:说话人 3]`），绝不伪装成高置信确认说话人；
- 若某条 `commitment` 或 `action_item` 的全部 `evidence_refs` 仅落在 `unknown` / `interpolated` 句上，置信度乘以衰减系数 `0.75`，强制降级为 `display_tier = "confirm"` 提醒用户人工核对责任人。

### 4. 机主 `spk:self` 冷启动标定与认领/合并联动协议

1. **机主 `spk:self` 冷启动标定（避免死绑 `lane == "mic"`）**：
   - 线下会议室 `mic` 会收到多位同事声音，因此不能写死 `mic == 我`；
   - **自举候选**：系统在最近 7 天所有单轨 `mic` 且无会议/媒体窗口的短独白句（时长 ≥ 2.0s）中统计频次最高、能量最稳的 Top 1–2 个 `spk:win:<id>`，在回听界面给用户展示 1 条 3 秒试听样片（可复用已确认的 Screenpipe `GET /speakers/sample/{id}` `[已确认]`）提示「这是您的声音吗？一键设为“我”」；
   - 用户确认后绑定至 `spk:self`（允许绑定多个 ID 以兼容换麦克风或感冒音色变化）；在用户尚未完成首次标定前，仅在“纯 `mic` 单说话人且无他人在场信号”下弱标 `is_self = true (confidence = 0.70)`。
2. **说话人认领 / 改名 / 合并 / 拆分与上游接口对齐**：
   - `[已确认]` Screenpipe HTTP API 已提供 `GET /speakers/unnamed`、`GET /speakers/search`、`POST /speakers/update`、`POST /speakers/delete`、`GET /speakers/sample/{id}`（及 MCP `merge-speakers`）。
   - **写回策略**：用户在回听 UI 认领未知说话人（`说话人 2` → `赵六`）时，主写入落在 Recall 自有 `speaker_directory` + `speaker_aliases`，并可选通过白名单桥接命令同步调 Screenpipe `POST /speakers/update` 保持两边名称一致（不强依赖写回成功）。
3. **重算边界铁律（保缓存命中）**：
   - **仅改显示名**（`说话人 2` → `赵六`）→ **零 L1 重算、零 L2 重算**！读取层按最新 `speaker_directory` 动态投影显示名；
   - **合并两个声纹 ID 到同一自然人** 或 **纠正错误归属的声纹拆分** → **不全局重算**，仅按索引查出包含该 `speaker_ref` 的受影响场景，局部刷新相关 L1 边界（若涉及软边界）与 L2 责任人抽取。

---

## Part B：屏幕上下文最小化接入与隐私边界（④）

### 5. 双适配器采集架构对比与选型

此前 [l1-l2-design.md](l1-l2-design.md) 阻塞项 `B3` 指出 WIN 侧视觉采集状态未核实。结合实务痛点，对比两种 WIN 窗口上下文采集方案：

| 对比维度 | **Adapter B：独立超轻量 Win32 窗口探针（推荐主路径）** | **Adapter A：复用 Screenpipe `frames` 表（零额外进程备选）** |
|---|---|---|
| **实现机制** | WIN 本地极小常驻/随桥探针：监听 `SetWinEventHook(EVENT_SYSTEM_FOREGROUND)` 捕获前台切窗 + 每 5 秒调用 `EnumWindows` 仅枚举匹配白名单的可见顶层会议/媒体窗口 | 经 Screenpipe `/raw_sql` 仅查 `SELECT timestamp, app_name, window_name, browser_url, focused FROM frames WHERE ...`（`[已确认]` 上游 `frames.rs` 存在这些列） |
| **隐私采集面** | **最小**（零截图、零 OCR、零剪贴板、零击键；仅进程名 + 经脱敏窗口标题） | 低（仅查元数据列不拉 `full_text`/截图），但前提是 WIN 上 Screenpipe 视觉采集本身处于开启状态 |
| **资源消耗** | 极低（内存 < 15MB，CPU < 0.1%，无磁盘图像 I/O） | 依赖 Screenpipe 持续截屏/无障碍树遍历（资源开销较高） |
| **切屏存活检测（关键！）** | **原生支持**：开钉钉会切去写 VSCode 代码时，`alive_meeting_windows` 依然知道钉钉会议子窗活着！ | **先天不足**：`frames` 主要记录焦点窗，切去 VSCode 后无法确认钉钉会议窗是否还开着 |
| **对 Screenpipe 视觉开关的依赖** | **零依赖**（就算用户为省电关掉 Screenpipe 视觉录制，L1 照样满血工作） | 强依赖（`disableVision = true` 时彻底无数据） |
| **推荐定位** | **P1 推荐默认主适配器**（独立落入 Recall 自有 SQLite `l1_screen_spans` 表） | **开箱即用降级备选**（若用户暂不装 Win32 探针且 WIN 开着视觉录制，自动读 `frames` 元数据） |

- **跨端兼容预留（P2）**：
  - **Omarchy Linux 宿主端**：可复刻同一 `WindowSpan` 契约，监听 Hyprland `activewindowv2` / `openwindow` 事件（既能识别在 Omarchy 浏览器看 B 站/YouTube，直接把 [media-consumption-design.md](media-consumption-design.md) 中的 `Path-4` 无屏外放升级为高置信 `Path-3` 级别！）；
  - **手机 / 录音笔边缘端**：无窗口探针时传 `screen_context = null`，L1 全部规则均保证无屏优雅降级。

### 6. 窗口时间片压缩与会议窗存活追踪算法

原始窗口切换事件频率高、杂讯多（如频繁 `Alt+Tab` 闪切），入库前在采集端直接执行确定性流式压缩：

1. **三层压缩规则**：
   - **同态合并**：相邻采样若 `(app_name, normalized_title, domain, alive_meeting_keys)` 完全相同，合并延长 `end_ms`，不写重复行；
   - **瞬时闪切防抖**：持续时间 `< 3,000 ms` 的非会议/非媒体前台闪切（如 `Alt+Tab` 掠过窗口或系统弹窗）直接吸收忽略；
   - **存活会议/媒体窗独立轨道**：每 5 秒检查可见顶层窗口是否命中会议/媒体规则表（见 [l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md) 第 2.2 节与 [media-consumption-design.md](media-consumption-design.md) 第 2.3 节），维护独立区间 `alive_window_spans`（不因切屏失焦而中断）。
2. **存储体量估算**：经压缩后，1 个典型 10 小时工作日仅产生约 **200 – 600 条 `WindowSpan`**，序列化 JSON 约 **30 – 80 KB**，随单次 SSH 批量同步几乎零开销。

### 7. 隐私最小化与入库前敏感标题脱敏规范

窗口标题可能意外包含敏感信息（私人聊天对象姓名、网银账户页、密码管理器条目、敏感文档路径），因此确立**“落盘前清洗 + 分类抽象 + 全量脱敏联动”**三道防线：

1. **严格数据不采集清单**：屏幕适配器**禁止采集**全屏 OCR 文本、屏幕截图、剪贴板内容、键盘敲击记录、完整 URL 查询参数（`?token=...` 一律剥离，浏览器最多保留 `host` 级域名如 `bilibili.com` / `meet.google.com`）。
2. **入库前声明式敏感标题清洗表**（清洗发生在写入 SQLite 之前，原始敏感标题永不落盘）：

| 命中类别 | 示例进程 / 域名 | 入库前清洗动作 |
|---|---|---|
| **密码管理器 / 安全认证** | `1Password`, `Bitwarden`, `KeePass`, 含 `login`/`oauth`/`2fa` | `title` 置 `"[redacted_auth]"`，`domain` 置 `null` |
| **无痕 / 隐私浏览器窗** | 标题含 `InPrivate` / `Incognito` / `隐私浏览` | `title` 置 `"[private_browsing]"`，`domain` 置 `null` |
| **金融 / 银行 / 医疗 / 薪酬** | 常见银行、证券、支付域名及标题关键字 | `title` 置 `"[redacted_sensitive]"`，`domain` 置 `"[redacted]"` |
| **IM 私人文字聊天窗** | `WeChat.exe` / `DingTalk.exe` / `Feishu.exe` 非会议主窗口 | 剥离具体联系人/群名，仅保留泛化标签如 `"WeChat (chat)"`（**仅当命中通话/会议子窗时才保留会议主题**） |
| **常规办公工具** | `Code.exe`, `Obsidian`, `WINWORD.EXE`, 常规浏览器 | 仅留应用名 + 截断 ≤ 60 字的清洗标题（剥离绝对本地路径与邮箱） |

3. **与回听脱敏及保留期联动**：
   - 所有 `window_title`、`alive_meeting_windows[].title` 与 `dominant_focused_apps` 纳入 `recall_bridge.py` 的 `REDACT_KEYS`（`RECALL_REDACT=1` 截图验收全覆盖）；
   - `l1_screen_spans` 随其关联场景的 `transcript_expires_at_ms` 同步过期清理，不长期孤立留存用户全天切窗足迹。

---

## 8. 完整合法 JSON 示例与验收核对清单

### 8.1 示例 A：说话人映射与冷启动标定结构（`speaker_registry`）

```json
{
  "schema_version": "spk.v1",
  "updated_at_ms": 1795882500000,
  "self_identity": {
    "speaker_ref": "spk:self",
    "display_name": "我",
    "calibration_state": "confirmed",
    "bound_raw_ids": ["spk:win:1", "spk:win:11"]
  },
  "persons": [
    {
      "speaker_ref": "spk:person:01JC9SPKLI0001",
      "display_name": "赵六",
      "name_source": "claimed",
      "bound_raw_ids": ["spk:win:3", "spk:win:19"],
      "sync_to_screenpipe": "synced"
    }
  ],
  "unclaimed_clusters": [
    {
      "speaker_ref": "spk:win:9",
      "display_name": "说话人 9",
      "provisional": true,
      "utterance_count_7d": 18,
      "avg_confidence": 0.76,
      "sample_endpoint": "/speakers/sample/9"
    }
  ],
  "null_gate_policy": {
    "upstream_skip_secs": 1.0,
    "upstream_match_only_secs": 2.0,
    "l1_interp_max_gap_ms": 5000,
    "l1_jaccard_min_known_ratio": 0.40,
    "l1_jaccard_zero_ratio": 0.20
  }
}
```

### 8.2 示例 B：压缩后的窗口时间片流（`WindowSpan[]`，覆盖切屏 VSCode 但钉钉会议窗存活）

```json
{
  "schema_version": "scr.v1",
  "device_id": "win-desktop-01",
  "adapter": "win32_window_hook",
  "date": "2026-11-28",
  "focused_spans": [
    {
      "span_id": "ws_001",
      "start_ms": 1795879815000,
      "end_ms": 1795880050000,
      "app_name": "DingTalk.exe",
      "window_title": "钉钉会议 - 接口联调排期",
      "domain": null,
      "category": "meeting_active",
      "redacted": false
    },
    {
      "span_id": "ws_002",
      "start_ms": 1795880050000,
      "end_ms": 1795881200000,
      "app_name": "Code.exe",
      "window_title": "recall_bridge.py - Visual Studio Code",
      "domain": null,
      "category": "editor",
      "redacted": false
    },
    {
      "span_id": "ws_003",
      "start_ms": 1795881200000,
      "end_ms": 1795881245000,
      "app_name": "WeChat.exe",
      "window_title": "WeChat (chat)",
      "domain": null,
      "category": "im_chat_main",
      "redacted": true
    }
  ],
  "alive_special_spans": [
    {
      "span_id": "as_001",
      "start_ms": 1795879815000,
      "end_ms": 1795882500000,
      "app_name": "DingTalk.exe",
      "window_title": "钉钉会议 - 接口联调排期",
      "category": "meeting_active",
      "platform": "dingtalk"
    }
  ]
}
```

### 8.3 双信号专项验收指标

| 验收维度 | 目标门槛 | 检验方式 |
|---|---|---|
| **53% `speaker=null` 抗震荡性** | 随机将 55% 短句（< 2s）置为 `speaker=null` 后，L1 切分边界 F1 相比完整说话人基线下降 **≤ 5%** | 合成消融实验（对照完整 vs 掩码 55% 短句） |
| **L2 零伪造归责** | 仅落在 `speaker=null` / `interpolated` 句上的承诺与待办，进入 `confirm`（人工确认）而非高置信 `auto` 的比率 **= 100%** | 单元测试校验器断言 |
| **说话人改名零无效重算** | 把 `说话人 3` 改名为 `赵六` 后，L1/L2 缓存重跑次数 **= 0**，UI 即时刷新显示新名 | 集成回归测试 |
| **Win32 探针切屏存活准确度** | 开钉钉/飞书/腾讯会议期间切到其他 App 30 分钟内，`alive_special_spans` 连续保持存活率 **≥ 98%**，常驻聊天主窗误报率 **= 0%** | WIN 实机模拟切屏回归 |
| **屏幕上下文隐私零泄漏** | 无痕浏览、密码管理器、微信私人文字聊天窗标题 **100%** 在入库前完成脱敏，零全屏 OCR 文本进入 Recall SQLite | 敏感窗口清单自动化测试 |
| **零屏降级可用性** | 传入 `screen_context = null`（模拟关闭视觉录制或移动端录制），L1 管线零报错运行 | 单元测试 + 移动端模拟夹具 |
