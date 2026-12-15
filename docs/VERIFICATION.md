# 验收记录（LanChat v1.0.0）

- 验收日期：2026-12-15（Asia/Shanghai）
- 验收环境：Windows 主机；Python 3.15.2；git 2.56.0.windows.4；ego-browser v2.3.1（Chromium，真实页面）
- 被测版本：LanChat `v1.0.0`（`server.py` 中 `VERSION = "1.0.0"`）
- 结论：`AGENTS.md` 中的最小功能清单与验收要求全部通过。实测数据、原始输出与截图见下文及 [`docs/evidence/`](evidence/)。

## 1. 自动化 HTTP 验收

执行命令：

```powershell
python tests/test_http.py
```

结果：**11 项全部通过**（`Ran 11 tests in 7.251s`、`OK`、`失败/错误 0`）。原始输出：[http-test-output.txt](evidence/http-test-output.txt)。

每个测试都会启动独立的服务端子进程（随机端口 + 独立临时数据目录），默认使用 `--max-mb 1` 便于验证大小限制；`test_11` 不带 `--max-mb`，验证默认值 200 MB。测试不读写项目默认的 `data/`。

| 测试 | 验收点 | 实测结果（原始输出摘录） |
| --- | --- | --- |
| `test_01` | 首页、静态资源、健康检查、配置接口、安全响应头 | 首页 200，`style.css` / `app.js` / `favicon.svg` 均 200；`maxFileSize=1048576`；CSP、`X-Frame-Options: DENY`、`nosniff` 存在 |
| `test_02` | 文字消息收发、历史、昵称/内容校验 | 文本消息 201；昵称与首尾空白被规范化；9 种非法参数均 400；超长 JSON 被拒；2000 字边界返回 201 |
| `test_03` | 中文文件名上传、文件卡片元数据、多人多次下载 | 中文文件名上传 201（24,256 字节）；两次独立下载 SHA-256 均为 `dc56569889025164…`；`Content-Disposition` 同时含 `attachment` 与 `filename*=UTF-8''…`；再次上传得到新的文件 ID，旧文件仍可下载 |
| `test_04` | 非法文件名拒绝与清理 | 12 种非法文件名（`../evil.txt`、`..\evil.txt`、`a/b.txt`、`a\b.txt`、`..`、`.`、空、NUL、换行、`C:\Windows\evil.txt`、300+ 字符、结尾点）全部 400；`uploads/` 无残留；随后正常上传 201 |
| `test_05` | 单文件大小限制 | 上限 1 MB 时，1 MB + 1 字节与 3 MB 上传均返回 413，无消息、无残留；随后正常上传 201 |
| `test_06` | 历史消息分页 | `limit=3` → `[5,6,7]`、`before=5&limit=3` → `[2,3,4]`、`before=2` → `[1]`、`after=6` → `[7]`；5 种非法分页参数均 400 |
| `test_07` | SSE 实时推送与在线人数 | A 连接后收到 `online=1`；B 连接后双方收到 `online=2`；发消息后 A、B 都立即收到该消息；B 关闭连接后 A 收到 `online=1` |
| `test_08` | 重启持久化 | 重启前后消息 ID 均为 `[1,2]`；文件 SHA-256 一致；重启后新消息 ID 为 3 |
| `test_09` | 路径穿越、未知路由、非 multipart 上传 | 9 个越权/未知 GET 探测全部 404，未泄露源码；非法文件 ID 与未知 POST 均 404；非 multipart 上传 400 |
| `test_10` | 上传失败路径的原子性 | 缺昵称、缺文件、错误 boundary 均 400 且无残留；成功上传后 `messages.jsonl` 恰好 1 行 |
| `test_11` | 默认大小上限 | 不带 `--max-mb` 启动时 `maxFileSize=209715200`（200 MB），首页 200 |

## 2. 真实浏览器验收（ego-browser）

启动方式：

