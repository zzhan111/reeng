# 以人为中心的多端采集 · 第一阶段：常开收件箱与语音备忘录融合

## 主线

```
采集（跟着人）                    常开收件箱（Cloudflare，总在线）           WIN 计算中枢（开机时）                         使用
iPhone 语音备忘录 ─共享→「存到录音收件箱」─PUT→ reeng-inbox（Worker + R2）←每 5 分钟取→ inbox_pull → reeng_ingest：定时间 → 校时钟 → SenseVoice 转写 → reeng.db 统一时间线 → 回听 / 搜索 / L1-L2
Watch 备忘录 → 同步到 iPhone → 同上           │ 状态页：等待 / 已融合 / ⚠️ 填开始时间
其他电脑 / 平板 → 状态页上传框 ────────────────┘
Screenpipe（WIN）── 只读 ──────────────────────────────────────────────────────────────────────────────┘
（备用：Slack #voice-memos + 有 Slack 连接器的 Claude 会话，见下）
```

## 常开收件箱（主路线，2026-12-05 起）

运行时只依赖 Cloudflare（总在线）和 WIN（开机时才计算），不经过 Linux 工作机、Slack 或浏览器登录态。

- **收件箱**：`https://reeng-inbox.<your-subdomain>.workers.dev`。代码在 `edge/inbox/`（`wrangler deploy`），文件存 R2 桶 `reeng-inbox`。
  - 设备上传：`PUT /up`，用 `UPLOAD_KEY`。
  - 状态页 `/`：设置链接 `/setup?k=…` 打开一次后，浏览器记住一年。
  - WIN 用另一把 `WIN_KEY`。
  - 两把钥匙存在 Linux 工作机的 `~/.config/reeng-inbox/keys.json`（600 权限），已设为 Worker secret。
- **iPhone**：快捷指令「存到录音收件箱」，放在共享菜单里，几秒后通知「已入库」。做法见收件箱的 `/setup` 页。其他电脑、平板用状态页的上传框。
- **WIN**：计划任务 `ReEng Inbox Pull`，登录后每 5 分钟运行一次 `pythonw inbox_pull.py`，不弹窗；配置在 `<REENG_DATA>\inbox.json`（`<REENG_DATA>` 是 WIN 上的数据目录；模板见 `config/inbox.example.json`）。
  - 一轮的流程：取队列 → 下载 → `ingest_file`（来源 `cf_inbox`，引用 `cf:<id>`）→ 回报结果 → 收件箱删掉原件（WIN 的 `media/` 里有）。
  - 状态页上填的开始时间，按 `retime` 改到已融合的录音上。
  - SenseVoice 还没起来就等下一轮；连续失败 3 次标「失败」，状态页可重试。轮次不重叠。
  - 空闲时一轮只是一次 HTTPS 请求。
- **限制**：
  - 单个文件 100 MB（Workers 免费版的请求上限，约 3.5 小时标准音质）。
  - `*.workers.dev` 在中国大陆通常连不上；需要时换成自有域名。
  - Python 默认 User-Agent 会被 Cloudflare 拦（错误 1010），脚本要带自己的 User-Agent。
- 2026-12-05 端到端测试（临时库）：上传 → 排队 → WIN 取走融合 → 状态页显示 → 原件已删 → 状态页填开始时间 → WIN 改时间，全部通过。

- 沿用已定规则：统一时间线在 `<REENG_DATA>\reeng.db`，**不往 Screenpipe 库写任何外来数据**。表名、列名沿用 `docs/design/l1-runtime-storage-multidevice-spec.md`（`ingest_batches`、`l0_utterances`），后续 L1/L2 不用迁库。
- 转写用 WIN 上 Screenpipe 正在用的同一个 SenseVoice（`127.0.0.1:8090`）。Screenpipe 有转写积压（≥4）时自动等待，不抢它的算力。

## 时钟

- **参考时钟：UTC（用户 2026-12-05 选定）**。库里一律存 UTC 毫秒（最佳估计），同时保留设备原始时间；参考时钟只在读取时换算，改选不用重写数据。
- 每台设备一条时差序列 `clock_observations`（设备时钟 − UTC）：
  - WIN：每次运行用 SNTP 测一次。2026-12-05 实测 **快 21.28 s**，Windows Time 服务未运行，会继续漂移。
  - iPhone：默认按 Apple 网络时间（0 ± 2 s）。**只要备忘录和 WIN 麦克风录到同一段声音，就用声音包络互相关直接测出两台设备的时差**，精度在几十毫秒，并作为 iPhone 的新时差记录，后面的备忘录直接用。
