# 回听 L1 工程规格：运行时生命周期、WIN 存储、桥接同步与多端预留（⑥ + ⑦）

- **文档状态**：工程规格稿（基于 `/plan` 确认产出，可直接用于 WIN 数据库建表、worker 调度与桥接扩展）
- **日期**：2026-11-30
- **所属总设计**：[l1-l2-design.md](l1-l2-design.md)
- **配套算法规格**：[l1-segmentation-engine-spec.md](l1-segmentation-engine-spec.md)（纯函数 L1 引擎与防抖/IoU 继承）
- **配套信号与场景规格**：[media-consumption-design.md](media-consumption-design.md)、[l1-work-and-solo-scenes-design.md](l1-work-and-solo-scenes-design.md)、[l1-signals-speaker-screen-design.md](l1-signals-speaker-screen-design.md)
- **范围边界**：聚焦系统运行时架构、SQLite DDL、算力护栏、人工覆盖回放、Omarchy 桥接同步与 P2 多端预留；本轮不改 `bin/` / `qml/` 业务代码。

> **事实标注约定**：`[已确认]`（本仓库最新 `b4324d1` 代码 / Codex 实机摸底 / 上游源码证实）、`[未验证猜测]`（工程推断，待实机复核）、`[查不到]`（需实测定参）。

---

## 1. 场景生命周期状态机与增量调度

### 1.1 状态转换图

```mermaid
stateDiagram-v2
    [*] --> open: 检测到新有效语音或活跃会议窗
    open --> cooling: 末句静默 >= 60s 或会议窗关闭
    cooling --> open: 冷却期内出现新有效语音
    cooling --> sealed: 静默达标且无 pending 块
    open --> sealed: 兜底强封口 (超 24h 或进程退出冲刷)
    sealed --> edited: 用户执行 split / merge / override_type
    sealed --> recomputing: 迟到音频 / 延迟转写补齐 / 规则升级
    recomputing --> sealed: 继承 scene_id 并回放 user_overrides
    edited --> recomputing: 底层转写变动 (保留人工裁决, 标需复核)
    sealed --> tombstoned: 保留期到期 / 拒绝告知删除 / N合1被吸收
    edited --> tombstoned: 强制合规清除
```

### 1.2 状态语义与触发边界

| 状态 (`lifecycle`) | 含义 | 是否持久落库 | 是否触发 Stage 1B / L2 |
|---|---|---|---|
| `open` | 正在录音或对话进行中（末句距 `now` < 60s 或会议窗存活且刚有发言） | 否（按需由纯内存 Stage 1A 瞬时生成预览，零写放大） | **否**（会议超 15 分钟且用户主动打开查看时，才允许触发 1 次 `provisional` 草稿） |
| `cooling` | 已停声 ≥ 60s 或会议窗刚关闭，等待是否续接及 `pending` 块落盘 | 否（内存态跟踪） | **否** |
| `sealed` | 满足封口条件：① 普通场景末句静默 ≥ 5 分钟，或会议窗已关闭且停声 ≥ 60 秒；② 区间内无 `pending`/`recording` 块；③ 兜底最长 24 小时强封口 | **是**（原子事务写入 `l1_scenes`） | **是**（按场景路由入 `job_queue`） |
| `edited` | 用户对该场景施加过 `split` / `merge` / `override_type` 等人工裁决 | **是**（原场景 + `user_overrides` 事件流） | 仅当人工改类型或拆合改变 `l2_input_digest` 时触发局部 L2 |
| `recomputing` | 延迟转写补齐、声纹合并或移动端迟到音频触发局部重算的瞬态 | 仅内存/作业锁 | 重算结束后回落 `sealed` / `edited` |
| `tombstoned` | 因 N 合 1 被吸收、合规到期或用户拒绝告知被删除 | 写入 `tombstones`（被吸收者另写 `l1_scene_redirects`） | **否**（同步通知 Omarchy 清本地缓存） |

### 1.3 增量水位探测（兼容 `b4324d1` 合批同名覆盖）
- `[已确认]` 最新提交 `b4324d1` 与 Codex 摸底证实：Screenpipe 延后合批会把多个 30s 块合并成 60s/90s MP4 并**原地覆盖首块原文件名**，导致同一 `file_name` 的 `size` 与 `dur` 变化。
- **增量同步规则**：WIN 侧同步器每 30–60 秒只读扫描 Screenpipe 增量转写与录音目录，以 `(file_name, size, dur)` 与 `l0_utterances` 规范化哈希判断变化；
  - 若仅仅是音频文件合批重整（`size`/`dur` 变）但 L0 有效转写句未变 → 仅更新 `audio_ref` 元数据，**绝不触发 L1/L2 重算**；
  - 若延迟转写补齐导致新增/更新了有效句 → 仅标记受影响的时间窗进入局部 `recomputing`。

