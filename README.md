<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/logo-light.svg">
    <img alt="拾帧 Shizhen" src="docs/readme/logo-light.svg" width="320">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/xzkyon-byte/shizhen/releases"><img src="https://img.shields.io/badge/version-2.0.0-0a84ff?style=flat-square" alt="version 2.0.0"></a>
  <a href="#快速开始"><img src="https://img.shields.io/badge/Windows%20%7C%20macOS-desktop-5e5ce6?style=flat-square" alt="Windows | macOS"></a>
  <a href="#架构"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?style=flat-square" alt="Python 3.10+"></a>
  <a href="#功能矩阵"><img src="https://img.shields.io/badge/yt--dlp-1700%2B%20%E7%AB%99%E7%82%B9-0a84ff?style=flat-square" alt="yt-dlp 1700+ 站点"></a>
  <a href="#ai-助手mcp"><img src="https://img.shields.io/badge/MCP-5%20tools-5e5ce6?style=flat-square" alt="MCP 5 tools"></a>
  <a href="#说明"><img src="https://img.shields.io/badge/license-MIT-111827?style=flat-square" alt="MIT License"></a>
</p>

<p align="center"><b>把 yt-dlp 包装成一个纯本地桌面工作台 · 粘贴即下、批量勾选、自动入库、可被 AI 调用。</b></p>

<p align="center">拾帧（Shizhen）是一个 Windows / macOS 双端桌面视频下载与素材管理工具：<br>支持 1700+ 站点、抖音与 TikTok 等主页批量解析、只下一段、素材库、订阅追踪、剪贴板提醒，并附带一个微信小程序端。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#功能矩阵">功能矩阵</a> ·
  <a href="#架构">架构</a> ·
  <a href="#开发与测试">开发与测试</a> ·
  <a href="#部署">部署</a> ·
  <a href="#作者与联系">联系作者</a>
</p>

---

拾帧（`shizhen`，v2.0.0）是一套**本地优先的桌面视频下载工作台**，同时提供 Windows 与 macOS 版本、一个 MCP 服务器和配套微信小程序。它把「解析 → 选清晰度/片段 → 下载 → 校验 → 入库 → 订阅/剪贴板提醒 → AI 调用」收进一个入口：粘贴任意视频、播放列表或博主主页链接，剩下的交给它。

和把命令行参数堆进 GUI 的常见做法不同，拾帧从设计上就是 **免登录优先、本地优先**：默认不加载任何 cookies、自动探测本机 JS 引擎（Node / Deno）处理 YouTube 挑战；所有任务、素材库、设置都只存在本机 `127.0.0.1`；抖音不依赖 yt-dlp 的残缺实现，而是用本机浏览器离屏读取页面自己的接口，拿到真实分辨率的无水印合轨直链。

<p align="center">
  <img src="docs/readme/preview-dark.png" alt="拾帧 界面预览" width="860">
</p>

## 核心能力

### 下载：粘贴链接，选清晰度 / 片段，直接下

- **通用多平台**：yt-dlp 内置约 1755 个解析器（去重后 1300+ 站点），YouTube、B站、TikTok、抖音、小红书、微博、Instagram、X、Vimeo 等；链接带不带 `https://` 都能识别，整段分享文案自动提取链接。
- **下载前看清每一档**：解析结果列出各档分辨率、编码、容器、预估体积（如 `1080P · avc1 · 视频+音频合并 · 约 71.7 MB`），也可用预设画质（最高 / 1080 / 720 / 540）。
- **只下一段**：勾选后填开始/结束（`1:23` 或秒数），可选「精确到帧」；片段不写入「已下载」归档，不把整条视频算作下过。
- **多链接一次粘贴**：一次粘多条，回车全部进队列；队列持久化，关掉重开会恢复未完成任务。
- **抖音专用解析**：单视频和创作者主页免登录、无水印、含原声；详情页给出真实分辨率与各档合轨直链（自动优先 H.264）。免登录主页只放出最近约 20 条，更多需登录抖音。
- **入库前核对**：下载完用 ffmpeg 核对文件是否为真媒体、时长是否合理；网页/占位文件删除不入库，会员试看片段判失败。
- **结构化错误 + 下一步按钮**：错误归类为 `need_login / need_verify / drm / geo / rate_limited / network / unavailable / unsupported / no_media / live / bad_section / tool`，任务卡显示中文原因与对应动作（去设置配 cookies / 打开原页面 / 重试）。

