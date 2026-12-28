# ReEng Scout：面向首次需求调研的中国企业轻量便携采集器设计

- **文档状态**：已确认落地蓝图（Phase 1 契约与后端导入已启动）
- **日期**：2026-12-09
- **阶段北极星与核心原则**：**适配中国企业的内部基建**
- **协议唯一事实源（SSOT）**：[rcap-v1-spec.md](../specs/rcap-v1-spec.md)
- **关联主架构文档**：[架构 C 北极星设计](architecture-c-northstar-roadmap.md)

---

## 1. 场景定位与设计出发点

### 1.1 典型业务场景
工程师或产品经理与企业业务人员（财务、供应链、运营、客服、仓库等）开展**首次开发需求调研 / 业务跟岗（Discovery Session）**（30–120 分钟，线下工位或线上钉钉/腾讯会议）：
- 业务人员在自己的 Windows 办公电脑上打开日常使用的十余个工具（国产或自研 ERP、OA、Excel/WPS、浏览器、微信/钉钉工作群、远程桌面等）；
- 边口头讲解日常业务规则和痛点，边用鼠标点击、翻表、复制粘贴演示具体操作；
- 工程师/PM 提问澄清，会后需要把**「业务说的话 + 当时看到/点到的画面与控件 + 跨系统手工搬砖路径」**完整沉淀，直接转化为 PRD、流程图与研发输入。

### 1.2 为什么不是“裁剪版 Screenpipe”，而是独立轻量便携探针？
1. **生命周期不同**：Screenpipe 是 24/7 常驻数据库守护进程；需求调研是**单次有界会话（用完即删）**。
2. **核心信息形态不同**：需求调研的最大难点是**指代消解（Deixis）**——业务人员说“点**这里**导出、把**这一列**粘到**那边**、如果**这里**报错就去群里问”。必须将**语音 × 点击坐标/UIA 控件 × 点击前后关键帧**毫秒级绑定。
3. **中国企业环境硬约束不同**：
   - 无管理员权限、缺 VC++ 运行库、内网隔离/严格管控 DLP 出网；
   - 360/火绒/企业 EDR 对全局键盘 Hook（`WH_KEYBOARD_LL`）极度敏感；
   - 业务人员对安装监控软件有极强心理防线；
   - 钉钉是事实上的企业文件与沟通中枢；
   - 大量国产/老旧软件（Qt 自绘、老 Win32、远程桌面、Excel 单元格、AntD 2 秒消失报错）UIA 极弱，**截图是唯一信息真源，绝不能漏帧或糊字**。
4. **算力归属不同**：ReEng WIN 主机（24 核 CPU + RTX 5080 + SenseVoice + RapidOCR PP-OCRv5 + CAM++）已完备，**采集端零 AI 模型、零 FFmpeg、零数据库、零网络请求**，把体积与开销压缩到极致。

---

## 2. 产品体验全闭环（Windows 10/11 单文件 `reeng-scout.exe`）

### 2.1 会前（30 秒零门槛 + 白纸黑字信任）
- **单文件便携绿色版**：目标体积 **6–10 MB**（Rust 静态 CRT `+crt-static`），不写注册表、不开机自启、零出网流量（IT 抓包 0 字节）。
- **负责人零编译注入**：支持文件名约定（如 `调研采集_发给吴工.exe`）或旁放 100 字节 `scout.json`。
- **原生轻窗知情同意页**（无黑框终端）：
  - 明确列出「录什么（选定屏幕、点击位置与控件、麦/会议音）」与「绝不录什么（**不录键盘明文、不录密码框、不联网、最长 2 小时自动停**）」；
  - 选择录制显示器（避开副屏私聊）+ 麦/系统音实时电平条自检 + 可选勾选「允许包含微信/钉钉工作演示窗口」。

