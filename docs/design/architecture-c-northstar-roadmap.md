# 架构 C（ReEng 北极星方案）：中文办公、多端融合与演进路线图

- **文档状态**：全阶段（Phase 0–4）均已完成并实机验收通过
- **日期**：2026-12-08
- **所属仓库**：本仓库 `reeng`
- **关联设计**：
  - [L1 / L2 总设计](l1-l2-design.md)
  - [L1 运行时存储与多端预留规格](l1-runtime-storage-multidevice-spec.md)
  - [L1 分段引擎规格](l1-segmentation-engine-spec.md)
  - [多端采集第一阶段：常开收件箱与时钟对齐](../mobile-ingest-phase1.md)

---

## 1. 北极星约束与实机算力底牌（2026-12-08 实测确认）

所有工程落点必须锚定当前 WIN 计算中枢与本地仓库的硬现实：

1. **硬件算力与显存铁律**：
   - **CPU / 内存充裕**：`Intel Core Ultra 7 270K Plus`（24 核 24 线程）、`31.4 GB RAM`、`D:` 盘剩余 `310+ GB`。
   - **GPU 显存已近满载**：`NVIDIA GeForce RTX 5080 (16,303 MiB)` 已被 `llama-server`（`Inkling-2-Mini-UD-Q3_K_XL.gguf` + `dspark` 投机解码，`-c 65536 -np 1`）占用 **`15,202 MiB`（仅余 `776 MiB`）**。
   - **架构铁律**：OCR、VAD、声纹、中文分词索引、中文 Embedding、混合检索**全部跑在 24 核 CPU**，绝不向 RTX 5080 塞任何常驻模型；RTX 5080 专职低并发执行 L1 复核、L2 结构化抽取、L3 记忆蒸馏与未来全双工推理。
2. **阻塞项 B2 实测关闭（`Inkling-2-Mini` @ `127.0.0.1:8080`）**：
   - 实测支持 `response_format: {"type": "json_schema", "strict": true}`，生成速率 **`76–80.5 tok/s`**（草稿命中率 ~73%）。
   - **关键参数约束**：`Inkling-2-Mini` 为推理模型，实测 `chat_template_kwargs: {"enable_thinking": false}` 与 `reasoning_budget: 0` 均不会关闭其 `reasoning_content`，若 `max_tokens: 512` 会在推理段提前截断导致 `content` 为空（`json_valid: false`）；短场景设 `4096` 可输出完整 JSON，但多句会议（实测 23 句 `meeting`）在 `4096` 下仍会因推理段超长触发 `finish_reason=length`，因此 L2 默认统一设 **`max_tokens: 8192`** + 精简思考提示（实测 `52.1s` 输出完整合法 JSON、`4,498` completion tokens），且承诺方向字段 `direction` 必须由后端按 `promisor == spk:self` 确定性纠偏。
3. **极其轻薄原则（Zero Bloat）**：
   - **零重型中间件**：不引入 Docker、Neo4j、Milvus、Elasticsearch、Kafka。
   - 全栈收敛为：**1 个主权 SQLite（WAL + FTS5 + 预留 `sqlite-vec`）+ 1 个 Python 异步 Worker + 可插拔采集适配层 + 统一 MCP/Realtime 总线**。
4. **Screenpipe 定位**：永远只作为可替换的底层传感器之一（只读不写），在 `hybrid-parquet-v1` 架构下：
   - 禁止对 `frames` 表直接 `/raw_sql` 读取 `full_text` / `accessibility_text`（会触发 `HTTP 500`），必须走类型化 HTTP API `/search?content_type=ocr`；
   - 读取 `ui_events` 历史文本/窗口标题必须查 `_bulk_logical_ui_events` 视图。

---

## 2. 中国办公室与中文 App 的 6 大卡点及解法

