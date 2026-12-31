# 拾帧去水印 · 微信小程序端

配套拾帧桌面端的原生微信小程序：粘贴分享链接 → 调用桌面端 `/api/mp/parse` 去水印解析 → 预览/保存到相册。界面为大字号深色风格，支持历史记录、服务器地址与接口密钥设置。

## 文件结构

```text
miniprogram/
├── app.js / app.json / app.wxss   # 小程序入口与全局样式
├── pages/index/                   # 唯一页面：解析、预览、保存、设置
├── utils/config.js                # 服务器地址与 API Key（本地存储）
├── project.config.json            # 微信开发者工具项目配置（记得换成自己的 AppID）
└── sitemap.json
```

## 使用步骤

1. 先在电脑上打开**拾帧桌面端**（默认监听 `http://127.0.0.1:17321`）。
2. 用[微信开发者工具](https://developers.weixin.qq.com/miniprogram/dev/devtools/download.html)导入本目录，把 `project.config.json` 里的 `appid` 换成你自己的小程序 AppID（或选择「测试号」）。
3. 在开发者工具右上角「详情 → 本地设置」勾选 **不校验合法域名**（本机调试用）。
4. 编译运行：首页默认服务器地址是 `http://127.0.0.1:17321`，点右上角设置可改成局域网地址（真机调试时填电脑的局域网 IP，例如 `http://192.168.1.10:17321`）。
5. 粘贴抖音 / TikTok / YouTube / B站等分享链接或整段分享文案 → 解析 → 保存到相册。

## 上线注意

- 微信要求正式版请求的域名必须是 **HTTPS 且已在公众平台配置为 request / downloadFile 合法域名**。真机使用需要把桌面端暴露到 HTTPS 域名或反代（例如 frp / 隧道 / 云服务器中转），并把该域名填进小程序后台。
- 桌面端可选配置接口密钥：设置环境变量 `SHIZHEN_MP_KEY` 后，小程序设置里填同一个 Key 即可（请求头 `X-Api-Key`）。

## 桌面端需要的接口

| 接口 | 说明 |
|---|---|
| `POST /api/mp/parse` | `{"text": "分享链接或分享文案"}` → `ok / title / author / platform / cover / stream_url / duration / width / height / size / watermark` |
| `GET /api/preview/stream/<token>` | 视频流代理（支持 Range，30 分钟有效） |
| `GET /api/thumb?u=<封面地址>` | 封面代理 |
| `GET /api/ping` | 连通性测试 |

## 声明

仅供个人学习与离线备份使用，请尊重原作者版权与平台规则。