```powershell
python server.py --port 8765 --data-dir C:\Users\time\AppData\Local\Temp\lanchat-e2e-20261215
```

浏览器使用 ego-browser 的真实 Chromium 页面，打开 `http://127.0.0.1:8765/`。浏览器验收使用独立临时数据目录，不污染项目默认的 `data/`。

### 2.1 两个会话互发文字消息、在线人数

- 会话 A 在首屏昵称弹层输入「张三」进入；会话 B 打开同一地址后，通过顶栏「切换」按钮把昵称改为「李四」。
- 双方顶栏均显示 `实时连接`、`在线 2 人`。
- A 发送「你好李四，我是张三，这是局域网实时消息。」，B 实时出现该消息，发言人为「张三」，时间非空，显示在左侧（非本人气泡）；B 回复「李四收到：消息实时显示，发送人和时间都正常。」，A 实时收到并显示在右侧（本人气泡）。
- 最终 A、B 各有 2 条消息，双方 13 项断言全部为 true（含 own 归属、发言人、文本一致性、时间格式、在线人数、连接状态）。
- 关闭 B 的页面后，A 的在线人数在 **35 ms** 内由 2 回落到 1，连接状态保持实时连接。

原始输出：[browser-messages-output.txt](evidence/browser-messages-output.txt)、[browser-online-output.txt](evidence/browser-online-output.txt)；截图：[browser-chat.png](evidence/browser-chat.png)。

### 2.2 文件上传、文件卡片与下载一致性

- 会话 A 通过文件选择上传 `验收文件-中文.txt`（363 字节，原始 SHA-256 `b1a2d3a734d8d193f470ce9820c722434424c6081a4d1d856db39450c9e6a60f`）。
- B 实时收到文件卡片：文件名 `验收文件-中文.txt`、`363 B · 点击下载`、发言人「张三」、链接 `/api/files/8319b10b…edeb6b`；A 端同一卡片为本人消息。
- B 点击卡片下载，浏览器建议文件名保持 `验收文件-中文.txt`；A 也下载一次。A、B 下载文件均为 363 字节，SHA-256 与原始文件完全一致。
- 另外用 `Get-FileHash` 对原始文件、B 下载文件、A 下载文件做了独立复核，三个 SHA-256 相同。

原始输出：[browser-file-output.txt](evidence/browser-file-output.txt)；截图：[browser-file-desktop.png](evidence/browser-file-desktop.png)。

### 2.3 上传进度（限速让进度可见）

- 在会话 B 用 CDP 把上传限速为约 400 KB/s，再上传 3 MB 的 `进度测试-3MB.bin`（3,145,728 字节）。
- 约 7.8 秒内采样 63 次进度：`0% → 2% → 3% → 4% → 6% → … → 100%`，状态由「准备上传…」变为「上传中…」，最终为「已发送」并带 `upload-item--done`；A、B 两端都出现该文件卡片。
- 原始输出：[browser-upload-progress-output.txt](evidence/browser-upload-progress-output.txt)；截图（100% 状态，桌面视口）：[browser-upload-progress.png](evidence/browser-upload-progress.png)。

### 2.4 手机视口（390×844，DPR 2，触摸模拟）

- 把会话 B 切到 390×844 手机视口并刷新：因昵称已保存在 `localStorage`，刷新后自动以「李四」进入，在线 2 人、实时连接、历史消息和文件卡片全部正常加载；输入框占位符切换为「输入消息…」。
- 首次布局测量：`innerWidth=390`、`innerHeight=844`、`documentElement.scrollWidth=390`、`body.scrollWidth=390`、消息区 `scrollWidth=clientWidth=390`；聊天面板 390×844 占满视口；顶栏 0–94.3px；输入区 783–844px；回形针按钮 10–50px、发送按钮 320–380px、输入框宽 254px；气泡右边界最大 378px、文件卡片 12–252px，全部在视口内。
- 在手机视口下用「发送」按钮发出「手机视口发送：布局自适应正常，按钮可点。」，桌面端 A 实时收到；随后再次检查 5 条消息时仍无横向溢出，且已滚动到底部。
- 15 项手机检查全部为 true（含 `bubblesWithin`、`fileCardsWithin`、`composerWithin`、`sendBtnWithin`、`nicknameRemembered` 等）。

