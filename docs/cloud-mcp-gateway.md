# ReEng 云端 MCP 网关接入指南（Grok Bot / 云端 Agent）

本指南介绍如何将 WIN 本地的 ReEng MCP 网关以 **MCP Streamable HTTP (`/mcp`)** 方式安全暴露给 **Grok Bot (`grok.com/connectors` / xAI API)** 及其他云端 Agent。

## 1. 安全与隐私边界（`--profile cloud`）

面向云端 Agent 时，网关默认以 **`profile=cloud` + `--mcp-only` + 强制只读 (`?mode=ro`)** 运行：

- **强制只读**：禁用全部 10 个写入工具（`--allow-write` 在 `cloud` 模式下会被拒绝启动）。
- **仅暴露 `/mcp` 与 `/health`**：关闭所有 `/v1/*` 实时/双工/传感器端点（返回 `404`）。
- **最小工具白名单（19 个只读工具 + 可选 3 个受控说话人写入工具）**：
  - ✅ 默认只读开放：`reeng_context_block`、`reeng_search`（支持 `scope=semantic` 与脱敏受控的 `scope=screen`；`scope=audio`/`all` 不搜原始音频转写，改由 L2 语义摘要作答，并在返回中显式给出 `requested_scope`、`effective_scope`、`downgraded=true` 与 `notice` 提示；语义命中附 `excerpt`：摘要里含检索词的句子，没有就取摘要开头，最多两句）、`reeng_day_scenes`、`reeng_scene_detail`（强制 `include_utterances=False`）、`reeng_screen_ocr`（按时间段/`date`/`scene_id` 与 `app_name` 浏览非 `redacted` 屏幕 OCR/UI 文本，自动合并相邻重复帧、剔除隐私锁场景重叠时段、单次最多 24 小时并二次脱敏密钥/路径）、`reeng_commitments_radar`、`reeng_memory_facts`（每条事实带 `confidence`、`display_tier`、`review_state` 与 `trust`：`reviewed` 已人工复核 / `auto` 高置信未复核 / `unverified` 未复核候选；旧库未记录这些字段的事实按置信度推断 `display_tier`，`review_state=null`、`trust_inferred=true`；默认检索把 `unverified` 排在后面）、`reeng_pre_meeting_brief`、`reeng_daily_report`（关闭桌面应用轨迹）、`reeng_export_team_minutes`（强制 `allow_private_scenes=False`）、`reeng_twin_draft`、`reeng_status`、`reeng_speakers`、`reeng_speaker_claims`（已隐藏 `spk:self`、`raw_speaker_key` 与隐私锁场景证据）、`reeng_scene_speaker_samples`（仅返回非隐私锁场景中每个说话人的 3–5 句代表性脱敏短句用于辨认姓名，绝不返回整场逐字稿，且过滤抱怨/密钥/路径）、`reeng_evidence_context`（局部原文查证：按 `fact_id` 或 `scene_id` + `utterance_id` 返回该非隐私锁场景内目标句前后 ±30–60 秒的 L0 原文窗口，含说话人、时间戳与相邻句间隔 `gap_ms_from_prev`；只返回该场景的句子，隐私锁场景直接拒绝，与隐私锁场景共享的句子剔除，抱怨句置空，密钥/路径脱敏，单句最多 300 字、整体不超过 24 KB，超出时先丢弃离锚点最远的句子）、`reeng_proactive_feed`。
  - ✍️ 可选受控说话人写入（在 `mcp_gateway.json` 设置 `"cloud_speaker_write": true` 或启动参数 `--allow-cloud-speaker-write` 后开放）：
    - `reeng_rename_speaker`：仅限修改库中已存在的普通 `speaker_ref` 的 `display_name`（1–40 字、无控制符/路径/密钥）；硬禁止修改 `spk:self`、`is_self=True` 或传入 `bind_raw_keys`；每次写入记入 `twin_action_audit`（保留 `before_name` 可回滚）。
    - `reeng_resolve_speaker_claim`：仅限审批/拒绝库中现存 `pending` 候选，硬禁止指向 `spk:self` / `is_self=1`，每次写入记入 `twin_action_audit`。
    - `reeng_propose_speaker_claim`：只新建（或给已有的待审认领追加证据）`pending` 认领，从不批准。只接受 CAM++ 声纹 `spk:wincl:N`、`spk:mobile:<设备>:N`，拒绝 Screenpipe 混合桶 `spk:win:*`、`spk:sp:*`；不能涉及本人；名字必须命中人员目录或已命名的声音（存为真名）；必须给 8–300 字证据，可附最多 5 个非隐私锁场景；用户拒绝过的同一对不再提；待审的提议最多 30 条；每次写入记入 `twin_action_audit`。
  - 👥 人员只读工具（默认开放）：
    - `reeng_person_lookup`：按真名、花名、OCR 变体或拼音同音查人员目录，返回部门、职位、在职/离职、已绑定的声音、按天的出现次数、话题词和点名此人的认领；只给计数和日期，绝不返回屏幕原文；隐私锁场景时段内的出现不计。
    - `reeng_speaker_context`：一个声音的登记名、关联的人、跨场景的短样本句（云端最多 8 句、每句 ≤120 字，跳过隐私锁场景、过滤抱怨句并脱敏）、它的认领及分项得分；传 `names` 可只读地评估「这个声音会不会是某人」（仅声纹和在场证据）。
    - 独立写限流：默认每分钟最多 10 次写操作（`write_rate_limit_rpm: 10`）。
  - ❌ 永久屏蔽：`reeng_vault_verify`、`reeng_recompute_plan`、`reeng_recompute_runs`、`reeng_timeline`、`reeng_screen_summary`、`reeng_twin_persona` 及其余全部 7 个写入工具。
