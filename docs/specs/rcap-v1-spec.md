# `.rcap` v1 便携会话包协议规格（SSOT）

- **协议标识**：`schema_version = "reeng.scout.v1"` / `spec_version = "1.0"`
- **状态**：已冻结（Frozen v1.0 · Single Source of Truth）
- **日期**：2026-12-09
- **所属主仓**：本仓库 `reeng`（权威定义方）
- **消费端**：本仓库 `reeng`（`adapters/scout_import/`）
- **生产端**：`reeng-scout`（轻量独立 Rust 便携探针）
- **核心原则**：**适配中国企业内部基建**（100% 零外网流量、单文件离线交付、高召回无遗漏截图、隐私纵深防御）

---

## 1. 版本与兼容性约定

1. **语义化版本**：
   - `schema_version` 固定为 `"reeng.scout.v1"`，表示主协议族（消费端同时向后兼容历史更名前产出的 `"recall.scout.v1"` 归档）。
   - `spec_version` 采用 `MAJOR.MINOR`（当前 `"1.0"`）：
     - `1.x`（次版本递增）：只允许向后兼容的**新增可选字段**或**新增可选文件前缀**；旧消费端必须忽略未知 JSON 字段。
     - `2.0`（主版本递增）：破坏性变更，需升级 `schema_version` 为 `"reeng.scout.v2"`。
2. **双仓松耦合铁律**：
   - `reeng`（本仓库） 与 `reeng-scout` **禁止使用 `git submodule`**，仅通过本协议文档与黄金样本测试包（Golden Fixture）保持契约同步。
   - 任何协议字段修改必须先更新本文档与 `adapters/scout_import/test_scout_import.py`，再同步生产端。

---

## 2. 容器格式与路径安全红线

### 2.1 ZIP 归档结构

`.rcap` 文件本质为标准 UTF-8 **ZIP** 归档（`DEFLATE` 或 `STORED`；已压缩的 `.webp` / `.ogg` / `.gz` 建议用 `STORED` 避免二次压缩耗时）。

```text
20261209_财务对账_张三_发给吴工.rcap (ZIP)
├── manifest.json             # [必需] 会话总清单、元数据与全文件 SHA-256 校验表
├── events.jsonl              # [必需] 严格按 (utc_ms, seq) 升序的交互与帧事件流
├── a11y_trees.jsonl.gz       # [可选] 按 tree_id 引用的精简 UIA/AX 控件树快照
├── audio/                    # [可选] 音频轨道目录（支持单轨或双轨）
│   ├── mic.ogg               #   本地麦克风（推荐 Opus 24kbps mono；兼容 .wav/.m4a/.mp3）
│   └── sys.ogg               #   系统回环音（线上钉钉/腾讯会议远端声音；推荐 Opus）
└── frames/                   # [可选] 高召回关键帧目录（1:1 原始分辨率，推荐 WebP q=85）
    ├── f_000001.webp
    ├── f_000002.webp
    └── ...
```

### 2.2 强安全红线（导入端 Fail-Closed 硬校验）

导入端在解压或落盘任何字节前，**必须**执行以下硬校验，任一失败立即拒绝整个 `.rcap` 包：

