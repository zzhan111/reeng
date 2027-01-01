# ReEng

私人「听 · 记 · 看」助理核心仓库：以人为中心的多端采集收件箱、统一时间线（`reeng.db`）、时钟校准与转写调度、以及 L0–L3 语义理解管线。

*Personal listen / record / watch assistant — always-on multi-device capture inbox, unified UTC timeline (`reeng.db`), capture adapters, L0–L3 semantic pipeline, and unified API/MCP.*

## 四仓库架构 / 4-Repo Topology

- **`reeng`（本仓库）**：助理本体与契约大脑 — 边缘收件、采集适配器（含 `.rcap` 导入器）、`reeng.db` 统一时间线、L0–L3 语义理解、统一 API / MCP 与协议唯一事实源（SSOT）。
- **Screenpipe 分支（私有，不随本仓发布）**：极薄的 Screenpipe 采集层补丁集（WAL 只读模式、本地 ASR 端口、Windows 编译部署），保持与上游可随时 rebase。它只是可选的屏幕来源之一；接入方式是自行安装 Screenpipe，在 `config.json` 里选 `screenpipe` 来源并写明程序和数据目录（见下文「屏幕采集」）。
- **`reeng-omaplugin`（独立仓库）**：Omarchy 桌面顶栏 UI 客户端（QML + 轻量桥接），通过本仓的查询命令和 MCP 接口读数据。
- **`reeng-scout`（独立仓库，轻量 Rust）**：面向中国企业首次需求调研的 Windows 绿色便携采集探针（零安装、零网络、零键盘明文 Hook、高召回关键帧 + 钉钉离线交付），与本仓仅通过 [rcap-v1-spec.md](docs/specs/rcap-v1-spec.md) 协议文档与黄金样本轻量相连。

## 目录结构 / Layout

```text
edge/inbox/                 Cloudflare Worker + R2 常开收件箱
adapters/cf_inbox/          WIN 定时拉取收件箱队列并写入统一时间线
adapters/slack_fallback/    Slack #voice-memos 备用搬运脚本与技能说明
adapters/win_asr/           WIN 本地 SenseVoice ASR HTTP 侧车
adapters/win_scheduler/     WIN 定时计划任务脚本（语义管线 worker + 每日 Vault 备份 + 云端 MCP 网关守护）
adapters/hyprland_sensor/   Omarchy Linux Hyprland IPC 窗口上下文传感器
adapters/edge_sensors/      USB 录音笔与手表伴侣包多端采集适配器
adapters/screenpipe/        可选屏幕来源：只读同步 Screenpipe 的屏幕帧、UI 事件与桌面音频转写（另见其 README）
adapters/win_hand/          WIN 本机命令行：后台读钉钉控件表、OCR 补名、发鼠标消息切页（只导航，不发消息；另见其 README）
adapters/scout_import/      ReEng Scout `.rcap` v1 离线需求调研包校验、导入与交互轨迹还原适配器
core/ingest/                时钟校准、声学互相关对齐、SenseVoice/OCR/声纹、CJK FTS5、reeng.db 入库与 CLI
core/semantic/              L1 场景引擎、L2 结构化抽取、L3 双时态图谱、数字分身、模型热插拔重算
core/gateway/               ReEng MCP Server (stdio + Streamable HTTP /mcp) 与纯标准库 Realtime API (HTTP/SSE/WS)
core/vault/                 ReEng Sovereign Vault v1 导出、完整性校验与冷恢复
config/                     本机配置模板（真实配置不入库）
docs/                       架构 C 北极星路线图、第一阶段落地记录与 L0/L1/L2 工程设计文档
```

## 安装 / Install

完整步骤在 [安装指南](docs/install.md)：Linux、macOS、Windows 三个平台的依赖、模型下载、可选组件（声纹、语义向量、OCR、本地 LLM），以及用 systemd、launchd 或计划任务常驻运行。每个配置项和环境变量见 [配置参考](docs/configuration.md)。

最短路径（Linux / macOS，需要 Python 3.10 以上、`git`、`curl` 和 `ffmpeg`；Windows 的写法见安装指南）。先装代码、转写模型和一段示例录音，再起转写服务：

