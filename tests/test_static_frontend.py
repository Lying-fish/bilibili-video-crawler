#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""前端静态资源检查（web/index.html、web/app.js、web/style.css）。

仅做静态检查，不启动浏览器：
- 三个文件存在且非空；
- index.html 引用 app.js / style.css；
- 无外部 CDN / 外网字体 / 外链资源（离线可用）；
- index.html / app.js / style.css 覆盖契约要求的关键 UI 文案与端点；
- B 站粉色主色 #fb7299、深浅色适配、viewport；
- `node --check web/app.js` 语法检查（node 不可用时 skip）；
- 下载轮询周期 800–1000ms、?q= 自动搜索、Esc/Enter 键盘交互、XSS 防护倾向；
- 扫码登录 UI（契约第 11 条）：B站账号区/登录弹窗/二维码/倒计时/刷新/停止轮询。
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = PROJECT_ROOT / "web"
INDEX_HTML = WEB_DIR / "index.html"
APP_JS = WEB_DIR / "app.js"
STYLE_CSS = WEB_DIR / "style.css"

REQUIRED_FILES = {
    "index.html": INDEX_HTML,
    "app.js": APP_JS,
    "style.css": STYLE_CSS,
}

# 契约要求前端覆盖的 API 端点
REQUIRED_API_ENDPOINTS = [
    "/api/search",
    "/api/up_videos",
    "/api/popular",
    "/api/ranking",
    "/api/video_info",
    "/api/audio_formats",
    "/api/downloads",
    "/api/config",
    "/api/cover",
    "/api/reveal",
    "/api/export",
    "/api/login/qrcode",
    "/api/login/status",
    "/api/login/account",
    "/api/login/logout",
]

# 资源型标签：其 src/href 指向的资源必须本地（离线可用）
RESOURCE_TAG_RE = re.compile(
    r"<(script|link|img|iframe|source|video|audio|embed|object)\b[^>]*>", re.I
)
ATTR_RE = re.compile(r"""\b(src|href|data)\s*=\s*["']([^"']*)["']""", re.I)
CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


