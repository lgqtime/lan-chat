# 验收记录（LanChat）

## 当前版本：v1.1.0（2026-12-16）

- 验收环境：Windows 主机；Python 3.15.2；ego-browser v2.3.1（Chromium 158，真实页面）
- 被测版本：LanChat `v1.1.0`（`server.py` 中 `VERSION = "1.1.0"`）
- 本轮变更：
  1. **任意文件格式**：确认前端无 `accept`/MIME 检查、服务端无扩展名/MIME 白名单；补充任意扩展名 + 中文名的上传/下载证据，README 写明「支持任意文件格式」。
  2. **默认不限制单文件大小**：`/api/config` 的 `maxFileSize=0` 表示不限；不传 `--max-mb` 即默认不限；保留 `--max-mb N`（N>0，或环境变量 `LANCHAT_MAX_MB`）作为可选上限；服务端上传与 multipart 解析在 0 时跳过大小拦截，仍流式写盘；前端在不限时不拦截并显示提示。
- 结论：**HTTP 14 项全部通过；ego-browser 双会话任意格式文件互传、不限模式、可选上限模式与 390×844 手机视口回归全部通过。** 无阻塞问题；遗留风险见第 5 节。
- 说明：测试与浏览器回归均使用独立临时数据目录和临时端口，未修改项目默认 `data/`；测试结束后临时服务已全部停止。

### 1. v1.1.0 自动化 HTTP 验收

```powershell
python tests/test_http.py
```

结果：**14 项全部通过**（`Ran 14 tests in 14.066s`、`OK`、`失败/错误 0`）。原始输出：[v1.1-http-test-output.txt](evidence/v1.1-http-test-output.txt)。

测试仍只依赖 Python 标准库；每个测试启动独立服务端子进程（随机端口 + 独立临时数据目录）。除 `test_11`–`test_13` 外，测试夹具以 `--max-mb 1` 启动以便验证上限逻辑；`test_11` / `test_12` 不传 `--max-mb`，验证默认不限。`test_12` 会在系统临时目录短暂写入 200 MiB + 1 字节的文件并在测试结束时清理，因此运行环境需要至少约 205 MB 可用临时空间。