- **隐私硬过滤**：
  - 自动排除 `tombstoned`、`local_private_lock=true`、`declined_must_purge`、`regulated_restricted` 场景；
  - 去掉所有 `quote_exact` 逐字原话，证据引用去掉客户端用不到的 `quote_hash`、`end_ms`、`ts_precision`、`channel`（留下的 `scene_id`、`utterance_id` 够 `reeng_evidence_context` 查原文），并脱敏内联密钥与本地绝对路径；
  - 为省 token，云端返回不带内部字段 `fact_key`、`recorded_at_ms`、`source_item_id`、`scene_type_confidence`；已有 `*_iso` 时间的不再给 `*_ms`；事实的 `meta` 和证据引用不重复事实本身已有的内容。下列字段取常见值时省略，没出现就是这个值：`lifecycle=sealed`、`tx_state=complete`、`extraction_status=ok`、`modality=binding_decision`；`spans_midnight`、`has_user_commentary`、`has_media_notes`、`trust_inferred` 为 `false`；`decisions_count`、`commitments_count`、`action_items_count`、`open_questions_count`、`commentary_notes_count` 为 `0`；`due_raw`、`due_iso`、`valid_to_ms`、`valid_to_iso`、`superseded_by`、`linked_commitment_id`、`media_subtype`、`scope`、`rationale` 为空；
  - 单次响应上限 64 KB + 默认每分钟 60 次限流（`--rate-limit-rpm 60`）；超过 64 KB 的结果按结构化分页返回：每页保留全部标量元信息，列表按连续切片分页，`pagination` 给出 `page`、`total_pages`、`next_page` 与各字段切片（`parts[].path/offset/count/total`），用相同参数加 `result_page=<next_page>` 取下一页；
  - 元数据审计日志（`logs/mcp_audit.jsonl`）仅记录时间、来源 IP、方法/工具名、参数键名与耗时，**不记录查询正文与响应内容**。

---

## 2. 在 WIN 上启动云端 MCP 网关