### 2.2 会中（永不隐身悬浮胶囊 + 两个高价值交互）
复刻 `screenpipe-overlay-win` 原生 Direct2D 悬浮胶囊（零 WebView/Tauri），调用 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 使胶囊**不遮挡也不出现在截屏中**：
```text
┌───────────────────────────────────────────────────────────┐
│  ● 00:24:18   │  ⏸ 暂停   │  📌 标重点 (7)  │  ⏹ 结束    │
└───────────────────────────────────────────────────────────┘
```
- **一键暂停 / 恢复（`Ctrl+Shift+P`）**：临时切回私人消息或输密码时一键停采。
- **一键「📌 标重点 / 痛点」（`Ctrl+Shift+M`）**：立刻强抓高清关键帧 + 完整 UIA 树并打高权重标记，回 ReEng 后直出核心痛点锚点。
- **自动隐私护盾**：命中密码管理器、网银、无痕窗、登录页或 `IsPassword == true` 控件时自动跳过截帧并提示「隐私保护中」。

### 2.3 会后（10 秒审查 → 钉钉 2 秒直发 → 二次确认阅后即焚）
1. **按应用分组 10 秒审查**：展示各 App 截图数与时长，取消勾选误切入的私人应用（如私人微信）即可在打包前物理剔除。
2. **纯离线生成 `.rcap` + 钉钉最后一公里交付**：
   - 自动将 `.rcap` 文件路径以 Windows **`CF_HDROP` 文件对象格式写入系统剪贴板**；
   - 弹出强提示卡片：「调研包已自动复制！切到钉钉 → 打开【吴工】聊天窗 → 按 `Ctrl+V` 直接发送」，提供 **`🚀 切到钉钉`** 与 **`📂 打开文件位置（explorer /select）`** 按钮。
3. **两步防误删清痕**：勾选「我已在钉钉发送给对方」后，才解锁「彻底清除本机缓存与数据包并退出」。

---

## 3. 中国业态「高召回无遗漏视觉引擎」（零 FFmpeg · 零键盘 Hook）

针对中国业态弱 UIA、高频键盘翻表、2 秒报错 Toast、快速滚屏等特点，摒弃低频全屏心跳，采用 5 层触发引擎：

1. **1Hz 8×6 分块网格差分雷达**：每秒通过 Direct WGC 抓帧并做 48 块网格局部比对（~5ms，CPU < 0.5%）。只要**任意 1–2 个局部网格变化超阈值**即落盘——无需任何键盘 Hook 即可 100% 捕获 Excel 方向键切公式、键盘翻页、2 秒消失的 AntD/ElementUI 报错 Toast 与新聊天消息；画面完全静止时 0 落盘。
2. **Click 双相位 + WinEvent 弹窗即抓**：Raw Input 鼠标点击触发 `T+0ms`（目标/悬停态）+ `T+300ms`（弹出结果）；监听 Win32 原生 `EVENT_SYSTEM_MENUPOPUPSTART` / `EVENT_SYSTEM_DIALOGSTART` 捕获下拉框、右键菜单与对话框。
3. **滚轮步进分段抓帧（Scroll Stride）**：每累计滚动 ~0.6 屏高度（或满 500ms）强制抓 1 帧，确保业务快速刷过长表格/审批单时中间每一屏不丢失。
4. **1:1 原始分辨率 + WebP q=85**：禁止缩放分辨率，保证 9–12px 中文小字、表头与金额数字在主机端 RapidOCR 下清晰可辨；进程声明 `PerMonitorV2` DPI Awareness，点击同时存物理像素 `(px_x, px_y)` 与归一化坐标 `(norm_x, norm_y)`。
5. **老系统抓屏自动降级**：Direct WGC 优先，若遇老 Win10 LTSC / 企业 VDI / RDP 失败则自动无缝降级 Win32 GDI `BitBlt`。
6. **跨应用复制粘贴指纹**：通过标准 `AddClipboardFormatListener` 仅记录剪贴板元数据（`ERP 复制 → Excel 粘贴`），零明文泄露却精准识别“人工搬砖胶水点”。
7. **崩溃安全追加写（Crash-Safe Spool）**：录制期逐行 flush `events.jsonl`、单帧独立写 `.webp`、Ogg/Opus 流式落盘，异常断电重启可恢复封包。

