# 配置参考 / Configuration reference

本页列出 reEng 代码读取的全部配置项和环境变量：每项的含义、默认值、示例，以及没设时是报错还是跳过。安装步骤见 [安装指南](install.md)。

代码、日志和数据库里的 **WIN** 指运行 reEng 的那台主机（最早部署在 Windows 上，名字沿用下来），在 Linux 或 macOS 上运行时它也叫 `win`。

## 配置文件一览

| 文件 | 谁读它 | 模板 | 没有时 |
| --- | --- | --- | --- |
| `<REENG_DATA>/config.json` | 几乎全部命令和计划任务 | [`config/reeng.example.json`](../config/reeng.example.json) | 全部用默认值；第一次写库时（`file`、`inbox_pull.py` 等）按默认值新建这个文件 |
| `<REENG_DATA>/inbox.json` | 收件箱拉取 `adapters/cf_inbox/inbox_pull.py` | [`config/inbox.example.json`](../config/inbox.example.json) | 拉取那一轮记一行 `inbox: no …/inbox.json` 并以退出码 2 结束；之后的屏幕来源同步和 OCR 照常跑 |
| `<REENG_DATA>/mcp_gateway.json` | 云端 MCP 网关 `adapters/win_scheduler/mcp_gateway.py` | [`config/mcp_gateway.example.json`](../config/mcp_gateway.example.json) | 改用 `REENG_MCP_TOKEN`；两者都没有时网关不启动，日志 `missing_mcp_token`，退出码 2 |
| `<REENG_DATA>/proactive.json` | 主动提醒 `proactive_digest.py`、`proactive_meeting_watcher.py` | [`config/proactive.example.json`](../config/proactive.example.json) | Windows 上只弹系统通知，其他平台不发任何通知（仍写进提醒流） |
| `~/.config/reeng/slack_fallback.json` | Slack 备用搬运 `adapters/slack_fallback/memo_push.py`（在另一台 Linux 机器上） | [`config/slack_fallback.example.json`](../config/slack_fallback.example.json) | `seen`、`push`、`retime` 缺 `ssh_host` 或 `remote_data_dir` 时报错退出（`missing ssh_host: …` / `missing remote_data_dir: …`，退出码 1）；`fetch` 不连 SSH，只在缺 `slack_team` 时报错退出；频道 ID 不检查（缺了只是记进元数据的是空值） |
| `<REENG_DATA>/cloudflared-mcp.yml` | `cloudflared`（不是 reEng 代码） | [`config/cloudflared-mcp.example.yml`](../config/cloudflared-mcp.example.yml) | 只在用 Cloudflare Tunnel 暴露 MCP 网关时需要 |
| `edge/inbox/.dev.vars` | 本地调试收件箱 Worker 的 `wrangler dev` | 见 [`edge/inbox/README.md`](../edge/inbox/README.md) | 只在本地调试时需要；已在 `.gitignore` 里 |

所有 JSON 文件都用 UTF-8 保存。配置值里的路径**不会展开 `~`**，要写完整路径（下文默认值里的 `~` 是代码自己展开的）。Windows 路径在 JSON 里要写成 `"C:\\Users\\<你>\\reeng-data"` 或 `"C:/Users/<你>/reeng-data"`。

## config.json

`config.json` 放在数据目录里（`<REENG_DATA>/config.json`）。下表的默认值就是不写这一项时代码用的值；模板 `config/reeng.example.json` 只写了常改的几项。

### 时间与时钟

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `display_utc_offset_min` | 你所在时区相对 UTC 的分钟数。决定查询结果的显示时间、按天分组的日界线，以及 `--hint` 和状态页里手填的开始时间按哪个时区理解 | `480`（UTC+8） | `-300`（美东标准时间） |
| `display_tz_label` | 显示时区的名字，出现在入库回执和查询结果里；写成空字符串时，查询结果显示成 `UTC+8.0` 这样 | `"北京时间"` | `"UTC-5"` |
| `reference_clock` | 参考时钟。只在第一次建库时写进数据库的 `settings` 表，建库后再改这一项不起作用 | `"utc"` | `"utc"` |
| `ntp_servers` | 测本机时钟偏差用的 SNTP 服务器（UDP 123）。每次入库前测一次；全部连不上时日志记 `clock: … failed`，入库照常进行 | `["time.apple.com", "time.windows.com"]` | `["ntp.aliyun.com"]` |
| `iphone_assumed_offset_ms` | 还没测过手机时差时，假定手机时钟比 UTC 快多少毫秒 | `0` | `0` |
| `iphone_assumed_uncertainty_ms` | 上面那个假定值的误差 | `2000` | `2000` |
| `iphone_max_plausible_offset_ms` | 用声音对齐测出的手机时差超过这个值就不采信 | `10000` | `10000` |
| `overlap_min_speech_s` | 录音里的语音至少多少秒，才去和本机麦克风录音做声音对齐（需要屏幕来源提供麦克风录音） | `15` | `15` |
| `export_search_back_ms` | 从分享导出的录音，往前多久的本机麦克风录音里找它 | `21600000`（6 小时） | `21600000` |