### 素材库：下载完自动入库，能搜、能播、能剪

- SQLite 素材库（`library.db`）自动记下每个下载；支持「扫描下载目录」把旧视频补登记。
- 按标题、作者、平台、标签搜索，按平台筛选、时间排序。
- 详情页可在线播放、打开位置、提取 MP3/M4A、转 MP4/MOV、按起止时间剪辑、打标签；「移出素材库」只删记录不动文件。

### 订阅与剪贴板提醒

- 订阅 YouTube / B站 / Twitch / TikTok / 微博等频道或列表；后台每 6 小时检查一次，可「只提醒」或「自动下载」（一次超过 10 条新视频不自动下，改为手动挑）。
- 复制视频链接后 1 分钟内回到拾帧，页面顶部出现「解析这个链接 / 忽略」提示条；只提示，不自动下载。

### AI 助手（MCP）

- `ShizhenMCP`（Windows 为 `ShizhenMCP.exe`）是 stdio MCP 服务器，提供 5 个工具：`analyze_video`、`download_video`、`get_tasks`、`search_library`、`list_subscriptions`，通过本地 `127.0.0.1:17321` 调用正在运行的拾帧。

### 微信小程序端

- `miniprogram/` 是原生微信小程序「拾帧去水印」：粘贴分享链接 → 调桌面端 `/api/mp/parse` 去水印解析 → 预览 / 保存相册 / 历史记录 / 服务器设置，详见 [miniprogram/README.md](miniprogram/README.md)。

## 功能矩阵

### 主流站点支持情况（免登录默认）

| 站点 | 主页 / 列表批量 | 单视频 | 备注 |
|---|---|---|---|
| YouTube | ✅ 频道自动合并 Videos + Shorts | ✅ | 遇人机验证与出口 IP 有关，可换节点或按站点配 cookies |
| TikTok | ✅ 主页 | ✅ | |
| 抖音 | ✅ 主页（免登录最近约 20 条） | ✅ 无水印含原声 | 需本机 Edge / Chrome 离屏读取 |
| 微博 | ✅ 主页、单条 | ✅ | 主页条目已修正为真实作品页 |
| Twitch | ✅ 频道（自动取往期视频） | ✅ | |
| B站 | ⚠️ UP 空间受 412/352 反爬 | ✅ | 可给 B站 单独配 cookies |
| 小红书 / 西瓜视频 | ⚠️ 需访客 cookies | ⚠️ 视内容 | 图文笔记无视频流会提示 |
| X（Twitter） | ❌ 仅单条推文 | ✅ | |
| Instagram / Facebook / Reddit / Vimeo | ⚠️ 视内容需登录 cookies | ✅ / ⚠️ | 域名归属「其他站点」 |
| 其他 1700+ 站点 | 视解析器而定 | ✅ | 首页「查看全部站点」可搜索 |

### 高级能力

| 能力 | 说明 |
|---|---|
| 只下一段 | yt-dlp `download_ranges`（精确到帧时强制关键帧切）；抖音用 ffmpeg 无损/重编码剪辑 |
| 结构化错误 | 错误码 + 动作按钮，错误文案按站点细分 |
| 素材入库核对 | ffmpeg 探测时长/分辨率，异常文件删除不入库 |
| 队列持久化 | `tasks_state.json`，重启恢复排队 |
| 订阅轮询 | 每 6 小时检查，手动「立即检查」，新内容待处理列表 |
| 剪贴板提醒 | Windows 剪贴板 API / macOS `pbpaste`，仅提示不自动下 |
| MCP | 5 个工具，Claude / Cursor 等可直接调用 |
| 微信小程序 | 去水印解析 + 视频流代理 |

## 快速开始