- Screenpipe 的历史数据目前一律按最近一次 WIN 实测时差换算（WIN 的历史漂移量无法追溯，属于近似值）。

### 备忘录的开始时间从哪来

**经 iPhone 分享面板发出的备忘录，文件里的时间是分享时刻，不是录音开始时间。** 2026-12-05 第一条真实备忘录：mvhd 创建 11:38:26Z、修改 11:38:31Z，30 分钟的录音 5 秒写完，是导出的副本。程序用 mvhd 的写入时长区分：
- **边录边写**：写入时长约等于录音时长，文件时间就是开始时间。
- **导出**：文件时间只说明录音在它之前结束。

按优先级定开始时间：
1. 人给的时间：分享时写在消息里，或事后在线程里回「开始 12-04 15:30」。
2. 在 WIN 麦克风录音里按声音找到：往前搜 6 小时，±0.2 s。
3. 边录边写文件的开始时间：±1–3 s，并据此测 iPhone 时差。
4. 「分享时间 − 时长」估计：回帖会标 ⚠️，请人补时间。

## 备用路线：Slack（需要开着有 Slack 连接器的 Claude 会话，以及 Linux 工作机）

**不用 Slack token、不用建 Slack app。** Slack 官方 MCP 不支持动态注册（只认预先注册、带 client secret 的 Slack app），所以自建 agent 接不上；改由已登录 claude.ai Slack 连接器的 agent 搬文件：Claude Code 会把 `slack_read_file` 的二进制结果直接存盘（实测 32 KB 测试音频逐字节一致、录音时间标签保留），再由 `memo_push.py` 送到 WIN。

**超过 10 MB 的文件**（连接器的上限，标准音质 64 kbps 约 20 分钟）：`memo_push.py fetch` 让自动化浏览器（ma-browser 的 Chromium，CDP 19825）用它自己的 Slack 登录态下载（`cdp_download.mjs`），大小不限。2026-12-05 用一条 30 分钟、14.7 MB 的备忘录实测：11 秒下完，与手动下载的文件逐字节一致。这台浏览器只要登录 `<your-workspace>.slack.com` 一次。

- agent 步骤：技能 `voice-memo-fuse`（副本 `adapters/slack_fallback/skill-voice-memo-fuse.md`）。
- Linux 工作机：`memo_push.py seen F…` / `memo_push.py push --bin … --file-id … --ts …`（配置在 `~/.config/reeng/slack_fallback.json`，`REENG_DATA_REMOTE=<WIN 上的临时数据目录>` 可对临时库演练）。
- WIN：
```
<REENG_DATA>\.venv\Scripts\python.exe <REENG_DATA>\bin\reeng_ingest.py file <路径>   # 旁边的 <路径>.json 带 Slack 信息
...\reeng_ingest.py seen slack:F… | clock | status
...\reeng_ingest.py timeline 2026-12-05T15:00:00+00:00 2026-12-05T15:10:00+00:00          # 融合视图（UTC）
...\selftest_overlap.py                                                                      # 时钟链路自检（临时库）
```

时钟校准的防误判（12-05 演练中 5 秒纯音曾被误配成 21 s 时差，已修）：语音 ≥ 15 s 才做互相关；峰值 ≥ 0.4 且比次峰高 0.1；换算出的 iPhone 时差必须在 ±10 s 内（同时据此判断文件时间标签是开始还是结束）。

## 验收

**节点 1：一条端到端融合**（在 WIN 旁边录 1–2 分钟备忘录，分享到 #voice-memos）
1. `run` 收进来一次，再跑不重复。
2. 时间取自文件内的录音时间；找到与 WIN 麦克风的重叠，测得「WIN 比 iPhone 快」的量与 SNTP 测得的 WIN 时差相差 ≤ 0.3 s。如果差值接近录音时长，说明文件里的时间是结束时间，按结束时间修正。
3. 用同一个 SenseVoice 转写，按 UTC 存进 `l0_utterances`。
4. `timeline` 里同一段话的 iPhone 句子和 WIN 句子在 UTC 下相距 1–2 s 以内（两边分句位置不同）。
5. Slack 原消息打 ✅，线程里回帖：融合后的时间、句数、时间来源和误差、测得的时差（由 agent 经连接器发出）。

