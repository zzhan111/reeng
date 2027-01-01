# 安装指南 / Installation

照这篇文档可以在 Linux、macOS 或 Windows 上从零装好 reEng：先入库一段示例录音并查到它，再让转写服务、收件箱拉取和语义加工常驻运行。每个配置项和环境变量的完整说明在 [配置参考](configuration.md)。

reEng 的核心只需要 Python、FFmpeg 和一个转写模型；声纹、语义向量、屏幕 OCR、本地 LLM、常开收件箱和 MCP 网关都是可选的，缺了只是对应步骤跳过。下文先装必需部分并验证，再按需加可选部分。

代码、日志和数据库里的 **WIN** 指运行 reEng 的那台主机（最早部署在 Windows 上，名字沿用下来），在 Linux 或 macOS 上运行时它也叫 `win`。

## 1. 组成和依赖

### 必装

| 依赖 | 用途 | 怎么装 |
| --- | --- | --- |
| Python 3.10 以上，自带的 `sqlite3` 要支持 FTS5 | 运行全部代码 | Linux 发行版自带；macOS 用 Homebrew 的 Python（系统自带的 3.9 太旧）；Windows 用 python.org 或 winget 的安装包 |
| FFmpeg（`ffmpeg`、`ffprobe`） | 解码录音、读媒体信息 | `apt install ffmpeg` / `brew install ffmpeg` / `winget install Gyan.FFmpeg` |
| Python 包 `numpy` | 入库、声学对齐、向量检索 | `pip install numpy` |
| 转写服务：仓库自带的 ASR 侧车，加 Python 包 `sherpa-onnx av soundfile uvicorn fastapi python-multipart` | 把录音转成文字（入库必需） | 见第 3 步 |
| SenseVoiceSmall 模型（ONNX int8 版） | ASR 侧车用的转写模型 | 见第 3 步 |

入库固定请求 `http://127.0.0.1:8090/v1/audio/transcriptions`（OpenAI 兼容的转写接口）。用仓库自带的 ASR 侧车最简单；也可以换成别的 OpenAI 兼容转写服务，只要它听这个地址。

### 可选

| 部分 | 需要什么 | 缺了会怎样 |
| --- | --- | --- |
| 声纹（区分说话人） | CAM++ 模型文件（用已装的 `sherpa-onnx`） | 入库跳过声纹，日志写 `diarize skipped … (set REENG_SPEAKER_MODEL)` |
| 语义向量检索 | `pip install onnxruntime` 和 bge-small-zh-v1.5 的 ONNX 版 | 关键词检索照常；向量检索和 `vec-index` 不可用，`status` 的 `models_missing` 列出 `embed_model_dir` |
| 屏幕帧 OCR 补字 | `pip install rapidocr onnxruntime`，模型第一次使用时自动下载 | 跳过补字。只有接了屏幕来源（如 Screenpipe）时才有帧可补 |
| 本地 LLM（L2 结构化抽取、L3 记忆） | 一个 OpenAI 兼容的 Chat Completions 服务，例如 llama.cpp 的 `llama-server` | 入库、查询、L1 场景切分照常；L2/L3 任务排队等待（`deferred`），LLM 可用后自动继续 |
| 人名拼音 | `pip install pypinyin` | 人员目录不生成拼音，按拼音查人不可用 |
| Vault 备份的 Parquet 和加密 | `pip install pyarrow cryptography` | 备份改用 gzip 压缩的 JSONL，不加密 |
| 常开收件箱（手机录音自动入库） | Cloudflare 账号、Node.js 20 以上 | 只能手动 `file` 入库；见 [`edge/inbox/README.md`](../edge/inbox/README.md) |
| 屏幕来源 Screenpipe | 自行安装的 Screenpipe（不在 MIT 范围内） | 不采集桌面；见 README「屏幕采集」 |
| 钉钉后台导航（WIN） | Windows 交互会话；`pip install --no-cache-dir -r adapters/win_hand/requirements.txt`；OCR 模型预先放进 `REENG_OCR_MODEL_DIR` | 没有这项能力；reEng 其他部分照常。见 [`adapters/win_hand/README.md`](../adapters/win_hand/README.md) |
| 云端 MCP 网关 | 无额外依赖；公网暴露需要 cloudflared 或 Tailscale | 只能本机用 MCP；见 [云端 MCP 网关接入指南](cloud-mcp-gateway.md) |

每个第三方包、模型和程序的许可见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。

### 模型从哪下载、放在哪里

模型放在下表的默认位置时不用设任何变量。放在别处时，设表里的变量指向它（变量的写法见第 6 步各平台的常驻配置）。

| 模型 | 下载 | 默认位置（`~` 是你的用户目录，Windows 上是 `C:\Users\<你>`） | 变量 |
| --- | --- | --- | --- |
| SenseVoiceSmall（必装） | `model.int8.onnx` 和 `tokens.txt`：<https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17>；或 GitHub 上的整包 `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2`：<https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models>（解压方法见第 3 步；Windows 自带的 `tar.exe` 解不了） | `~/.cache/reeng/models/sensevoice-small/`（目录里直接放这两个文件） | `SENSEVOICE_MODEL_DIR`（目录） |
| CAM++ 声纹 | `3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`：<https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models> | `~/.cache/reeng/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` | `REENG_SPEAKER_MODEL`（文件） |
| bge-small-zh-v1.5 | 官方仓库 <https://huggingface.co/BAAI/bge-small-zh-v1.5> 没有 ONNX 版；用转换好的 <https://huggingface.co/Xenova/bge-small-zh-v1.5> 里的 `onnx/model_quantized.onnx` 和 `vocab.txt` | `~/.cache/reeng/models/bge-small-zh-v1.5/`（目录里直接放 `model_quantized.onnx` 和 `vocab.txt`） | `REENG_EMBED_MODEL_DIR`（目录），或 `config.json` 的 `embedding_model_dir` |
| RapidOCR（PP-OCRv5 mobile） | RapidOCR 第一次补字时自动下载（需要联网），也可以用第 5 步的命令预先下载 | `~/.cache/reeng/models/rapidocr/` | `REENG_OCR_MODEL_DIR`（目录） |
| 本地 LLM | 默认配置写的是 Inkling-2-Mini（<https://huggingface.co/thinkingmachines/Inkling-2-Mini>），可换成任何 OpenAI 兼容服务能加载的模型 | 由你的 LLM 服务自己加载 | `config.json` 的 `llm_url`、`llm_model` |

