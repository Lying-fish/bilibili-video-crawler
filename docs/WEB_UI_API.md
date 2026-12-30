# 网页版 API 契约（v1）

本文件是「视频爬虫网页版」前后端的唯一接口约定。前端只依赖本契约，不直接 import Python 代码。

## 总览

- 服务默认地址：`http://127.0.0.1:8765`（可用 `--port` 修改，仅监听本机；`--host 0.0.0.0` 可局域网访问）
- 启动：`.venv/bin/python web_app.py`
- POST API 必须带 `Content-Type: application/json`（否则 415），请求体为 JSON
- 带 `Origin` 的请求必须与 `Host` 同源；本机监听时 `Host` 只允许 `127.0.0.1` / `localhost` / `::1`；`Sec-Fetch-Site: cross-site` 一律 403
- 成功：HTTP 200，`{"ok": true, "data": <任意>}`
- 失败：HTTP 4xx/5xx，`{"ok": false, "error": "<可直接展示给用户的中文消息>"}`
- 静态页面：`GET /` → `web/index.html`；`GET /style.css`、`GET /app.js`；`Cache-Control: no-cache` + `ETag`，带 `If-None-Match` 且未变化时返回 304
- 前端不依赖任何外部 CDN（离线可用）；图标用内联 SVG 或 CSS 实现

## 数据结构

### VideoInfo（前端渲染用，字段可能缺省为默认值）

```json
{
  "bvid": "BV1xx411c7mD",
  "title": "视频标题",
  "desc": "简介",
  "cover": "//i0.hdslb.com/bfs/archive/xxx.jpg",
  "duration": 2055,
  "view": 123456,
  "like": 100,
  "coin": 10,
  "favorite": 20,
  "share": 3,
  "danmaku": 50,
  "reply": 8,
  "pubdate": 1700000000,
  "owner_name": "UP主",
  "owner_mid": 2,
  "owner_face": "//i0.hdslb.com/bfs/face/xxx.jpg",
  "cid": 0,
  "url": "https://www.bilibili.com/video/BV1xx411c7mD"
}
```

- `duration` / `pubdate` 单位为**秒**（`duration` 为整数）
- `cover`、`owner_face` 可能是协议相对地址（以 `//` 开头）：**原样** URL 编码后传给 `GET /api/cover?url=...` 即可，不要在前端拼接协议
- `cover` 可能为空字符串 → 前端显示占位图

### DownloadTask（下载任务）

```json
{
  "id": "a1b2c3d4",
  "bvid": "BV1xx411c7mD",
  "url": "https://www.bilibili.com/video/BV1xx411c7mD",
  "title": "视频标题",
  "cover": "//i0.hdslb.com/...",
  "status": "downloading",
  "percent": 42.5,
  "speed": "5.2MiB/s",
  "eta": "00:12",
  "downloaded": 12345678,
  "total_bytes": 29000000,
  "path": null,
  "error": null,
  "warning": null,
  "created_at": 1700000000.0,
  "started_at": 1700000001.0,
  "finished_at": null,
  "options": { "quality": "best", "resolution": 1080, "dolby": false, "dir": "/Users/you/Downloads/视频爬虫" }
}
```

- `status` 枚举：`queued`（排队）、`downloading`（下载中）、`postprocessing`（合并/转码）、`done`（完成）、`error`（失败）、`cancelled`（已取消）
- `percent`：0–100 的浮点数；`queued` 为 0
- `speed`、`eta`：展示用字符串，未知时为空字符串
- `downloaded`、`total_bytes`：字节；未知为 0
- `path`：仅在 `done` 时有值（实际保存的文件路径）
- `error`：仅在 `error` 时有值（中文错误消息）
- `warning`：非致命提示（例如勾选杜比全景声但该视频无法获取时，提示"已回退标准音频"）；无提示为 `null`
  - 勾选杜比全景声后，后端会先检测视频是否提供杜比音轨（B站杜比音轨需要登录/大会员）；不可获取时不会失败，任务照常下载并带 `warning`；可用时 `warning` 为 `null`
- `options`：任务参数快照；发生杜比回退时 `options.dolby` 仍保留用户请求值 `true`，是否真正使用杜比以 `warning` 为准（这样重试时会重新检测）
- `title` 可能暂时等于 URL/BV 号，下载开始后由后端更新为真实标题