| 测试 | 验收点 | 实测结果（原始输出摘录） |
| --- | --- | --- |
| `test_01` | 首页、静态资源、健康检查、配置接口、安全响应头 | 首页 200，`style.css` / `app.js` / `favicon.svg` 均 200；`/api/health` 版本 `1.1.0`；`--max-mb 1` 下 `maxFileSize=1048576`；CSP、`X-Frame-Options: DENY`、`nosniff` 存在 |
| `test_02` | 文字消息收发、历史、参数校验 | 文本消息 201；9 种非法参数均 400；非法 JSON 400；超长 JSON 被拒；2000 字边界 201 |
| `test_03` | 中文文件名上传、多次独立下载 | 中文文件名 201；两次独立下载 SHA-256 均为 `dc56569889025164…`；`Content-Disposition` 含 `attachment` 与 `filename*=UTF-8''…` |
| `test_03b` | **任意扩展名与中文文件名** | 9 种文件全部上传 201、下载逐字节一致：`验收 报告#1 & 100% 完成.v2.自定义扩展`、`archive.tar.gz`、`page.html`、`vector.svg`、`program.exe`、无扩展名 `README`、`数据包.7z`、`.env.local`、`表情😀文件.扩展名`；全部 `Content-Type: application/octet-stream` + `attachment`，HTML/SVG 不会被内联执行 |
| `test_04` | 非法文件名拒绝与清理 | 12 种非法文件名全部 400；无消息、无残留；随后正常上传 201 |
| `test_05` | 可选上限 `--max-mb 1` 仍生效 | 1 MB + 1 字节与 3 MB 上传均返回 413，无消息、无残留；随后正常上传 201 |
| `test_06` | 历史消息分页 | `limit=3` → `[5,6,7]`、`before=5&limit=3` → `[2,3,4]`、`before=2` → `[1]`、`after=6` → `[7]`；5 种非法分页参数均 400 |
| `test_07` | SSE 实时推送与在线人数 | A 连接后 `online=1`；B 连接后双方 `online=2`；发消息双方即时收到；B 关闭后 A 收到 `online=1` |
| `test_08` | 重启持久化 | 重启前后消息 ID 均为 `[1,2]`；文件 SHA-256 一致；重启后新消息 ID 为 3 |
| `test_09` | 路径穿越、未知路由、非 multipart 上传 | 9 个越权/未知 GET 探测全部 404 且未泄露源码；非法文件 ID、未知 POST 均 404；非 multipart 上传 400 |
| `test_10` | 上传失败路径的原子性 | 缺昵称、缺文件、错误 boundary 均 400 且无残留；成功上传后 `messages.jsonl` 恰好 1 行 |
| `test_11` | **默认不限：配置与 banner** | 不带 `--max-mb` 启动时 `maxFileSize=0`，banner 显示「单文件上限： 不限」，首页 200 |
| `test_12` | **默认不限：实际上传并下载超过 200 MB** | 流式上传 `超大文件-超过200MB-中文名.bin` **209,715,201 字节**（200 MiB + 1 字节）返回 201，上传耗时 0.7 s；服务端落盘大小一致；流式下载 209,715,201 字节耗时 0.5 s，SHA-256 与源内容一致；`uploads/` 仅 1 个文件；测试客户端用 1 MiB chunk 发送/读取，不把整个大文件放进内存 |
| `test_13` | CLI、帮助与 banner 语义一致 | `python server.py --help` 退出码 0，说明 `--max-mb N` 是可选上限且「不传表示不限制大小（默认）」，不再出现旧默认 200；`--max-mb 0/-1/abc` 均非 0 退出并报「大于 0」；显式 `--max-mb 1` 时 config=1 MiB、banner 显示 `单文件上限： 1 MB` |

### 2. v1.1.0 真实浏览器回归（ego-browser）

#### 2.1 默认不限 + 任意扩展名 + 中文名（双会话）

- 服务端启动命令（不传 `--max-mb`）：

  ```powershell
  python server.py --port 8765 --data-dir C:\Users\time\AppData\Local\Temp\lanchat-v11-e2e-20261216-0915
  ```

  启动 banner 实测显示 `单文件上限： 不限`（原始 banner：[v1.1-server-banner.txt](evidence/v1.1-server-banner.txt)）；`GET /api/config` 返回 `{"maxFileSize":0,"maxNicknameLength":24,"maxTextLength":2000,"version":"1.1.0"}`。
- 两个浏览器会话：A 为「格式验收员」，B 为「下载验收员」；均显示 `实时连接`、`在线 2 人`。两页实测 `maxFileSize=0`、`hintText="文件格式不限 · 单个文件大小不限"`、提示行可见、`file-input` **没有 `accept` 属性**、回形针 `title`/`aria-label` 含「大小不限」；9 项初始化断言全部 true。
- A 通过文件选择上传 `浏览器验收 报告#1 & 100% 完成.自定义扩展`（432 字节，SHA-256 `78166b6bba0b1b3713c05e4c083c7778420bca17ade9d4d4ac5e6fc032f8397c`），B 实时收到文件卡片（文件名完整、432 B、发言人「格式验收员」、非本人气泡）；A 端为本人气泡。卡片链接为 `/api/files/8b0d3969418646f598b3757bce512f59`。
- B 与 A 各自下载一次：浏览器建议文件名均保持 `浏览器验收 报告#1 & 100% 完成.自定义扩展`，字节数均为 432，SHA-256 均与原始文件一致；8 项断言全部 true。
- 原始输出：[v1.1-browser-regression-output.txt](evidence/v1.1-browser-regression-output.txt)；截图：[v1.1-browser-unlimited-desktop.png](evidence/v1.1-browser-unlimited-desktop.png)（可见底部提示「文件格式不限 · 单个文件大小不限」）。