1. **路径白名单与防穿越（Zip-Slip）**：
   - 仅允许相对路径且分隔符必须为 `/`；
   - 禁止绝对路径（`/`、`\`、`C:`）、禁止 `..` 路径段、禁止空路径或以 `/` 结尾的伪文件；
   - 禁止 ZIP 符号链接（Unix `S_IFLNK` external_attr）；
   - 仅允许以下顶层成员与目录前缀：
     - `manifest.json`
     - `events.jsonl`
     - `a11y_trees.jsonl.gz`
     - `audio/<basename>.(ogg|opus|wav|m4a|mp3|flac|aac)`
     - `frames/<basename>.(webp|png|jpg|jpeg)`
2. **防 Zip-Bomb 配额护栏**：
   - 默认单包最大文件数 `<= 20,000`；
   - 默认解压后总字节数 `<= 2 GiB`（`2,147,483,648` bytes）；
   - 单张关键帧 `<= 25 MiB`；`manifest.json` `<= 16 MiB`。
3. **完整性双向闭合校验（SHA-256）**：
   - 归档中**每一个非 `manifest.json` 文件**都必须登记在 `manifest.json` 的 `files[]` 列表中（禁止夹带未声明的“幽灵文件”）；
   - `manifest.json` 的 `files[]` 中每一项都必须在归档中存在，且流式读取计算的实际 `bytes` 与小写 64 位 `sha256` 必须与声明值逐字节一致。

---

## 3. `manifest.json` 规范

UTF-8 JSON 对象：

```json
{
  "schema_version": "reeng.scout.v1",
  "spec_version": "1.0",
  "session_id": "20261209T101500_a1b2c3d4",
  "device_id_hint": "scout_a1b2c3d4",
  "title": "月度财务对账流程调研",
  "project": "财务自动化一期",
  "stakeholder_name": "张三(财务主管)",
  "recipient_name": "吴工",
  "privacy_scope": "internal_discovery",
  "started_utc_ms": 1796811300000,
  "ended_utc_ms": 1796814000000,
  "duration_ms": 2700000,
  "tz_offset_min": 480,
  "clock": {
    "method": "local_rtc",
    "offset_ms": 0,
    "uncertainty_ms": 5000
  },
  "host": {
    "os": "windows",
    "os_version": "10.0.22631",
    "arch": "x86_64",
    "dpi_aware": "per_monitor_v2",
    "scout_version": "0.1.0",
    "capture_backend": "wgc"
  },
  "monitors": [
    {
      "monitor_id": "m0",
      "name": "\\\\.\\DISPLAY1",
      "primary": true,
      "x": 0,
      "y": 0,
      "width": 1920,
      "height": 1080,
      "scale_factor": 1.25
    }
  ],
  "audio_tracks": [
    {
      "channel": "mic",
      "rel_path": "audio/mic.ogg",
      "codec": "opus",
      "sample_rate": 24000,
      "channels": 1,
      "start_utc_ms": 1796811300000,
      "duration_ms": 2700000,
      "device_name": "麦克风阵列 (Realtek)"
    },
    {
      "channel": "sys",
      "rel_path": "audio/sys.ogg",
      "codec": "opus",
      "sample_rate": 24000,
      "channels": 1,
      "start_utc_ms": 1796811300000,
      "duration_ms": 2700000,
      "device_name": "扬声器 (Realtek)"
    }
  ],
  "redaction_policy": {
    "zero_network": true,
    "keystrokes_disabled": true,
    "password_fields_blocked": true,
    "private_windows_blocked": true,
    "allow_im_work_demo": false,
    "excluded_apps": ["WeChat.exe"]
  },
  "stats": {
    "frames_count": 412,
    "events_count": 785,
    "bookmarks_count": 6,
    "redacted_count": 3
  },
  "files": [
    {
      "rel_path": "events.jsonl",
      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "bytes": 182400
    }
  ]
}
```

### 字段约束表

| 字段 | 必需 | 约束与语义 |
|---|---|---|
| `schema_version` | 是 | 必须严格等于 `"reeng.scout.v1"` |
| `spec_version` | 是 | 字符串，如 `"1.0"`，主版本必须为 `1` |
| `session_id` | 是 | 全局唯一会话 ID，正则 `^[A-Za-z0-9_-]{8,64}$` |
| `device_id_hint` | 否 | 必须符合 ReEng `devices.device_id` 约束 `^[a-z0-9_-]{1,32}$`；缺失或不合规时由导入端确定性派生 `scout_<sha256(session_id)[:12]>` |
| `title` | 否 | 人类可读会话标题，缺省取 `session_id` |
| `project` / `stakeholder_name` / `recipient_name` | 否 | 业务项目名、业务方信息、钉钉对接负责人 |
| `privacy_scope` | 否 | 默认 `"internal_discovery"`，导入 ReEng 后绑定至批次与表元数据，隔离公网云端 MCP |
| `started_utc_ms` / `ended_utc_ms` | 是 | 整数 UTC 毫秒时间戳，满足 `started_utc_ms > 0` 且 `ended_utc_ms >= started_utc_ms` |
| `tz_offset_min` | 否 | 采集端本地时区偏移分钟数（默认 `480` 北京时间） |
| `clock` | 否 | 离线采集默认 `method = "local_rtc"`；如 ReEng WIN 主机同时录音，导入后通过声学互相关（`media_overlaps`）自动精校时钟 |
| `audio_tracks` | 否 | `channel` 仅允许 `"mic"` \| `"sys"` \| `"mixed"`；`rel_path` 必须存在于 `files[]` |
| `redaction_policy` | 否 | 记录采集端声明的脱敏策略与会后用户勾选剔除的 `excluded_apps`（导入端仍会执行纵深二次脱敏） |
| `files` | 是 | 非空数组，覆盖归档中全部非 `manifest.json` 文件 |

---

## 4. `events.jsonl` 规范

每行为一个独立 UTF-8 JSON 对象，**禁止包含原始键盘明文输入（Keystroke Text）与剪贴板明文内容**。

### 4.1 公共信封字段

```json
{
  "event_id": "ev_000042",
  "seq": 42,
  "utc_ms": 1796811552310,
  "rel_ms": 252310,
  "event_type": "click",
  "app_name": "chrome.exe",
  "window_title": "未核销订单列表 - 某ERP云版",
  "browser_url": "https://erp.corp.local/orders/pending?token=redacted",
  "monitor_id": "m0",
  "redacted": false,
  "data": {},
  "element": {},
  "frame": {}
}
```

### 4.2 `event_type` 枚举与专属 `data` 负载

| `event_type` | 触发来源 | `data` 典型字段 |
|---|---|---|
| `click` | Raw Input 鼠标按下（`button`: `0=left,1=right,2=middle`） | `{"button": 0, "click_count": 1, "modifiers": 0, "x": 1420, "y": 218, "norm_x": 0.7396, "norm_y": 0.2019}` |
| `scroll` | 滚轮事件 / 分段步进采样 | `{"x": 960, "y": 540, "norm_x": 0.5, "norm_y": 0.5, "delta_x": 0, "delta_y": -360, "cumulative_px": 648}` |
| `focus` | `SetWinEventHook(EVENT_SYSTEM_FOREGROUND)` 窗口焦点变化 | `{"pid": 12480, "prev_app": "EXCEL.EXE"}` |
| `app_switch` | 跨进程切换 | `{"pid": 12480, "prev_app": "EXCEL.EXE"}` |
| `popup` | `EVENT_SYSTEM_MENUPOPUPSTART` / `EVENT_SYSTEM_DIALOGSTART` | `{"popup_kind": "menu" \| "dialog" \| "tooltip" \| "toast"}` |
| `clipboard_meta` | `AddClipboardFormatListener`（**仅元数据，零明文！**） | `{"op": "copy" \| "cut" \| "paste", "format": "text" \| "html" \| "tsv" \| "image" \| "files", "byte_len": 128, "char_len": 48, "line_count": 3}` |
| `bookmark` | 用户点击悬浮胶囊 📌 或按 `Ctrl+Shift+M` | `{"note": "月底手工导数最容易出错", "source": "hotkey" \| "button", "priority": "high"}` |
| `frame` | 独立视觉触发（`grid_diff_1hz`、`scroll_stride`、`click_post`、`focus_settle`） | `{"trigger": "grid_diff_1hz", "grid_rows": 6, "grid_cols": 8, "changed_tiles": [2, 3, 10]}` |
| `pause` / `resume` | 用户点击暂停 / 恢复或按 `Ctrl+Shift+P` | `{"reason": "user_toggle"}` |
| `redacted` | 采集端隐私护盾拦截或会后排除应用 | `{"reason": "auth_app" \| "password_field" \| "private_browsing" \| "finance" \| "excluded_app"}` |

### 4.3 `element`（点击/焦点下的 UIA/AX 控件上下文，可选）

```json
{
  "role": "Button",
  "name": "导出Excel",
  "automation_id": "btnExportExcel",
  "class_name": "Chrome_RenderWidgetHostHWND",
  "bounds": {"x": 1380, "y": 200, "w": 88, "h": 32},
  "is_password": false,
  "value_hint": null
}
```
> **安全硬规则**：当 `is_password == true` 时，`value_hint` **必须为 `null`**，且禁止携带该控件截图或所在密码字段文本；ReEng 导入端检测到 `is_password == true` 会强制整条置 `redacted = 1` 并物理丢弃关联截图。

### 4.4 `frame`（关联关键帧描述，可选）

```json
{
  "frame_id": "f_000042",
  "rel_path": "frames/f_000042.webp",
  "trigger": "click_pre",
  "width": 1920,
  "height": 1080,
  "monitor_id": "m0",
  "grid_changed_tiles": [11, 12],
  "a11y_tree_id": "t_000018",
  "a11y_text": "未核销订单列表 供应商编码 含税金额 导出Excel"
}
```
- `trigger` 规范枚举：`click_pre` | `click_post` | `grid_diff_1hz` | `scroll_stride` | `focus_settle` | `popup` | `bookmark` | `manual`。
- `rel_path` 必须存在于 `manifest.files[]` 中。

---

## 5. `a11y_trees.jsonl.gz` 规范（可选）

Gzip 压缩的 UTF-8 JSONL，按 `tree_id` 被 `events.jsonl` 中的 `frame.a11y_tree_id` 引用（同一界面多帧可复用同一 `tree_id` 避免冗余）：

```json
{
  "tree_id": "t_000018",
  "utc_ms": 1796811552310,
  "app_name": "chrome.exe",
  "window_title": "未核销订单列表 - 某ERP云版",
  "browser_url": "https://erp.corp.local/orders/pending",
  "text_flat": "未核销订单列表\n订单号 供应商编码 含税金额 状态\n导出Excel",
  "node_count": 64
}
```

---

## 6. 中国企业钉钉离线交付约定

为了让 `reeng-scout.exe` 在无需重新编译的前提下，对不同业务调研会话自动展示钉钉对接负责人：

1. **配置优先级（高 → 低）**：
   - 同目录可选轻量配置 `scout.json`（UTF-8）：
     ```json
     {
       "recipient": "吴工",
       "project": "财务对账调研",
       "stakeholder": "张三",
       "max_duration_min": 120,
       "allow_im_work_demo": false
     }
     ```
   - 可执行文件名解析：匹配 `发给<姓名>` 或 `_to_<name>`（例如 `调研采集_发给吴工.exe` → `recipient = "吴工"`）；
   - 启动窗手填或默认提示「发送给本次调研对接人」。
2. **输出文件名规范**：
   - `YYYYMMDD_<project>_<stakeholder>_发给<recipient>.rcap`（自动清洗 Windows 非法文件名字符 `\ / : * ? " < > |`）。