---

## 2. WIN 独立 SQLite 存储 Schema（`<数据目录>\recall.db`）

遵循总架构铁律：**绝不往 Screenpipe DB 写入任何外来音频或语义表** `[已确认]`。WIN 上独立维护目录 `RECALL_WIN_SEMANTIC_DIR`（默认 `<数据目录>`），主库为 `recall.db`（WAL 模式、`busy_timeout = 5000`、`foreign_keys = ON`）。

以下 DDL 已包含 P1 全部表结构与 **P2 多端统一时间线预留列**（可直接执行建表）：

```sql
PRAGMA foreign_keys = ON;

-- 1. 多端采集批次表（P1 记录 Screenpipe 同步批次，P2 承接 Tailscale recall-ingest 批次）
CREATE TABLE IF NOT EXISTS ingest_batches (
  batch_id         TEXT PRIMARY KEY,
  source_adapter   TEXT NOT NULL,          -- 'screenpipe_win' | 'laptop_edge' | 'mobile_edge' | 'dingtalk_import'
  device_id        TEXT NOT NULL,
  ingested_at_ms   INTEGER NOT NULL,
  range_start_ms   INTEGER,
  range_end_ms     INTEGER,
  clock_offset_ms  INTEGER NOT NULL DEFAULT 0,
  status           TEXT NOT NULL DEFAULT 'ready', -- 'staged' | 'ready' | 'failed'
  manifest_json    TEXT
);

-- 2. 统一时间线 L0 规范化句表（由 Screenpipe 适配器或 P2 recall-ingest 写入）
CREATE TABLE IF NOT EXISTS l0_utterances (
  utterance_id        TEXT PRIMARY KEY,
  source_adapter      TEXT NOT NULL,
  device_id           TEXT NOT NULL,
  ingest_batch_id     TEXT REFERENCES ingest_batches(batch_id),
  channel             TEXT NOT NULL CHECK (channel IN ('mic', 'sys', 'mixed', 'imported')),
  start_ms            INTEGER NOT NULL,
  end_ms              INTEGER NOT NULL,
  ts_precision        TEXT NOT NULL CHECK (ts_precision IN ('exact', 'chunk_approx')),
  text_raw            TEXT NOT NULL,
  text_clean          TEXT NOT NULL,
  raw_speaker_id      TEXT,                -- 原始声纹 ID（可 NULL，对齐 53% speaker=null）
  speaker_ref         TEXT NOT NULL DEFAULT 'spk:unknown',
  speaker_confidence  REAL,
  speaker_provisional INTEGER NOT NULL DEFAULT 0,
  lang                TEXT,
  emotion             TEXT,
  audio_events_json   TEXT NOT NULL DEFAULT '[]',
  tag_window_start_ms INTEGER,             -- SenseVoice 28s 切片窗起点
  tag_window_end_ms   INTEGER,             -- SenseVoice 28s 切片窗终点
  audio_ref_json      TEXT,                -- {kind, chunk_name, size, dur_ms, offset_ms, available}
  audio_available     INTEGER NOT NULL DEFAULT 1,
  updated_at_ms       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_l0_time ON l0_utterances(start_ms, end_ms);
CREATE INDEX IF NOT EXISTS idx_l0_device_time ON l0_utterances(device_id, start_ms);
CREATE INDEX IF NOT EXISTS idx_l0_speaker ON l0_utterances(speaker_ref, start_ms);

-- 3. 屏幕上下文压缩时间片表（由 Win32 窗口探针或 Screenpipe frames 适配器写入）
CREATE TABLE IF NOT EXISTS l1_screen_spans (
  span_id          TEXT PRIMARY KEY,
  device_id        TEXT NOT NULL,
  adapter          TEXT NOT NULL,          -- 'win32_window_hook' | 'screenpipe_frames' | 'hyprland_ipc'
  span_kind        TEXT NOT NULL CHECK (span_kind IN ('focused', 'alive_special')),
  start_ms         INTEGER NOT NULL,
  end_ms           INTEGER NOT NULL,
  app_name         TEXT NOT NULL,
  window_title     TEXT NOT NULL,          -- 入库前已完成敏感标题脱敏
  domain           TEXT,
  category         TEXT NOT NULL,          -- 'meeting_active' | 'media_edu' | 'media_ent' | 'im_chat_main' | 'editor' | 'other'
  platform         TEXT,
  redacted         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_scr_time ON l1_screen_spans(device_id, start_ms, end_ms);

-- 4. 说话人自然人目录与多声纹别名表
CREATE TABLE IF NOT EXISTS speaker_registry (
  speaker_ref        TEXT PRIMARY KEY,     -- 'spk:self' | 'spk:person:<ulid>' | 'spk:win:<id>'
  display_name       TEXT NOT NULL,
  name_source        TEXT NOT NULL CHECK (name_source IN ('claimed', 'context_inferred', 'diarization_label')),
  is_self            INTEGER NOT NULL DEFAULT 0,
  calibration_state  TEXT NOT NULL DEFAULT 'uncalibrated',
  updated_at_ms      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS speaker_aliases (
  raw_speaker_key    TEXT PRIMARY KEY,     -- 例如 'win:3' | 'win:19' | 'mobile:pixel:2'
  speaker_ref        TEXT NOT NULL REFERENCES speaker_registry(speaker_ref) ON DELETE CASCADE,
  bound_at_ms        INTEGER NOT NULL,
  bound_by           TEXT NOT NULL DEFAULT 'auto' -- 'auto' | 'user'
);
CREATE INDEX IF NOT EXISTS idx_alias_ref ON speaker_aliases(speaker_ref);

-- 5. L1 场景主表
CREATE TABLE IF NOT EXISTS l1_scenes (
  scene_id              TEXT PRIMARY KEY,  -- ULID（经 IoU>=0.70 稳定继承）
  primary_date          TEXT NOT NULL,     -- 'YYYY-MM-DD'（按 start_ms 归属）
  start_ms              INTEGER NOT NULL,
  end_ms                INTEGER NOT NULL,
  speech_ms             INTEGER NOT NULL DEFAULT 0,
  spans_midnight        INTEGER NOT NULL DEFAULT 0,
  lifecycle             TEXT NOT NULL CHECK (lifecycle IN ('open', 'cooling', 'sealed', 'edited', 'recomputing', 'tombstoned')),
  tx_state              TEXT NOT NULL CHECK (tx_state IN ('complete', 'partial', 'pending', 'notext')),
  scene_type            TEXT NOT NULL CHECK (scene_type IN ('meeting', 'call', 'in_person_chat', 'solo_memo', 'media_consumption', 'ambient_noise', 'mixed_uncertain')),
  scene_type_confidence REAL NOT NULL,
  media_subtype         TEXT CHECK (media_subtype IS NULL OR media_subtype IN ('educational', 'editorial', 'entertainment', 'unknown_media')),
  media_ingest_path     TEXT CHECK (media_ingest_path IS NULL OR media_ingest_path IN ('sys_only', 'sys_with_mic_echo', 'mic_with_win_ctx', 'mic_ambient_inferred')),
  has_user_commentary   INTEGER NOT NULL DEFAULT 0,
  primary_device_id     TEXT NOT NULL,     -- 多端重叠时的主轨设备
  tracks_json           TEXT NOT NULL,     -- [{device_id, channels, role: 'primary'|'secondary', clock_offset_ms}]
  sub_windows_json      TEXT NOT NULL,     -- 停顿对齐后的 15min 子窗列表
  meta_json             TEXT NOT NULL DEFAULT '{}', -- work_scene_meta / media_meta / solo_memo_meta
  governance_json       TEXT NOT NULL,     -- consent + retention + privacy_class
  l1_cache_key          TEXT NOT NULL,
  l1_content_hash       TEXT NOT NULL,
  l1_rule_ver           TEXT NOT NULL,
  l1_degraded_no_llm    INTEGER NOT NULL DEFAULT 0,
  split_from_scene_id   TEXT,
  updated_at_ms         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scenes_date ON l1_scenes(primary_date, start_ms);
CREATE INDEX IF NOT EXISTS idx_scenes_range ON l1_scenes(start_ms, end_ms);
CREATE INDEX IF NOT EXISTS idx_scenes_lifecycle ON l1_scenes(lifecycle, updated_at_ms);

-- 6. 场景 ↔ 句关联表（含场景内局部角色、插值标记与回声标记）
CREATE TABLE IF NOT EXISTS l1_scene_utterances (
  scene_id              TEXT NOT NULL REFERENCES l1_scenes(scene_id) ON DELETE CASCADE,
  local_idx             INTEGER NOT NULL,
  utterance_id          TEXT NOT NULL REFERENCES l0_utterances(utterance_id) ON DELETE CASCADE,
  track_role            TEXT NOT NULL DEFAULT 'primary' CHECK (track_role IN ('primary', 'secondary', 'media', 'user_commentary', 'probable_echo')),
  effective_speaker_ref TEXT NOT NULL,
  speaker_interpolated  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (scene_id, local_idx),
  UNIQUE (scene_id, utterance_id)
);
CREATE INDEX IF NOT EXISTS idx_scn_utt_uid ON l1_scene_utterances(utterance_id);

-- 7. N合1 场景重定向表（保旧深链与 L3 外键不断裂）
CREATE TABLE IF NOT EXISTS l1_scene_redirects (
  from_scene_id    TEXT PRIMARY KEY,
  to_scene_id      TEXT NOT NULL REFERENCES l1_scenes(scene_id) ON DELETE CASCADE,
  reason           TEXT NOT NULL,          -- 'auto_merge' | 'user_merge'
  created_at_ms    INTEGER NOT NULL
);

-- 8. L2 结构化抽取表（支持模型/提示词多版本并存 A/B 验收 + 按需深抽并存）
CREATE TABLE IF NOT EXISTS l2_extractions (
  scene_id            TEXT NOT NULL REFERENCES l1_scenes(scene_id) ON DELETE CASCADE,
  l2_cache_key        TEXT NOT NULL,
  extraction_mode     TEXT NOT NULL CHECK (extraction_mode IN ('default', 'commentary_only', 'media_notes_on_demand')),
  extraction_status   TEXT NOT NULL CHECK (extraction_status IN ('ok', 'provisional', 'minimal_media', 'skipped_media_noise', 'commentary_only', 'media_notes_on_demand', 'skipped_noise', 'skipped_policy', 'partial', 'failed')),
  is_active           INTEGER NOT NULL DEFAULT 1,
  model_id            TEXT NOT NULL,
  prompt_ver          TEXT NOT NULL,
  policy_ver          TEXT NOT NULL,
  payload_json        TEXT NOT NULL,       -- 完整 SceneExtraction JSON
  l3_exportable       INTEGER NOT NULL DEFAULT 0,
  generated_at_ms     INTEGER NOT NULL,
  PRIMARY KEY (scene_id, l2_cache_key)
);
CREATE INDEX IF NOT EXISTS idx_l2_active ON l2_extractions(scene_id, extraction_mode, is_active);

-- 9. 人工编辑与拆合覆盖层（不可变事件流，重算时确定性回放，永不被模型抹除）
CREATE TABLE IF NOT EXISTS user_overrides (
  override_id      TEXT PRIMARY KEY,       -- ULID，兼作跨端幂等 mutation_id
  target_scene_id  TEXT,                   -- 针对场景（或 split/merge 主场景）
  op_type          TEXT NOT NULL CHECK (op_type IN ('split_scene', 'merge_scenes', 'override_type', 'override_governance', 'review_l2_item', 'revert_override')),
  payload_json     TEXT NOT NULL,
  origin_device    TEXT NOT NULL,          -- 'omarchy' | 'win' | 'mobile'
  created_at_ms    INTEGER NOT NULL,
  applied_at_ms    INTEGER,
  reverted_by      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ovr_scene ON user_overrides(target_scene_id, created_at_ms);

-- 10. WIN 本地异步作业队列（单槽位低优先级串行消费）
CREATE TABLE IF NOT EXISTS job_queue (
  job_id           TEXT PRIMARY KEY,
  job_type         TEXT NOT NULL CHECK (job_type IN ('l1_window', 'l1_stage1b_backfill', 'l2_extract', 'l2_media_notes', 'retention_sweep')),
  target_key       TEXT NOT NULL,          -- date 或 scene_id
  priority         INTEGER NOT NULL DEFAULT 50, -- 越小越优先：10=用户按需 30=新封口 70=历史回填
  status           TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed', 'deferred')),
  attempts         INTEGER NOT NULL DEFAULT 0,
  not_before_ms    INTEGER NOT NULL DEFAULT 0,
  last_error       TEXT,
  created_at_ms    INTEGER NOT NULL,
  updated_at_ms    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_poll ON job_queue(status, priority, not_before_ms);

-- 11. 删除与清理墓碑表（驱动 Omarchy 本地缓存级联清理）
CREATE TABLE IF NOT EXISTS tombstones (
  entity_type      TEXT NOT NULL CHECK (entity_type IN ('scene', 'utterance', 'day_audio')),
  entity_id        TEXT NOT NULL,
  primary_date     TEXT NOT NULL,
  reason           TEXT NOT NULL,          -- 'retention_expired' | 'consent_declined' | 'merged_away'
  purged_at_ms     INTEGER NOT NULL,
  PRIMARY KEY (entity_type, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_tomb_date ON tombstones(primary_date, purged_at_ms);
```

