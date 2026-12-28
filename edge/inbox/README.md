# reeng-inbox：常开录音收件箱（Cloudflare Worker + R2）

手机、手表、其他电脑把录音传到这个 Worker；运行 reEng 的主机开机时，计划任务 `inbox_pull.py` 每 5 分钟来取一次，转写后写进统一时间线。Worker 本身不依赖任何 npm 包，代码只有 [`src/index.js`](src/index.js)。整条链路的设计见 [多端采集第一阶段](../../docs/mobile-ingest-phase1.md)。

| 接口 | 钥匙 | 作用 |
| --- | --- | --- |
| `PUT /up` | `UPLOAD_KEY` | 上传一个文件。可选请求头 `X-Name`（文件名）、`X-Hint`（开始时间，如 `12-27 15:30`）、`X-Device`（设备名，默认 `iphone`），中文要 URL 编码 |
| `GET /`、`GET /setup` | `UPLOAD_KEY` | 状态页和 iPhone 快捷指令设置页。第一次用 `?k=<UPLOAD_KEY>` 打开，浏览器记住一年 |
| `GET /api/queue`、`GET /api/file/:id`、`POST /api/done/:id` | `WIN_KEY` | 拉取端用 |

钥匙可以放在 `Authorization: Bearer <key>` 请求头里，上传和状态页也接受 `?k=<key>`。

下面的命令都在仓库的 `edge/inbox/` 目录里运行，需要 Node.js 20 以上。`npx wrangler@4` 第一次运行时会下载 wrangler，不需要 `npm install`。

## 1. 本地试运行（不需要 Cloudflare 账号）

`wrangler dev` 在本机模拟 Worker 和 R2 桶，数据存在 `.wrangler/state/`。

```bash
cd edge/inbox
node --test test/index.test.mjs                       # Worker 的单元测试
printf 'UPLOAD_KEY=local-upload\nWIN_KEY=local-win\n' > .dev.vars   # 本地钥匙，已在 .gitignore 里
npx wrangler@4 dev --ip 127.0.0.1 --port 8787
```

另开一个终端试一次上传和取队列（`sample.wav` 换成任意录音文件，例如安装指南第 3 步下载的 `~/reeng-sample-zh.wav`）：

```bash
curl -X PUT -H 'Authorization: Bearer local-upload' -H 'Content-Type: audio/wav' \
     -H 'X-Hint: 12-27 10:05' --data-binary @sample.wav http://127.0.0.1:8787/up
curl -H 'Authorization: Bearer local-win' http://127.0.0.1:8787/api/queue
```

第一条返回 `已入库 · recording · …`，第二条返回一个含这条录音的 JSON 数组。reEng 按内容去重：如果传的是已经入库过的同一个文件（例如安装指南第 4 步已入库的示例录音），拉取后会归到已有的那条记录，时间线里不会多出一条；想看到新记录就换一个录音文件。要让本机的 reEng 来取，把 `<REENG_DATA>/inbox.json` 写成 `{"url": "http://127.0.0.1:8787", "win_key": "local-win"}`，再运行 `python adapters/cf_inbox/inbox_pull.py --verbose`（在仓库根目录，需要先按 [安装指南](../../docs/install.md) 装好 reEng 并起好转写服务）。

## 2. 不登录检查部署配置

```bash
npx wrangler@4 deploy --dry-run --outdir /tmp/reeng-inbox-dist
```

成功时列出绑定 `env.BUCKET (reeng-inbox)  R2 Bucket` 并以 `--dry-run: exiting now.` 结束。这一步只打包和检查 `wrangler.toml`，不连 Cloudflare。

## 3. 部署到 Cloudflare

需要一个 Cloudflare 账号。R2 要先在 Cloudflare 控制台开通一次（免费额度内也要求绑定付款方式）。

1. 登录（会打开浏览器授权）：

   ```bash
   npx wrangler@4 login
   ```

2. 建 R2 桶。桶名要和 `wrangler.toml` 里的 `bucket_name` 一致：

   ```bash
   npx wrangler@4 r2 bucket create reeng-inbox
   ```

3. 部署。第一次部署时 wrangler 会请你给账号注册一个 `workers.dev` 子域名：

   ```bash
   npx wrangler@4 deploy
   ```

   输出的地址形如 `https://reeng-inbox.<your-subdomain>.workers.dev`，记下来。这时还没有钥匙，所有请求都返回 401 或 403。

4. 生成两把不同的钥匙，用 `wrangler secret put` 设成 Worker 的 secret（命令会提示粘贴值，值不会出现在命令行历史里）：

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # 运行两次，得到两把钥匙
   npx wrangler@4 secret put UPLOAD_KEY
   npx wrangler@4 secret put WIN_KEY
   ```

   把两把钥匙存进密码管理器或只有自己可读的文件（例如 `chmod 600`），不要提交进仓库。

5. 在运行 reEng 的主机上写 `<REENG_DATA>/inbox.json`（模板 [`config/inbox.example.json`](../../config/inbox.example.json)），`win_key` 填 `WIN_KEY`：

   ```json
   {
     "url": "https://reeng-inbox.<your-subdomain>.workers.dev",
     "win_key": "<WIN_KEY>"
   }
   ```

6. 用 `UPLOAD_KEY` 传一个文件试试，然后在 reEng 主机上手动取一轮：

   ```bash
   curl -X PUT -H "Authorization: Bearer <UPLOAD_KEY>" -H 'Content-Type: audio/wav' \
        -H 'X-Hint: 12-27 10:05' --data-binary @sample.wav https://reeng-inbox.<your-subdomain>.workers.dev/up
   python adapters/cf_inbox/inbox_pull.py --verbose
   ```

   日志出现 `inbox: <id> ingest: N lines, …` 就通了。之后交给计划任务每 5 分钟跑一次（见安装指南的「常驻运行」）。

7. 手机：在手机浏览器里打开一次 `https://reeng-inbox.<your-subdomain>.workers.dev/setup?k=<UPLOAD_KEY>`，按页面说明做 iPhone 共享菜单里的快捷指令「存到录音收件箱」。其他电脑和平板用状态页 `/` 上的上传框。

## 轮换钥匙

重新运行 `npx wrangler@4 secret put UPLOAD_KEY`（或 `WIN_KEY`），新值立即生效、旧值立即失效。换了 `WIN_KEY` 要同时改 `inbox.json`；换了 `UPLOAD_KEY` 要重新打开一次 `/setup?k=<新钥匙>`，并更新快捷指令。

## 限制

- 单个文件最大 100 MB（Workers 免费版的请求体上限），约 3.5 小时标准音质录音。
- `*.workers.dev` 在中国大陆通常连不上。需要时在 Cloudflare 上给 Worker 绑一个自己的域名（控制台的 Worker 设置里添加 Custom Domain，或在 `wrangler.toml` 里加 `routes`）。
- Cloudflare 会拦截 Python 默认的 User-Agent（错误 1010）；`inbox_pull.py` 已带自己的 User-Agent，自己写脚本访问时也要带。
- 文件被拉取端取走并回报成功后，Worker 删掉自己的副本；原件留在 reEng 主机的 `<REENG_DATA>/media/`。