## 配置

### GET /api/config

```json
{
  "ok": true,
  "data": {
    "download_dir": "/Users/you/Downloads/视频爬虫",
    "cookie": "",
    "sessdata": "",
    "has_cookie": false,
    "has_sessdata": false,
    "quality": "best",
    "resolution": 1080,
    "dolby": false,
    "concurrency": 3,
    "default_download_dir": "/Users/you/Downloads/视频爬虫",
    "ffmpeg": true,
    "download_dir_exists": true,
    "download_dir_writable": true
  }
}
```

- `default_download_dir`：系统默认下载路径（只读），用于「恢复默认」按钮
- `ffmpeg`：是否可用（决定杜比全景声选项是否可用）
- `cookie` / `sessdata` 是**只写字段**：响应中永远为空字符串，明文只保存在本机 config.json；用 `has_cookie` / `has_sessdata` 判断是否已设置。设置页输入框留空表示不修改，填写新值才覆盖
- 其余字段可写

### POST /api/config

请求体为任意字段子集（只写字段，未提供的不变）：

```json
{ "download_dir": "/Users/you/Downloads/视频爬虫", "cookie": "SESSDATA=xxx; ...", "sessdata": "", "resolution": 1080, "dolby": false, "concurrency": 3 }
```

- `resolution` 允许值：`0`(仅音频) / `480` / `720` / `1080` / `2160`(4K) / `4320`(8K) / `9999`(最高可用)
- `concurrency` 允许 1–8
- `quality` 允许 `best` / `worst` / `bestvideo` / `bestaudio`（一般由 `resolution` 自动决定，界面可不暴露）
- 返回更新后的完整配置（同 GET 的 `data`）
- 校验失败返回 400 `{"ok": false, "error": "..."}`
- Cookie / SESSDATA 未提供（或留空）时保持原值；要清空请调用退出登录

## 登录（扫码自动获取 Cookie）

> 流程：前端请求生成二维码 → 用户用 B 站手机 App 扫码并确认 → 前端轮询状态 → 成功后后端自动把 Cookie 写入配置并即时生效，无需手动 F12 复制。

### POST /api/login/qrcode

创建扫码登录会话（每次调用生成新二维码；会话 5 分钟后清理）：

```json
{
  "ok": true,
  "data": {
    "session_id": "3f2a9c0d1e4b5a6c",
    "qr": "data:image/png;base64,iVBORw0KGgo...",
    "expires_in": 180,
    "hint": "请使用 B 站手机 App 扫码登录"
  }
}
```

- `qr`：PNG 二维码 data URI，可直接用作 `<img src>`
- `expires_in`：二维码有效期（秒），前端据此显示倒计时/过期提示
- 请求 B 站生成二维码失败时返回 `{"ok": false, "error": "..."}`

### GET /api/login/status?session=<session_id>

轮询登录状态（前端建议 1.5–2s 一次；后端对同一会话做 ≥1s 节流，重复请求返回缓存状态）：

```json
{
  "ok": true,
  "data": {
    "status": "waiting",
    "message": "等待扫码",
    "logged_in": false,
    "account": null
  }
}
```

- `status` 枚举：
  - `waiting`：等待扫码（B 站 code 86101）
  - `scanned`：已扫码，等待手机端确认（86090）
  - `success`：登录成功；后端已自动将完整 Cookie 写入 `config.json`（同时更新 `sessdata`）并重建爬虫实例；`account` 为账号信息
  - `expired`：二维码已过期（86038），需重新 `POST /api/login/qrcode`
  - `error`：上游请求异常，`message` 为可读原因
- `account`（仅 success 时非空）：`{ "mid": 123, "uname": "用户名", "face": "https://...", "is_login": true }`
- 未知/已清理的 `session_id` 返回 404 `{"ok": false, "error": "登录会话不存在或已过期"}`

### GET /api/login/account

校验当前配置 Cookie 是否有效：

```json
{ "ok": true, "data": { "logged_in": true, "account": { "mid": 123, "uname": "用户名", "face": "...", "is_login": true } } }
```

- 未配置 Cookie 或已失效时返回 `logged_in: false, account: null`（网络异常也按未登录返回，不报 500）

### POST /api/login/logout

退出登录：清空配置中的 `cookie` / `sessdata`，并重建爬虫实例：