---

## 3. WIN 本地算力让路与故障熔断护栏

`[已确认]` 仓库历史修复 `10b8dc6` 暴露了 WIN 上 ffmpeg/转写争抢或阻塞会导致录音中断的现实风险。因此 WIN 语义 worker 恪守**“实时录音永远第一优先级，语义计算永远让路”**的铁律：

1. **单槽位低优先级执行**：
   - 本地 LLM（`8080` `inkling-2-mini`）作业槽位硬锁定 **`concurrency = 1`**（Stage 1B 与 L2 共用同一把信号量，绝不并发双打显存）；
   - Worker 进程在 Windows 上以 `BELOW_NORMAL_PRIORITY_CLASS` 运行。
2. **Screenpipe 忙碌探测与自动退避（Backoff）**：
   - 每次从 `job_queue` 取下需调用 LLM 的任务前，执行轻量只读检查（耗时 < 5ms）：
     - 统计 `<Screenpipe 数据目录>\data\pending-transcriptions` 文件数 `pending_cnt`；
     - 若 `pending_cnt >= 4`（说明 SenseVoice 正在积压追赶）→ 本次作业标记 `deferred`，按指数退避延后 `30s → 60s → 120s`，把 CPU/GPU 完全让给实时转写；
     - 同时若检测到最新落盘音频距今超过 15 分钟且录音活跃标志异常，不抢占 I/O，写诊断状态。
