# 第三方说明 / Third-party notices

reEng 本体的代码按 [MIT 许可](LICENSE) 发布。下面列出 reEng 运行时会用到、但**不属于** reEng、也**不随本仓库分发**的第三方软件和模型。它们各有自己的许可，MIT 不覆盖它们；安装或下载它们时，你要遵守它们各自的许可。

本仓库不带任何第三方包、模型文件或程序：Python 包由你用 `pip` 安装，模型文件和外部程序由你自己下载。仓库里唯一参考了第三方代码的地方见文末「仓库内参考第三方代码的部分」。

许可名称按包或模型自己声明的写法记录（Python 包读的是 PyPI 上最新发布的 wheel 元数据，2026-12-27 核对）。本仓库不锁定版本；你装的版本如果不同，以那个版本自己声明的许可为准。

## Python 包

| 包 | reEng 用它做什么 | 必需 / 可选 | 许可 | 来源 |
| --- | --- | --- | --- | --- |
| numpy | 录音入库的声学对齐、向量检索、测试 | 必需 | BSD-3-Clause（另含 0BSD、MIT、Zlib、CC0-1.0 的内置组件） | <https://github.com/numpy/numpy> |
| pypinyin | 人名表的拼音（`core/semantic/people_sync.py`） | 可选 | MIT | <https://github.com/mozillazg/python-pinyin> |
| sherpa-onnx | ASR 侧车跑 SenseVoiceSmall、CAM++ 声纹 | 可选 | Apache-2.0 | <https://github.com/k2-fsa/sherpa-onnx> |
| onnxruntime | bge-small-zh-v1.5 向量、RapidOCR 推理 | 可选 | MIT（包内另附 `ThirdPartyNotices.txt`） | <https://github.com/microsoft/onnxruntime> |
| rapidocr | 屏幕帧补字（OCR） | 可选 | Apache-2.0 | <https://github.com/RapidAI/RapidOCR> |
| rapidocr_onnxruntime | 旧版 RapidOCR，没有 `rapidocr` 时的后备 | 可选 | Apache-2.0 | <https://github.com/RapidAI/RapidOCR> |
| pyarrow | Sovereign Vault 导出 Parquet | 可选 | Apache-2.0 | <https://github.com/apache/arrow> |
| cryptography | Sovereign Vault 加密（AES-GCM） | 可选 | Apache-2.0 OR BSD-3-Clause | <https://github.com/pyca/cryptography> |
| fastapi | ASR 侧车的 HTTP 服务 | ASR 侧车需要 | MIT | <https://github.com/fastapi/fastapi> |
| uvicorn | ASR 侧车的 HTTP 服务器 | ASR 侧车需要 | BSD-3-Clause | <https://github.com/Kludex/uvicorn> |
| python-multipart | ASR 侧车接收上传文件（FastAPI 需要它解析表单） | ASR 侧车需要 | Apache-2.0 | <https://github.com/Kludex/python-multipart> |
| av（PyAV） | ASR 侧车解码音频 | ASR 侧车需要 | BSD-3-Clause | <https://github.com/PyAV-Org/PyAV> |
| soundfile | ASR 侧车读写音频 | ASR 侧车需要 | BSD-3-Clause | <https://github.com/bastibe/python-soundfile> |

两个包的预编译 wheel 里自带了别的许可的原生库，只在你自己安装时下载：

- **av**：Linux wheel 自带 FFmpeg 库，并链接了 libx264、libx265 等 GPL 许可的编码库。
- **soundfile**：wheel 自带 libsndfile（LGPL-2.1），包内 `licensing/license_notes.md` 列了它链接的其他库。

## 模型（都不随仓库分发，需要自己下载）