- **典型体量（1 小时高密度中国业态演示）**：`600–1,000 张` 1080p WebP（`55–95 MB`）+ 双轨 Opus 24kbps（`21 MB`）+ 事件与 UIA 树（`2–4 MB`）≈ **`80–120 MB`**。

---

## 4. Screenpipe 私有分支 精确复用与避坑矩阵

基于对 Screenpipe 私有分支（v0.4.58）各 crate `Cargo.toml` 的实测审计：

| 上游 Crate | 依赖审计结论 | 复用策略 |
|---|---|---|
| `screenpipe-a11y` | 🟢 `db` 已是可选 feature，默认构建不含 `sqlx`/`ort`/`whisper` | 固定 git `rev` 直接复用（`default-features = false`），关闭键盘文本采集，仅用 UIA 控件定位、树遍历、无痕与 URL 过滤 |
| `screenpipe-overlay-win` | 🟢 纯 `windows-rs` + Direct2D/DirectWrite，零 WebView | 直接复刻改造为悬浮胶囊与启动/收尾原生轻窗，补充 `WDA_EXCLUDEFROMCAPTURE` |
| `screenpipe-audio` | 🔴 硬依赖 `whisper-rs`、`ort`、`vad-rs`、`hf-hub`、`sqlx` | **禁止直接引用整个 crate**；只复用其验证过的 `screenpipe/cpal` fork（含 WASAPI AEC/Loopback）与 `eCommunications` 探测，自接轻量静态 Opus 编码 |
| `screenpipe-screen` | 🟡 硬依赖 `screenpipe-db`(`sqlx`)、`rusty-tesseract`、`reqwest` | **禁止直接引用整个 crate**；仅借用其 Direct WGC 单帧抓屏思路与 `image` 帧差管线，补充 GDI `BitBlt` 降级与 8×6 网格差分 |

---

## 5. 四仓轻量协作架构与维护契约

保持 本仓库 `reeng` 主仓（纯 Python 标准库）与 Screenpipe 私有分支（可随时 rebase 的极薄 fork）双纯净，新增轻量独立 Rust 仓 `reeng-scout`：

```mermaid
flowchart LR
    subgraph REPO_SP["Screenpipe 私有分支 (薄 Fork)"]
        SP1["screenpipe-a11y (no-db)"]
        SP2["screenpipe-overlay-win"]
        SP3["screenpipe/cpal fork"]
    end

    subgraph REPO_SCOUT["reeng-scout (独立轻量 Rust 仓)"]
        SC1["reeng-scout.exe (<10MB)\n零网络 · 零安装 · 零键盘Hook\n1Hz 网格差分 + 钉钉 CF_HDROP"]
    end

    subgraph REPO_REENG["reeng (主仓 · 契约与语义大脑)"]
        R0["docs/specs/rcap-v1-spec.md\n(唯一事实源 SSOT)"]
        R1["adapters/scout_import/\nSHA-256校验 + 纵深脱敏 + 入库"]
        R2["reeng_ingest + reeng_ocr\nSenseVoice + CAM++ + CPU PP-OCRv5\n(RTX 5080 增量 0 MB)"]
        DB[("reeng.db\nl0_utterances + l0_screen_spans\nl1_screen_spans + l0_ui_actions")]
        L2["L2 discovery_prd + MCP\n(Milestone 3)"]
    end

    SP1 -. "git rev 锁定" .-> SC1
    SP2 -. "git rev 锁定" .-> SC1
    SP3 -. "git rev 锁定" .-> SC1
    SC1 == "钉钉离线交付 .rcap (rcap-v1)" ==> R1
    R0 -. "协议契约 + Golden Fixture" .- SC1
    R0 -. "协议契约 + Golden Fixture" .- R1
    R1 --> R2 --> DB --> L2
```