Hugging Face 连不上时，可以把下文链接里的 `huggingface.co` 换成你能访问的镜像站。

## 2. 装系统依赖、取代码、建 Python 环境

下文假设代码放在 `~/reeng`，数据目录是 `~/reeng-data`。放在别处时，把命令和常驻配置里的路径一起改掉。

**Linux（Debian / Ubuntu）**

```bash
sudo apt update && sudo apt install -y git curl ffmpeg python3 python3-venv
git clone <本仓库地址> ~/reeng
cd ~/reeng
python3 -m venv .venv
. .venv/bin/activate
pip install numpy sherpa-onnx av soundfile uvicorn fastapi python-multipart
```

**macOS**

```bash
brew install git ffmpeg python@3.13
git clone <本仓库地址> ~/reeng
cd ~/reeng
python3.13 -m venv .venv
. .venv/bin/activate
pip install numpy sherpa-onnx av soundfile uvicorn fastapi python-multipart
```

**Windows（PowerShell）**

```powershell
winget install -e --id Git.Git
winget install -e --id Gyan.FFmpeg
winget install -e --id Python.Python.3.13
# 关掉再重新打开 PowerShell，让 PATH 生效
git clone <本仓库地址> $HOME\reeng
cd $HOME\reeng
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1      # 报“禁止运行脚本”时先运行：Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install numpy sherpa-onnx av soundfile uvicorn fastapi python-multipart
```

检查 Python 的 sqlite 是否支持 FTS5（输出 `fts5 ok` 才能继续）：

```bash
python -c "import sqlite3; sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)'); print('fts5 ok')"
```

想先确认代码本身没问题，可以跑全部单元测试（不需要模型和任何外部服务）：`pip install pypinyin` 后在 Linux / macOS 上运行 `.github/scripts/run_tests.sh`，最后一行应是 `18 test files, 0 failed`。

## 3. 下载转写模型并启动 ASR 侧车

下载 SenseVoiceSmall（约 240 MB）和一段示例录音（`zh.wav`，5 秒中文，来自同一个模型仓库）：

**Linux / macOS**

```bash
M=~/.cache/reeng/models
HF=https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main
mkdir -p $M/sensevoice-small
curl -fL -o $M/sensevoice-small/model.int8.onnx $HF/model.int8.onnx
curl -fL -o $M/sensevoice-small/tokens.txt $HF/tokens.txt
curl -fL -o ~/reeng-sample-zh.wav $HF/test_wavs/zh.wav
```

**Windows（PowerShell）**

```powershell
$M = "$HOME\.cache\reeng\models"
$HF = "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
New-Item -ItemType Directory -Force "$M\sensevoice-small" | Out-Null
curl.exe -fL -o "$M\sensevoice-small\model.int8.onnx" "$HF/model.int8.onnx"
curl.exe -fL -o "$M\sensevoice-small\tokens.txt" "$HF/tokens.txt"
curl.exe -fL -o "$HOME\reeng-sample-zh.wav" "$HF/test_wavs/zh.wav"
```

也可以改下 GitHub 上的整包（约 160 MB，里面同样有 `model.int8.onnx`、`tokens.txt` 和 `test_wavs/zh.wav`）。**Windows 不要用系统自带的 `tar.exe` 解 `.tar.bz2`**：它会失败，报 `Can't initialize filter; unable to run program "bzip2 -d"`。用 Python 自带的 `tarfile` 解，三个平台都能用：

```powershell
New-Item -ItemType Directory -Force "$HOME\.cache\reeng\models" | Out-Null
Set-Location "$HOME\.cache\reeng\models"
curl.exe -fL -o sensevoice.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2
python -c "import tarfile; tarfile.open('sensevoice.tar.bz2', 'r:bz2').extractall('.', filter='data')"
Remove-Item -Recurse -Force sensevoice-small -ErrorAction SilentlyContinue
Rename-Item sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17 sensevoice-small
Copy-Item sensevoice-small\test_wavs\zh.wav "$HOME\reeng-sample-zh.wav"
Set-Location "$HOME\reeng"
```

这里的 `python` 要是第 2 步虚拟环境里的（先激活）。较旧的 Python 补丁版本不认 `filter='data'`，报 `TypeError` 时去掉 `, filter='data'` 再运行。

先在前台起一次 ASR 侧车，看它能加载模型（第 6 步再让它常驻）：

```bash
cd ~/reeng && . .venv/bin/activate
python adapters/win_asr/server.py
```

Windows 上：

```powershell
cd $HOME\reeng; .venv\Scripts\Activate.ps1
python adapters\win_asr\server.py
```

看到 `Loaded SenseVoiceSmall ONNX` 和 `Uvicorn running on http://127.0.0.1:8090` 就好了。让它开着，另开一个终端继续。日志里的 `Silero gate off: no silero_gate module on the Python path` 是正常的：静音过滤是可选的，没装时每段录音都转写，见下面。