下文 `<REENG_DATA>` 指 WIN 上的数据目录，也就是环境变量 `REENG_DATA` 的值；网关进程必须带着这个变量启动，否则找不到数据库会直接报错退出。

### 步骤 A：生成 Bearer Token（不入库）

生成一个只含 32 字节随机 token 的 `<REENG_DATA>\mcp_gateway.json`（其余设置见 [mcp_gateway.example.json](../config/mcp_gateway.example.json) 和 [配置参考](configuration.md#mcp_gatewayjson云端-mcp-网关)，需要时再加）。用 Python 直接写文件，不要用 PowerShell 的 `>` 重定向（Windows PowerShell 5.1 会写成 UTF-16，网关读不了）：

```powershell
python -c "import json, secrets, sys; json.dump({'mcp_token': secrets.token_hex(32)}, open(sys.argv[1], 'w', encoding='utf-8'), indent=2)" <REENG_DATA>\mcp_gateway.json
```

这个文件就是网关的钥匙，只让自己可读（Linux / macOS 上 `chmod 600`），不要提交进任何仓库。

### 步骤 B：启动网关（仅监听本机回环 `127.0.0.1:8766`）

```powershell
<REENG_DATA>\.venv\Scripts\python.exe <REENG_DATA>\bin\reeng_ingest.py mcp-serve `
  --profile cloud `
  --host 127.0.0.1 `
  --port 8766 `
  --token-file <REENG_DATA>\mcp_gateway.json `
  --rate-limit-rpm 60
```

也可以直接运行 `reeng_mcp.py`：

```powershell
python core/gateway/reeng_mcp.py --db <REENG_DATA>\reeng.db `
  --transport http --profile cloud --host 127.0.0.1 --port 8766 `
  --token-file <REENG_DATA>\mcp_gateway.json
```

### 步骤 C：本机联调自检

```bash
# 1) 健康检查（无需鉴权）
curl -s http://127.0.0.1:8766/health

# 2) 未带 Token 应返回 401
curl -i -X POST http://127.0.0.1:8766/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

# 3) 带 Bearer Token 初始化并拉取云端工具列表（默认返回 19 个只读工具）
curl -s -X POST http://127.0.0.1:8766/mcp \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer <YOUR_TOKEN>" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"1.0"}}}'

curl -s -X POST http://127.0.0.1:8766/mcp \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer <YOUR_TOKEN>" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
```

---

## 3. 公网 HTTPS 暴露

### 方案 A：Cloudflare Tunnel（推荐，自有域名 + TLS + WAF）

1. 在 WIN 上安装 `cloudflared` 并登录 Cloudflare：
   ```powershell
   cloudflared tunnel login
   cloudflared tunnel create reeng-mcp
   cloudflared tunnel route dns reeng-mcp mcp.<your-domain>
   ```
2. 按 [cloudflared-mcp.example.yml](../config/cloudflared-mcp.example.yml) 创建 `<REENG_DATA>\cloudflared-mcp.yml`（只放行 `/mcp`、`/health` 和 claude.ai 连接器要用的 OAuth 端点 `/register`、`/authorize`、`/token`、`/.well-known/oauth-*`；没开 `oauth` 时网关自己对这些 OAuth 路径返回 404），并在 `mcp_gateway.json` 里加 `"trusted_proxy_header": "cf-connecting-ip"`（见下文「来源 IP 与限流」）。
3. 启动隧道（或注册为 Windows 服务 `cloudflared service install`）：
   ```powershell
   cloudflared tunnel --config <REENG_DATA>\cloudflared-mcp.yml run
   ```

### 方案 B：Tailscale Funnel（5 分钟快速联调）

```powershell
tailscale funnel --bg 8766
```
访问地址为 `https://<win-node>.<your-tailnet>.ts.net/mcp`。Funnel 是**公网**地址，任何人都能连上，只靠 token 保护；只给自己的设备用时改用 `tailscale serve --bg 8766`，地址相同，但只有你 tailnet 里的设备能访问（见下文「安全建议」）。

在 `mcp_gateway.json` 里加 `"trusted_proxy_header": "x-forwarded-for-rightmost"`（见下文）。

### 来源 IP 与限流

隧道和反向代理把公网请求转发到 `127.0.0.1`，网关看到的 TCP 对端永远是本机。`mcp_gateway.json` 的 `trusted_proxy_header` 告诉网关该信哪个请求头里的真实来源 IP，这个 IP 用于授权端点每分钟 20 次的限流、`/mcp` 的 `rate_limit_rpm` 和 `write_rate_limit_rpm`，以及审计日志的 `client_ip`：

| 值 | 用在哪里 | 网关怎么取来源 IP |
| --- | --- | --- |
| `none`（默认） | 其他反向代理、路由器端口转发，或者拿不准时 | 只用 TCP 对端地址，任何请求头都不信 |
| `cf-connecting-ip` | Cloudflare Tunnel（方案 A） | 对端是本机时取 `CF-Connecting-IP`；Cloudflare 会用真实来源覆盖这个头，并拒绝客户端自带它的请求 |
| `x-forwarded-for-rightmost` | Tailscale Funnel / serve（方案 B） | 对端是本机时取 `X-Forwarded-For` 的最后一项；Tailscale 会用真实来源覆盖这个头 |

- 头不存在、为空或不是合法 IP 时退回对端地址。对端不是本机回环地址时永远用对端地址，不信请求头。
- 只按你实际用的那种暴露方式设置。设错了（例如在 Funnel 后面设 `cf-connecting-ip`），客户端就能自己填这个头，每次换一个值来绕过限流。
- 写了三种以外的值（例如 `x-forwarded-for`、`true`），网关拒绝启动：`logs/mcp_gateway.log` 最后一行是 `{"ok": false, "event": "error", ...}`，错误里含 `trusted_proxy_header`，退出码 1。启动成功时 `starting` 事件里会写出生效的取值。
- `reeng_ingest.py mcp-serve`、`realtime-serve` 和 `reeng_mcp.py --transport http` 没有这个选项，固定按 `none` 处理。

**升级提示**：旧版本会无条件相信本机转发来的 `CF-Connecting-IP` 和 `X-Forwarded-For`（客户端可以伪造它们来绕过限流）。升级后不加这个键时按 `none` 运行，仍然安全，但隧道进来的所有请求共用一个限流桶（授权端点每分钟合计 20 次、`/mcp` 合计 `rate_limit_rpm` 次），审计里的来源 IP 都显示为 `127.0.0.1`。按上表给你的暴露方式加上对应的值并重启网关。

---

## 4. 接入 Grok Bot / xAI API

### 方式 1：Grok Web / Grok Bot 自定义连接器 (`grok.com/connectors`)
1. 打开 `grok.com/connectors` → **Add Custom Connector**。
2. **Server URL**：`https://mcp.<your-domain>/mcp`
3. **Authentication**：选择 Bearer Token（或自定义请求头 `Authorization: Bearer <YOUR_TOKEN>` / `X-API-Key: <YOUR_TOKEN>`）。
4. 保存后即可在 Grok / Grok Bot 对话中直接调用 ReEng 记忆工具（如「查一下我这周对谁有未结承诺」「给我生成赵总的会前 10 秒简报」）。

### 方式 2：xAI API / Python SDK
```python
tools = [
    {
        "type": "mcp",
        "server_url": "https://mcp.<your-domain>/mcp",
        "server_label": "reeng",
        "authorization": "Bearer <YOUR_TOKEN>",
        "allowed_tools": [
            "reeng_context_block",
            "reeng_commitments_radar",
            "reeng_pre_meeting_brief",
            "reeng_daily_report",
            "reeng_memory_facts",
            "reeng_evidence_context",
        ],
    }
]
```

### 方式 3：claude.ai 自定义连接器（OAuth）

claude.ai 的 Custom Connector 只支持 OAuth 或无鉴权，没有静态 Bearer 请求头入口，同一账号下的其他 Claude 客户端也复用该连接器。网关内置一个最小的**无状态单用户 OAuth 2.1 层**（`core/gateway/oauth_shim.py`：RFC 9728/8414 元数据、RFC 7591 动态注册、授权码 + PKCE S256、refresh），不开启时行为与之前完全一致。

在 `mcp_gateway.json` 中加入（`label` 必须是 `mcp_tokens` 里已有的标签，其 token 同时作为授权页口令和签名密钥来源）：

```json
"mcp_tokens": { "client_a": "<64 位十六进制>" },
"oauth": {
  "enabled": true,
  "label": "client_a",
  "public_base_url": "https://<win>.<tailnet>.ts.net",
  "redirect_prefixes": ["https://claude.ai/", "https://claude.com/"]
}
```

然后在 claude.ai → Settings → Connectors 添加连接器，URL 填 `https://<win>.<tailnet>.ts.net/mcp`（不要填鉴权信息），点 Connect，在弹出的授权页输入该 token。

- 所有 client_id / 授权码 / access（1 小时）/ refresh（90 天）都是 HMAC 签名串，不落盘，网关重启不会掉线；**轮换该标签的 token 会一次性作废全部 OAuth 令牌**。
- Cloudflare Tunnel 模板已经放行这些 OAuth 端点（`/register`、`/authorize`、`/token`、`/.well-known/oauth-*`），照模板配置即可。
- 回调地址只接受 `https://`，且必须和 `redirect_prefixes` 里某个前缀的主机名、端口相同、路径落在 `/` 边界上（前缀 `https://claude.ai/api` 不放行 `https://claude.ai/apix` 或 `https://claude.ai.evil.example/`）；含换行等控制字符、非 ASCII 字符、反斜杠或 `#` 的地址一律拒绝，主机段（`//` 之后、路径之前）含 `@` 时也拒绝。升级前注册的客户端在授权时会重新检查。授权相关端点按来源 IP 每分钟最多 20 次（来源 IP 怎么认见「来源 IP 与限流」）。
- OAuth 令牌的审计标签为该 `label`，权限与 `cloud` 画像、限流完全相同。

---

## 5. 安全建议

### 公网暴露只靠 token 的风险

把网关接到公网（Cloudflare Tunnel、Tailscale Funnel、路由器端口转发）以后，挡在你的数据前面的只有 Bearer token 这一道锁：

- **token 泄露就等于数据泄露。** 拿到 token 的人能读到会议摘要、承诺、人员目录、屏幕 OCR 文本和局部原文。`cloud` 画像只读、做了脱敏，但脱敏只去掉逐字原话、密钥和路径，不让内容变成公开信息。token 可能从客户端配置、截图、日志、聊天记录或第三方平台泄露。
- **网关不认人，只认 token。** 没有来源 IP 限制、没有二次验证、没有设备绑定；限流（默认每分钟 60 次）只能拖慢批量读取，挡不住。
- **OAuth 授权页的口令就是 token。** 开了 `oauth` 时，授权页在公网上，任何人都能打开并尝试口令（每个 IP 每分钟最多 20 次）；64 位十六进制的随机 token 猜不中，但短的、手编的 token 会被猜中。
- **隧道会绕过“只听本机”的保护。** `cloudflared` 和 Funnel 把公网请求转发到 `127.0.0.1`，在网关看来就是本机请求。所以所有 HTTP 网关（`mcp_gateway.py`、`reeng_ingest.py mcp-serve` / `realtime-serve`、`reeng_mcp.py --transport http`）在 `127.0.0.1` 上也要求 token，没配 token 就拒绝启动。对外只用只开放 `/mcp` 的 `mcp_gateway.py`（计划任务用的就是它）、`reeng_ingest.py mcp-serve` 或 `reeng_mcp.py --transport http`；`realtime-serve` 还开放 `/v1/*`，不要接到隧道后面。
- **实时接口的客户端也要带 token。** `realtime-serve` 的 `/v1/*`（包括 `/v1/ws`、`/v1/events`、`/v1/sensors/spans`）和 `/mcp` 一样，每个请求都要带 `Authorization: Bearer <token>` 或 `X-API-Key: <token>`，只有 `/health` 和 `OPTIONS` 预检不要。仓库外接 `/v1/ws` 的 LiveKit、Pipecat 等实时前端和 Hyprland 窗口传感器都要配上 token。
- **只用 HTTPS。** 不要把 `8766` 端口直接转发到公网：HTTP 明文会把 token 暴露给路径上的每一跳。Cloudflare Tunnel 和 Tailscale 都自带 TLS。

### 建议的开放范围（从安全到方便）

1. **只在本机用。** 本机的 Agent（Amp、Claude Desktop 等）用 stdio 方式启动 `python core/gateway/reeng_mcp.py`，不开任何端口。
2. **只在私有网络开放。** 自己的其他设备要用时，让网关继续只听 `127.0.0.1`，用 `tailscale serve --bg 8766` 在 tailnet 内提供 HTTPS（只有登录了你 tailnet 的设备能连），或用 WireGuard 等 VPN。
3. **确实要给云端 Agent 用时才上公网**（Grok、claude.ai 只能从公网连）：
   - 用 Cloudflare Tunnel，模板 [cloudflared-mcp.example.yml](../config/cloudflared-mcp.example.yml) 只放行 `/mcp`、`/health` 和 OAuth 端点，其他路径（包括 `/v1/*`）由 cloudflared 返回 404；能加 Cloudflare Access（例如 service token）时再加一层。
   - 每个客户端一个带标签的 token（`mcp_tokens`），出事时只撤销那一个。
   - 不需要时不要开 `cloud_speaker_write`。
   - 定期看 `<REENG_DATA>/logs/mcp_audit.jsonl`：它记录每次调用的时间、来源 IP、token 标签和工具名（不记录查询内容），出现陌生 IP 或不认识的调用就立刻轮换。在隧道后面要先设好 `trusted_proxy_header`，否则来源 IP 都是 `127.0.0.1`。

### 生成 token

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

得到 64 位十六进制串。每个客户端单独生成一个，写进 `mcp_gateway.json` 的 `mcp_tokens`：

```json
{
  "mcp_tokens": {
    "grok": "<64 位十六进制>",
    "claude_ai": "<另一个 64 位十六进制>"
  }
}
```

### 轮换 token

网关只在启动时读 `mcp_gateway.json`，改完都要重启网关：Linux 上 `systemctl --user restart reeng-mcp-gateway`，macOS 上 `launchctl kickstart -k gui/$(id -u)/com.reeng.mcp-gateway`，Windows 上 `Stop-ScheduledTask -TaskName "ReEng Cloud MCP Gateway"; Start-ScheduledTask -TaskName "ReEng Cloud MCP Gateway"`（单元和任务的写法见 [安装指南](install.md#6-常驻运行)）。

不中断地轮换一个客户端的 token：

1. 生成新 token，在 `mcp_tokens` 里加一个新标签（例如 `grok_2027q1`），重启网关。
2. 在客户端里换成新 token，确认 `mcp_audit.jsonl` 里出现新标签的调用。
3. 删掉旧标签，再重启网关。旧 token 立即失效。

怀疑 token 泄露时，直接删掉或替换那个标签的 token 并重启，再按标签和时间查 `mcp_audit.jsonl`，看泄露期间被调用了什么。轮换 `oauth.label` 指向的那个 token 会让全部 OAuth 令牌失效，claude.ai 要重新点 Connect 并输入新 token。没有出事也建议定期轮换（例如每 90 天），以及在设备丢失、换人时轮换。