```bash
git clone <本仓库地址> ~/reeng && cd ~/reeng
python3 -m venv .venv && . .venv/bin/activate
pip install numpy sherpa-onnx av soundfile uvicorn fastapi python-multipart
M=~/.cache/reeng/models
HF=https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main
mkdir -p $M/sensevoice-small
curl -fL -o $M/sensevoice-small/model.int8.onnx $HF/model.int8.onnx    # 约 240 MB
curl -fL -o $M/sensevoice-small/tokens.txt $HF/tokens.txt
curl -fL -o ~/reeng-sample-zh.wav $HF/test_wavs/zh.wav                 # 5 秒中文示例录音
python adapters/win_asr/server.py            # 转写服务；开着它，另开一个终端继续
```

在另一个终端建数据目录、入库示例录音并查询：

```bash
cd ~/reeng && . .venv/bin/activate
export REENG_DATA=~/reeng-data
mkdir -p $REENG_DATA && cp config/reeng.example.json $REENG_DATA/config.json
python core/ingest/reeng_ingest.py file ~/reeng-sample-zh.wav --hint "2026-12-27 10:00"
python core/ingest/reeng_ingest.py query timeline 2026-12-27T09:59 2026-12-27T10:01
python core/ingest/reeng_ingest.py query search 开放时间
```

后两条都输出 `2026-12-27 10:00:00.729  iphone:mic  [med_…] 开放时间早上9点至下午5点。` 就装好了。`REENG_DATA` 是数据目录，之后每条命令都要带着它；WAV 这类不带录音时间的文件要用 `--hint` 给开始时间（按北京时间理解，可在 `config.json` 里改时区）。接下来按安装指南加装可选部分、让它常驻运行；要让手机录音自动进来，部署 [常开收件箱](edge/inbox/README.md)。

跑全部单元测试（不需要模型和外部服务）：`pip install pypinyin` 后运行 `.github/scripts/run_tests.sh`。

## 屏幕采集 / Screen capture

屏幕采集是可替换的“屏幕来源”。本体只依赖 [`core/ingest/screen_source.py`](core/ingest/screen_source.py) 里的 `ScreenSource` 接口：来源把录屏程序采到的屏幕帧、UI 事件和桌面音频转写同步进 `reeng.db`，并告诉本体它的录音目录、转写积压等少量信息。录音收件箱、手机录音、传感器、语义管线和检索都不依赖屏幕来源。

`config.json` 里的 `screen_source` 选择来源：

| 值 | 含义 |
| --- | --- |
| `none` | 默认。不采集桌面；其余功能照常，按 WIN 麦克风对齐手机录音的步骤会跳过（开始时间用录音自带的时间） |
| `screenpipe` | 只读同步本机 Screenpipe 的数据，配置见 [`adapters/screenpipe/config.example.json`](adapters/screenpipe/config.example.json) |

**接一个新来源**：新建 `adapters/<名字>/source.py`，继承 `ScreenSource`，设置它写进库里的标记（如 `utterance_adapter`），实现它支持的方法（`sync`、`live_utterances`、`mic_recordings`、`backlog` 等，不实现的保持“没有”的默认行为），并提供 `load(cfg)` 返回实例；然后在 `config.json` 写 `"screen_source": "<名字>"`。写入屏幕记录前用 `core/ingest/reeng_screen.py` 的 `redact_and_classify` 做脱敏。`adapters/screenpipe/` 是完整的参考实现。

**Screenpipe 的许可限制**：Screenpipe 是独立的第三方程序，不在 reEng 的 MIT 许可范围内。reEng 用的 Screenpipe 分支只允许个人非商业使用，并禁止用于开发竞品，因此本仓不包含它的源码或程序，只有读取它本机数据的适配器。选 `screenpipe` 前请自行安装 Screenpipe 并确认你的用途符合它的许可（见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。

## 本机配置 / Configuration

仓库内不包含真实域名、IP、频道 ID、密钥和本机路径。数据目录、本地模型和密钥文件都从环境变量或配置文件读取；每个配置项和环境变量的含义、默认值、没设时是报错还是跳过，见 [配置参考](docs/configuration.md)。最常用的几个：

