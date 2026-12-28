---
name: voice-memo-fuse
description: 把 Slack #voice-memos（<your-workspace>.slack.com 工作区）里的 iPhone 语音备忘录融合进 WIN 的统一时间线（`<REENG_DATA>/reeng.db`，`<REENG_DATA>` 是 WIN 上的数据目录）：经已登录的 claude.ai Slack 连接器下载（不用 Slack token；超过 10 MB 的经自动化浏览器自己的 Slack 登录态下载），送到 WIN 定时间、校时钟（UTC 参考）、用 WIN 本地的 SenseVoice 服务转写，再在原消息下打 ✅ 并回帖。用户说「融合备忘录」「处理/同步语音备忘录」「voice memos」「把 Slack 里的录音收进来」时使用；批量补存量备忘录也用它。
---

# 语音备忘录融合（iPhone → Slack → WIN）

> **这是备用路线。** 主路线从 2026-12-05 起是常开收件箱：iPhone 共享到「存到录音收件箱」→ Cloudflare `reeng-inbox` → WIN 计划任务每 5 分钟自动取走融合，不需要 Claude 会话。见 `<repo>/docs/mobile-ingest-phase1.md`「常开收件箱」。
> 只有用户还往 Slack #voice-memos 发录音，或明确要求时，才用本技能。

路线：iPhone 语音备忘录 → 分享到 Slack 私有频道 **#voice-memos**（`<SLACK_CHANNEL_ID>`）→ 本 agent 用 Slack 连接器下载（Claude Code 会把二进制结果直接存盘，不进上下文）→ `memo_push.py` 送到 WIN → `reeng_ingest.py` 处理 → agent 回帖。

代码：`<repo>/adapters/slack_fallback/` 与 `<repo>/core/ingest/`（WIN 端部署在 `<REENG_DATA>\bin`，本地配置在 `~/.config/reeng/slack_fallback.json`）。设计和验收见 `<repo>/docs/mobile-ingest-phase1.md`。

## 步骤

1. **列出频道里的音频文件**（按时间从旧到新）：
   `slack_read_channel(channel_id="<SLACK_CHANNEL_ID>", response_format="detailed", limit=100)`，需要时翻页。
   每条带音频的消息记下：文件 ID（`F…`）、消息 `ts`、文件名、标题、大小。
   如果频道读取结果里看不到文件 ID：用 `slack_search_public_and_private(filters="in:<#<SLACK_CHANNEL_ID>>", content_types="files", sort="timestamp", sort_dir="asc")` 取 `File ID`，再用 `slack_read_channel` 对上消息 `ts`。
2. **去掉已融合的**：
   `<repo>/adapters/slack_fallback/memo_push.py seen F… F… …` → 输出 `NEW …`，只处理这些。
3. **逐个融合**（一次一个，旧的先）：
   - 取文件（**不要读这个文件**）：
     - ≤ 10 MB：`slack_read_file(file_id="F…")` → 结果里有 `saved to <路径>`。
     - > 10 MB（约 20 分钟以上；连接器报 `file_too_large`）：`<repo>/adapters/slack_fallback/memo_push.py fetch --file-id F… --name "<文件名>"` → `BIN <路径>`。
       由自动化浏览器（ma-browser 的 Chromium，CDP 19825）用它自己的 Slack 登录态下载，不用 token；14.7 MB 约 11 秒。
       报 `no download started … signed in to Slack?`：这台浏览器的 Slack 登录掉了。停下，告诉用户按 Super+` 打开 Quake 控制台里的 Chromium，登录 `<your-workspace>.slack.com` 一次（`curl -s http://127.0.0.1:19825/json/list` 找到 Slack 标签页 id，`curl -s http://127.0.0.1:19825/json/activate/<id>` 把它放到最前）。
   - `<repo>/adapters/slack_fallback/memo_push.py push --bin <路径> --file-id F… --ts <消息ts> --name "<文件名>" --title "<标题>"`
     消息正文里写了开始时间（如 `12-04 15:30`、`15:30`）就加 `--hint "<正文>"`。
     → 输出 `RESULT {...}`。30 分钟的录音约 10 分钟，超过 Bash 前台上限：用后台运行，等完成通知。
   - `RESULT` 里有 `reply`：
     `slack_add_reaction(channel_id="<SLACK_CHANNEL_ID>", message_ts=<ts>, emoji="white_check_mark")`，
     `slack_send_message(channel_id="<SLACK_CHANNEL_ID>", thread_ts=<ts>, message=<reply 原文>)`。
   - `RESULT` 是 `skipped`：什么也不发。
   - 失败（非零退出）：`slack_add_reaction(... emoji="x")`，线程里回一句错误摘要（不含转写内容）。
4. **改时间**：回帖是「⚠️ 时间是估计的」的备忘录，用 `slack_read_thread` 看线程里人有没有回「开始 …」。有、且之后还没有「已改到」的回帖，就
   `<repo>/adapters/slack_fallback/memo_push.py retime F… "<那句话>"` → 把 `RESULT` 里的 `reply` 回到同一线程。
5. **回报给用户**：每条一行，包括：
   - 文件名；
   - 融合后的时间，用回帖的时区（默认北京时间）；
   - 时长、句数；
   - 时间来源（`start_source`）和误差：`audio_match:win_mic` 声音对齐、文件里的开始时间、`export_time_minus_duration` 估计、`user_hint`；
   - 测到 iPhone 时差时给出 `device_offset_ms`。

## 规则

- 不打印、不复述转写正文；只报数量和时间。
- 只往 #voice-memos 发消息，且只在对应消息的线程里回帖。
- 不改屏幕采集程序的数据库和录音目录；WIN 上只写 `<REENG_DATA>`。
- WIN 连不上（`memo_push.py` 报 SSH 连接错误）：停下，告诉用户 WIN 离线，不要重试轰炸。
- 定时间的顺序，前面的优先：
  1. 人给的开始时间；
  2. 在 WIN 麦克风录音里按声音找到（往前搜 6 小时，误差约 ±0.2 s）；
  3. 文件里的录音开始时间：只有边录边写的文件才有；
  4. 估计：分享时间 − 时长。
  经 iPhone 分享面板导出的备忘录，文件里的时间是**分享时刻**（mvhd 只写了几秒），不是开始时间。存量备忘录请用户在分享时把开始时间写进消息（语音备忘录列表里有）。
- 时钟校准只在三个条件同时满足时生效：语音 ≥ 15 s；互相关峰值 ≥ 0.4 且比次峰高 0.1；换算出的 iPhone 时差在 ±10 s 内。
- WIN 麦克风一直是近乎静音（例如 2026-12-05 起 −90 dBFS），就不可能按声音对上：回报时提一句。

## 自检

`ssh <win-ssh-host> "set REENG_DATA=<REENG_DATA>&& <REENG_DATA>/.venv/Scripts/python.exe <REENG_DATA>/bin/adapters/screenpipe/selftest_overlap.py"`（`REENG_DATA` 指向正式数据目录，自检从那里的 `config.json` 读 Screenpipe 位置） → 末行 `SELFTEST PASS`。约 30 s，用临时库，不碰正式数据。分享导出的文件和边录边写的文件各测一次，用的是 12-03 有声的麦克风录音。