**直接下载安装包**：到 [Releases](https://github.com/xzkyon-byte/shizhen/releases) 下载对应平台压缩包。

- **Windows x64**：解压 `Shizhen-Windows-x64.zip` → 双击 `Shizhen.exe`（`ffmpeg.exe`、`ShizhenMCP.exe` 保持同目录）。
- **macOS（Apple Silicon / Intel）**：解压 `Shizhen-macOS-arm64.zip` 或 `Shizhen-macOS-x64.zip` → 把 `Shizhen.app` 拖进「应用程序」→ 首次打开请**右键 App → 打开**（未公证的本地构建）。`ffmpeg` 已打进 App 包内，无需另装。

**从源码运行**（Windows / macOS / Linux 通用，需要 Python 3.10+）：

```bash
python -m pip install -r requirements.txt
python app.py                 # 启动服务并打开窗口；加 --server-only 只开服务
python mcp_server.py          # 可选：MCP 服务器（需先启动 app.py）
```

打开 `http://127.0.0.1:17321/` 后：

1. **粘贴链接**：把视频、播放列表或博主主页链接整段粘进输入框（`youtube.com/watch?v=…`、`www.bilibili.com/video/…`、`v.douyin.com/…`、`douyin.com/user/…` 都行）；
2. **解析**：单个视频会列出标题、封面、时长、播放/点赞与各档清晰度；主页/列表会列出全部作品供勾选；
3. **下载**：选清晰度（或勾「只下一段」）点下载，顶部下载图标 / 右下角悬浮按钮看队列；
4. **管理**：下载完成自动进「素材库」，可搜索、播放、转码、剪辑、打标签；在「订阅」页可追踪频道新视频。

> 代理：设置里默认 `http://127.0.0.1:7897`（Clash 混合端口），海外站点走代理、国内站点默认直连；不用代理留空即可。程序不会自动改你的代理软件节点。

**微信小程序**：用微信开发者工具导入 `miniprogram/`，把 AppID 换成自己的，按 [miniprogram/README.md](miniprogram/README.md) 配置服务器地址即可。

## 架构

纯 Python 标准库 + Flask + yt-dlp，不做任何云端依赖；前端为单文件原生 HTML/CSS/JS，无外链资源；抖音解析借用本机 Edge/Chrome 的离屏页面（CDP）读取页面自身接口，不破解签名。

| 模块 | 职责 |
|---|---|
| `app.py` | Flask 后端：解析/格式探测、分段下载、任务调度与持久化、入库核对、素材库/转码/剪辑接口、订阅抓取、剪贴板监听、跨平台适配 |
| `library.py` | 素材库 / 订阅的 SQLite 存储层 |
| `douyin_web.py` | 抖音专用读取：Edge/Chrome 离屏 + CDP，截取 `aweme/post`、`aweme/detail` 响应 |
| `mcp_server.py` | MCP stdio 服务器（打包为 `ShizhenMCP` / `ShizhenMCP.exe`） |
| `static/index.html` | 单文件界面（原生 JS + CSS，深色 UI） |
| `assets/app.ico` | 应用图标 |
| `build.py` / `build_mac.sh` | 跨平台 PyInstaller 打包（Windows exe / macOS .app） |
| `miniprogram/` | 配套微信小程序源码 |
| `.github/workflows/release.yml` | CI：自动构建 Windows / macOS（arm64 + x64）/ 小程序压缩包并发布 Release |

### 项目结构

```text
shizhen/
├── app.py                  # Flask 后端入口
├── library.py              # 素材库 / 订阅 SQLite 层
├── douyin_web.py           # 抖音主页 / 详情离屏读取
├── mcp_server.py           # MCP 服务器
├── static/index.html       # 前端（单文件）
├── assets/app.ico          # Windows 图标
├── build.py                # 跨平台打包脚本
├── build_mac.sh            # macOS 一键打包
├── requirements.txt        # Python 依赖
├── docs/
│   ├── USAGE.md            # 使用说明（跨平台）
│   └── readme/             # Logo、预览图、作者二维码
├── miniprogram/            # 微信小程序端
└── .github/workflows/      # GitHub Actions 发布流水线
```

## 安全与设计原则

- **本地优先**：后端只监听 `127.0.0.1:17321`，不对外暴露；前端不加载任何 CDN / 外部脚本。
- **免登录优先**：默认不读取、不要求 cookies；只有个别站点确实需要时，按站点单独配置 `cookies.txt`（不进入版本库）。
- **最小权限与可清理**：不上传任何任务或素材到云端；「移出素材库」只删记录不删文件；取消任务自动清理 `.part`。
- **不自动改你的网络**：代理只按设置里的地址走；不会自动切换或修改代理软件节点。
- **凭据管理**：仓库不包含 cookies、代理配置、素材数据库、下载文件；`.gitignore` 已排除 `cookies.txt`、`*.db`、`*.exe` 等。
- **可追溯**：下载任务、失败原因、素材来源 URL 都记录在本机 SQLite 与 `tasks_state.json` 中。

## 开发与测试

```bash
python -m pip install -r requirements.txt
python -m py_compile app.py library.py mcp_server.py douyin_web.py build.py
python app.py --server-only      # 开发调试：http://127.0.0.1:17321
```

- 本地数据目录：Windows `%APPDATA%\Shizhen\`、macOS `~/Library/Application Support/Shizhen/`（含 `settings.json`、`library.db`、`tasks_state.json`）；**不要提交到仓库**。
- 抖音离屏读取依赖本机 Edge 或 Chrome；没有浏览器时会自动提示并降级到 iesdouyin 分享页（仅单视频）。
- 打包：`python build.py`（Windows 输出 `Shizhen.exe` + `ShizhenMCP.exe`；macOS 输出 `Shizhen.app` + `ShizhenMCP`，自动注入 `ffmpeg` 并做 ad-hoc 签名）。

## 部署

- **发布新版本**：推送 `v*` 标签（如 `git tag v2.0.0 && git push origin v2.0.0`），GitHub Actions 会自动构建并发布：
  - `Shizhen-Windows-x64.zip`
  - `Shizhen-macOS-arm64.zip` / `Shizhen-macOS-x64.zip`
  - `Shizhen-miniprogram.zip`
- **手动打包**：
  - Windows：`python build.py`，把 `ffmpeg.exe` 放到 `Shizhen.exe` 同目录后打包分发。
  - macOS：`bash build_mac.sh`（依赖里的 `imageio-ffmpeg` 自带静态 ffmpeg，无需另装），产物在 `~/Downloads/Shizhen/Shizhen.app`。
- **小程序上线**：正式版要求 HTTPS 合法域名，可用反代/隧道把本机服务映射到 HTTPS 域名，再把域名配置进小程序后台。

## 文档

- [使用说明（Windows / macOS）](docs/USAGE.md)
- [微信小程序端说明](miniprogram/README.md)
- [更新日志 / Releases](https://github.com/xzkyon-byte/shizhen/releases)

## 作者与联系

> **如果这个项目正好解决了你的问题，别只点 Star —— 来聊两句。**
>
> 我是 Kyon，拾帧来自我在做短剧 / 投放素材归档时踩过的坑：命令行 yt-dlp 太散、素材下完就找不到、订阅新作靠手动刷。加微信 [**Kyon9988**](docs/readme/wechat-qr.png)（点击看二维码），备注 **「拾帧」+ 你想做的事**（例如：部署 / 二次开发 / 同行交流），我会直接发你：
>
> - 《拾帧 Windows / macOS 打包与签名避坑清单》
> - 可直接复用的 `ffmpeg` 剪辑 / 转码命令模板与 cookies 导出步骤
> - 后续版本更新与新功能优先通知
>
> 不建群、不群发，只回复真正在做事的人。只想要源码的话，仓库里都有，不必加；想把这套东西真正用到自己的素材流程里，欢迎来对一下路子。

## 说明

- 本项目基于 MIT License 开源，详见 [LICENSE](LICENSE)。
- 仓库不包含任何 cookies、代理配置、数据库、下载文件或内网地址。
- 仅供个人学习、离线备份使用，请尊重创作者版权与平台规则，不要用于搬运、商用或未授权传播。
- 本项目与 YouTube、TikTok、抖音、B站、微博等平台无隶属关系；界面与 README 中提及的商标归各自所有者所有。
- 2.0 版本的产品逻辑参考了开源项目 [Captae](https://github.com/sol1560/Captae)，在此致谢。