3. **优先级调度与按需插队**：
   - `priority = 10`：用户在回听 UI 主动点击「提取要点」或「立即重抽」；
   - `priority = 30`：刚由 `cooling → sealed` 封口的新场景；
   - `priority = 70`：历史回填或 `l1_degraded_no_llm` 降级补跑（默认仅在夜间或空闲窗口限量跑）。
4. **故障熔断**：`8080` 连续 3 次失败/超时自动熔断 5 分钟，L1 退回纯 Stage 1A 规则模式，L2 作业延后重试；任何时候都不抛出未捕获异常拖垮主进程。

---

## 4. 人工编辑与拆合覆盖层（`user_overrides`）事件回放协议

### 4.1 五类原子操作 + 撤销

所有用户主动整理动作均写为不可变事件（`user_overrides`），绝不直接原地魔改可重算列导致下次模型升级丢失编辑：

```json
{
  "override_id": "ovr_01JC9W100000000000000001",
  "target_scene_id": "scn_01JC9M200DINGTALKMTG00002",
  "op_type": "split_scene",
  "origin_device": "omarchy",
  "created_at_ms": 1795883100000,
  "payload": {
    "split_before_utterance_id": "utt_demo_103510_mic",
    "reason": "user_manual_split"
  }
}
```

| `op_type` | `payload` 核心字段 | 确定性回放时机 |
|---|---|---|
| `split_scene` | `{ split_before_utterance_id }` | **Stage 1A 最先加载**，注入为最高优先级硬切锚点 |
| `merge_scenes` | `{ scene_ids: [id_a, id_b], keep_scene_id }` | **Stage 1A 最先加载**，标记区间为硬保护（豁免自动静默/窗口切分） |
| `override_type` | `{ scene_type, media_subtype? }` | **Stage 1D 末段回放**，锁定最终类型并触发对应 L2 重路由（如把误判媒体改为会议） |
| `override_governance` | `{ notice_status?, local_private_lock?, legal_hold? }` | **Stage 1D 末段回放**，立即更新 `governance_json` 与 `l3_exportable` |
| `review_l2_item` | `{ target_kind, item_id, review_state, status?, edited_fields? }` | **读取视图层叠加**（在 L2 JSON 输出后按 `item_id` 叠加确认态/完成态/改过的截止日） |
| `revert_override` | `{ revert_override_id }` | 将目标记录置 `reverted_by`，触发单场景轻量重放恢复自动判定 |

