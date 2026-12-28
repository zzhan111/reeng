# Screenpipe 屏幕来源

在 `config.json` 里写 `"screen_source": "screenpipe"` 时启用。它只读访问本机的 Screenpipe（`/raw_sql`、`/search` 接口和录音目录），把新内容复制进 `reeng.db`，从不写 Screenpipe。

| 文件 | 作用 |
| --- | --- |
| `source.py` | `ScreenpipeSource`：本体通过它使用 Screenpipe |
| `client.py` | `/raw_sql` 访问、API token、未同步转写的实时查询 |
| `transcript_sync.py` | 桌面音频转写 → `l0_utterances`（`source_adapter = screenpipe_win`） |
| `screen_sync.py` | 屏幕帧与 UI 事件 → `l0_screen_spans`（`screenpipe_frames` / `screenpipe_ui`） |
| `snapshots.py` | 给中文 App 的帧补截图路径，供 RapidOCR 补字 |
| `selftest_overlap.py` | WIN 上的时钟链路验收自测（需要 Screenpipe 正在录音） |

配置项见 [`config.example.json`](config.example.json)，省略时用 Screenpipe 自己的默认安装位置：`sp_url`（`/raw_sql` 地址，默认 `http://127.0.0.1:3030/raw_sql`）、`sp_exe`（Screenpipe 程序，默认 PATH 上的 `screenpipe`；同目录有 ffmpeg / ffprobe 时也会被使用）、`sp_data_dir`（数据目录，默认 `~/.screenpipe`，录音在其 `data/` 下）。Screenpipe 装在别处时（例如 WIN 部署）要在 `config.json` 里写明 `sp_exe` 和 `sp_data_dir`。

**许可**：Screenpipe 是独立的第三方程序，不在 reEng 的 MIT 许可范围内，reEng 不包含它的源码或程序；本目录只有读取它本机数据的适配器，这部分是 reEng 自己的代码，按 MIT 发布。reEng 用的 Screenpipe 分支只允许个人非商业使用，并禁止用于开发竞品。使用本适配器前请自行安装 Screenpipe，并确认你的用途符合它的许可（见 [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)）。
