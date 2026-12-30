# 视频爬虫（B站 / 多平台）

一个本地视频下载工具：**网页版交互界面（推荐）** 与 **命令行版** 两种用法，默认下载到 `~/Downloads/视频爬虫`。

支持 B 站搜索、UP 主视频列表、热门视频、排行榜、视频详情、音频格式检测、批量下载，以及 YouTube 等多平台单视频下载（基于 yt-dlp）。

> GitHub 仓库：<https://github.com/Lying-fish/bilibili-video-crawler>

## 功能特点

- 🖥️ **网页版界面**：浏览器内搜索/浏览/勾选视频，可视化下载队列（进度条、速度、ETA），无需记命令
- 🎨 支持按 1080p / 4K / 8K / 最高可用 / 仅音频下载，支持杜比全景声音轨
- 📚 支持批量下载、并发下载、取消/重试、导出下载清单
- 📁 默认下载路径为 `~/Downloads/视频爬虫`，可在界面或 `config.json` 中修改
- 🔐 **扫码登录**：设置里用 B 站 App 扫码，自动获取并保存 Cookie，无需手动 F12 复制
- 🔧 CLI 入口保留，可与网页版共用配置和下载目录

## 快速开始（网页版）

> 界面预览：[网页版界面截图](docs/web_ui_screenshot.png)

### 从 GitHub 克隆后的首次安装

```bash
git clone https://github.com/Lying-fish/bilibili-video-crawler.git
cd bilibili-video-crawler

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 可选：复制配置模板；也可以首次打开网页版后在「设置」中修改
cp config.example.json config.json
```