```json
{ "ok": true, "data": { "logged_in": false } }
```



## 查询接口（全部 POST，JSON 请求体）

### POST /api/search

```json
{ "keyword": "python教程", "pages": 1, "order": "totalrank" }
```

- `order`：`totalrank`(综合) / `click`(播放) / `pubdate`(最新) / `stow`(收藏) / `dm`(弹幕)
- `pages`：1–5，默认 1（多页结果合并去重）
- 返回：

```json
{ "ok": true, "data": { "videos": [VideoInfo...], "total": 20 } }
```

- 搜索接口受 B 站风控限制：后端会尽力（WBI 签名/重试/回退）获取；仍失败时返回 `{"ok": false, "error": "搜索失败，可能触发B站风控，请尝试在设置中填写 Cookie"}`

### POST /api/up_videos

```json
{ "url_or_mid": "https://space.bilibili.com/546195", "pages": 3 }
```

- 接受：UP 主空间 URL、纯数字 mid、或视频 URL（后端会尝试解析 UP 主）
- `pages`：1–10，默认 3
- 返回：`{ "ok": true, "data": { "videos": [VideoInfo...], "total": 60, "mid": "546195" } }`

### POST /api/popular

```json
{ "pages": 1 }
```

- 返回：`{ "ok": true, "data": { "videos": [VideoInfo...], "total": 20 } }`

### POST /api/ranking

```json
{ "rid": 0 }
```

- `rid`：分区 ID，0=全站（可选值：0/1/3/4/5/36/188/234/223/160 等，前端可用下拉：全站/动画/音乐/游戏/科技/生活/影视/鬼畜/舞蹈/时尚/娱乐）
- 返回：`{ "ok": true, "data": { "videos": [VideoInfo...], "total": 100 } }`

### POST /api/video_info

```json
{ "url_or_bvid": "BV1xx411c7mD" }
```

- 返回：`{ "ok": true, "data": { "video": VideoInfo } }`；获取失败 `{"ok": false, "error": "..."}`

### POST /api/audio_formats

```json
{ "url_or_bvid": "BV1xx411c7mD" }
```

- 返回（音频格式检测较慢，前端需加载态）：

```json
{
  "ok": true,
  "data": {
    "audio": {
      "dolby_atmos": [{ "format_id": "30250", "codec": "ec-3", "ext": "m4a", "bitrate": 448, "desc": "杜比全景声", "format": "..." }],
      "dts": [],
      "aac_320k": { "format_id": "30280", "...": "..." },
      "all_audio": [ ... ],
      "has_dolby_atmos": true,
      "has_dts": false
    }
  }
}
```

- 检测失败返回 502 `{"ok": false, "error": "音频格式检测失败：..."}`，且失败结果不会被缓存

## 下载接口

### POST /api/downloads

```json
{
  "items": [
    { "bvid": "BV1xx411c7mD", "url": "https://www.bilibili.com/video/BV1xx411c7mD", "title": "标题", "cover": "//i0.hdslb.com/..." }
  ],
  "options": { "resolution": 1080, "dolby": false, "dir": "/Users/you/Downloads/视频爬虫" }
}
```

- `items`：1–50 个；每项至少 `bvid` 或 `url` 之一（`bvid` 优先）
- `options.dir`：留空或省略则用配置里的 `download_dir`
- `options.resolution` / `options.dolby`：留空则用配置默认
- 同一视频 + 同一输出目录已有未结束任务时，复用已有任务，`task_ids` 中返回它的 id（不会并发写同一个输出文件）；不同目录可同时存在
- 立即返回，不等待下载完成：

```json
{ "ok": true, "data": { "task_ids": ["a1b2c3d4", "e5f6a7b8"] } }
```

### GET /api/downloads

返回全部任务（新任务在前）与汇总：

```json
{
  "ok": true,
  "data": {
    "tasks": [DownloadTask...],
    "summary": { "queued": 0, "downloading": 1, "postprocessing": 0, "done": 2, "error": 0, "cancelled": 0, "total": 3 }
  }
}
```

- 前端轮询周期建议 800–1000ms（有活动任务时）
- 任务列表保留上限 200 条（后端自动裁剪最旧的已完成任务）

### POST /api/downloads/{id}/cancel