### 可选：Silero 静音过滤

打开后，侧车转写前先用 Silero VAD 判断有没有人声，没有就直接返回空文字，省掉一次模型推理。它由外部模块 `silero_gate` 提供，本仓库不带（许可情况见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)）。打开步骤：

1. 把 `silero_gate` 装进运行侧车的那个 Python 环境：`pip install` 装它的包，或者把 `silero_gate.py` 所在的目录加进 `PYTHONPATH`。
2. 不要设 `ASR_DISABLE_SILERO_GATE=1`，设了就总是关。
3. 重启侧车。日志应有 `Silero gate on`，`curl http://127.0.0.1:8090/health/gate` 返回模块自己报告的状态，不再是 `{"profile":"disabled","worker_ready":false}`。

模块装了但导入失败（比如它自己缺依赖），或者 `Gate()` 初始化出错（比如找不到它的模型文件）时，侧车照样启动、每段都转写，日志写 `Silero gate off: silero_gate is there but cannot be imported (…)` 或 `Silero gate off: silero_gate.Gate() failed to initialize (…)`，括号里是出错原因。

侧车对这个模块的要求：`silero_gate.Gate()` 不带参数就能构造；`gate.test(samples)` 接 16 kHz 单声道 float32 数组，没有人声时返回 `"rejected"`，否则返回别的状态字符串；还要有 `gate.lock`（可以 `with` 的锁）、`gate.start()`（启动时预热）、`gate.close()`（退出时调用）和 `gate.health()`（返回 `/health/gate` 的 JSON 字典）。

## 4. 建数据目录、入库示例录音、查询

`REENG_DATA` 是数据目录，里面放数据库 `reeng.db`、`config.json`、录音原件 `media/` 和日志 `logs/`。**每条 reEng 命令和每个常驻任务都要带着这个变量运行**：没设时默认目录是 `~/reeng-data`，但那里还没有数据库时命令会报错退出，不会悄悄新建空库。

**Linux / macOS**

```bash
cd ~/reeng && . .venv/bin/activate
export REENG_DATA=~/reeng-data
mkdir -p $REENG_DATA
cp config/reeng.example.json $REENG_DATA/config.json
curl -s http://127.0.0.1:8090/health; echo                   # 转写服务在不在

python core/ingest/reeng_ingest.py file ~/reeng-sample-zh.wav --hint "2026-12-27 10:00"
python core/ingest/reeng_ingest.py query days
python core/ingest/reeng_ingest.py query timeline 2026-12-27T09:59 2026-12-27T10:01
python core/ingest/reeng_ingest.py query search 开放时间
python core/ingest/reeng_ingest.py status
```

**Windows（PowerShell）**

Windows PowerShell 5.1 默认不按 UTF-8 处理中文：控制台按系统代码页（中文 Windows 上通常是 GBK）显示，Python 的输出和 `query search 开放时间` 这样的中文参数会乱码。每个新开的 PowerShell 窗口先运行下面开头的两行。把命令存成 `.ps1` 脚本时，用**带 BOM 的 UTF-8** 保存：PowerShell 5.1 会把没有 BOM 的 `.ps1` 按系统 ANSI 代码页读，脚本里的中文字符串会坏掉（PowerShell 7 没有这个问题）。

```powershell
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
cd $HOME\reeng; .venv\Scripts\Activate.ps1
$env:REENG_DATA = "$HOME\reeng-data"
New-Item -ItemType Directory -Force $env:REENG_DATA | Out-Null
Copy-Item config\reeng.example.json "$env:REENG_DATA\config.json"
curl.exe -s http://127.0.0.1:8090/health

python core\ingest\reeng_ingest.py file "$HOME\reeng-sample-zh.wav" --hint "2026-12-27 10:00"
python core\ingest\reeng_ingest.py query days
python core\ingest\reeng_ingest.py query timeline 2026-12-27T09:59 2026-12-27T10:01
python core\ingest\reeng_ingest.py query search 开放时间
python core\ingest\reeng_ingest.py status
```

应该看到：

- `file` 最后一行是 `RESULT {"media_id": "med_…", "start_utc": "2026-12-27T02:00:00.000+00:00", …, "lines": 1, …}`。前面一行 `diarize skipped … (set REENG_SPEAKER_MODEL)` 是正常的：还没装可选的声纹模型。
- `query days` 列出 `2026-12-27` 这一天，`media_count` 为 1。
- `query timeline` 和 `query search` 都输出 `2026-12-27 10:00:00.729  iphone:mic  [med_…] 开放时间早上9点至下午5点。`
- `status` 的 `paths.data_root` 是你的数据目录；`models_missing` 列出还没装的可选模型，标准错误里有对应的 `warning: … set REENG_…`。