- Windows 下请把 `.venv/bin/python` / `.venv/bin/pip` 换成 `.venv\Scripts\python` / `.venv\Scripts\pip`
- 需要 Python 3.10+；高清画质与音视频合并还需要 ffmpeg（见[依赖说明](#依赖说明)）
- 已有 `config.json` 的用户无需重新复制，原有配置会继续生效

### 启动网页版

#### 方式一：双击启动（macOS）

在 Finder 中双击 **`启动网页版.command`**，浏览器会自动打开界面。

> 首次若提示"无法打开"，在终端执行一次：`chmod +x "启动网页版.command"`

#### 方式二：命令行启动

```bash
cd bilibili-video-crawler
.venv/bin/python web_app.py
```

启动后浏览器会自动打开 <http://127.0.0.1:8765>。常用参数：

```bash
.venv/bin/python web_app.py --port 8888      # 指定端口
.venv/bin/python web_app.py --no-browser     # 不自动打开浏览器
.venv/bin/python web_app.py --host 0.0.0.0   # 允许局域网访问（手机/平板也能用）
```

按 `Ctrl+C` 停止服务。

### 网页版功能

| 模块 | 说明 |
| --- | --- |
| 搜索 | 关键词 + 页数 + 排序，结果带封面、时长、播放量 |
| UP主视频 | 输入 UP 主空间链接 / mid，分页拉取全部投稿 |
| 热门 / 排行榜 | 热门视频、全站及各分区排行榜 |
| 单视频 | 输入 BV 号或链接，查看详情与可用音频格式（杜比全景声/DTS） |
| 下载队列 | 勾选批量下载，实时进度、速度、ETA；完成后可在 Finder 中显示、复制路径 |
| 设置 | 下载目录、**B站扫码登录**、Cookie、SESSDATA、并发数、默认画质、杜比开关，配置持久化 |

> 页面支持 `?q=关键词` 参数，打开即自动搜索（如 `http://127.0.0.1:8765/?q=python教程`）。

## 配置

网页版配置保存在项目根目录的 `config.json`（首次修改设置时自动创建，权限 600）：

| 字段 | 说明 | 默认值 |
| --- | --- | --- |
| `download_dir` | 下载目录 | `~/Downloads/视频爬虫` |
| `cookie` | 完整 Cookie 字符串（可选，用于降低风控/获取高清画质） | 空 |
| `sessdata` | B站 SESSDATA（可选，与 Cookie 二选一） | 空 |
| `quality` | 画质策略 | `best` |
| `resolution` | 分辨率：0(仅音频)/480/720/1080/2160(4K)/4320(8K)/9999(最高) | `1080` |
| `dolby` | 是否优先下载杜比全景声 | `false` |
| `concurrency` | 并发下载数（1-8） | `3` |

- 配置里可能包含 Cookie，请勿提交到 Git 或分享给他人
- 搜索/UP 主接口触发 B 站风控（412 / -799 请求过于频繁）时，程序会自动更换指纹并退避重试；仍失败可稍后再试，或在设置里填写 Cookie

## 扫码登录（自动获取 Cookie）

> 登录界面预览：[扫码登录截图](docs/web_ui_login_screenshot.png)

网页版内置 B 站扫码登录，登录后 Cookie 会自动写入 `config.json` 并立即生效（搜索/UP 主接口风控更少、4K/8K 等高清画质可用）：

1. 打开网页版 →「设置」→「B站账号」→ 点击「扫码登录」
2. 用手机 B 站 App 扫描弹出的二维码，并在手机上确认登录
3. 页面提示「登录成功：昵称」后即完成；之后可随时在设置里查看登录状态或「退出登录」

说明：

- 只走 B 站官方扫码流程，程序不接收账号密码，也不会上传任何数据
- 二维码约 3 分钟有效，过期后点「刷新二维码」重新生成
- 登录状态只保存在本机 `config.json`（权限 600），不会同步到任何地方
- 手动填写 Cookie / SESSDATA 的方式仍然保留（设置里「手动填写 Cookie」高级选项），CLI 用户可继续用

## 依赖说明

```bash
pip install -r requirements.txt
```

- yt-dlp：主要下载工具，支持 B 站及多个平台
- requests：HTTP 请求库
- qrcode[pil]：本地渲染扫码登录二维码（自动带上 Pillow，纯本地生成，不依赖外网图片服务）
- ffmpeg（系统命令，可选）：合并高清音视频流；未安装时最高只能下载 720p 内置流
  - macOS 安装：`brew install ffmpeg`（程序也会自动探测 conda 等常见安装路径）
- `video_downloader.py` 的 bilibili-api 备用下载方案额外需要 `bilibili-api-python` 与 `aiohttp`（网页版不需要）：`pip install -r requirements-cli.txt`

## 运行测试

```bash
.venv/bin/python -m unittest discover -s tests
```

测试默认不联网（真实只读冒烟用例需要 `BILI_REAL_SMOKE=1` 才会运行）。

## CLI 用法

### 视频下载器（多平台简单版）

```bash
python video_downloader.py
```

按照提示操作：
1. 选择操作（下载视频或退出）
2. 输入视频URL
3. 选择保存路径（直接回车使用默认路径 `~/Downloads/视频爬虫`）
4. 选择视频质量
5. 等待下载完成

### B站视频爬虫（完整版）

```bash
python bilibili_crawler.py
```

功能：获取 UP 主视频列表、批量下载、热门/排行榜、视频详情、音频格式检测、下载单个视频。

按照提示操作（菜单 1-0）：
1. 选择操作
2. 输入 B 站视频 URL / UP 主链接
3. 输入 SESSDATA（可选，用于绕过反爬虫）
4. 选择页数、保存路径和质量
5. 对批量下载可输入序号（如 `1,3,5-8` 或 `all`）

## 支持的URL格式

- 桌面版：`https://www.bilibili.com/video/BVxxxxx`
- 移动版：`https://m.bilibili.com/video/BVxxxxx`（会自动转换为桌面版）
- 短链接：`https://b23.tv/xxxxx`（可能需要手动展开）
- UP 主空间：`https://space.bilibili.com/546195`
- 其他平台：交给 yt-dlp，如 YouTube、抖音等

程序会自动处理 URL 格式转换。

## 下载机制

程序使用双重下载机制：
1. 首先尝试 yt-dlp（支持多种平台，速度快）
2. 如果 yt-dlp 失败，自动切换到 bilibili-api（专为 B 站优化，仅 CLI 视频下载器）

网页版通过后台线程池执行下载：任务排队 → 下载 → 合并/转码 → 完成；可在队列中取消、重试，取消时会自动清理未完成的 `.part` 临时分片文件。

## 常见问题

- **搜索/UP主列表失败（412 / -799）**：B 站风控/限流。程序会自动更换指纹并退避重试；仍失败请稍后再试，或在「设置」中填写 Cookie（登录后可大幅降低风控概率）。
- **4K/8K/HDR 下载失败或只有 1080p**：需要登录 Cookie，且需要 ffmpeg。
- **勾选了杜比全景声，下载出来却是普通音频 / 文件很小**：B站只会向**已登录（通常需大会员）**的账号下发杜比全景声音轨（E-AC-3）。未登录或账号无权限时，程序会自动回退为普通 AAC 音频并继续下载——例如 4 分半的视频约 6.8MB（≈211kbps AAC），这**不是**杜比。现在下载队列任务会显示"已回退标准音频"的黄色提示。想拿到真正的杜比：设置 → 扫码登录（大会员账号），再勾选杜比全景声重新下载。真正的杜比音轨是 E-AC-3 编码，文件明显更大（例：BV1mTgKzMEBG 4 分半的 5.1 杜比约 **33MB**，而回退的 211kbps AAC 只有 6.8MB）。此前版本存在登录 Cookie 未正确传给 yt-dlp 的问题（导致大会员也拿不到杜比），已修复；升级后重新下载即可。
- **`~/Downloads/视频爬虫` 不存在或不可写**：程序会尝试自动创建；若失败，请在「设置」里换成其他目录（例如外接磁盘 `/Volumes/资料`）。
- **ffmpeg 不可用**：网页版启动时会显示 `ffmpeg: 不可用（最高 720p）`，安装后重启服务即可。
- **端口被占用**：`--port 8766` 换一个端口启动。
- **局域网访问**：`--host 0.0.0.0`，然后在手机浏览器访问 `http://电脑IP:8765`。注意本工具没有登录鉴权，请只在可信网络使用。

## 获取 SESSDATA

> **推荐**：网页版直接用「设置 → 扫码登录」，扫码后自动获取并保存 Cookie，无需手动查找 SESSDATA。以下为手动方式（CLI 或兜底使用）。

如果下载失败，可以提供 B 站 SESSDATA 来绕过反爬虫：

1. 在浏览器登录 B 站
2. 按 F12 打开开发者工具
3. 切换到 Application/Storage > Cookies
4. 找到 bilibili.com 的 SESSDATA 值（网页版可直接填到「设置 - SESSDATA」）
5. 复制粘贴到程序中

## 示例

### 视频下载器

```
==================================================
视频下载器
==================================================

选项:
1. 下载视频
2. 退出

请选择操作 (1/2): 1

请输入视频URL: https://www.youtube.com/watch?v=xxxxx
请输入保存路径 (直接回车使用默认路径 '/Users/you/Downloads/视频爬虫'):

可选质量:
1. 最佳质量 (best)
2. 最差质量 (worst)
3. 最佳音频 (bestaudio)
4. 最佳视频 (bestvideo)

请选择质量 (1-4，直接回车使用默认 'best'): 1

开始下载...
下载进度: 100% | 速度: 5.2MiB/s
下载完成，正在处理...
视频已保存到: /Users/you/Downloads/视频爬虫/视频标题.mp4
```

### B站视频爬虫

```
==================================================
B站视频爬虫
==================================================

选项:
1. 获取UP主视频列表
2. 下载UP主视频
3. 获取视频信息
4. 下载单个视频
5. 退出

请选择操作 (1/2/3/4/5): 4

请输入B站视频URL: https://www.bilibili.com/video/BV12841187Xx
请输入B站SESSDATA (如果有，直接回车跳过):

可选质量:
1. 最佳质量 (best)
2. 最差质量 (worst)
3. 最佳音频 (bestaudio)
4. 最佳视频 (bestvideo)

请选择质量 (1-4，直接回车使用默认 'best'): 1

开始下载...
下载进度: 100% | 速度: 5.2MiB/s
下载完成，正在处理...
视频已保存到: /Users/you/Downloads/视频爬虫/视频标题.mp4
```

## 项目结构

```
视频爬虫/
├── web_app.py            # 网页版后端（HTTP 服务 + 路由）
├── web_core.py           # 配置存储 + 下载任务队列
├── web/                  # 网页版前端（index.html / style.css / app.js）
├── bilibili_crawler.py   # B站爬虫核心（CLI + 网页版共用）
├── video_downloader.py   # 多平台简单下载器（CLI）
├── docs/                 # 网页版 API 契约与界面截图
├── tests/                # 自动化测试（mock 下载，不联网；含格式选择/路径/安全回归）
├── 启动网页版.command     # 双击启动网页版
├── config.example.json   # 配置模板（Cookie 为空，可复制为 config.json）
├── config.json           # 本地配置（已忽略，不要提交；可能含 Cookie）
├── LICENSE               # MIT 许可证
├── pyproject.toml        # ruff / pytest 配置
├── requirements.txt      # 网页版依赖
└── requirements-cli.txt  # 可选 CLI 依赖（bilibili-api）
```

## 注意事项

- 请确保网络连接正常
- 请遵守目标视频平台的使用条款
- 下载的视频仅供个人学习和研究使用
- 如果遇到反爬虫限制，提供 SESSDATA/Cookie 可能解决问题
- `config.json` 含有 Cookie，已被 `.gitignore` 排除，请勿强制提交或分享；网页版不会再通过 API 回显 Cookie 明文
- 默认仅监听本机；`--host 0.0.0.0` 无登录鉴权，请只在可信局域网使用

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