### 版本兼容矩阵

| `rcap` 协议版本 | `reeng` 导入端最低版本 | `reeng-scout` 生产端版本 | 兼容性说明 |
|---|---|---|---|
| `reeng.scout.v1` (`1.0`) | `adapters/scout_import` v1.0（本阶段已落地） | `v0.1.x`（Milestone 2） | 冻结基线；后续 `1.x` 仅允许向后兼容新增可选字段 |

---

## 6. 接回 ReEng 主架构（Phase 1 已落盘范围）

### 6.1 统一数据模型扩展（仅新增 1 张轻量表 `l0_ui_actions`）
在不破坏 `reeng.db` 既有 27 张表和 `Sovereign Vault v1` 迁移体系的前提下，仅新增 `l0_ui_actions` 表：
- 记录每次 `click` / `scroll` / `focus` / `app_switch` / `popup` / `clipboard_meta` / `bookmark` / `frame` / `pause` / `resume` / `redacted` 动作；
- 保留 `session_id`、`seq`、`utc_ms`、归一化坐标 `(norm_x, norm_y)`、UIA 控件（`element_role`/`element_name`/`element_id`）、关联 `frame_span_id` 与 `privacy_scope = 'internal_discovery'`；
- 同步纳入 `core/vault/sovereign_vault.py` 的 `VAULT_TABLES` / `L0_CORE_TABLES`，冷恢复 100% 闭环。

### 6.2 现有 ReEng 管线全复用
- **音频轨**：`audio/mic.ogg`（`channel='mic'`）与 `audio/sys.ogg`（`channel='sys'`）直接调用 `reeng_ingest.ingest_file()`（本次向后兼容扩展 `channel` 参数），复用 SenseVoice ASR、CPU CAM++ 声纹与 `media_overlaps` 声学互相关时钟精校。
- **视觉与检索**：非脱敏关键帧写入 `l0_screen_spans` + `l0_screen_fts`（CJK Bigram FTS5），焦点切换压缩写入 `l1_screen_spans`；对 UIA 稀疏画面按需调度 CPU `reeng_ocr.py`（RapidOCR PP-OCRv5 ONNX，**0 MB GPU 显存增量**）。
- **纵深安全**：导入端强制重跑 `reeng_screen.redact_and_classify()`，触发脱敏的帧**绝不落盘截图文件**；若 OCR 后新发现敏感内容，立即擦除文本并物理删除已落盘截图。
- **工作流还原基础**：提供 `query_scout_trace(con, session_id)` 只读视图，自动提取应用停留分布、📌 重点标记列表与跨应用 `copy → paste` 手工搬砖边，直接为后续 Milestone 3 的 L2 `discovery_prd` 模式与 MCP 工具供数。

---

## 7. 三阶段里程碑

- **Milestone 1（当前阶段 · 已完成/执行中）**：冻结 `docs/specs/rcap-v1-spec.md`、落盘本设计文档、实现 `adapters/scout_import/` + `l0_ui_actions` + `reeng_ingest.py scout-import` CLI + Sovereign Vault 联动 + 全量单测。
- **Milestone 2（下一阶段 · `reeng-scout` 独立轻量仓）**：实现 Windows 单文件 `.exe`（Raw Input + `screenpipe-a11y` + WGC/GDI 1Hz 8×6 网格差分 + `cpal` 双轨 Opus + Direct2D 悬浮胶囊 + 会后按 App 剔除 + `CF_HDROP` 钉钉强提示交付）。
- **Milestone 3（需求洞察闭环）**：在 `core/semantic/l2_engine.py` 新增 `discovery_prd` 抽取模式（现状流程图 + 系统字段清单 + 痛点/手工胶水 + 隐性规则 + 点击红圈证据图），并在 `core/gateway/reeng_mcp.py` 暴露研发调研查询工具。