3. **钉钉收尾交付规范**：
   - 打包完成自动将 `.rcap` 路径写入 Windows 剪贴板 **`CF_HDROP`** 文件对象；
   - 弹出强引导卡片引导切回钉钉负责人聊天窗按 `Ctrl+V` 发送，提供「切到钉钉」与「打开文件位置（`explorer /select`）」按钮；
   - **必须由用户显式勾选「已在钉钉发送给对方」后**，才允许执行一键删除本机临时目录与 `.rcap` 数据包。

---

## 7. 隐私与纵深防御基线（双端一致）

1. **采集端（Pre-Capture）**：
   - 绝不采集原始键盘输入文本；绝不采集剪贴板明文；
   - 命中密码管理器（`1Password`/`Bitwarden`/`KeePass` 等）、无痕窗口、网银/支付、认证登录页或 UIA `IsPassword == true` 时，自动跳过截帧与文本提取并写 `event_type = "redacted"`；
   - 会后提供按应用分组剔除列表，被剔除应用的截图与事件**在打包前物理删除**（不进入 `.rcap`）。
2. **ReEng 导入端（Defense-in-Depth，永不盲信客户端）**：
   - 对每一条事件、窗口标题、URL、UIA 文本及后续 RapidOCR 识别文本，强制重跑 `reeng_screen.redact_and_classify()`；
   - URL 强制剥离路径与查询参数，仅保留规范化小写主机名 `domain`（敏感认证路径在剥离前先触发脱敏拦截）；
   - 任何在导入端触发 `redacted = 1` 的帧：**禁止将截图文件写入 ReEng 磁盘**，清空文本并不写入 `l0_screen_fts`；
   - 若后续 RapidOCR 在画面中识别出敏感金融/认证内容，同步触发撤回脱敏并物理删除已落盘截图。

---

## 8. 黄金测试样本（Golden Fixture）契约

`reeng`（本仓库） 的 `adapters/scout_import/scout_import.py` 提供参考构造器 `build_rcap_bundle()`；`reeng-scout` 需在 `tests/` 维护一份最小合法样本生成测试（覆盖 `click` + `frame` + `scroll` + `clipboard_meta` + `bookmark` + `redacted` + `mic`/`sys` 音轨 + `a11y_trees.jsonl.gz`），两仓均以本文档为验收准绳。