#### 2.2 手机视口（390×844，DPR 2，触摸模拟）

- 新增输入区提示行后，把 B 切到 390×844 并刷新：自动以「下载验收员」进入，实时连接、在线 2 人、历史消息与文件卡片正常加载。
- 布局实测：`innerWidth=390`、`innerHeight=844`、`documentElement.scrollWidth=390`、`body.scrollWidth=390`、消息区 `scrollWidth=clientWidth=390`；聊天面板 390×844 占满视口；输入区 763.2–844px（高 80.8px）；提示行 10–380px、位于 821.2–836px；回形针 10–50px、发送按钮 320–380px、输入框宽 254px；文件卡片 12–334.1px，全部在视口内。15 项检查全部 true。
- 原始输出（追加在 [v1.1-browser-regression-output.txt](evidence/v1.1-browser-regression-output.txt) 后半部分）；截图：[v1.1-browser-unlimited-mobile.png](evidence/v1.1-browser-unlimited-mobile.png)。

#### 2.3 可选上限模式（`--max-mb 1`）

- 另起临时数据目录并以 `python server.py --port 8799 --max-mb 1 --data-dir <临时目录>` 启动：banner 显示 `单文件上限： 1 MB`（[v1.1-server-limit-banner.txt](evidence/v1.1-server-limit-banner.txt)），`/api/config` 返回 `maxFileSize=1048576`。
- 单会话页面实测：提示行显示「文件格式不限 · 单个文件最大 1 MB」，回形针 `title` 含「单个文件最大 1 MB」，`file-input` 仍无 `accept`。
- 选择 1.5 MB 的 `超出上限-1.5MB.bin`：前端直接弹出错误提示 `「超出上限-1.5MB.bin」超过单文件上限 1 MB，未上传`；`uploadItems=0`、上传面板隐藏、消息 0、文件卡片 0（没有发起上传）。
- 随后上传 500 KB 的 `上限内-500KB.任意扩展`：上传成功并生成文件卡片；下载建议文件名保持原样，512,000 字节，SHA-256 `1d58c7be84369ed0392a811c68413d6947b14bde7d1ccb64d2faf8507826380c` 与原始文件一致；13 项断言全部 true。
- 原始输出：[v1.1-browser-limit-output.txt](evidence/v1.1-browser-limit-output.txt)；截图：[v1.1-browser-limit-1mb.png](evidence/v1.1-browser-limit-1mb.png)（同时可见超限错误提示、上限提示文字和上传成功的文件卡片）。

### 3. v1.1.0 需求对照