### 4.2 重算冲突处理
- 当底层 L0 转写发生变化（如补齐延迟转写）触发已 `edited` 场景重算时：
  - 若 `split_before_utterance_id` 仍存在 → 人工切点 100% 生效；若旧句 ID 因 L0 重分句消失 → 退回用原句 `start_ms` ±3s 匹配最近句首保持切点；
  - 已确认的 `review_l2_item` 原样保留，仅当该条目的原证据句内容哈希改变时附加弱提示 `stale_after_transcript_update = true` 提醒用户复核。

---

## 5. WIN ↔ Omarchy 桥接同步协议（读写分离与离线容错）

### 5.1 读写物理分离（延续现有零常驻监听端口安全模型）
- `[已确认]` 现状 `bin/recall_win.js` 经 `ssh ... node -` 只读执行，不监听网络端口，令牌不出 WIN。
- **读通道扩展（只读）**：
  - `recall_win.js` 新增只读命令 `op: "day_semantic"`（或由 `op: "day"` 携带可选参数 `includeSemantic: true` 合并在**同一次 SSH 往返**中，省去额外 0.3–1s 建连开销 `[已确认]`），只读打开 `<数据目录>\recall.db`（`immutable` / read-only WAL 视图），一次性返回：
    - 当日相交的全部 `scenes[]`（已叠加 `user_overrides` 与最新 `speaker_directory` 显示名）；
    - 每个场景当前 `is_active = 1` 的 L2 精简投影（若既有 `commentary_only` 又有 `media_notes_on_demand` 则合并返回）；
    - 自上次同步点以来的 `tombstones[]` 与 `redirects[]`。
  - Omarchy `recall_bridge.py` 将结果原子落盘至 `~/.cache/<插件 ID>/semantic/YYYY-MM-DD.json`（目录 `0700`、文件 `0600`），并立即按 `tombstones[]` 同步清理本地过期/已删缓存。