原始输出：[browser-mobile-output.txt](evidence/browser-mobile-output.txt)；截图：[browser-mobile.png](evidence/browser-mobile.png)。

### 2.5 拖拽上传流程

- 另起一个全新的数据目录和会话「拖拽测试员」，在页面内构造带文件的 `DataTransfer` 并依次触发 `dragenter`、`dragover`、`drop`（验证拖拽遮罩与 drop 上传逻辑；**不是系统级鼠标拖拽自动化**）。
- 实测：`types=["Files"]`、1 个文件；`dragenter`/`dragover` 后遮罩显示，`drop` 后遮罩隐藏；聊天出现文件卡片 `拖拽上传-中文.txt`（75 字节），发言人「拖拽测试员」、本人消息；下载返回 200，SHA-256 `f2054bc4602ffd8ce5a8ebfa22ae756191c553af205ea39c06ed66c6b176d743` 与预期一致。
- 原始输出：[browser-dragdrop-output.txt](evidence/browser-dragdrop-output.txt)；截图：[browser-dragdrop.png](evidence/browser-dragdrop.png)。

### 2.6 启动脚本与局域网地址

- `cmd /c "call start.bat --help"` 退出码 0，正确输出中文帮助。
- 用 `start.bat --port 8799 --data-dir <临时目录>` 实际拉起服务，`GET http://127.0.0.1:8799/api/health` 返回 `{"ok":true,"name":"lan-chat","version":"1.0.0"}`；结束后端口已释放。原始输出：[startbat-check-output.txt](evidence/startbat-check-output.txt)。
- 以 `python server.py --port 8765 --data-dir <临时目录>` 启动时控制台打印：
  - 本机访问：`http://127.0.0.1:8765`
  - 局域网访问：`http://192.168.1.100:8765`（当前网络下的主机 IPv4；换网络后以控制台实际打印为准）
- 通过该局域网地址实测：`GET http://192.168.1.100:8765/api/health` → 200；`GET http://192.168.1.100:8765/` → 200 且包含「局域网聊天」。原始输出：[lan-url-check-output.txt](evidence/lan-url-check-output.txt)。

## 3. 对照 `AGENTS.md` 验收清单

| 要求 | 结果 | 证据 |
| --- | --- | --- |
| 1. 进入先填昵称，记在 localStorage | 通过 | 2.1；2.4 中刷新后「李四」自动进入 |
| 2. 单一公共聊天室、文字消息实时显示、历史/时间/发言人/在线人数 | 通过 | 2.1；HTTP `test_02`、`test_06`、`test_07` |
| 3. 选择/拖拽上传、带进度、文件卡片、点击下载、多人下载 | 通过 | 2.2 文件互传；2.3 进度 0→100%；2.5 拖拽流程 |
| 4. 消息与文件重启后仍可查 | 通过 | HTTP `test_08`（重启后消息、下载内容一致，ID 连续） |
| 5. 界面干净、自适应手机 | 通过 | 截图 `browser-chat.png`、`browser-file-desktop.png`、`browser-mobile.png`；2.4 的 390×844 布局数据 |
| 零第三方依赖（Python 标准库） | 通过 | `server.py` 仅导入标准库；`tests/test_http.py` 同样；前端无外部资源 |
| 中文界面；桌面与手机可用 | 通过 | 截图与浏览器断言 |
| 文件落盘、聊天记录持久化 | 通过 | `data/uploads/<id>.bin`、`data/messages.jsonl`；HTTP `test_08` |
| 上传防路径穿越、单文件上限可配（默认 200 MB）、保留中文文件名 | 通过 | HTTP `test_03`–`test_05`、`test_09`、`test_11`；2.2 |
| 上传文件/日志/聊天数据不入 git | 通过 | `.gitignore` 忽略 `data/` 等；提交文件清单见最终汇报 |
| 一条命令启动（默认 0.0.0.0:8765），控制台打印局域网地址；`start.bat` | 通过 | 2.6；README 快速开始 |
| 本机 HTTP 验证：首页 200、发消息、上传、下载一致、非法文件名被拒 | 通过 | 第 1 节 11 项测试 |
| 真实浏览器双会话：A 发 B 看到、A 传文件 B 下载且一致 | 通过 | 2.1、2.2 |
| 手机尺寸视图不破版 | 通过 | 2.4 |
| README 运行说明与实际一致 | 通过 | README 的命令、参数、目录与 2.6 实测一致 |