| 用户要求 | 结果 | 证据 |
| --- | --- | --- |
| 确认无隐藏的文件格式限制（前端 accept/MIME、服务端扩展名白名单） | 确认并修复风险：`<input type=file>` 无 `accept`、前端无 MIME/扩展名判断、服务端无格式白名单；`Content-Disposition` 对异常扩展名使用 `filename*=UTF-8''…` 保留原名，ASCII fallback 只用扩展名安全字符 | `public/index.html`、`public/app.js`、`server.py`；HTTP `test_03b`；2.1 浏览器上传/下载 |
| 补一条任意扩展名/中文名上传下载一致的测试证据 | 通过：HTTP `test_03b` 9 种文件；浏览器 2.1 自定义中文扩展名 + 空格 + `#`/`&`/`%` 文件名 | [v1.1-http-test-output.txt](evidence/v1.1-http-test-output.txt)、[v1.1-browser-regression-output.txt](evidence/v1.1-browser-regression-output.txt) |
| README 写清「支持任意文件格式」 | 通过 | README「功能」「安全设计」「常见问题」 |
| 默认不设硬上限（`maxFileSize=0` 表示不限） | 通过：默认 `/api/config` 返回 0；banner 显示「不限」；未传 `--max-mb` 时后端不做大小拦截 | HTTP `test_11`、`test_12`；[v1.1-server-banner.txt](evidence/v1.1-server-banner.txt) |
| 保留 `--max-mb N`（N>0）可选上限 | 通过：`--max-mb 1` 下 HTTP 413 用例通过；CLI 0/-1/abc 被拒；浏览器上限提示、拦截与上限内上传成功 | HTTP `test_05`、`test_13`；2.3 |
| 前端不限时不拦截大小、显示对应提示 | 通过：`maxFileSize=0` 时跳过大小判断，页面提示「文件格式不限 · 单个文件大小不限」；`--max-mb 1` 时提示切换为「单个文件最大 1 MB」并拦截 1.5 MB 文件 | 2.1、2.3 |
| 服务端 `/api/upload` 与 multipart 解析在不限时跳过大小拦截，仍流式写盘 | 通过：`max_file_size=0` 时跳过 Content-Length 预检与写入字节上限检查；解析器使用固定 64 KB 级缓冲逐块写入临时文件；`test_12` 以 200 MiB + 1 字节实际验证 | `server.py`；HTTP `test_12` |
| `/api/config`、启动 banner、`--help` 文案一致 | 通过：`maxFileSize=0` ⇔ 「不限」；显式上限时为字节数 ⇔ banner 显示 MB；帮助说明「不传表示不限制大小（默认）」 | HTTP `test_11`、`test_13`；[v1.1-help-output.txt](evidence/v1.1-help-output.txt) |
| 同步更新 README、AGENTS.md 规则，保留 `--max-mb` | 通过 | `AGENTS.md` 约束条目；`README.md` 多处说明 |
| 原有 `--max-mb 1` 被拒用例仍通过 | 通过 | HTTP `test_05`（1 MB + 1 字节、3 MB 均 413） |
| 跑 `python tests/test_http.py` 全绿 | 通过 | **14/14 通过**，14.066 s，见 [v1.1-http-test-output.txt](evidence/v1.1-http-test-output.txt) |
| ego-browser 上传/下载回归（任意格式 + 中文名；大文件用不限/小上限模式） | 通过：默认不限模式自定义中文扩展名文件双会话上传/下载一致；`--max-mb 1` 模式验证前端拦截与 500 KB 文件上传/下载；超过 200 MB 的大文件在 HTTP 层实际验证 | 2.1、2.3；HTTP `test_12` |

### 4. v1.1.0 证据文件

| 文件 | 内容 |
| --- | --- |
| [v1.1-http-test-output.txt](evidence/v1.1-http-test-output.txt) | 14 项 HTTP 自动化测试原始输出（含 200 MiB + 1 字节上传/下载证据） |
| [v1.1-browser-regression-output.txt](evidence/v1.1-browser-regression-output.txt) | 默认不限模式初始化检查、双会话任意格式文件上传/下载、手机视口检查 |
| [v1.1-browser-limit-output.txt](evidence/v1.1-browser-limit-output.txt) | `--max-mb 1` 模式页面提示、1.5 MB 拦截与 500 KB 文件上传/下载 |
| [v1.1-server-banner.txt](evidence/v1.1-server-banner.txt) | 默认启动 banner（`单文件上限： 不限`） |
| [v1.1-server-limit-banner.txt](evidence/v1.1-server-limit-banner.txt) | `--max-mb 1` 启动 banner（`单文件上限： 1 MB`） |
| [v1.1-help-output.txt](evidence/v1.1-help-output.txt) | `python server.py --help` 原始输出 |
| [v1.1-browser-unlimited-desktop.png](evidence/v1.1-browser-unlimited-desktop.png) | 默认不限模式：任意扩展名中文文件卡片与提示行截图 |
| [v1.1-browser-unlimited-mobile.png](evidence/v1.1-browser-unlimited-mobile.png) | 390×844 手机视口：新增提示行后布局不破版 |
| [v1.1-browser-limit-1mb.png](evidence/v1.1-browser-limit-1mb.png) | `--max-mb 1`：超限提示、上限提示文字与 500 KB 文件卡片截图 |