| 变量 | 作用 | 不设时 |
| --- | --- | --- |
| `REENG_DATA` | 数据目录：`reeng.db`、`config.json`、`media/`、`logs/` 和各计划任务的配置 | `~/reeng-data`；那里没有数据库时报错退出，不新建空库 |
| `REENG_OCR_MODEL_DIR` | RapidOCR 模型目录（屏幕帧补字） | `~/.cache/reeng/models/rapidocr` |
| `REENG_SPEAKER_MODEL` | CAM++ 声纹模型文件（`.onnx`） | `~/.cache/reeng/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` |
| `REENG_EMBED_MODEL_DIR` | bge-small-zh-v1.5 向量模型目录（也可写在 `config.json` 的 `embedding_model_dir`） | `~/.cache/reeng/models/bge-small-zh-v1.5` |
| `REENG_LLM_API_KEY_FILE` | 本地 LLM 服务的 API key 文件（也可写在 `config.json` 的 `llm_api_key_file`，或直接用 `REENG_LLM_API_KEY`） | `~/.config/reeng/llm_api_key`；没有就不带 key 请求 |
| `SENSEVOICE_MODEL_DIR` | ASR 侧车 `adapters/win_asr/server.py` 的 SenseVoice 模型目录 | `~/.cache/reeng/models/sensevoice-small` |
| `REENG_MCP_TOKEN` | HTTP 网关（`reeng_mcp.py --transport http`、`reeng_ingest.py mcp-serve` / `realtime-serve`）要求的 Bearer token，也可以用 `--token-file` 给；生成和使用方法见 [安装指南第 8 节](docs/install.md#8-让-agent-读-reengmcp) | 这些 HTTP 网关拒绝启动并提示怎么配，听 `127.0.0.1` 时也一样；默认的 stdio 方式不需要 |

`reeng_ingest.py status` 的 `paths` 列出实际用到的数据目录和模型路径，`models_missing` 列出找不到的模型，并在标准错误里提示该设哪个变量。OCR、声纹和向量模型是可选的：缺了时对应步骤（`ocr-enrich`、声纹匹配、`diarize-backfill`、向量检索）跳过、不报错，但命令的标准错误、`logs/ingest.log`、收件箱日志和 `semantic_tick` 日志（`models_missing`）都会写明缺了哪个模型、该设哪个变量。

配置模板按下表复制到本机（`<REENG_DATA>` 指上面的数据目录）：

- `<REENG_DATA>/inbox.json` ← `config/inbox.example.json`
- `<REENG_DATA>/config.json` ← `config/reeng.example.json`；用 Screenpipe 做屏幕来源时，再按 `adapters/screenpipe/config.example.json` 加上 `screen_source`、`sp_exe`、`sp_data_dir`
- `<REENG_DATA>/mcp_gateway.json`、`proactive.json`、`cloudflared-mcp.yml` ← `config/mcp_gateway.example.json`、`config/proactive.example.json`、`config/cloudflared-mcp.example.yml`
- Linux 端 `~/.config/reeng/slack_fallback.json`（权限 `600`）← `config/slack_fallback.example.json`，其中 `remote_data_dir` 填 WIN 上的数据目录

### 升级 WIN 部署（屏幕来源改为可插拔、本机路径改为配置之后）

以下是 **WIN 部署示例**，路径是现有 WIN 部署的位置（也是改动前写在代码里的默认值）。设好后读到的数据目录和模型路径与改动前完全相同。代码副本在 `D:\reeng-data\bin`。部署这一版之前：

1. **为运行计划任务的 Windows 用户设好环境变量。** 改动前这些路径写死在代码里，现在不设就找不到：数据库找不到时命令和计划任务会报错退出，模型找不到时 `status` 会列在 `models_missing` 里。用户级环境变量会被该用户的全部计划任务继承（`ReEng Inbox Pull`（`inbox_pull.py`）、`semantic_tick.py`、`vault_backup.py`、`mcp_gateway.py`、`proactive_digest.py`、`proactive_meeting_watcher.py`、ASR 侧车 `server.py`），设完后注销再登录或重启，让任务计划程序拿到新变量：

   ```bat
   setx REENG_DATA "D:\reeng-data"
   setx REENG_OCR_MODEL_DIR "D:\Models\rapidocr"
   setx REENG_SPEAKER_MODEL "D:\Models\sherpa-onnx\3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
   setx REENG_EMBED_MODEL_DIR "D:\models\embeddings\bge-small-zh-v1.5"
   setx REENG_LLM_API_KEY_FILE "D:\Tools\llama.cpp\api-key.txt"
   setx SENSEVOICE_MODEL_DIR "D:\Models\huggingface\sensevoice-small"
   ```

   | 变量 | 用到它的计划任务和命令 |
   | --- | --- |
   | `REENG_DATA` | 全部计划任务，以及手动运行的 `reeng_ingest.py`、`reeng_mcp.py`、`selftest_overlap.py` |
   | `REENG_OCR_MODEL_DIR` | `inbox_pull.py`（每轮的屏幕帧补字）、`reeng_ingest.py ocr-enrich` |
   | `REENG_SPEAKER_MODEL` | `inbox_pull.py`（录音入库后的声纹）、`semantic_tick.py`（WIN 说话人聚类） |
   | `REENG_EMBED_MODEL_DIR` | `semantic_tick.py`、`mcp_gateway.py`（语义检索）、`reeng_ingest.py vec-index` |
   | `REENG_LLM_API_KEY_FILE` | `semantic_tick.py`（本地 LLM） |
   | `SENSEVOICE_MODEL_DIR` | ASR 侧车 `adapters/win_asr/server.py` |

   以前数据目录不存在时会退回旧目录 `D:\recall-data`，这个兼容已删掉。
2. **在 `D:\reeng-data\config.json` 加上 Screenpipe 来源和它的位置**（改动前 `sp_exe`、`sp_data_dir` 的默认值就是 WIN 的路径，现在默认是 Screenpipe 自己的安装位置）：

   ```json
   "screen_source": "screenpipe",
   "sp_exe": "D:\\Tools\\screenpipe\\bin\\screenpipe.exe",
   "sp_data_dir": "D:\\screenpipe-data"
   ```

   漏了 `screen_source` 不会报错：默认值是 `none`，Screenpipe 的转写、屏幕帧和 UI 事件同步会悄悄停掉，`reeng_ingest.py status` 里会显示 `"screen_source": "none"`。部署后先看这一项。漏了 `sp_exe` 时收件箱日志每轮记一行 `screenpipe transcripts skipped:`，说明找不到 `screenpipe` 程序。
3. **把仓库的 `adapters/screenpipe/` 整个目录复制到 `D:\reeng-data\bin\adapters\screenpipe\`。** 漏了会在每轮同步时明确报错（找不到 `adapters/screenpipe/source.py`）。
4. **旧命令 `sp-sync` 和 `screen-sync` 合成了 `source-sync`**，它不接受旧命令的 `--full`、`--days`、`--no-ui`、`--no-frames`，只跑一轮增量同步。手写的脚本或计划任务如果调用了旧命令要一起改；计划任务 `inbox_pull.py` 和 `semantic_tick.py` 不受影响。收件箱日志的措辞也变了（`sp-sync:` 变为 `screenpipe transcripts:`，`screen-sync:` 变为 `screenpipe screen:`），按旧措辞匹配日志的监控需要跟着改。
5. 时钟自检脚本移到了 `bin\adapters\screenpipe\selftest_overlap.py`，运行时要带 `REENG_DATA`（从正式数据目录的 `config.json` 读 Screenpipe 位置），自己在系统临时目录里建临时库。
6. Linux 端 `~/.config/reeng/slack_fallback.json` 要写 `"remote_data_dir": "D:/reeng-data"`（改动前这是默认值，现在不写会报错）。
7. 部署后运行 `reeng_ingest.py status`：`paths` 里应是上面的路径，`models_missing` 为空，`screen_source` 为 `screenpipe`。

## 文档 / Docs

- [安装指南：依赖、模型、三个平台的常驻运行](docs/install.md)
- [配置参考：config.json 各项与环境变量](docs/configuration.md)
- [常开收件箱 Worker 部署](edge/inbox/README.md)
- [多端采集第一阶段：常开收件箱与时钟对齐](docs/mobile-ingest-phase1.md)
- [云端 MCP 网关接入指南（Grok Bot / 云端 Agent）](docs/cloud-mcp-gateway.md)
- [架构 C 北极星设计：中文办公、多端融合与演进路线图](docs/design/architecture-c-northstar-roadmap.md)
- [L1 / L2 总设计](docs/design/l1-l2-design.md)
- [L1 运行时存储与多端预留规格](docs/design/l1-runtime-storage-multidevice-spec.md)
- [L1 分段引擎规格](docs/design/l1-segmentation-engine-spec.md)
- [ReEng Scout：中国企业首次需求调研轻量便携采集器设计](docs/design/reeng-scout-design.md)
- [`.rcap` v1 便携会话包协议规格（SSOT）](docs/specs/rcap-v1-spec.md)

## 许可 / License

reEng 按 [MIT 许可](LICENSE) 发布。运行时用到的 Python 包、模型和外部程序不随本仓库分发，各有自己的许可，列在 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)；其中 SenseVoiceSmall、CAM++、bge-small-zh-v1.5 和 OCR 模型要自己下载。Screenpipe 不在 MIT 范围内，见上文「屏幕采集」。