**第一阶段：批量融合**（把存量备忘录一次性发到频道）
- 每条只融合一次；每条都有时间来源和误差；不与 WIN 重叠的按 iPhone 已测时差定位（±1 s）；失败的打 ❌ 并记录原因；输出逐条报告。

自检结果（2026-12-05，用 WIN 12-03 的麦克风音频模拟 iPhone）：
- 分享导出的文件：只靠声音在 6 小时里找到，与真实开始时间差 6 ms。
- 边录边写的文件：测得 iPhone 时差 −80 ms，预期 −86 ms（文件时间只精确到秒），误差 6 ms。转写 18 句，与 Screenpipe 同一段话的句子中位相距 0.9 s。

生产第一条（2026-12-05，`新录音 14.m4a`，30 分钟，14.7 MB）：
- 经浏览器路线验证下载逐字节一致；融合 318 句。
- 时间是估计值：文件只有分享时间。WIN 麦克风当天 10:10Z 起为 −90 dBFS（近乎静音），声音对齐不可能成立，等用户在线程里补开始时间。

## 之后
- 回听界面加 iPhone 轨（现在界面只有麦克风、系统声两轨，约 100 处依赖两轨假设）。
- 定时：在开着的 Claude 会话里 `/loop` 轮询，或交给 Alma 卡片；打开 Windows Time 同步（时差序列会记下这次跳变）。
- 笔记本、平板经 Tailscale 投递 inbox。

## Screenpipe → `l0_utterances` 增量同步（2026-12-06）

`adapters/screenpipe/transcript_sync.py`（屏幕来源设为 `screenpipe` 时生效，见 README「屏幕采集」），命令 `reeng_ingest.py source-sync`；`inbox_pull.py` 每轮（5 分钟）收件箱处理完后顺带跑一轮，Screenpipe 没起来就跳过。Screenpipe 仍只读（经 `/raw_sql`）。

- 每句 Screenpipe 转写对应一行 `l0_utterances`：`utterance_id = sp:<id>`，`source_adapter = screenpipe_win`，`device_id = win`，时间按 WIN 时钟偏差换成 UTC；`audio_ref_json` 留着 WIN 原始块时间、块文件名和所用偏差。
- **新句**：按 Screenpipe id 水位（`settings.sp_sync_max_id`）分页取。Screenpipe 给迟到的补转写分配新 id，所以水位也能接住旧时段的补转写。
- **改删**：每轮把最近 3 天（`--full` 为全部）重新对一遍：Screenpipe 自己的字段（文本、说话人、块时间、块内偏移、时长）变了就更新，Screenpipe 里没了就删（合批、重转写会删旧行）。
  - **不删 Screenpipe 已过保留期的历史**：早于 Screenpipe 现存最早一句（再留 10 分钟余量）的行永远不删，`--full` 也一样；reeng.db 是长期时间线。
  - 只因 WIN 时钟换算变了而挪动的行：挪 ≥ 1 秒记为 `retimed`（算变化），< 1 秒是测量抖动（`retimed_minor`，不写库也不算变化；存的时间不跟着动，所以累计超过 1 秒时会记为 `retimed`）；只有音频块变了只更新 `audio_ref_json`，也不算变化。
- **锁**：先把 Screenpipe 的数据全部取完（每轮只取一次 token），再在一个很短的 `BEGIN IMMEDIATE` 事务里写库；若期间另一轮已提交（水位或上一轮结果变了），本轮放弃，不会用旧数据覆盖。
- 有变化的轮次写一行 `ingest_batches`，`manifest_json` 里有计数和内容变化的 UTC 时间窗，留给 L1 局部重算。
- 查询层：已同步的句子显示为 `screenpipe` 来源；实时查询只取水位以上的新句，并按 `sp:<id>` 去重。顺带修了 `/raw_sql` 的 LIMIT 上限（10000）导致 `days --screenpipe` 报 400 的问题。
- 2026-12-06 在库副本上实测：全量 16,524 句 12 秒；之后一轮增量 0.4 秒（3 天 1,557 句全部对上）；12-05 全天 323 句与原实时查询逐条一致（id、时间、声道、文本）。