class StaticFrontendTests(unittest.TestCase):
    maxDiff = None

    # ---- 工具方法 -------------------------------------------------------
    def _read_file(self, name):
        path = REQUIRED_FILES[name]
        if not path.is_file():
            self.fail(f"前端文件缺失：{path}")
        text = path.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            self.fail(f"前端文件为空：{path}")
        return text

    def html(self):
        return self._read_file("index.html")

    def css(self):
        return self._read_file("style.css")

    def js(self):
        return self._read_file("app.js")

    # ---- 文件与引用 -----------------------------------------------------
    def test_required_files_exist(self):
        self.assertTrue(
            WEB_DIR.is_dir(),
            msg=f"web/ 目录不存在：{WEB_DIR}",
        )
        present = sorted(p.name for p in WEB_DIR.iterdir() if p.is_file())
        missing = [name for name, path in REQUIRED_FILES.items() if not path.is_file()]
        self.assertFalse(
            missing, msg=f"web/ 缺少文件 {missing}；当前文件：{present}"
        )
        for name, path in REQUIRED_FILES.items():
            with self.subTest(file=name):
                self.assertGreater(
                    path.stat().st_size, 100, msg=f"{path} 文件内容过小"
                )

    def test_index_references_assets(self):
        html = self.html()
        self.assertRegex(
            html,
            r"<script[^>]+src\s*=\s*[\"'][^\"']*app\.js[\"']",
            msg="index.html 未通过 <script src> 引用 app.js",
        )
        self.assertRegex(
            html,
            r"<link[^>]+href\s*=\s*[\"'][^\"']*style\.css[\"']",
            msg="index.html 未通过 <link href> 引用 style.css",
        )

    def test_index_document_structure(self):
        html = self.html()
        lower = html.lower()
        self.assertIn("<!doctype html", lower, msg="index.html 缺少 HTML5 doctype")
        self.assertRegex(lower, r"<html[^>]*lang\s*=\s*[\"']zh", msg="应声明 lang=zh-CN")
        self.assertRegex(
            html,
            r"<meta[^>]+name\s*=\s*[\"']viewport[\"']",
            msg="缺少 viewport meta（移动端适配）",
        )
        self.assertRegex(
            html,
            r"<meta[^>]+charset\s*=\s*[\"']?[Uu][Tt][Ff]-8",
            msg="缺少 UTF-8 声明",
        )
        self.assertIn("</html>", lower)

    # ---- 离线 / 无外部 CDN ----------------------------------------------
    def test_no_external_resources(self):
        html = HTML_COMMENT_RE.sub("", self.html())
        for tag_match in RESOURCE_TAG_RE.finditer(html):
            tag = tag_match.group(0)
            for attr_match in ATTR_RE.finditer(tag):
                value = attr_match.group(2).strip()
                if not value:
                    continue
                if value.startswith(("http://", "https://", "//")):
                    self.fail(
                        f"检测到外部资源依赖（应离线可用）：{tag[:160]!r} -> {value!r}"
                    )

    def test_no_external_font_or_style_import(self):
        for name, raw, is_css in (
            ("index.html", HTML_COMMENT_RE.sub("", self.html()), False),
            ("style.css", CSS_COMMENT_RE.sub("", self.css()), True),
        ):
            with self.subTest(file=name):
                if is_css:
                    self.assertNotRegex(
                        raw,
                        r"@import\s+(?:url\()?\s*[\"']?(?:https?:)?//",
                        msg="style.css 不允许 @import 外部样式",
                    )
                    self.assertNotRegex(
                        raw,
                        r"url\(\s*[\"']?(?:https?:)?//",
                        msg="style.css 不允许 url() 引用外部资源",
                    )
                self.assertNotIn(
                    "fonts.googleapis.com", raw, msg="不允许 Google Fonts 外部字体"
                )
                self.assertNotIn(
                    "fonts.gstatic.com", raw, msg="不允许外部字体 CDN"
                )
                self.assertNotIn(
                    "cdn.jsdelivr.net", raw, msg="不允许 jsDelivr 外部 CDN"
                )
                self.assertNotIn(
                    "unpkg.com", raw, msg="不允许 unpkg 外部 CDN"
                )

    def test_js_has_no_external_network_calls(self):
        js = self.js()
        for pattern, hint in (
            (r"fetch\s*\(\s*[\"'](?:https?:)?//", "fetch 绝对地址"),
            (r"XMLHttpRequest", "XMLHttpRequest"),
            (r"import\s*\(\s*[\"'](?:https?:)?//", "动态 import 外链"),
            (r"from\s+[\"'](?:https?:)?//", "ESM 外链 import"),
        ):
            with self.subTest(hint=hint):
                self.assertNotRegex(
                    js, pattern, msg=f"app.js 不允许外部网络依赖（{hint}）"
                )

    # ---- 契约 UI 覆盖 ---------------------------------------------------
    def test_key_ui_texts_present(self):
        combined = self.html() + "\n" + self.js()
        required = [
            "下载队列",  # 下载队列面板
            "设置",  # 设置弹窗
            "搜索",  # 搜索导航
            "热门",  # 热门
            "排行榜",  # 排行榜
            "下载选中",  # 批量下载按钮
            "重试",  # 失败重试
            "取消",  # 取消任务
            "清空",  # 清空已完成
            "杜比",  # 杜比全景声
            "SESSDATA",  # 设置项
            "并发",  # 设置项
            # 扫码登录（契约第 11 条）
            "B站账号",
            "扫码登录",
            "退出登录",
            "等待扫码",
            "已扫码",
            "已过期",
            "刷新二维码",
            "登录成功",
        ]
        missing = [word for word in required if word not in combined]
        self.assertFalse(
            missing, msg=f"前端缺少契约要求的关键文案：{missing}"
        )

        quality_words = ["画质", "分辨率", "1080", "4K", "8K"]
        self.assertTrue(
            any(word in combined for word in quality_words),
            msg=f"前端缺少画质/分辨率相关 UI：{quality_words}",
        )
        file_words = ["打开", "复制", "路径"]
        self.assertTrue(
            all(word in combined for word in file_words),
            msg="下载完成后应提供「打开所在文件夹」「复制路径」能力",
        )
        status_words = ["排队", "下载中", "完成", "失败", "已取消"]
        self.assertTrue(
            any(word in combined for word in status_words),
            msg="前端缺少下载状态文案",
        )

    def test_uses_contract_api_endpoints(self):
        combined = self.html() + "\n" + self.js()
        missing = [ep for ep in REQUIRED_API_ENDPOINTS if ep not in combined]
        self.assertFalse(
            missing,
            msg=f"前端未使用契约要求的部分 API 端点：{missing}",
        )

    def test_visual_theme_contract(self):
        css = self.css()
        css_lower = css.lower()
        self.assertIn(
            "#fb7299", css_lower, msg="style.css 缺少 B 站粉色主色 #fb7299"
        )
        self.assertIn(
            "prefers-color-scheme", css_lower, msg="style.css 缺少浅色/深色适配"
        )
        self.assertNotIn(
            "http://", css_lower, msg="style.css 不应包含 http 外链"
        )

    # ---- 交互细节 -------------------------------------------------------
    def test_download_polling_interval(self):
        js = self.js()
        self.assertRegex(
            js,
            r"setInterval|setTimeout",
            msg="app.js 应轮询 GET /api/downloads 更新进度",
        )
        numbers = {int(x) for x in re.findall(r"\b(8\d\d|9\d\d|1000)\b", js)}
        self.assertTrue(
            numbers,
            msg="下载队列轮询周期应在 800–1000ms（未找到相关毫秒常量）",
        )

    def test_keyboard_shortcuts(self):
        js = self.js()
        self.assertRegex(
            js, r"Escape|keydown|keyup", msg="应支持 Esc 关闭弹窗（未发现键盘事件处理）"
        )
        enter_ok = bool(re.search(r"[\"']Enter[\"']|\bkeydown\b|\bkeyup\b", js))
        self.assertTrue(enter_ok, msg="应支持回车触发搜索")

    def test_q_query_param_auto_search(self):
        js = self.js()
        q_ok = bool(re.search(r"get\(\s*[\"']q[\"']\s*\)", js)) or (
            "URLSearchParams" in js and re.search(r"[\"']q[\"']", js) is not None
        )
        self.assertTrue(
            q_ok,
            msg="应支持 URL 参数 ?q=<关键词> 页面加载后自动搜索（未发现解析逻辑）",
        )

    def test_xss_guardrails(self):
        js = self.js()
        self.assertTrue(
            any(
                token in js
                for token in ("textContent", "escapeHtml", "createTextNode")
            ),
            msg="app.js 应使用 textContent/转义渲染外部数据，避免 XSS",
        )

    # ---- 扫码登录 UI ----------------------------------------------------
    def test_login_ui_elements_present(self):
        html = self.html()
        css = self.css()
        for element_id in (
            "btn-login-qr",  # 设置弹窗「扫码登录」按钮
            "btn-logout",  # 设置弹窗「退出登录」按钮
            "login-modal",  # 登录弹窗
            "login-qr",  # 二维码 <img>
            "login-qr-expired",  # 二维码过期遮罩
            "btn-login-refresh",  # 刷新二维码按钮
            "login-status-text",  # 状态文案
        ):
            with self.subTest(id=element_id):
                self.assertIn(f'id="{element_id}"', html, msg=f"缺少登录 UI 元素 #{element_id}")
        self.assertIn('aria-label="B站账号"', html, msg="设置弹窗缺少 B站账号区")
        self.assertRegex(
            html,
            r'<img[^>]+id="login-qr"[^>]*>',
            msg="登录弹窗缺少二维码 <img> 元素",
        )
        self.assertIn("推荐扫码登录", html, msg="手动 Cookie 应作为高级方式并提示推荐扫码登录")
        # 二维码样式：白底、清晰尺寸（约 260-300px）
        self.assertRegex(
            css,
            r"\.login-qr[^{]*\{[^}]*width\s*:\s*\d+px",
            msg="style.css 缺少二维码尺寸样式",
        )

    def test_login_polling_and_qr_handling(self):
        js = self.js()
        self.assertRegex(
            js,
            r"/api/login/qrcode",
            msg="app.js 应调用 POST /api/login/qrcode",
        )
        self.assertRegex(
            js,
            r"/api/login/status\?session=",
            msg="app.js 应轮询 /api/login/status?session=",
        )
        self.assertRegex(
            js,
            r"encodeURIComponent\(\s*sessionId\s*\)",
            msg="session_id 作为查询参数应做 URL 编码",
        )
        # data URI 直接赋给 img.src，不能二次编码
        self.assertRegex(
            js,
            r"\.src\s*=\s*qr\b",
            msg="二维码 data URI 应直接赋给 img.src",
        )
        self.assertNotRegex(
            js,
            r"encodeURIComponent\(\s*qr\s*\)",
            msg="二维码 data URI 不能二次编码",
        )
        # 登录轮询间隔应在契约建议的 1.5-2s
        match = re.search(r"LOGIN_POLL_MS\s*=\s*(\d+)", js)
        self.assertIsNotNone(match, msg="app.js 缺少 LOGIN_POLL_MS 轮询常量")
        poll_ms = int(match.group(1))
        self.assertGreaterEqual(poll_ms, 1500, msg=f"登录轮询间隔过短：{poll_ms}ms")
        self.assertLessEqual(poll_ms, 2000, msg=f"登录轮询间隔过长：{poll_ms}ms")

    def test_login_close_stops_polling(self):
        js = self.js()
        self.assertRegex(
            js,
            r"function\s+stopLoginPolling\s*\(",
            msg="应存在停止登录轮询的逻辑",
        )
        self.assertRegex(
            js,
            r"clearTimeout\(\s*state\.login\.pollTimer\s*\)",
            msg="关闭登录弹窗时应 clearTimeout 停止轮询",
        )
        self.assertRegex(
            js,
            r"clearInterval\(\s*state\.login\.countdownTimer\s*\)",
            msg="关闭登录弹窗时应清理倒计时 timer",
        )
        # 登录弹窗应参与统一的 Esc/关闭处理
        self.assertIn("login-modal", js)

    # ---- 杜比回退提示 UI（warning + 未登录提示）-------------------------
    def test_dolby_warning_ui(self):
        html = self.html()
        js = self.js()
        css = self.css()

        # 1) 下载队列任务卡片渲染后端 warning 字段（橙色提示行，null 时隐藏）
        self.assertRegex(
            js,
            r"task\.warning|\.warning\b",
            msg="app.js 应读取 DownloadTask.warning 字段",
        )
        self.assertIn(
            "task-warning", js, msg="任务卡片应包含 warning 提示行元素"
        )
        self.assertIn(
            "task-warning", css, msg="style.css 应包含 .task-warning 橙色提示样式"
        )
        self.assertIn(
            "--warning", css, msg="warning 提示应使用醒目（橙色）颜色变量"
        )
        # 后端文案可能为「该视频支持杜比全景声…已回退标准音频」
        self.assertTrue(
            any(word in js or word in html for word in ("回退", "标准音频")),
            msg="前端缺少杜比回退相关提示文案",
        )
        # XSS 安全：warning 必须用 textContent 渲染
        self.assertRegex(
            js,
            r"warningText\.textContent\s*=\s*warningText",
            msg="warning 提示应使用 textContent 渲染（防 XSS）",
        )

        # 2) 未登录时杜比选项旁提示「未登录将自动回退标准音频」
        self.assertIn(
            'id="dolby-login-hint"', html, msg="下载选项缺少未登录杜比提示元素"
        )
        self.assertIn(
            "renderDolbyLoginHint",
            js,
            msg="app.js 应根据登录态渲染杜比未登录提示",
        )
        self.assertIn(
            "未登录将自动回退标准音频",
            js,
            msg="缺少「未登录将自动回退标准音频」提示文案",
        )
        self.assertRegex(
            js,
            r"login\.loggedIn",
            msg="杜比提示应依据登录态（/api/login/account）实时更新",
        )
        # 3) 任务完成时提示（toast）只弹一次
        self.assertIn(
            "warnedTaskIds", js, msg="任务完成 warning toast 应防重复弹出"
        )

    # ---- node 语法检查 --------------------------------------------------
    def test_app_js_syntax_with_node(self):
        app_js = APP_JS
        if not app_js.is_file():
            self.fail(f"app.js 不存在：{app_js}")
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用，跳过 `node --check web/app.js`")
        result = subprocess.run(
            [node, "--check", str(app_js)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=(
                "node --check web/app.js 语法检查失败：\n"
                f"stdout: {result.stdout}\nstderr: {result.stderr}"
            ),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