| # | 中国用户 / 办公室真实卡点 | 实测证据 | 架构 C 最优解 |
|---|---|---|---|
| **1** | **中文 App 视觉暴露差异极大**（微信 4.0 Qt 自绘 UIA 几乎无正文；Windows OCR 会把汉字拆成 `调 研 中`） | 实测 Chrome UIA 抓 `1,325` 字是 OCR 的 `5.8` 倍；微信 UIA 最长仅 `10` 字；Windows OCR `100%` 字间插空格 | **分级视觉路由**：① Chrome/Edge/文档优先取 A11y + `browser_url`；② 微信/钉钉群聊/Alma 正文由 CPU 跑 `RapidOCR (PP-OCRv5 ONNX)` 按需精识；③ 入库前执行 CJK 字间异常空格清洗 |
| **2** | **中文全文搜索归零** | 实测 Screenpipe `unicode61` FTS5 搜 `"调研"` 返回 **`0` 命中**；原 `reeng.db` 无 FTS 仅做 `LIKE` 全表扫 | **`reeng.db` 自建中文检索**：Phase 0 零依赖 **CJK Bigram + ASCII FTS5**（秒级命中 2 字及以上中文词 + 1 字 `LIKE` 兜底）；Phase 1/2 叠加 `sqlite-vec`（`Qwen3-Embedding-0.6B` / `BGE-M3` CPU ONNX）与 `RRF` 混合重排 |
| **3** | **线上会议系统音缺失风险** | 实测 `render_console` 与 `render_comm` 均指向 `耳机 (MC001)`，当前因日常音频未走该耳机仅 2 块静默输出；同时通信软件易切独占或触发闪避 | 关闭 Windows 通信闪避与独占模式；必要时接入进程级 WASAPI Loopback（`VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK`）定向抓 `DingTalk/wemeetapp/Weixin`；L1 保留 `single_side_audio` 降级 |
| **4** | **中文短句 53% 无声纹 + 手机录音全员未知** | Screenpipe `<1s` 跳过、`1–2s` 仅匹配，788 声纹仅 3 个命名；手机录音全为 `spk:unknown` | 保留 SenseVoice token 时间戳与 28s 标签；手机录音在 CPU 串接 `FSMN-VAD + CAM++ / 3D-Speaker`；音画交叉辅助一键认领声纹并映射 `speaker_aliases` |
| **5** | **线上线下混杂 + 移动录音 + 媒体干扰** | WIN 与 iPhone 时钟漂移与重叠录音；网课/播客易误抽待办；`*.workers.dev` 国内连通性受限 | `cf_inbox` 绑定自有域名 + Tailscale 内网直传；声学互相关 + L1 文本 bigram 去重与主辅轨选举；媒体硬隔离 + 边看边批注保留 |
| **6** | **办公室隐私与团队协作合规** | 微信私聊、密码窗、网银、内部商业会议敏感性强 | 原声与全文 100% 留 WIN 本地；屏幕入库前自动脱敏密码/无痕/网银窗并剥离 URL 参数；跨端/团队分享仅走白名单脱敏派生物 `L2_shareable_derivative` |

---

## 3. 架构 C 四层总蓝图