取消排队中或下载中的任务。返回 `{"ok": true, "data": {"cancelled": true}}`；任务不存在返回 404。

### POST /api/downloads/{id}/retry

重试失败/取消的任务（复用同一 id，状态重置为 `queued` 并重新排队）。返回 `{"ok": true, "data": {"task": DownloadTask}}`。

### POST /api/downloads/clear

清除所有已结束（`done` / `error` / `cancelled`）任务记录（**不删除已下载文件**）。返回 `{"ok": true, "data": {"removed": 5}}`。

### POST /api/downloads/{id}/remove

移除单个已结束任务记录。返回 `{"ok": true, "data": {"removed": true}}`；活动中的任务返回 400。

### GET /api/export

以附件形式返回已下载成功的任务清单（文件名 `bilibili_downloads_YYYYMMDD_HHMMSS.json`）：

```json
[ { "title": "...", "bvid": "...", "url": "...", "path": "/Users/you/Downloads/视频爬虫/xxx.mp4", "finished_at": 1700000000.0, "options": {...} } ]
```

### POST /api/reveal

在 Finder（macOS）/文件管理器中显示已下载文件（用于下载完成后的「打开所在文件夹」）。

```json
{ "path": "/Users/you/Downloads/视频爬虫/xxx.mp4" }
```

- 仅允许配置下载目录内、或属于已下载任务的路径，否则 400
- 返回 `{"ok": true, "data": {"revealed": true}}`

### GET /api/cover?url=<URL编码的封面地址>

- 后端代理下载 B 站图片（补 Referer），返回图片二进制，`Content-Type: image/*`
- 仅允许 B 站图片域名（`*.hdslb.com`、`*.bilibili.com`、`*.bilivideo.com`），否则 403
- 失败返回 404（纯文本/空）

### GET /api/health

```json
{ "ok": true, "data": { "status": "ok", "version": "1.0.0", "ffmpeg": true, "download_dir_exists": true } }
```

## 前端交互要求（验收清单）

1. 单页应用：顶部标题栏 + 左侧/顶部导航（搜索 / UP主视频 / 热门 / 排行榜 / 单视频），右侧或底部为「下载队列」面板；移动端窄屏可折叠
2. 搜索：关键词、页数、排序；回车即搜索；结果表格含封面缩略图、标题、UP主、时长（mm:ss 或 h:mm:ss）、播放量（万/亿格式化）、发布时间
3. 结果表格：全选、单选（checkbox）、显示已选数量、「下载选中」按钮、单个视频「详情」「下载」
4. 详情弹窗：封面大图、标题、UP主、简介、统计数据、BV号（可复制）、音频格式列表（加载中骨架）、快捷下载
5. 画质选项：1080p（默认）/ 4K / 8K / 最高可用 / 720p / 480p / 仅音频；杜比全景声 checkbox（`ffmpeg=false` 时禁用并提示）；下载目录输入框（默认取配置，支持「恢复默认」）
6. 下载队列：任务卡片/行显示标题、封面、状态徽章、进度条 + 百分比、速度、ETA；完成后显示文件路径并提供「打开所在文件夹」「复制路径」；失败显示错误信息与「重试」；支持「取消」「移除」「清空已完成」；顶部显示汇总计数
7. 设置弹窗：下载目录、Cookie、SESSDATA、并发数、默认画质/分辨率、杜比开关；保存后即时生效；配置持久化
8. 全局：操作反馈 toast；请求失败显示可读错误；按钮 loading 态防重复点击；空状态提示；键盘 Esc 关闭弹窗/回车触发搜索
9. 视觉：现代简洁风格，B 站粉色（#fb7299）作为主色，支持浅色/深色（`prefers-color-scheme`），系统中文无衬线字体，不依赖外网字体/CDN
10. 支持 URL 参数 `?q=<关键词>`：页面加载后自动执行一次搜索（便于分享/验收截图）
11. **扫码登录**：设置弹窗内含「B站账号」区，显示当前登录状态（未登录 / 已登录：用户名+UID）；「扫码登录」打开登录弹窗展示二维码，自动轮询（1.5–2s）并区分 等待扫码 / 已扫码待确认 / 登录成功 / 二维码过期（提供「刷新二维码」）；成功后 toast 提示、刷新登录态与配置；提供「退出登录」；手动 Cookie / SESSDATA 输入作为高级方式保留
