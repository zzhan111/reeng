# win_hand：钉钉后台导航

`hand.py` 在 Windows 上替你在钉钉里切页。它读钉钉主窗口的 UI Automation 控件表，用 OCR 给没有名字的控件补名，再往钉钉窗口发鼠标消息。工具本身不移动真鼠标，也不调用切换前台窗口的接口，钉钉在别的窗口后面或锁屏时也能用。

它只是本机命令行工具：不开端口，不联网，不调用任何模型，也不接 MCP。它只能切换 消息、通讯录、工作台 三页，或者按名字打开一个会话。它没有输入文字、按键、滚动或发消息的命令。

## 只支持

- Windows 10 1607 及以上，在用户登录的**交互会话**里运行（不能在 SSH、服务或计划任务的会话 0 里运行）。
- 钉钉 9.0（实测 9.0.10.261117008），主窗口不能最小化。

## 安装

```powershell
python -m venv D:\hand-test\venv
D:\hand-test\venv\Scripts\python.exe -m pip install --no-cache-dir -r adapters\win_hand\requirements.txt
```

OCR 复用 `core/ingest/reeng_ocr.py`（PP-OCRv5 mobile）。模型**不会自动下载**：把 `ch_PP-OCRv5_det_mobile.onnx`、`ch_PP-OCRv5_rec_mobile.onnx`、`ch_ppocr_mobile_v2.0_cls_mobile.onnx` 复制到一个目录，然后只在运行 `hand.py` 的进程里设置 `REENG_OCR_MODEL_DIR` 指向那个目录。缺模型时命令返回 10，不会联网。

## 命令

下面的 `$H` 指 `D:\hand-test\venv\Scripts\python.exe adapters\win_hand\hand.py`。

```powershell
$H version                         # 提交、Python 和依赖版本、DingTalk.exe 文件版本、DPI、显示器数量
$H doctor                          # 检查交互会话、钉钉窗口、锁屏状态、OCR 模型
$H list                            # 列出主窗口里能点的控件和有名字的比例
$H where                           # 当前页面（消息、通讯录、工作台或 unknown）和当前会话
$H nav --to 通讯录                 # 切到 消息、通讯录 或 工作台；最多点 1 次
$H open-chat --name 文件小助手   # 在消息页的会话列表里打开会话；最多点 2 次
```

通用参数：

- `--work-dir`：默认是当前目录下的 `hand-work`。锁文件、`actions.jsonl` 和截图都写在这里，别处一概不写。
- `--keep-shots`：把操作前后的截图存进 `<work-dir>\shots`。截图只留在本机。
- `--show-names`：显示真实名字，只给坐在这台电脑前的人看。

每次调用向 stdout 打印一行 JSON（纯 ASCII，任何代码页都不乱码），同一行同时追加到 `<work-dir>\actions.jsonl`。名字默认脱敏：钉钉自带的界面词（`PUBLIC_LABELS`）原样输出，其他名字输出 `#` 加 SHA-256 的前 8 位。

## 退出码

| 码 | reason | 含义 | 是否点击过 |
| --- | --- | --- | --- |
| 0 | `ok`、`already_there` | 成功；已经在目标页时不点击 | 可能 |
| 1 | `internal_error` | 未预料的异常 | 否 |
| 2 | `bad_args` | 参数错误 | 否 |
| 3 | `app_not_running` | 找不到钉钉主窗口 | 否 |
| 4 | `window_minimized`、`no_interactive_session`、`window_unresponsive` | 窗口不能用，或 30 秒总超时 | 否 |
| 5 | `not_found` | 目标区域里没有名字完全相同的控件；相近的名字放在 `candidates` 里（最多 5 个） | 否 |
| 6 | `ambiguous` | 目标区域里有两个以上同名控件 | 否 |
| 7 | `refused` | 被安全规则拒绝（`rule` 字段给出规则编号） | 否 |
| 8 | `not_verified` | 已点击，但页面或会话没变成目标；不会重试 | 是 |
| 9 | `obstructed`、`stale_target`、`busy` | 钉钉弹窗挡住目标、主窗口被模态框禁用、目标在点击前移动或改名，或另一个实例正在运行 | 否 |
| 10 | `env_not_ready` | 不是 Windows、缺依赖，或 OCR 模型不在本地 | 否 |

## 安全规则（代码强制）

- R1：`nav` 只接受 消息、通讯录、工作台。
- R2：目标名、命中控件的名字和控件里的 OCR 文字，只要含 `DANGER_WORDS` 里的任何一个词（发送、回复、删除、审批、确认、支付、Send、Delete 等），就返回 7。比较时忽略大小写、全半角和空白。
- R3：`nav` 只点左侧导航栏里的控件；`open-chat` 只点会话列表（`ConvListView`）里的条目。
- R4：只按完全相同的名字点击（先统一全半角，去掉空白和零宽字符）。子串和相近的名字只放进 `candidates`，不会被点击。
- R5：只向钉钉主窗口发 `WM_MOUSEMOVE`、`WM_LBUTTONDOWN` 和 `WM_LBUTTONUP`，坐标换算成客户区坐标。
- R6：点击前重新读目标位置，移动超过 4 像素或名字变了就返回 9。
- R7：不监听端口，不发起网络连接。
- R8：不调用模型，输出里的 `model_calls` 恒为 0。
- R9：`nav` 最多点 1 次，`open-chat` 最多点 2 次，失败不重试；同一个 work-dir 同时只允许一个实例。
- R10：只写 work-dir；关掉 uiautomation 默认生成的 `@AutomationLog.txt`。

## 已知限制

- 只测了钉钉的导航，不发消息，也不做任何写操作。
- 只测了单屏（1920×1080），只测了实测时的 DPI（100%）。其他 DPI 和多显示器的坐标换算只有单元测试。
- 钉钉 9.0 内嵌页面偶发自行激活抢前台：工具本身不调用切换前台窗口的接口，但实测在解锁状态下 47 次点击中出现过 1 次由钉钉内嵌页面主动激活切到前台，之后 86 轮未复现。
- 判断当前页依赖钉钉 9.0 的界面结构：消息页靠会话列表 `ConvListView` 判断，其他页靠导航栏里带焦点标记的条目判断。钉钉改版后，`where` 可能返回 `unknown`，这时 `nav` 会返回 8。
- 打开会话会给对方发已读回执。切回消息页时，钉钉会直接打开上次选中的会话，所以 `open-chat` 从别的页出发时，第一次点击会让那个会话变成已读。用之前先手动选中自己的会话（例如文件小助手）。
- `open-chat` 不滚动：目标会话必须在会话列表当前这一屏里，否则返回 5，已经点过“消息”时返回 8。