### 外部程序

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `ffmpeg` | `ffmpeg` 的完整路径 | 屏幕来源自带的 `ffmpeg`，否则 PATH 上的 `ffmpeg` | `"/opt/homebrew/bin/ffmpeg"` |
| `ffprobe` | `ffprobe` 的完整路径 | 同上，找 `ffprobe` | `"C:\\ffmpeg\\bin\\ffprobe.exe"` |

转写服务的地址不能配置：入库固定请求 `http://127.0.0.1:8090/v1/audio/transcriptions`（见安装指南的「已知限制」）。

### 屏幕来源

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `screen_source` | 屏幕来源：`none` 不采集桌面；`screenpipe` 只读同步本机 Screenpipe；也可以是 `adapters/<名字>/source.py` 的目录名。写了不存在的来源时，用到它的命令报错 | `"none"` | `"screenpipe"` |
| `sp_url` | Screenpipe 的 `/raw_sql` 地址（只在 `screen_source` 为 `screenpipe` 时读） | `"http://127.0.0.1:3030/raw_sql"` | `"http://127.0.0.1:3030/raw_sql"` |
| `sp_exe` | Screenpipe 程序（取 API token 用；同目录有 `ffmpeg`、`ffprobe` 时也用它们） | PATH 上的 `screenpipe` | `"/usr/local/bin/screenpipe"`；WIN 部署示例：`"D:\\Tools\\screenpipe\\bin\\screenpipe.exe"` |
| `sp_data_dir` | Screenpipe 的数据目录，录音在它的 `data/` 下 | `~/.screenpipe` | `"/home/me/.screenpipe"`；WIN 部署示例：`"D:\\screenpipe-data"` |

### 本地 LLM（语义加工 L2/L3）

**日常加工只读顶层的键。** 语义加工计划任务（`semantic_tick.py`）和 `reeng_ingest.py worker` / `semantic-run` 用的是 `config.json` 顶层的 `llm_url`、`llm_model`、`llm_backend_tag`、`llm_api_key`、`llm_api_key_file`、`llm_reasoning_effort`、`llm_chat_template_kwargs`，**不读 `model_profiles`**。要换 LLM 地址或模型，改顶层这几个键。

`model_profiles` 里的画像（profile）只在换模型后重算时用：`reeng_ingest.py recompute plan` / `recompute run --profile <画像名>`（不给 `--profile` 时用 `active_model_profile`）。重算时每个字段取画像里的值，画像没写就取顶层的值，再没有用默认值。模板 `config/reeng.example.json` 只在 `model_profiles.default` 里写了 LLM 地址和模型名，它们和代码默认值相同，所以日常加工照样连 `http://127.0.0.1:8080/v1/chat/completions`；地址不同时要在顶层加 `llm_url`。

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `active_model_profile` | `recompute` 不给 `--profile` 时用哪个画像 | `"default"` | `"default"` |
| `model_profiles` | 画像表：`{"画像名": {…}}`，只供 `recompute` 用，字段见下文 | 无（全部用顶层值或默认值） | 见 `config/reeng.example.json` |
| `llm_url` | OpenAI 兼容的 Chat Completions 地址 | `"http://127.0.0.1:8080/v1/chat/completions"` | `"http://127.0.0.1:8080/v1/chat/completions"` |
| `llm_model` | 请求里的模型名 | `"inkling-2-mini"` | `"qwen3-8b"` |
| `llm_backend_tag` | 记进结果的后端标签，只用于记录和判断要不要重算 | `"llama.cpp-win-cuda"` | `"llama.cpp-linux-cpu"` |
| `llm_api_key` | LLM 服务的 API key 原文（建议改用 key 文件） | 无（查找顺序见下） | `"sk-…"` |
| `llm_api_key_file` | 存 API key 的文件路径（文件里只放 key 本身） | 无（查找顺序见下） | `"/home/me/.config/reeng/llm_api_key"` |
| `llm_reasoning_effort` | 请求里的 `reasoning_effort` | 环境变量 `REENG_LLM_REASONING_EFFORT`，再没有是 `"low"` | `"medium"` |
| `llm_chat_template_kwargs` | 原样放进请求的 `chat_template_kwargs`（JSON 对象） | 无 | `{"enable_thinking": false}` |
| `asr_model`、`ocr_engine`、`diarize_model` | 也可以写在顶层，作为画像没写时的值，含义见下文的画像字段表 | 见画像字段表 | `"sensevoice-small"` |