```mermaid
flowchart TD
    subgraph L0["Layer 0 · 可插拔采集层 (只读传感器)"]
        A1["WIN Screenpipe (只读)\n音频 + 视觉 frames + ui_events"]
        A2["Win32 轻探针 (可选)\n后台存活会议窗 (钉钉/飞书/腾讯/微信)"]
        A3["移动与边缘端\niPhone 快捷指令 / 录音笔 / 钉钉导入"]
    end

    subgraph L1["Layer 1 · 主权记忆核 (<REENG_DATA>/reeng.db + 单进程 Worker)"]
        B1["L0 统一 UTC 时间线\nl0_utterances + l0_screen_spans\n(CJK 空格清洗 + 隐私脱敏 + 帧聚合并)"]
        B2["中文混合检索引擎 (CPU)\nFTS5 CJK Bigram + 预留 sqlite-vec (RRF)"]
        B3["L1 场景引擎 (纯函数)\n7类场景 + 媒体隔离 + 跨端去重 + ULID 继承"]
        B4["L2 结构化抽取 (RTX 5080 单槽 Inkling-2-Mini)\n决定 / 双向承诺 / 待办 / 实体 + 100% 证据回填"]
        B5["L3 双时态记忆图谱 (SQLite 2表, 零图库)\nmemory_facts (valid_from/to) + memory_edges"]
        B6["不可变事件与迁移包\nuser_overrides + events.jsonl + Parquet"]
    end

    subgraph L2["Layer 2 · 统一能力总线 (ReEng Gateway)"]
        C1["ReEng MCP Server (stdio / HTTP)\n供 Alma / Claude / Cursor 调用"]
        C2["ReEng Realtime API (HTTP / WS)\n250ms 内上下文块注入与事件流"]
    end

    subgraph L3["Layer 3 · 效率交付与未来演进面"]
        D1["今日效率面\n中文三秒全搜 / 承诺雷达 / 日报与脱敏纪要"]
        D2["全双工多模态前端\nLiveKit + Pipecat / Omni + CosyVoice"]
        D3["个人数字分身\n情景 + 语义 + 程序性三层记忆"]
        D4["端到端主权迁移\nReEng Sovereign Vault v1 一键跨机重建"]
    end

    A1 --> B1
    A2 --> B1
    A3 --> B1
    B1 --> B2
    B1 --> B3
    B3 --> B4
    B4 --> B5
    B4 -.-> B2
    B5 -.-> B2
    B6 -.-> B3
    B6 -.-> B4
    B6 -.-> B5
    B2 --> C1
    B4 --> C1
    B5 --> C1
    B2 --> C2
    B5 --> C2
    C1 --> D1
    C2 --> D1
    C2 --> D2
    C1 --> D3
    C2 --> D3
    B6 --> D4
```

### 面向三大未来路线的架构预留

1. **个人数字分身（无需重型图库）**：
   - 在 SQLite 内扩展两张表即可支撑三层记忆：**情景记忆**（`l1_scenes` + `l2_extractions`）、**双时态语义记忆**（`memory_facts` 含 `valid_from_ms / valid_to_ms / superseded_by`，区分“上周结论”与“最新真相”）、**程序性/风格记忆**（从 `user_overrides` 与历史输出提炼个人偏好与审批底线）及轻量关系边 `memory_edges`。
2. **全双工多模态前端（`<250ms` 上下文注入）**：
   - 预留只读接口 `GET /v1/context-block?q=...&active_app=...&budget_tokens=1200`：并行读取当前活跃现场（近 5 分钟 `open` 场景 + 当前屏幕焦点）、中文混合检索召回与未结承诺，在 `250ms` 内返回紧凑上下文块注入 **LiveKit + Pipecat**（或本地 Omni + CosyVoice）全双工推理流，交互结束后异步写回记忆库。
3. **端到端主权迁移（`ReEng Sovereign Vault v1`）**：
   - 统一导出结构 `vault.manifest.json` + `events.jsonl`（不可变人工裁决、声纹绑定、墓碑）+ `parquet/`（`l0_utterances` / `l0_screen_spans` / `l1_scenes` / `l2_extractions` / `memory_facts`）+ 可选加密 `media/`。任意新机或新模型执行 `reeng vault restore` 即可确定性重建 `reeng.db` 与索引，实现零厂商锁死。

---

## 4. 六大高 ROI 中文办公效率闭环