- **写通道物理隔离（白名单最小权限）**：
  - 独立极简脚本 `bin/recall_win_mutate.js`（不复用音频读取代码、不接触 Screenpipe 目录）：只接收白名单 `user_overrides` 与 `speaker_registry` 变更批次，校验字段白名单后以事务写入 `<数据目录>\recall.db`，按 `override_id` 做 `INSERT OR IGNORE` 天然幂等，必要时向 `job_queue` 插入高优先（`priority = 10`）单场景重算任务。
  - **Omarchy 离线写暂存**：WIN 离线时，用户的待办勾选、场景改类型、说话人改名先立即生效于本地视图并追加至 `~/.cache/<插件 ID>/pending_mutations.jsonl`（`0600`）；下次与 WIN 连通时按序幂等回放并清理已确认行。

### 5.2 `RECALL_REDACT=1` 截图脱敏字段最终总表
`recall_bridge.py` 现有 `REDACT_KEYS = ('t', 'title', 'sp')` `[已确认]`，引入 L1/L2 后统一扩展为：
- 原有：`t`, `title`, `sp`
- 说话人与窗口：`display_name`, `role_hint`, `window_title`, `meeting_titles`, `source_label`
- L2 结构化正文：`text`（bullets/takeaways/commentary_notes）, `statement`, `rationale`, `what`, `question`, `canonical_name`, `surface_forms`, `suspected_asr_variants`, `quote_exact`, `media_context_summary`, `term`, `brief`, `label`

---

## 6. 多端统一时间线接入与跨设备重叠归并（⑦，P2 架构与 P1 预留钩子）

总方向明确「移动端（笔记本 / 手机 / 录音笔 / 钉钉导入）边缘录制经 Tailscale 回传至 WIN 统一时间线，绝不写回 Screenpipe DB」`[已确认]`。P1 在第 2 节 DDL 中已全部预留字段，P2 接入时零迁库：

### 6.1 统一入湖清单（`IngestManifest` JSON 示例）