**API key 的查找顺序**（取第一个找到的；文件不存在或为空就看下一项）：

1. `config.json` 的 `llm_api_key`（`recompute` 时画像里写的优先于顶层）
2. 环境变量 `REENG_LLM_API_KEY`（旧名 `RECALL_LLM_API_KEY`）
3. `config.json` 的 `llm_api_key_file` 指向的文件（`recompute` 时画像里写的优先于顶层）
4. 环境变量 `REENG_LLM_API_KEY_FILE` 指向的文件
5. `~/.config/reeng/llm_api_key`，再是旧位置 `~/.config/recall/llm_api_key`

都没有就不带 `Authorization` 头请求，不报错；LLM 服务要求 key 时它会拒绝，L2/L3 任务记为 `deferred`。

`model_profiles` 里每个画像可以写这些字段（都可省略，只在 `recompute` 时读）：

| 字段 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `llm_url`、`llm_model`、`llm_backend_tag`、`llm_api_key`、`llm_api_key_file` | 同上表 | 顶层的值 | 见上表各行 |
| `asr_model` | 转写模型的标签，只作记录 | `"sensevoice-small"` | `"sensevoice-small"` |
| `ocr_engine` | OCR 引擎标签；`recompute` 用它判断哪些屏幕帧要重新补字 | `"rapidocr_ppocrv5"` | `"rapidocr_ppocrv5"` |
| `diarize_model` | 声纹模型标签；`recompute` 用它判断哪些声纹要重算 | `"campplus_zh_cn_16k"` | `"campplus_zh_cn_16k"` |
| `prompt_ver` | L2 提示词版本标签。设了就用于所有场景类型；`recompute` 发现已有结果的版本不同就重做 L2 | 按场景类型取代码内置值，如会议是 `"l2_meeting_zh_v1.1"` | `"l2_meeting_zh_v1.2"` |
| `policy_ver` | L2 治理策略版本；不同就重做 L2 | `"gov_personal_v1"` | `"gov_personal_v2"` |
| `l1_rule_ver` | L1 场景切分规则版本；不同就重新切分 L1 | `"l1_rules_v1.0"` | `"l1_rules_v1.1"` |
| `distill_ver` | L3 记忆提炼版本；不同就重做 L3 | `"l3.v2"` | `"l3.v3"` |

这四个版本号只在换模型或改规则后、用 `reeng_ingest.py recompute plan` / `recompute run` 按画像重算时才需要写；平时省略即可。

没有 LLM 服务时，入库、查询、L1 场景切分照常工作；需要 LLM 的 L2/L3 任务记为 `deferred`（`semantic_tick.log` 里的 `worker_deferred`），等 LLM 可用后自动继续。

### 语义向量

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `embedding_model_dir` | bge-small-zh-v1.5 ONNX 模型目录（里面要有 `vocab.txt` 和 `model_quantized.onnx` 或 `model.onnx`）。优先于环境变量 `REENG_EMBED_MODEL_DIR` | 依次找环境变量 `REENG_EMBED_MODEL_DIR` 和 `~/.cache/reeng/models/bge-small-zh-v1.5` | `"/srv/models/bge-small-zh-v1.5"` |

## inbox.json（收件箱拉取）

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `url` | 收件箱 Worker 的地址，不带结尾斜杠 | 无，必填（缺了这一轮报错） | `"https://reeng-inbox.<your-subdomain>.workers.dev"`；本地调试 `"http://127.0.0.1:8787"` |
| `win_key` | Worker 的 `WIN_KEY` secret，拉取时作为 Bearer token | 无，必填 | `"<WIN_KEY>"` |