### 5. v1.1.0 遗留风险与边界

1. **默认不限制大小 → 磁盘写满风险**：任何能访问服务的用户都可以持续上传，直到主机磁盘耗尽；本轮未加入磁盘配额、剩余空间预检或自动清理。共享/不可信网络建议显式加 `--max-mb`，README 已注明。
2. **不限制格式 → 恶意文件分发风险**：任意扩展名可互传，下载虽强制为 `application/octet-stream` 附件（浏览器不会内联执行 HTML/SVG），但接收方自行打开 `.exe`、宏文档、压缩包等仍有风险；请只在可信局域网内使用。
3. **200 MB+ 大文件验证范围**：超过 200 MB 的实际上传/下载在 HTTP 层完成（`test_12`，209,715,201 字节，流式上传/下载，SHA-256 一致）；浏览器回归只上传了 432 字节（不限模式）和 500 KB（1 MB 上限模式）文件，未在浏览器中实际传输 200 MB+ 文件。服务端代码对浏览器与测试客户端走同一 `/api/upload` 与流式解析路径。
4. **`--max-mb 0` / `LANCHAT_MAX_MB=0` 不是「不限」的信号**：CLI/环境变量只接受大于 0 的数字；「不限」由默认不传/不设来启用（`maxFileSize=0` 是 API 返回值）。若脚本习惯写 0，需要改为省略参数。
5. **手机适配仍是视口模拟**：Chromium 390×844、DPR 2、触摸模拟，不是真机测试；手机上的 `--max-mb` 拦截与不限提示逻辑与桌面共用同一份代码，但只在桌面视口实际拦截过超限文件。
6. **Python 版本**：仅在 Python 3.15.2 实测；README 标注 3.8+，未在 3.8–3.14 上逐一运行。
7. **仅可信局域网**：没有 HTTPS、账号鉴权、限流/防刷或公网暴露防护；数据备份仍是停止服务后手动复制 `data/`。

## 历史记录：v1.0.0（2026-12-15）

v1.0.0 的基础验收结论仍然有效，但其「默认单文件上限 200 MB」已被 v1.1.0 的「默认不限，可用 `--max-mb` 设上限」取代；相关旧输出/截图保留在 `docs/evidence/` 作为历史记录，例如：

- HTTP 11 项测试通过（11 项，7.251 s）：[http-test-output.txt](evidence/http-test-output.txt)
- 双会话文字消息 / 在线人数：[browser-messages-output.txt](evidence/browser-messages-output.txt)、[browser-chat.png](evidence/browser-chat.png)
- 文件互传 SHA-256 一致：[browser-file-output.txt](evidence/browser-file-output.txt)、[browser-file-desktop.png](evidence/browser-file-desktop.png)
- 限速上传进度 0%→100%：[browser-upload-progress-output.txt](evidence/browser-upload-progress-output.txt)、[browser-upload-progress.png](evidence/browser-upload-progress.png)
- 390×844 手机视口 15 项布局检查：[browser-mobile-output.txt](evidence/browser-mobile-output.txt)、[browser-mobile.png](evidence/browser-mobile.png)、[browser-online-output.txt](evidence/browser-online-output.txt)
- 页面内 DataTransfer 拖拽事件流程：[browser-dragdrop-output.txt](evidence/browser-dragdrop-output.txt)、[browser-dragdrop.png](evidence/browser-dragdrop.png)
- `start.bat` 启动与局域网地址访问：[startbat-check-output.txt](evidence/startbat-check-output.txt)、[lan-url-check-output.txt](evidence/lan-url-check-output.txt)