| 模型 | reEng 用它做什么 | 许可 | 来源 | 放在哪里 |
| --- | --- | --- | --- | --- |
| SenseVoiceSmall | ASR 侧车的语音转写 | FunASR Model License v1.1（允许商用；要求注明来源和作者，并保留 SenseVoiceSmall 的名字） | 原始模型 <https://huggingface.co/FunAudioLLM/SenseVoiceSmall>；ONNX 版（`model.int8.onnx`、`tokens.txt`）<https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17>，或 <https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models> 的整包。安装指南用的示例录音 `test_wavs/zh.wav` 也来自这个 ONNX 仓库 | `SENSEVOICE_MODEL_DIR` |
| CAM++（`3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`） | 声纹（说话人区分） | Apache-2.0 | 原始模型 <https://www.modelscope.cn/models/iic/speech_campplus_sv_zh-cn_16k-common>；ONNX 版 <https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models> | `REENG_SPEAKER_MODEL` |
| bge-small-zh-v1.5 | 语义向量检索（需要 ONNX 版和 `vocab.txt`） | MIT（原始模型；ONNX 转换版没有另外声明许可） | 原始模型 <https://huggingface.co/BAAI/bge-small-zh-v1.5>（没有 ONNX 版）；ONNX 版 <https://huggingface.co/Xenova/bge-small-zh-v1.5>（`onnx/model_quantized.onnx`、`vocab.txt`） | `REENG_EMBED_MODEL_DIR` |
| RapidOCR 的 PP-OCR 模型（PP-OCRv5 / v4 mobile，PaddleOCR 训练） | 屏幕帧补字 | Apache-2.0（见 rapidocr 包内 `MODEL_LICENSES.md`） | <https://github.com/RapidAI/RapidOCR>，上游 <https://github.com/PaddlePaddle/PaddleOCR>；rapidocr 第一次使用时自动下载 | `REENG_OCR_MODEL_DIR` |
| Inkling-2-Mini | L2 结构化抽取的本地 LLM（`config/reeng.example.json` 的默认值，可换成别的模型） | Apache-2.0，另有使用政策 <https://thinkingmachines.ai/model-acceptable-use-policy/> | <https://huggingface.co/thinkingmachines/Inkling-2-Mini> | 由你的 LLM 服务加载 |
| Silero VAD（经 `silero_gate`） | ASR 侧车可选的静音过滤 | **未确认**，见下 | <https://github.com/snakers4/silero-vad> | 由 `silero_gate` 加载 |

**Silero VAD 标为未确认**：上游 Silero VAD 声明的许可是 MIT，但 ASR 侧车导入的 `silero_gate` 模块不在本仓库里，它的来源和用的模型版本没有记录，所以无法确认实际用的是哪个模型、什么许可。没装这个模块时侧车自动不用它；装了又不想用时设 `ASR_DISABLE_SILERO_GATE=1`。

## 外部程序（不随仓库分发，需要自己安装）

| 程序 | reEng 用它做什么 | 必需 / 可选 | 许可 | 来源 |
| --- | --- | --- | --- | --- |
| FFmpeg（`ffmpeg`、`ffprobe`） | 解码录音、读媒体信息 | 必需 | LGPL-2.1-or-later；带 GPL 组件编译时为 GPL-2.0-or-later | <https://ffmpeg.org/legal.html> |
| llama.cpp（`llama-server`） | 本地 LLM 服务（可换成其他 OpenAI 兼容服务） | 可选 | MIT | <https://github.com/ggml-org/llama.cpp> |
| cloudflared | 把云端 MCP 网关接到公网（`config/cloudflared-mcp.example.yml`） | 可选 | Apache-2.0 | <https://github.com/cloudflare/cloudflared> |
| wrangler | 部署和本地调试收件箱 Worker（`edge/inbox/`，用 `npx wrangler@4` 临时下载） | 可选 | MIT OR Apache-2.0 | <https://github.com/cloudflare/workers-sdk> |
| Node.js（`node`） | Slack 备用搬运下载大于 10 MB 的录音（`adapters/slack_fallback/cdp_download.mjs`），也是 ma-browser 和 wrangler 的运行环境 | 可选 | MIT（包内另附内置组件的许可） | <https://github.com/nodejs/node> |
| ma-browser（MultiAgentsBrowser） | Slack 备用搬运用它的 Chromium 和 Slack 登录态下载大文件（`memo_push.py fetch`，经 CDP 连接，位置由 `MA_NODE_BIN`、`REENG_CDP_URL` 设置） | 可选 | MIT | <https://github.com/zzhan111/multi-agents-browser> |
| Screenpipe | 可选的屏幕来源 | 可选 | Screenpipe Commercial License（源码可见，不是开源许可），见下 | <https://github.com/screenpipe/screenpipe> |

**Screenpipe 不在 reEng 的 MIT 范围内。** Screenpipe 是独立的第三方程序，reEng 不包含它的源码或程序，只有读取它本机数据的适配器（`adapters/screenpipe/`，这部分是 reEng 自己的代码，按 MIT 发布）。reEng 用的 Screenpipe 分支只允许个人非商业使用，并禁止用于开发竞品；上游当前的许可见 <https://github.com/screenpipe/screenpipe/blob/main/LICENSE.md>。选 `screenpipe` 做屏幕来源前，请自行安装 Screenpipe 并确认你的用途符合它的许可。

## 仓库内参考第三方代码的部分

- `core/semantic/semantic_vec.py` 的 `BertWordPieceTokenizer` 和它用到的字符判断函数，是按 Google BERT 的 `tokenization.py` 的算法重写的：代码是 reEng 自己写的，但中日韩字符的码位区间、ASCII 标点区间和切分规则与原文件相同。原文件 Copyright 2018 The Google AI Language Team Authors，许可 Apache-2.0：<https://github.com/google-research/bert/blob/master/tokenization.py>。

除此之外，仓库里没有带别的版权或许可声明的文件，也没有拷贝来的第三方代码。`edge/inbox/` 的 Cloudflare Worker 不依赖任何 npm 包。