## mcp_gateway.json（云端 MCP 网关）

这个文件含 token，权限设为只有自己可读（Linux / macOS：`chmod 600`）。安全建议见 [云端 MCP 网关接入指南](cloud-mcp-gateway.md#5-安全建议)。网关只在启动时读一次这个文件，改完要重启网关。

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `mcp_token` | 默认 token（标签 `default`）。也接受键名 `token`、`bearer_token` | 无；`mcp_token` 和 `mcp_tokens` 都没有时改用环境变量 `REENG_MCP_TOKEN`，再没有就不启动 | 64 位十六进制串 |
| `mcp_tokens` | 带标签的多个 token：`{"标签": "token"}`。审计日志按标签记录调用方，可以给每个客户端一个 token、单独轮换。也接受键名 `tokens` | 无 | `{"amp": "…", "client_a": "…"}` |
| `host` | 监听地址 | `"127.0.0.1"` | `"127.0.0.1"` |
| `port` | 监听端口 | `8766` | `8766` |
| `profile` | 只能是 `cloud`；写别的值网关拒绝启动（日志 `refused_non_cloud_profile`） | `"cloud"` | `"cloud"` |
| `cloud_speaker_write` | 是否开放 3 个受控的说话人写入工具 | `false` | `true` |
| `rate_limit_rpm` | 每个客户端每分钟最多多少次 `/mcp` 请求（`0` 不限） | `60` | `60` |
| `write_rate_limit_rpm` | 每个客户端每分钟最多多少次写入调用 | `10` | `10` |
| `trusted_proxy_header` | 从哪里认出客户端的真实来源 IP，用于限流和审计日志的 `client_ip`。`none`：只用 TCP 对端地址，不信任何请求头；`cf-connecting-ip`：Cloudflare Tunnel 后面用，对端是本机（回环地址）时取 `CF-Connecting-IP`；`x-forwarded-for-rightmost`：Tailscale serve / Funnel 后面用，对端是本机时取 `X-Forwarded-For` 最右边一项。头不存在或不是合法 IP 时退回对端地址。写别的值网关拒绝启动（日志 `event: error`，错误含 `trusted_proxy_header`，退出码 1）。说明见 [来源 IP 与限流](cloud-mcp-gateway.md#来源-ip-与限流) | `"none"`（隧道进来的请求共用一个限流桶，审计里来源 IP 显示 `127.0.0.1`） | `"cf-connecting-ip"` |
| `allowed_origins` | 允许跨域访问的网页来源列表（CORS）；`["*"]` 允许任何来源。写了就只允许列表里的来源 | 无：网关有 token（总是有）时允许任何来源的网页跨域调用（仍要带 token） | `["https://claude.ai"]` |
| `oauth` | 内置 OAuth 层（给只支持 OAuth 的客户端，如 claude.ai）。字段见下 | 无（关闭） | 见模板 |
| `oauth.enabled` | 是否开启 | `true`（写了 `oauth` 对象就开启） | `true` |
| `oauth.label` | 用 `mcp_tokens` 里哪个标签的 token 作为授权页口令和签名密钥 | 无，必填；不是已配置的标签时网关启动报错 `oauth label … is not a configured token label` | `"client_a"` |
| `oauth.public_base_url` | 网关的公网地址（不带 `/mcp`），写进 OAuth 元数据给客户端 | 不设时用 `https://<请求里的 Host 头>`；在反向代理或隧道后面时，Host 可能不是公网地址，建议写明 | `"https://<your-host>.<your-tailnet>.ts.net"` |
| `oauth.redirect_prefixes` | 允许的 OAuth 回调地址前缀。只接受 `https://` 地址，不能带查询串或 `#`，写错时网关启动报错。回调地址按协议、主机名、端口（不写按 443）完全相同，且路径落在前缀路径的 `/` 边界上才算匹配：前缀 `https://app.example.com/api` 接受 `/api` 和 `/api/cb`，不接受 `/apix` 和 `https://app.example.com.evil.example/`。回调地址里有空白、换行等控制字符、非 ASCII 字符、反斜杠、`#` 或 `.`/`..` 路径段时一律拒绝，主机段含 `@` 时拒绝 | `["https://claude.ai/", "https://claude.com/"]`（不设或写空列表时） | `["https://claude.ai/"]` |

## proactive.json（主动提醒）

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `win_toast` | 用 Windows 系统通知提醒（只在 Windows 上有效） | Windows 上 `true`，其他平台 `false` | `true` |
| `linux_notify` | 用 `notify-send` 发桌面通知（Linux 桌面） | `false` | `true` |
| `meeting_watcher.poll_sec` | 会议检测每隔多少秒看一次前台窗口（最小 2） | `4` | `4` |
| `meeting_watcher.debounce_polls` | 连续几次检测到会议窗口才算开会（最小 1） | `2` | `2` |
| `meeting_watcher.cooldown_min` | 同一个会议多少分钟内不重复提醒（最小 5） | `45` | `45` |
| `webhooks` | 推送渠道列表，每项字段见下 | `[]` | 见模板 |
| `webhooks[].name` | 渠道名，出现在结果里 | `webhook_<序号>` | `"bark_iphone"` |
| `webhooks[].type` | `dingtalk`、`feishu`、`slack`、`bark`，或 `generic`（POST 一个 JSON） | `"generic"` | `"bark"` |
| `webhooks[].enabled` | 是否启用 | `true` | `false` |
| `webhooks[].url` | 推送地址（含 token 的地址要当作密钥保管） | 无，必填 | `"https://api.day.app/<YOUR_BARK_KEY>/"` |
| `webhooks[].secret` | 钉钉、飞书机器人的加签密钥 | 无 | `"<SEC…>"` |
| `webhooks[].headers` | `generic` 类型额外带的 HTTP 头 | 无 | `{"Authorization": "Bearer <TOKEN>"}` |

会议检测读取的是 Windows 前台窗口，只在 Windows 上工作。

## slack_fallback.json（Slack 备用搬运，可选）

这条路线在另一台 Linux 机器上运行，经 SSH 把录音送到 Windows 上的 reEng，详见 [多端采集第一阶段](mobile-ingest-phase1.md)。每一项也可以用括号里的环境变量覆盖（环境变量优先）。

| 键 | 含义 | 默认值 | 示例 |
| --- | --- | --- | --- |
| `ssh_host`（`REENG_SSH_HOST`） | 运行 reEng 的 Windows 主机在 `~/.ssh/config` 里的别名 | 无；`seen`、`push`、`retime` 必填 | `"<win-ssh-host-alias>"` |
| `ssh_hostname`（`REENG_SSH_HOSTNAME`） | 覆盖 SSH 连接的地址（不走 ProxyCommand） | 无 | `"<optional-tailscale-ip>"` |
| `remote_data_dir`（`REENG_DATA_REMOTE`） | Windows 上的数据目录，用正斜杠 | 无；`seen`、`push`、`retime` 必填 | `"C:/Users/<你>/reeng-data"`；WIN 部署示例：`"D:/reeng-data"` |
| `slack_channel`（`REENG_SLACK_CHANNEL`） | Slack 频道 ID，`push` 时记进录音的元数据 | 无（不检查，缺了记为空） | `"<SLACK_CHANNEL_ID>"` |
| `slack_team`（`REENG_SLACK_TEAM`） | Slack workspace ID | 无；`fetch` 必填 | `"<SLACK_TEAM_ID>"` |
| `cdp_url`（`REENG_CDP_URL`） | `fetch` 下载大文件用的浏览器 CDP 地址；连不上时先运行 `ma-browser daemon start` | `"http://127.0.0.1:19825/json/version"` | 同默认值 |
| `ma_node_bin`（`MA_NODE_BIN`） | `fetch` 启动 `ma-browser` 时加到 PATH 前面的目录 | 无 | `"/home/me/.local/bin"` |

## 环境变量

**旧名**：下面的 `REENG_*` 变量里，除了 `REENG_LLM_API_KEY_FILE`，每个都还认一个把 `REENG_` 换成 `RECALL_` 的旧名（如 `RECALL_DATA`），只在 `REENG_*` 没设时才读。`REENG_LLM_API_KEY_FILE` 没有旧名，设 `RECALL_LLM_API_KEY_FILE` 不起作用。`SENSEVOICE_*`、`ASR_*`、`MA_NODE_BIN`、`CDP_*` 也没有旧名。

### 数据目录和模型

| 变量 | 含义 | 默认值 | 没设或找不到时 |
| --- | --- | --- | --- |
| `REENG_DATA` | 数据目录：`reeng.db`、`config.json`、`media/`、`logs/` 和各配置文件 | `~/reeng-data` | 设了：目录不存在就新建，数据库在第一次写库时建立。没设且 `~/reeng-data` 里没有数据库：命令和计划任务**报错退出**，不悄悄新建空库（防止漏设变量后数据“消失”） |
| `REENG_OCR_MODEL_DIR` | RapidOCR 模型目录 | `~/.cache/reeng/models/rapidocr` | **跳过** OCR 补字；日志和 `status` 写明缺哪个模型 |
| `REENG_SPEAKER_MODEL` | CAM++ 声纹模型文件（`.onnx`） | `~/.cache/reeng/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` | **跳过**声纹；入库日志记 `diarize skipped … (set REENG_SPEAKER_MODEL)` |
| `REENG_EMBED_MODEL_DIR` | bge-small-zh-v1.5 ONNX 目录（`config.json` 的 `embedding_model_dir` 优先） | `~/.cache/reeng/models/bge-small-zh-v1.5` | 计划任务**跳过**向量（`models_missing` 写明）；手动运行 `vec-index` 报错退出，退出码 2 |
| `REENG_DISABLE_DIARIZE` | 设为 `1` 时入库不做声纹 | 未设（做声纹） | — |

### 本地 LLM

| 变量 | 含义 | 默认值 | 没设时 |
| --- | --- | --- | --- |
| `REENG_LLM_API_KEY` | LLM 服务的 API key 原文。`config.json` 的 `llm_api_key` 优先于它 | 无 | 去找 key 文件（顺序见 [API key 的查找顺序](#本地-llm语义加工-l2l3)）；都没有就不带 key 请求，不报错 |
| `REENG_LLM_API_KEY_FILE` | 存 API key 的文件。排在 `REENG_LLM_API_KEY` 和 `config.json` 的 `llm_api_key_file` 之后 | 无 | 接着找 `~/.config/reeng/llm_api_key` 和 `~/.config/recall/llm_api_key`；都没有就不带 key 请求，不报错 |
| `REENG_LLM_REASONING_EFFORT` | 请求里的 `reasoning_effort`（`config.json` 的 `llm_reasoning_effort` 优先） | `low` | 用默认值 |

### 语义加工计划任务 `semantic_tick.py`

| 变量 | 含义 | 默认值 |
| --- | --- | --- |
| `REENG_SEMANTIC_LLM_BUDGET_SEC` | 每轮 LLM 任务最多跑多少秒 | `480` |
| `REENG_SEMANTIC_MAX_LLM_JOBS`（旧名 `REENG_SEMANTIC_MAX_JOBS`） | 每轮最多几个 LLM 任务 | `40` |
| `REENG_SEMANTIC_MAX_FAST_JOBS` | 每轮最多几个不需要 LLM 的快速任务 | `500` |
| `REENG_WIN_DIARIZE_MAX_CHUNKS` | 每轮给屏幕来源的转写做声纹的最大块数 | `60` |
| `REENG_SEMANTIC_DAYS` | 每轮重新切分最近几天的 L1 场景 | `2` |

这些变量都有默认值，不设不影响运行。

### 网关、提醒和备份

| 变量 | 含义 | 默认值 | 没设时 |
| --- | --- | --- | --- |
| `REENG_MCP_TOKEN` | HTTP 网关的 Bearer token：`reeng_mcp.py --transport http`、`reeng_ingest.py mcp-serve` / `realtime-serve` 在没给 `--token` / `--token-file` 时读它；`mcp_gateway.py` 在 `mcp_gateway.json` 里没有 token 时读它；Hyprland 窗口传感器带 `--push-url` 推送、没给 `--token-file` 时读它 | 无 | `reeng_mcp.py --transport http`、`mcp-serve`、`realtime-serve` 和 `mcp_gateway.py` **拒绝启动**，听 `127.0.0.1` 时也一样；带 `--push-url` 的 Hyprland 传感器也拒绝启动 |
| `REENG_MCP_GATEWAY_CONFIG` | `mcp_gateway.json` 的路径 | `<REENG_DATA>/mcp_gateway.json` | 用默认路径 |
| `REENG_PROACTIVE_CONFIG` | `proactive.json` 的路径 | `<REENG_DATA>/proactive.json` | 用默认路径 |
| `REENG_VAULTS_DIR` | 每日 Vault 备份的目录 | `<REENG_DATA>/vaults` | 用默认路径 |
| `REENG_VAULT_RETAIN_DAYS` | 保留最近几天的每日备份 | `14` | 用默认值 |

### ASR 侧车 `adapters/win_asr/server.py`

| 变量 | 含义 | 默认值 | 没设或找不到时 |
| --- | --- | --- | --- |
| `SENSEVOICE_MODEL_DIR` | SenseVoiceSmall ONNX 目录，里面要有 `model.int8.onnx` 和 `tokens.txt` | `~/.cache/reeng/models/sensevoice-small` | 服务**启动失败**，报 `Model file not found … (set SENSEVOICE_MODEL_DIR)` |
| `ASR_DISABLE_SILERO_GATE` | 设为 `1` 总是关闭 Silero 静音过滤 | 未设：装了 `silero_gate` 模块（不在本仓库里）就开，没装就关 | 没装模块时照常启动，日志写 `Silero gate off: …`；打开方法见安装指南第 3 步 |
| `SENSEVOICE_NUM_THREADS` | 推理线程数 | `4` | 用默认值 |
| `ASR_HOST` | 监听地址 | `127.0.0.1` | 用默认值 |
| `ASR_PORT` | 监听端口 | `8090` | 用默认值；入库固定连 `127.0.0.1:8090`，改端口后入库会找不到转写服务 |

### Slack 备用搬运（可选）

| 变量 | 含义 | 默认值 |
| --- | --- | --- |
| `REENG_SLACK_CONFIG` | `slack_fallback.json` 的路径 | `~/.config/reeng/slack_fallback.json`；它不存在而旧位置 `~/.config/recall/slack_fallback.json` 存在时用旧位置。文件不存在或不是合法 JSON 时当作空配置 |
| `REENG_SSH_HOST`、`REENG_SSH_HOSTNAME`、`REENG_DATA_REMOTE`、`REENG_SLACK_CHANNEL`、`REENG_SLACK_TEAM`、`REENG_CDP_URL`、`MA_NODE_BIN` | 覆盖 `slack_fallback.json` 里对应的项，见上文 | 见上文 |
| `CDP_PORT` | `cdp_download.mjs` 连接浏览器的 CDP 端口。`memo_push.py fetch` 会按 `cdp_url` 的端口自动设它，只有单独运行 `cdp_download.mjs` 时才要手动设 | `19825` |
| `CDP_TIMEOUT_MS` | 单个文件下载的超时 | `600000` |

### 系统提供的变量

| 变量 | 谁读 | 说明 |
| --- | --- | --- |
| `HYPRLAND_INSTANCE_SIGNATURE`、`XDG_RUNTIME_DIR` | Hyprland 窗口传感器 `adapters/hyprland_sensor/` | 由 Hyprland 会话设置，不用自己设 |

### 收件箱 Worker 的 secret

| 名字 | 含义 | 设置方式 | 没设时 |
| --- | --- | --- | --- |
| `UPLOAD_KEY` | 设备上传和状态页的钥匙 | `npx wrangler@4 secret put UPLOAD_KEY`；本地调试写在 `edge/inbox/.dev.vars` | 上传和状态页的请求全部被拒：`GET` 返回 401 页面，其他返回 403 |
| `WIN_KEY` | 拉取端（`inbox.json` 的 `win_key`）的钥匙 | `npx wrangler@4 secret put WIN_KEY` | `/api/*` 全部返回 403，拉取端每轮记 `inbox unreachable: HTTP Error 403` |
| `BUCKET` | R2 桶绑定，在 `wrangler.toml` 里，不是 secret | 见 [`edge/inbox/README.md`](../edge/inbox/README.md) | 不用另设，已写在 `wrangler.toml` 里；桶本身要先用 `npx wrangler@4 r2 bucket create reeng-inbox` 建好（见部署步骤） |

## 查看实际生效的配置

```bash
python core/ingest/reeng_ingest.py status
```

输出里的 `paths` 是实际用到的数据目录和模型路径，`models_missing` 列出找不到的可选模型（标准错误里同时提示该设哪个变量），`screen_source` 是当前的屏幕来源。