```json
{
  "schema_version": "ingest.v1",
  "batch_id": "bat_01JC9Z100MOBILE00000001",
  "source_adapter": "mobile_edge",
  "device_id": "phone-android-01",
  "device_clock_utc_ms": 1795889100000,
  "capture_mode": "file_recording",
  "audio_files": [
    {
      "rel_path": "2026-11-28/130500_meeting.m4a",
      "start_ms": 1795889100000,
      "duration_ms": 780000,
      "channel": "mic",
      "sha256": "8f2a901bc4e1..."
    }
  ],
  "optional_hints": {
    "user_tag": "线下评审",
    "capture_context": "work_internal",
    "consent_notice_status": "disclosed_verbal"
  }
}
```

### 6.2 时钟漂移校准与跨设备重叠去重（防同一场会抽双倍待办）
典型场景：用户在办公室同时开着 WIN Screenpipe 和手机录音（或笔记本边缘录制），两者录到了同一场会议，且两台设备系统时钟可能偏差 2–25 秒。

1. **重叠候选检测**：新入湖批次写入 `l0_utterances` 后，查询 `[batch.start_ms - 60s, batch.end_ms + 60s]` 内是否存在**其他 `device_id`** 的有效句流。
2. **滑动文本互相关估测 `clock_offset_ms`**：
   - 在 `[-30s, +30s]` 内以 1 秒步长滑动搜索，计算跨设备句对的去标点字符 bigram 相似度之和；
   - 若峰值重合度 `>= 0.65` 且至少匹配 4 句以上 → 判定为**同一物理事件的多端重叠录音**，记录校准偏移 `clock_offset_ms` 并存入 `ingest_batches`。
3. **主辅轨选举与归并**：
   - 同一 Scene 的多设备轨道按**信噪比与通道完整度固定优先级**选举 `primary` 主轨：
     $$\text{WIN 双路 (mic+sys)} > \text{笔记本双路} > \text{WIN 单路} > \text{专用录音笔} > \text{手机单路}$$
   - 主轨句标 `track_role = "primary"`，辅轨句标 `track_role = "secondary"` 仍关联到同一 `scene_id`（可供用户回听时切换更清晰音轨），但 **L2 仅消费 `primary` 轨句流**，彻底杜绝同一场会产出两份重复待办与承诺！

### 6.3 迟到数据（Late-Arriving Audio）局部并入机制
例如手机白天离线录了 2 小时客户沟通，晚上 21:00 回到内网经 Tailscale 回传至 WIN：
1. `recall-ingest` 完成本地 SenseVoice L0 转写并落入 `l0_utterances`；
2. 调度器计算受影响局部区间 `[late_start_ms - 10min, late_end_ms + 10min]`，仅取出与该区间相交的旧场景（若无重叠则直接切出全新场景，**绝不触碰当天其他无关的已封口场景**）；
3. 若与旧场景重叠 → 先跑 6.2 节主辅轨去重；如新端成为更清晰主轨或补齐了原缺失段，走 Stage 1D 继承旧 `scene_id` 并回放 `user_overrides`，最后入 `job_queue` 更新单场景 L2。

---

## 7. 运行时系统级验收指标

| 验收维度 | 目标门槛 | 检验方式 |
|---|---|---|
| **SQLite DDL 完整性与并发安全** | 全部 12 张表与索引可在 SQLite3 零错误建表，WAL 模式下读桥接与写 worker 并发无 `SQLITE_BUSY` 失败 | 内存建表校验 + 双进程读写并发压测 |
| **Screenpipe 录音零干扰** | 模拟 `pending-transcriptions = 6` 积压时，worker 100% 自动退避，不抢占本地 GPU/CPU，录音 `stalledMin` 不触发 | WIN 隔离压测 + 队列日志审计 |
| **人工覆盖不可抹除** | 用户执行 `split`/`merge`/`override_type`/`review_l2_item` 后，强行升级 `l1_rule_ver` 触发全天重算，人工裁决留存率 **= 100%** | 自动化重算回放测试 |
| **离线写幂等同步** | Omarchy 离线写入 5 条 `pending_mutations`，恢复连接重复提交同一批次两次，WIN 端结果完全幂等无重复记录 | Mock SSH 断线重连回归 |
| **跨设备重叠防双倍待办** | 构造时钟偏移 12 秒的 WIN + 手机同场会议双份语料，归并为 **1** 个 `Scene`，L2 待办/承诺零重复 | 多端合成夹具单元测试 |
| **迟到数据局部隔离** | 晚间补入上午 10:00–10:30 迟到音频，下午 14:00–17:00 已 `sealed` 场景的 `updated_at_ms` 与 L2 缓存保持 **0 变动** | 时间窗隔离回归测试 |