关于 `--hint`：录音的开始时间优先取文件里记录的录音时间（iPhone 语音备忘录的 `.m4a` 有）。WAV 之类不带录音时间的文件必须用 `--hint` 给开始时间，否则报 `no recording time in the file and no upload time`。`--hint` 按 `config.json` 的 `display_utc_offset_min` 指定的时区理解（默认 UTC+8），写法如 `"2026-12-27 10:00"`、`"12-27 15:30"`、`"15:30"`。查询命令里的时间也按这个时区理解，输出也用这个时区。你在别的时区时，先把 `config.json` 的 `display_utc_offset_min` 和 `display_tz_label` 改掉（见 [配置参考](configuration.md#时间与时钟)）。

不知道录音什么时候开始时，也可以用 `--upload-ms <上传时间的 UTC 毫秒>` 代替 `--hint`，例如 Linux / macOS 上 `--upload-ms "$(python -c 'import time; print(int(time.time()*1000))')"`，Windows 上 `--upload-ms ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())`。这时开始时间按“上传时间减时长”估算，时间线里标 `⚠️ ESTIMATED:upload_minus_duration`。

**实测情况。** Linux 和 macOS 上，本节和第 2、3 步原样实测过。Windows 上，用户在一台 Windows 实机上用隔离的全新 HOME 和 `REENG_DATA` 跑通了同样的流程：建虚拟环境、装依赖、FTS5 检查通过、前台起 ASR 侧车、设 `REENG_DATA` 并复制配置、入库示例音频、`query days` / 时间线 / `query search` 都查到它；中文乱码和 `tar.exe` 解不了整包这两条，就是在那台机器上发现的。实机上和本文写法不同的地方：模型用的是 GitHub 整包加 Python `tarfile` 解压（上面的备选写法），入库用的是 `--upload-ms`，Python 是 3.14。本文主线的 winget 安装、Hugging Face 逐个下载文件和 `--hint` 写法没有在 Windows 实机上测过。

入库时会先用 SNTP（UDP 123 端口）测一次本机时钟；连不上时日志记 `clock: … failed`，入库照常进行。

## 5. 加装可选部分

都在 `~/reeng` 的虚拟环境里运行。模型放在默认位置，不用设变量。Windows 上把 `~/.cache/reeng/models` 换成 `$HOME\.cache\reeng\models`，`curl` 换成 `curl.exe`，`mkdir -p` 换成 `New-Item -ItemType Directory -Force`。

**声纹（CAM++）**

```bash
mkdir -p ~/.cache/reeng/models
curl -fL -o ~/.cache/reeng/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx \
  https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx
python core/ingest/reeng_ingest.py diarize-backfill      # 给已入库的录音补做声纹
```

**语义向量（bge-small-zh-v1.5）**

```bash
pip install onnxruntime
B=~/.cache/reeng/models/bge-small-zh-v1.5
XB=https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/main
mkdir -p $B
curl -fL -o $B/model_quantized.onnx $XB/onnx/model_quantized.onnx
curl -fL -o $B/vocab.txt $XB/vocab.txt
python core/ingest/reeng_ingest.py vec-index             # 给已有内容建向量；之后语义加工每轮自动补
python core/ingest/reeng_ingest.py vec-status            # model_ready 应为 true
```

**屏幕帧 OCR（RapidOCR）**：只在接了屏幕来源时有用。装好后第一次补字时自动下载模型；想预先下载（例如之后会断网），运行第二条命令：

```bash
pip install rapidocr onnxruntime
python -c "import sys; sys.path.insert(0, 'core/ingest'); import reeng_ocr as o; o.RapidOCREngine(model_dir=o.DEFAULT_MODEL_DIR)._ensure_engine()"
```

**人名拼音和 Vault 备份**：`pip install pypinyin pyarrow cryptography`。

**本地 LLM**（没有实测过）：起一个 OpenAI 兼容的 Chat Completions 服务，默认地址 `http://127.0.0.1:8080/v1/chat/completions`。用 llama.cpp 时大致是：

```bash
llama-server -m <模型>.gguf --host 127.0.0.1 --port 8080 --api-key-file ~/.config/reeng/llm_api_key
```

服务要求 API key 时，把 key 单独写进 `~/.config/reeng/llm_api_key`（reEng 默认读这个文件，也可以用 `REENG_LLM_API_KEY_FILE` 指到别处）：

```bash
mkdir -p ~/.config/reeng
python -c "import secrets; print(secrets.token_hex(32))" > ~/.config/reeng/llm_api_key   # 或者写入服务给你的 key
chmod 600 ~/.config/reeng/llm_api_key
```

地址或模型名不同时，在 `config.json` **顶层**加 `llm_url` 和 `llm_model`（语义加工只读顶层；`model_profiles` 只在重算时用，见 [配置参考](configuration.md#本地-llm语义加工-l2l3)）。没有 LLM 时一切照常，L2/L3 任务等着。

装完后再运行一次 `python core/ingest/reeng_ingest.py status`，`models_missing` 里应只剩没装的部分。

## 6. 常驻运行

常驻的有三样，另外两样按需：

| 任务 | 运行方式 | 不需要时 |
| --- | --- | --- |
| ASR 侧车 `adapters/win_asr/server.py` | 一直运行 | 入库和收件箱都要它 |
| 收件箱拉取 `adapters/cf_inbox/inbox_pull.py` | 每 5 分钟一轮，轮次不重叠 | 没部署收件箱时不装：没有 `inbox.json` 时每轮记 `inbox: no …/inbox.json` 并以失败结束 |
| 语义加工 `adapters/win_scheduler/semantic_tick.py` | 每 10 分钟一轮 | — |
| 每日 Vault 备份 `adapters/win_scheduler/vault_backup.py`（可选） | 每天一次 | — |
| 云端 MCP 网关 `adapters/win_scheduler/mcp_gateway.py`（可选） | 一直运行 | 先读 [安全建议](cloud-mcp-gateway.md#5-安全建议)，再按需开 |

先停掉第 3 步在前台开的 ASR 侧车（Ctrl+C），避免端口冲突。每轮的结果写在 `<REENG_DATA>/logs/`：`ingest.log`（入库和收件箱）、`semantic_tick.log`、`vault_backup.log`、`mcp_gateway.log`。日志只记数字和状态，不记转写原文。

### Linux：systemd 用户服务

以下在 Debian 13 上实测过。单元文件里的 `%h` 是你的用户目录；代码不在 `~/reeng` 或数据不在 `~/reeng-data` 时改掉对应路径。模型不在默认位置时，在每个单元的 `[Service]` 里加一行 `Environment=REENG_SPEAKER_MODEL=…` 之类。

```bash
mkdir -p ~/.config/systemd/user

cat > ~/.config/systemd/user/reeng-asr.service <<'EOF'
[Unit]
Description=reEng ASR sidecar (SenseVoiceSmall)

[Service]
ExecStart=%h/reeng/.venv/bin/python %h/reeng/adapters/win_asr/server.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF

cat > ~/.config/systemd/user/reeng-inbox-pull.service <<'EOF'
[Unit]
Description=reEng inbox pull (one round)
After=reeng-asr.service

[Service]
Type=oneshot
Environment=REENG_DATA=%h/reeng-data
ExecStart=%h/reeng/.venv/bin/python %h/reeng/adapters/cf_inbox/inbox_pull.py --verbose
EOF

cat > ~/.config/systemd/user/reeng-inbox-pull.timer <<'EOF'
[Unit]
Description=reEng inbox pull every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF

cat > ~/.config/systemd/user/reeng-semantic.service <<'EOF'
[Unit]
Description=reEng semantic tick (one round)

[Service]
Type=oneshot
Nice=10
Environment=REENG_DATA=%h/reeng-data
ExecStart=%h/reeng/.venv/bin/python %h/reeng/adapters/win_scheduler/semantic_tick.py --verbose
EOF

cat > ~/.config/systemd/user/reeng-semantic.timer <<'EOF'
[Unit]
Description=reEng semantic tick every 10 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now reeng-asr.service reeng-inbox-pull.timer reeng-semantic.timer
sudo loginctl enable-linger "$USER"      # 不登录也运行、开机自启
```

没部署收件箱时，最后的 `enable` 去掉 `reeng-inbox-pull.timer`。

检查：

```bash
systemctl --user list-timers 'reeng-*'                 # 两个定时器和下次运行时间
systemctl --user start reeng-semantic.service          # 立刻跑一轮语义加工（不用等 10 分钟）
systemctl --user status reeng-asr reeng-semantic reeng-inbox-pull --no-pager
tail -n 3 ~/reeng-data/logs/semantic_tick.log ~/reeng-data/logs/ingest.log
```

刚启用时定时器会立刻跑第一轮，这时 ASR 侧车可能还在加载模型，收件箱那一轮会记 `inbox: <n> waiting, but SenseVoice is not up yet; next round`，下一轮自动处理；想马上处理就运行 `systemctl --user start reeng-inbox-pull.service`。正常时 `reeng-asr` 是 `active (running)`；`reeng-semantic` 跑完是 `inactive (dead)`、结果 `status=0/SUCCESS`，`semantic_tick.log` 新增一行 `{"ok": true, …}`；`reeng-inbox-pull` 有新录音时 `ingest.log` 记 `inbox: <id> ingest: N lines, …`，没有时 `status` 里是 `nothing to do`。`--verbose` 让每轮的结果也进 systemd 日志，`journalctl --user -u reeng-semantic` 能看到（发行版没开 journald 持久化时用 `systemctl --user status` 看最近几行）。

可选的每日备份和 MCP 网关（网关要先按 [云端 MCP 网关接入指南](cloud-mcp-gateway.md) 准备好 `mcp_gateway.json`）：

```bash
cat > ~/.config/systemd/user/reeng-vault.service <<'EOF'
[Unit]
Description=reEng daily vault backup

[Service]
Type=oneshot
Environment=REENG_DATA=%h/reeng-data
ExecStart=%h/reeng/.venv/bin/python %h/reeng/adapters/win_scheduler/vault_backup.py
EOF

cat > ~/.config/systemd/user/reeng-vault.timer <<'EOF'
[Unit]
Description=reEng daily vault backup at 03:30

[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

cat > ~/.config/systemd/user/reeng-mcp-gateway.service <<'EOF'
[Unit]
Description=reEng cloud MCP gateway (read-only, 127.0.0.1:8766)

[Service]
Environment=REENG_DATA=%h/reeng-data
ExecStart=%h/reeng/.venv/bin/python %h/reeng/adapters/win_scheduler/mcp_gateway.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now reeng-vault.timer reeng-mcp-gateway.service
```

停用：`systemctl --user disable --now reeng-asr.service reeng-inbox-pull.timer reeng-semantic.timer`。

### macOS：launchd

以下在 macOS 27（Apple Silicon，zsh）上实测过。每个任务一个 `~/Library/LaunchAgents/` 里的 plist，登录后运行。launchd 不展开 `~`，所以下面用 `$HOME` 在写文件时展开成完整路径（注意 `<<EOF` 没加引号）。launchd 给任务的 `PATH` 很短，找不到 Homebrew 装的 `ffmpeg`，所以 plist 里把 `/opt/homebrew/bin` 加进 `PATH`（Intel Mac 上是 `/usr/local/bin`）。

```bash
mkdir -p ~/Library/LaunchAgents ~/reeng-data/logs
PY="$HOME/reeng/.venv/bin/python"
ENVS="<key>REENG_DATA</key><string>$HOME/reeng-data</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>"

cat > ~/Library/LaunchAgents/com.reeng.asr.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.reeng.asr</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$HOME/reeng/adapters/win_asr/server.py</string></array>
  <key>EnvironmentVariables</key><dict>
    $ENVS
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/reeng-data/logs/launchd-asr.log</string>
  <key>StandardErrorPath</key><string>$HOME/reeng-data/logs/launchd-asr.log</string>
</dict></plist>
EOF

cat > ~/Library/LaunchAgents/com.reeng.inbox-pull.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.reeng.inbox-pull</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$HOME/reeng/adapters/cf_inbox/inbox_pull.py</string></array>
  <key>EnvironmentVariables</key><dict>
    $ENVS
  </dict>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$HOME/reeng-data/logs/launchd-inbox-pull.log</string>
  <key>StandardErrorPath</key><string>$HOME/reeng-data/logs/launchd-inbox-pull.log</string>
</dict></plist>
EOF

cat > ~/Library/LaunchAgents/com.reeng.semantic.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.reeng.semantic</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$HOME/reeng/adapters/win_scheduler/semantic_tick.py</string></array>
  <key>EnvironmentVariables</key><dict>
    $ENVS
  </dict>
  <key>StartInterval</key><integer>600</integer>
  <key>RunAtLoad</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$HOME/reeng-data/logs/launchd-semantic.log</string>
  <key>StandardErrorPath</key><string>$HOME/reeng-data/logs/launchd-semantic.log</string>
</dict></plist>
EOF

for j in asr inbox-pull semantic; do
  plutil -lint ~/Library/LaunchAgents/com.reeng.$j.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.reeng.$j.plist
done
```

没部署收件箱时，`for` 那一行去掉 `inbox-pull`。检查：

```bash
launchctl print gui/$(id -u)/com.reeng.asr | grep -E 'state|last exit'
launchctl kickstart gui/$(id -u)/com.reeng.semantic      # 立刻跑一轮语义加工（不等它跑完就返回）
sleep 10
launchctl print gui/$(id -u)/com.reeng.semantic | grep -E 'runs|last exit'   # last exit code = 0
tail -n 3 ~/reeng-data/logs/semantic_tick.log ~/reeng-data/logs/ingest.log ~/reeng-data/logs/launchd-*.log
```

刚加载时两个定时任务会立刻跑一轮，ASR 侧车可能还没加载完模型，收件箱那一轮会记 `SenseVoice is not up yet; next round`，下一轮自动处理（想马上处理就 `launchctl kickstart gui/$(id -u)/com.reeng.inbox-pull`）。改了 plist 后先 `launchctl bootout gui/$(id -u)/com.reeng.<名字>`，等几秒再重新 `bootstrap`；马上 `bootstrap` 可能报 `Bootstrap failed: 5: Input/output error`，等一下重试即可。每日备份和 MCP 网关照同样的格式各写一个：备份用 `StartCalendarInterval`（`<dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>30</integer></dict>`）运行 `vault_backup.py`，网关用 `RunAtLoad` + `KeepAlive` 运行 `mcp_gateway.py`，Label 用 `com.reeng.mcp-gateway`。Mac 睡眠时 launchd 不运行定时任务，醒来后接着跑。

### Windows：计划任务

**实测情况。** 语义加工任务用户在 Windows 实机上测过：用隔离的全新 HOME 和 `REENG_DATA`，像下面这样用 `[Environment]::SetEnvironmentVariable` 设用户变量，用 `Register-ScheduledTask` 注册 `pythonw.exe` 运行 `semantic_tick.py`，每 10 分钟重复一次，再用 `Start-ScheduledTask` 跑一轮：`LastTaskResult` 为 `0`，`semantic_tick.log` 是 `"ok": true`，之后 `Unregister-ScheduledTask` 能干净删除任务。其余部分没有在 Windows 实机上测过，包括 ASR 启动文件、收件箱拉取、备份、网关几个任务，以及运行时限和电池选项。PowerShell 语法和路径引号用 PowerShell 7 检查过，ASR 启动文件在 Linux 上模拟 `pythonw.exe`（没有控制台）验证过。现有的 WIN 部署也用计划任务运行这几个脚本（收件箱拉取、语义加工、备份、网关的任务名和下面相同），但代码副本放在数据目录的 `bin\` 下，和这里从仓库目录运行不同。任务在你登录期间运行，用 `pythonw.exe`，所以不弹控制台窗口。

**ASR 侧车不能直接用 `pythonw.exe` 启动。** `pythonw.exe` 没有控制台，`sys.stdout` 和 `sys.stderr` 都是 `None`；侧车用的 uvicorn 配置日志时要检查它们，启动即退出（`ValueError: Unable to configure formatter 'default'`，因为 `'NoneType' object has no attribute 'isatty'`），而且错误信息也没地方显示。下面第 2 步先写一个很短的启动文件 `asr_launcher.pyw`：它把输出接到日志文件 `<数据目录>\logs\asr.log`，再运行侧车。其他脚本不受影响（它们自己写日志文件），可以直接用 `pythonw.exe`。

1. 设用户级环境变量（计划任务会继承它们），设完**注销再登录**，任务计划程序才拿得到：

   ```powershell
   [Environment]::SetEnvironmentVariable("REENG_DATA", "$HOME\reeng-data", "User")
   ```

   模型不在默认位置时，同样设 `SENSEVOICE_MODEL_DIR`、`REENG_SPEAKER_MODEL`、`REENG_EMBED_MODEL_DIR`、`REENG_OCR_MODEL_DIR`。

2. 用你自己的账号打开“以管理员身份运行”的 PowerShell（Windows 10 / 11 自带的 Windows PowerShell 5.1 即可），写 ASR 启动文件并建任务。路径里有空格也没关系：

   ```powershell
   $R = "$HOME\reeng"
   $D = "$HOME\reeng-data"
   $PYW = "$R\.venv\Scripts\pythonw.exe"
   New-Item -ItemType Directory -Force "$D\logs" | Out-Null

   # ASR 侧车的启动文件：把输出接到 logs\asr.log，再运行 server.py
   @"
   import runpy, sys
   log = open(r"$D\logs\asr.log", "a", encoding="utf-8", buffering=1)
   sys.stdout = sys.stderr = log
   runpy.run_path(r"$R\adapters\win_asr\server.py", run_name="__main__")
   "@ | Set-Content -Encoding utf8 "$D\asr_launcher.pyw"

   # 不限运行时长（默认 72 小时后会被停掉；ASR 和网关要一直运行），错过的轮次开机后补跑，用电池时也运行，上一轮没跑完就不另起一轮
   $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable `
       -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
   $logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
   function Every($min) { New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $min) }
   function Run($script) { New-ScheduledTaskAction -Execute $PYW -Argument "`"$script`"" -WorkingDirectory $R }

   Register-ScheduledTask -Force -TaskName "ReEng ASR" -Trigger $logon -Settings $settings -Action (Run "$D\asr_launcher.pyw")
   Register-ScheduledTask -Force -TaskName "ReEng Inbox Pull" -Trigger (Every 5) -Settings $settings -Action (Run "$R\adapters\cf_inbox\inbox_pull.py")
   Register-ScheduledTask -Force -TaskName "ReEng Semantic Worker" -Trigger (Every 10) -Settings $settings -Action (Run "$R\adapters\win_scheduler\semantic_tick.py")
   # 可选：
   Register-ScheduledTask -Force -TaskName "ReEng Daily Vault" -Trigger (New-ScheduledTaskTrigger -Daily -At 03:30) -Settings $settings -Action (Run "$R\adapters\win_scheduler\vault_backup.py")
   Register-ScheduledTask -Force -TaskName "ReEng Cloud MCP Gateway" -Trigger $logon -Settings $settings -Action (Run "$R\adapters\win_scheduler\mcp_gateway.py")
   ```

   没部署收件箱时不建 `ReEng Inbox Pull`。`-Once` 加 `-RepetitionInterval` 不写 `-RepetitionDuration`，在 Windows 10 / 11 上就是无限重复。

3. 立刻跑一次并检查：

   ```powershell
   Start-ScheduledTask -TaskName "ReEng ASR"
   Start-Sleep 15
   curl.exe -s http://127.0.0.1:8090/health
   Get-Content "$HOME\reeng-data\logs\asr.log" -Tail 3
   Start-ScheduledTask -TaskName "ReEng Semantic Worker"
   Start-Sleep 10
   Get-ScheduledTaskInfo -TaskName "ReEng Semantic Worker" | Select-Object LastRunTime, LastTaskResult
   Get-Content "$HOME\reeng-data\logs\semantic_tick.log" -Tail 3
   ```

   `health` 返回 `{"status":"ok",…}`，`asr.log` 最后是 `Uvicorn running on http://127.0.0.1:8090`。`LastTaskResult` 为 `0` 表示上一轮成功；一直运行的 ASR 和网关显示 `267009`（正在运行）。ASR 起不来时先看 `asr.log`。停用：`Disable-ScheduledTask -TaskName "<任务名>"`；删除：`Unregister-ScheduledTask -TaskName "<任务名>" -Confirm:$false`。

## 7. 常开收件箱

让手机录音自动进来：部署 Cloudflare Worker，在本机写 `<REENG_DATA>/inbox.json`，再启用上一步的收件箱拉取。完整步骤（含不登录 Cloudflare 的本地试运行、`wrangler secret put` 设钥匙、轮换钥匙）见 [`edge/inbox/README.md`](../edge/inbox/README.md)。

## 8. 让 Agent 读 reEng（MCP）

本机的 Agent（Amp、Claude Desktop 等支持 MCP 的客户端）用 stdio 方式启动 MCP Server，不开任何端口。在客户端的 MCP 配置里加一项（路径换成你的完整路径；Windows 上 `command` 是 `C:\\Users\\<你>\\reeng\\.venv\\Scripts\\python.exe`）：

```json
{
  "mcpServers": {
    "reeng": {
      "command": "/home/<你>/reeng/.venv/bin/python",
      "args": ["/home/<你>/reeng/core/gateway/reeng_mcp.py"],
      "env": {"REENG_DATA": "/home/<你>/reeng-data"}
    }
  }
}
```

### 用 HTTP 方式（必须配 token）

客户端不能自己起进程、要连一个地址时，用 `--transport http`（Streamable HTTP，地址 `/mcp`）。这种方式**必须配 token**，本机地址也一样：隧道和反向代理会把外面的请求变成本机请求。没配 token 时它拒绝启动，并在错误信息里说明怎么配。

生成一个随机 token 存进只有自己能读的文件，再启动：

```bash
cd ~/reeng && . .venv/bin/activate && export REENG_DATA=~/reeng-data
mkdir -p ~/.config/reeng
python -c "import secrets; print(secrets.token_hex(32))" > ~/.config/reeng/mcp_token
chmod 600 ~/.config/reeng/mcp_token
python core/gateway/reeng_mcp.py --transport http --token-file ~/.config/reeng/mcp_token
```

默认听 `127.0.0.1:8766`，用 `--host`、`--port` 改。token 也可以放在环境变量 `REENG_MCP_TOKEN` 里，或用 `--token <token>` 直接给（命令行参数会出现在进程列表里，优先用文件）。`--token-file` 也认 `mcp_gateway.json` 那样的 JSON（读 `mcp_token` 键）。

客户端每个请求都要带 `Authorization: Bearer <token>`（或 `X-API-Key: <token>`），不带或带错返回 `401`。在另一个终端检查：

```bash
curl -s -X POST http://127.0.0.1:8766/mcp -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $(cat ~/.config/reeng/mcp_token)" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

返回工具列表就通了。不要把 token 贴进聊天、截图或提交里；泄露了就重新生成文件、重启服务，旧 token 立即失效。

默认是 `local` 画像、只读。要给云端 Agent（Grok、claude.ai 等）用，见 [云端 MCP 网关接入指南](cloud-mcp-gateway.md)，并先读其中的 [安全建议](cloud-mcp-gateway.md#5-安全建议)：公网上只有 token 一道锁，建议只在本机或私有网络开放。

## 9. 已知限制

- **转写服务地址固定。** 入库总是请求 `http://127.0.0.1:8090`；ASR 侧车的 `ASR_HOST`、`ASR_PORT` 只改侧车自己听哪里，改了端口入库就找不到它。转写服务必须和 reEng 在同一台机器上、听 8090 端口。
- **会议检测和 Windows 通知只在 Windows 上工作。** `proactive_meeting_watcher.py` 读的是 Windows 前台窗口；Linux 上可以用 `proactive.json` 的 `linux_notify`（`notify-send`），macOS 上没有系统通知渠道，用 `webhooks`（Bark、钉钉、飞书、Slack 等）。
- **Slack 备用搬运只能送到 Windows 主机。** `memo_push.py` 在另一台 Linux 机器上运行，经 SSH 调用远端的 `.venv/Scripts/python.exe`，所以 reEng 主机必须是 Windows。主路线（常开收件箱）没有这个限制。
- **Screenpipe 屏幕来源只在 Windows 上验证过。** 适配器本身不依赖平台，但在 Linux 和 macOS 上没有实测；按 WIN 麦克风对齐手机录音的步骤也依赖它提供的麦克风录音。
- **Hyprland 窗口传感器只用于 Hyprland 桌面（Linux）。** 用 `--push-url` 推送到网关时要带 token（`--token-file <文件>`，或环境变量 `REENG_MCP_TOKEN`），网关要用 `realtime-serve --allow-write` 启动；没有 token 时传感器拒绝启动（退出码 2），网关回 `401`（token 不对）或 `403`（网关只读）时不再重试，以退出码 3 退出。`http://` 推送时 token 是明文，只在 Tailscale、WireGuard 等加密网络里推送。
- **语义加工只在 Windows 上自动降低进程优先级。** 其他系统上由服务配置来降（上文 systemd 单元的 `Nice=10`、plist 的 `Nice`），功能不受影响。
- **没设 `REENG_DATA` 时不会自动建库。** 这是有意的保护：防止漏设变量后在默认目录里新建一个空库，让旧数据像是消失了。第一次安装时设好变量，或者把数据放在别处并设变量指过去。
- **`config.json` 的 `reference_clock` 只在第一次建库时生效。**

## 10. 排错

| 现象 | 原因和办法 |
| --- | --- |
| `ReEng database not found: …/reeng-data/reeng.db. REENG_DATA is not set` | 这个进程没有 `REENG_DATA`。命令行里 `export REENG_DATA=…`；常驻任务在单元文件、plist 或 Windows 用户环境变量里设（Windows 设完要注销再登录） |
| `no recording time in the file and no upload time` | 文件里没有录音时间，加 `--hint "YYYY-MM-DD HH:MM"`，或 `--upload-ms <UTC 毫秒>`（开始时间按上传时间估算） |
| 入库卡住或报连接被拒（`Connection refused`、`urlopen error`） | ASR 侧车没起来：`curl http://127.0.0.1:8090/health` 检查；看侧车的日志或 `systemctl --user status reeng-asr` |
| `query search` 的中文参数或输出在 Windows 上乱码 | PowerShell 5.1 没按 UTF-8 处理：先运行 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8` 和 `$env:PYTHONUTF8 = "1"`；存成 `.ps1` 时用带 BOM 的 UTF-8 |
| Windows 上 `tar` 解 `.tar.bz2` 报 `unable to run program "bzip2 -d"` | 系统自带的 `tar.exe` 不支持，改用 Python `tarfile`（见第 3 步） |
| 侧车日志 `Silero gate off: …` | 静音过滤没开，转写照常。要开见第 3 步的「可选：Silero 静音过滤」 |
| `reeng_mcp.py --transport http` 报 `needs a Bearer token and none is configured` | 没配 token，按第 8 节「用 HTTP 方式」生成并用 `--token-file` 给它；本机 Agent 可以改用默认的 stdio 方式 |
| `reeng_ingest.py mcp-serve` / `realtime-serve` 报 `the gateway needs a Bearer token and none is configured` | 同上，没配 token；听 `127.0.0.1` 时也要配。用 `--token-file` 或 `REENG_MCP_TOKEN` 给它 |
| 侧车启动报 `Model file not found … (set SENSEVOICE_MODEL_DIR)` | 模型不在默认目录，或目录里缺 `model.int8.onnx` / `tokens.txt` |
| `inbox: no …/inbox.json` | 没部署收件箱却启用了收件箱拉取，停用它；或按第 7 步写 `inbox.json` |
| `inbox: <n> waiting, but SenseVoice is not up yet; next round` | 收件箱有录音，但 ASR 侧车没在运行；起好后下一轮自动处理 |
| `inbox: ocr-enrich skipped: RapidOCR is not installed …` | 没装可选的 OCR，可以忽略；不接屏幕来源时 OCR 没有可补的帧 |
| `semantic_tick.log` 里 `models_missing` 不为空、`worker_deferred` 大于 0 | 可选模型没装、LLM 服务不在；对应步骤跳过或等待，其余照常 |
| `fts5 ok` 那条检查报 `no such module: fts5` | 这个 Python 的 sqlite 没编进 FTS5，换用发行版或 Homebrew、python.org 的 Python |