1. **「谁欠我 / 我欠谁」承诺雷达**：会后 30 秒自动抽取双向承诺与截止时间，每条附原声跳播；早 9 点推送当日到期未结事项。
2. **中文三秒全量寻物**：统一检索语音转写、网页正文/URL、微信/钉钉/终端窗口与 OCR，敲两个汉字 100ms 内定位原话与当时画面。
3. **8 秒口述变待办**：通勤 iPhone 备忘录或工位随口一句，自动归并入库并抢救短口述待办。
4. **会前 10 秒人物/项目简报**：切入某同事通话或会议窗前，自动拉出近 30 天历史决定、未结承诺与争议点。
5. **18:30 一键有据日报/周报**：融合屏幕工作轨迹、线上线下会议与手机备忘录，按项目汇总进展与阻塞，条条可点回证据。
6. **团队协作一键脱敏纪要**：勾选即可导出 `Markdown / 钉钉文档` 纪要，自动剥离私聊窗口、个人吐槽与非授权原声。

---

## 5. 五阶段实现路线图与验收门槛

| 阶段 | 时间 | 核心工程交付 | 终端用户直接收益 | 硬性验收门槛 |
|---|---|---|---|---|
| **Phase 0：止血与中文底座** | **第 1 周** | ✅ **已完成并实机验收**（`feat/screenpipe-sync` @ `ea1129d`）：<br>1. 关闭 B2（验证 `Inkling-2-Mini` JSON 抽取）<br>2. 新增 `reeng_fts.py`：CJK 空格清洗 + 零依赖 Bigram FTS5（`l0_utterances_fts`、`l0_screen_fts`）<br>3. 新增 `reeng_screen_sync.py`：同步 Screenpipe `frames`（HTTP API）+ `_bulk_logical_ui_events` 至 `l0_screen_spans`（含预存储脱敏、密钥清洗与聚合并；Chrome 无痕窗口在 Windows 上未必含标题词，需配合 Screenpipe 内置无痕/忽略窗口过滤作为双层防线）<br>4. 升级 `reeng_query.py` / `reeng_ingest.py` / `inbox_pull.py` 支持统一中文搜索与每日屏幕汇总 | • 中文 2+ 字词毫秒级搜遍全部语音 + 网页 + 桌面轨迹<br>• 告别 Windows OCR 字间空格撕裂与 `unicode61` 0 命中<br>• 线上音频采集边界明确化 | 中文查询召回 `>= 95%`；单次检索 `< 100ms`；RTX 5080 显存增量 `0 MB`；全量单元测试 100% 通过 |
| **Phase 1：L1 / L2 核心闭环** | **第 2–3 周** | ✅ **已完成并实机验收**（`feat/phase1-l1-l2-mcp`）：<br>**Phase 1A**（`1cdad0b`、`358c08f`）：<br>1. 落地剩余 L1/L2 DDL 表（含 `vocab_candidates`、`l2_extractions_fts`、`v_l3_eligible_scenes`）<br>2. 实现纯函数 5 阶段 L1 引擎 + 跨端文本去重 + 媒体隔离（`core/semantic/l1_engine.py`）<br>3. WIN 单槽 `BELOW_NORMAL` 异步 Worker + `Inkling-2-Mini` L2 抽取（`core/semantic/worker.py`, `l2_engine.py`, `llm_client.py`，`max_tokens=8192`）<br>4. 暴露 **ReEng MCP Server**（`core/gateway/reeng_mcp.py` stdio JSON-RPC 2.0）<br>**Phase 1B**（WIN CPU 侧车与 L0 信号丰富化）：<br>5. 升级 `adapters/win_asr/server.py` 与 `core/ingest/reeng_ingest.py`：`response_format="verbose_json"` 保留 SenseVoice 28s `lang`/`emotion`/`audio_events` 与 token 级时间戳，100% 兼容 Screenpipe `json` 接口与 `silero_gate`<br>6. 新增 `core/ingest/reeng_ocr.py` 与 `reeng_screen_sync.py` 截图字段联动：针对微信/钉钉/Alma/Grok 等中文应用跑 CPU `RapidOCR (PP-OCRv5 mobile ONNX)`，含预存储脱敏与 FTS5 同步（实测 19+10 帧分别补齐 `9,161→14,481` 与 `+9,159` 字）<br>7. 新增 `core/ingest/reeng_diarize.py`：CPU `CAM++` 为移动端/导入录音执行 `<1s / 1-2s / >=2s` 三档门禁聚类（实测 6 段 / 204.7 min 历史 iPhone 录音 58.5s 完成、`1,731/2,186` 句建库 28 个声纹中心，`0 MB` RTX 5080 显存增量） | • 自动切成会议/通话/口述/网课场景卡<br>• 自动输出「谁欠我/我欠谁」双向待办，点证跳播<br>• 微信/钉钉/Alma 截图正文精准可搜<br>• 手机录音自动分化为 `spk:mobile:*` 并保留 28s 情绪/语种/事件标签<br>• Alma/Claude 直接通过 MCP 调记忆 | `Inkling-2-Mini` JSON 合法率 `>= 98%`；网课误抽待办 `= 0`；人工编辑重算留存 `100%`；RTX 5080 显存增量 `0 MB`；全量 40/40 单元测试通过 |
| **Phase 2：L3 双时态与协作** | **第 4–6 周** | ✅ **已完成并实机验收**（`feat/phase2-l3-collab`）：<br>1. `core/semantic/schema.py` v2 升级与 `core/semantic/l3_engine.py`：落地 `memory_facts`（`valid_from/to`、`superseded_by`）、`memory_edges`、`memory_facts_fts` 与夜间/按需 L3 蒸馏（无逐字原话 `quote_exact=0`）<br>2. `core/semantic/speaker_claim.py`：CPU 4 路音画交叉认领（`self_bootstrap`、1v1 通话窗、IM 文本+L2 共现、自述/点名）+ 冲突保护 + 一键绑定闭环<br>3. `core/semantic/collaboration.py`：`export_team_minutes`（硬拦截私聊/隐私锁/抱怨且全剥离密钥与路径）+ `promote_scene_shareable`（打通 `v_l3_eligible_scenes`）+ 会前 10 秒简报 / 晨报 / 日报与热词反馈闭环（回注 L2 Prompt）<br>4. 升级 `worker.py`、`reeng_mcp.py`（v0.2.0：`12` 只读 + `5` 写入工具）与 `reeng_ingest.py` CLI | • 会前 10 秒人物/项目简报<br>• 早 9 点晨间承诺雷达与 18:30 一键有据日报/周报<br>• 团队脱敏 Markdown / 钉钉文档纪要秒发<br>• 常用专名与同事声纹越用越准 | 双时态演进测试 `10/10` 准确；脱敏导出 `0` 隐私/原话泄露；RTX 5080 显存增量 `0 MB`；全量 `49/49` 单元测试通过（WIN 实机：`memory_facts=6`、`memory_edges=12`、候选声纹 `8` 条、4 张 FTS5 表一致） |
| **Phase 3：全双工与数字分身 v1** | **第 2–3 月** | ✅ **已完成并实机验收**（`feat/phase3-realtime-twin`）：<br>1. `core/semantic/schema.py` v3 与 `core/semantic/digital_twin.py`：落地 `twin_persona_profile`、`twin_action_audit`，三层记忆快照（`?mode=ro`）、确定性风格蒸馏、严格证据引用的代草拟代理，以及 `T0–T3` 分级授权台账（`T3_EXTERNAL_EXEC` 强制 Fail-Closed、`T2_LOCAL_MUTATE` 须人工审批且防重入）<br>2. `core/gateway/context_block.py`：四表 FTS5（`memory_facts_fts` / `l2_extractions_fts` / `l0_utterances_fts` / `l0_screen_fts`）两阶段 RRF 融合与 CJK Token 预算裁剪（`?mode=ro`，`budget_tokens=1200`）<br>3. `core/gateway/duplex_bridge.py` & `core/gateway/realtime_api.py`：纯标准库 `ReEngRealtimeServer`（REST + SSE + RFC 6455 `/v1/ws`）、`DuplexSession` `<5ms` Barge-In 打断、受控记忆异步写回与 LiveKit / Pipecat 声明式桥接配置<br>4. 升级 `reeng_mcp.py`（v0.3.0：`15` 只读 + `7` 写入 = `22` 工具）与 `reeng_ingest.py`（`context-block` / `realtime-serve` / `twin` / `status`） | • 边看屏边实时语音副驾驶与毫秒级上下文注入<br>• 按个人口吻与证据立场代起草回复与问答代理<br>• 外部执行动作硬件级/代码级 Fail-Closed 拦截 | 上下文块实机 P95 `19.25 ms`（`< 250ms`）；WS Barge-In `0.0011 ms`（`< 5ms`）；`T3` 拦截率 `100%`（未授权动作 `0` 执行）；RTX 5080 显存增量 `0 MiB`（`15608/16303 MiB`）；全量 `62/62` 单元测试通过 |
| **Phase 4：端到端主权迁移** | **持续演进** | ✅ **已完成并实机验收**（`feat/phase4-sovereign-vault`）：<br>1. `core/vault/sovereign_vault.py`：`ReEng Sovereign Vault v1`（`vault export / verify / restore`），输出 `vault.manifest.json` + 不可变 `events.jsonl` + 双格式 `parquet/`（`pyarrow` 真 Parquet / 零依赖规范 `jsonl.gz` 自描述兼容）+ 可选认证加密 `media/`（AES-256-GCM 或纯标准库 PBKDF2 + SHA256-CTR + Encrypt-then-MAC），只读导出、原子冷恢复、4 张 FTS5 重建与全链路篡改/路径穿越硬拦截<br>2. `adapters/hyprland_sensor/` & `adapters/edge_sensors/`：Omarchy Hyprland IPC 窗口传感器（三层流式压缩、`<3s` 闪切防抖、`alive_special` 会议/媒体存活轨、入库前隐私脱敏与 `POST /v1/sensors/spans` 推送）；USB 录音笔与手表伴侣包多端导入（文件名时间解析、`sha256` 去重、穿戴上下文 FTS 索引）<br>3. `core/semantic/schema.py` v4（`recompute_runs`）、`core/semantic/llm_client.py`（模型 Profile 工厂）与 `core/semantic/recompute.py`：全模态端到端模型热插拔重算（`recompute plan / run / rollback / status`），100% 保留 `user_overrides`/声纹/墓碑、严格遵守单槽与待转写退避护栏，并支持一键无损回滚旧模型 L2/L3/Twin 状态<br>4. 升级 `reeng_mcp.py`（v0.4.0：`18` 只读 + `9` 写入 = `27` 工具）、`realtime_api.py`（v0.4.0：`POST /v1/sensors/spans`、`GET /v1/vault/parity`、`GET /v1/recompute/runs`）与 `reeng_ingest.py`（`vault` / `sensor-import` / `recompute`） | • 换机、换系统、换模型一条命令完整迁移多年数字分身<br>• Omarchy Linux / 录音笔 / 手表多端上下文与录音统一入主权时间线<br>• 切换新模型零破坏、可预览、可一键无损回滚 | WIN 实机 `164 MB` 真实 `reeng.db`（27 表 / `45,873` 行 / `21,144` 语料 / `22,488` 屏幕帧 / `28` 声纹 / `50` 场景 / `29` L2 / `6` 事实 / `12` 边）：`vault export` `2.39s`（`8.7 MB`）、冷恢复 + 4 张 FTS5 重建 `8.35s`，全 7 域 + 4 张 FTS5 校验一致率 **`= 100.0%`**；Hyprland 脱敏泄露 `= 0`；L3 重算回滚图谱 SHA-256 逐字节一致；RTX 5080 显存增量 **`0 MiB`**（`11624/16303 MiB`）；全量 `69/69` 单元测试通过 |