## 4. 证据文件清单

| 文件 | 内容 |
| --- | --- |
| [http-test-output.txt](evidence/http-test-output.txt) | 11 项 HTTP 自动化测试原始输出 |
| [browser-messages-output.txt](evidence/browser-messages-output.txt) | 双会话文字消息、own 归属与在线人数断言 |
| [browser-file-output.txt](evidence/browser-file-output.txt) | 文件卡片信息、A/B 下载文件名、字节数与 SHA-256 |
| [browser-upload-progress-output.txt](evidence/browser-upload-progress-output.txt) | 限速上传 3 MB 的 63 次进度采样（0%→100%） |
| [browser-mobile-output.txt](evidence/browser-mobile-output.txt) | 390×844 手机视口 15 项布局检查与手机端发消息 |
| [browser-online-output.txt](evidence/browser-online-output.txt) | 最终手机视口检查、关闭 B 后 A 在线人数 35 ms 内回落 |
| [browser-dragdrop-output.txt](evidence/browser-dragdrop-output.txt) | DataTransfer 拖拽事件流程、卡片与下载校验 |
| [startbat-check-output.txt](evidence/startbat-check-output.txt) | `start.bat --help` 与实际启动健康检查 |
| [lan-url-check-output.txt](evidence/lan-url-check-output.txt) | 通过局域网 IP 访问健康接口与首页的实测输出 |
| [browser-chat.png](evidence/browser-chat.png) | 双会话文字聊天桌面截图 |
| [browser-file-desktop.png](evidence/browser-file-desktop.png) | 桌面端文件卡片与上传完成状态截图 |
| [browser-mobile.png](evidence/browser-mobile.png) | 390×844 手机视口最终截图（5 条消息含文件卡片） |
| [browser-upload-progress.png](evidence/browser-upload-progress.png) | 限速上传完成（100% / 已发送）截图 |
| [browser-dragdrop.png](evidence/browser-dragdrop.png) | 拖拽上传后的文件卡片截图 |

## 5. 遗留问题与边界

1. **手机适配是视口模拟**：使用 Chromium 390×844、DPR 2、触摸模拟完成，未在真机 iOS Safari / Android Chrome 上实测；未测试横屏、超长文件名、极端长消息等压力场景。
2. **拖拽是页面内事件验证**：通过构造 `DataTransfer` 并派发真实 `DragEvent` 验证了遮罩和上传逻辑，没有做操作系统级的鼠标拖拽自动化。
3. **Python 版本**：只在 Python 3.15.2 上实测；README 标注 3.8+，未在 3.8–3.14 上逐一运行。
4. **默认 200 MB 上限**：通过 `test_11` 验证默认配置为 209715200 字节；413 行为用 `--max-mb 1`（1 MB + 1 字节、3 MB）验证，未实际传输 200 MB 级别的大文件。
5. **定位与安全边界**：仅供可信局域网使用；无 HTTPS、无账号/鉴权、无限流与防刷；不要把端口直接映射到公网。
6. **数据备份**：未提供自动备份/迁移工具；停止服务后整体复制 `data/` 即可，详见 README。
