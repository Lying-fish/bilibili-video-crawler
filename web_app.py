#!/usr/bin/env python3
"""视频爬虫网页版 —— 本地 Web 服务

用法：
    .venv/bin/python web_app.py                 # 默认 http://127.0.0.1:8765，自动打开浏览器
    .venv/bin/python web_app.py --port 8888     # 指定端口
    .venv/bin/python web_app.py --no-browser    # 不自动打开浏览器
    .venv/bin/python web_app.py --host 0.0.0.0  # 允许局域网访问（注意安全）

接口契约见 docs/WEB_UI_API.md。
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import OrderedDict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from bilibili_crawler import BilibiliCrawler, extract_bvid, extract_mid
from bili_login import LoginError, LoginManager, SessionNotFound
from web_core import (
    ALLOWED_SEARCH_ORDERS,
    AUDIO_CACHE_TTL,
    BVID_RE,
    COVER_ALLOWED_SUFFIXES,
    COVER_CACHE_LIMIT,
    COVER_CACHE_TTL,
    COVER_UA,
    LOOPBACK_HOSTNAMES,
    MAX_BODY_BYTES,
    ApiError,
    ConfigStore,
    TaskManager,
)

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
VERSION = "1.0.0"

log = logging.getLogger("biliweb")

# ---------------------------------------------------------------------------
# 爬虫实例管理（配置变化时重建）
# ---------------------------------------------------------------------------
class CrawlerService:
    def __init__(self, config: ConfigStore):
        self._config = config
        self._lock = threading.Lock()
        self._crawler: Optional[BilibiliCrawler] = None
        self._key: Optional[tuple] = None

    def get(self) -> BilibiliCrawler:
        cfg = self._config.get()
        key = (cfg["cookie"], cfg["sessdata"])
        with self._lock:
            if self._crawler is None or key != self._key:
                self._crawler = BilibiliCrawler(
                    cookie=cfg["cookie"], sessdata=cfg["sessdata"]
                )
                self._key = key
            return self._crawler

    def invalidate(self):
        with self._lock:
            self._crawler = None
            self._key = None


# ---------------------------------------------------------------------------
# 应用（路由处理 + 业务逻辑）
# ---------------------------------------------------------------------------
class App:
    def __init__(
        self,
        config_path: Optional[str] = None,
        static_dir: Optional[str] = None,
    ):
        self.static_dir = Path(static_dir or WEB_DIR).resolve()
        self.config = ConfigStore(config_path)
        self.crawlers = CrawlerService(self.config)
        self.tasks = TaskManager(self.config, self.crawlers)
        self.login = LoginManager(self.config, self.crawlers)
        self.started_at = time.time()
        self._audio_lock = threading.Lock()
        self._audio_cache: dict[str, tuple[float, dict]] = {}
        self._cover_lock = threading.Lock()
        self._cover_cache: "OrderedDict[str, tuple[float, bytes, str]]" = OrderedDict()

    # ---- 健康检查 / 配置 ----------------------------------------------
    def api_health(self) -> dict:
        cfg = self.config.snapshot()
        return {
            "status": "ok",
            "version": VERSION,
            "ffmpeg": cfg["ffmpeg"],
            "download_dir": cfg["download_dir"],
            "download_dir_exists": cfg["download_dir_exists"],
            "tasks": self.tasks.snapshot()["summary"],
        }

    def api_update_config(self, body: dict) -> dict:
        self.config.update(body)
        self.crawlers.invalidate()
        self.tasks.on_config_changed()
        # update() 返回的内部快照含明文 Cookie，响应前必须换成只写字段视图。
        return self.config.public_snapshot()

    # ---- 扫码登录 ------------------------------------------------------
    def api_login_qrcode(self, body: dict) -> dict:
        try:
            return self.login.start()
        except LoginError as exc:
            raise ApiError(502, str(exc))

    def api_login_status(self, session_id: str) -> dict:
        try:
            return self.login.status(session_id)
        except SessionNotFound:
            raise ApiError(404, "登录会话不存在或已过期")
        except LoginError as exc:
            raise ApiError(502, str(exc))

    def api_login_account(self, body: dict) -> dict:
        return self.login.account()

    def api_login_logout(self, body: dict) -> dict:
        try:
            return self.login.logout()
        except LoginError as exc:
            raise ApiError(500, str(exc))

    # ---- 查询 ----------------------------------------------------------
    def api_search(self, body: dict) -> dict:
        keyword = self._require_str(body, "keyword", max_length=100)
        pages = self._parse_int(body, "pages", default=1, low=1, high=5)
        order = str(body.get("order") or "totalrank")
        if order not in ALLOWED_SEARCH_ORDERS:
            raise ApiError(400, "排序方式无效")

        crawler = self.crawlers.get()
        videos: list[dict] = []
        seen: set[str] = set()
        try:
            for page in range(1, pages + 1):
                page_videos = crawler.search(
                    keyword, page=page, page_size=20, order=order, strict=True
                )
                for video in page_videos:
                    if video.bvid in seen:
                        continue
                    seen.add(video.bvid)
                    videos.append(video.to_dict())
                if len(page_videos) < 20:
                    break
                if page < pages:
                    time.sleep(0.4)
        except Exception as exc:
            raise ApiError(502, f"搜索失败：{self._friendly_error(exc)}")
        return {"videos": videos, "total": len(videos)}

    def api_up_videos(self, body: dict) -> dict:
        raw = self._require_str(body, "url_or_mid", max_length=500)
        pages = self._parse_int(body, "pages", default=3, low=1, high=10)
        crawler = self.crawlers.get()

        mid = extract_mid(raw)
        if not mid and raw.strip().isdigit():
            mid = raw.strip()
        if not mid:
            bvid = extract_bvid(raw)
            if bvid:
                try:
                    info = crawler.get_video_info(bvid, strict=True)
                except Exception as exc:
                    raise ApiError(502, f"获取视频信息失败：{self._friendly_error(exc)}")
                if info and info.owner_mid:
                    mid = str(info.owner_mid)
        if not mid:
            raise ApiError(400, "无法识别 UP 主，请输入空间链接或数字 mid")

        videos: list[dict] = []
        seen: set[str] = set()
        try:
            for page in range(1, pages + 1):
                page_videos = crawler.get_up_videos(
                    mid, page=page, page_size=30, strict=True
                )
                for video in page_videos:
                    if video.bvid in seen:
                        continue
                    seen.add(video.bvid)
                    videos.append(video.to_dict())
                if len(page_videos) < 30:
                    break
                if page < pages:
                    time.sleep(0.6)
        except Exception as exc:
            raise ApiError(502, f"获取 UP 主视频失败：{self._friendly_error(exc)}")
        return {"videos": videos, "total": len(videos), "mid": mid}

    def api_popular(self, body: dict) -> dict:
        pages = self._parse_int(body, "pages", default=1, low=1, high=5)
        crawler = self.crawlers.get()
        videos: list[dict] = []
        seen: set[str] = set()
        try:
            for page in range(1, pages + 1):
                page_videos = crawler.get_popular(page, strict=True)
                for video in page_videos:
                    if video.bvid in seen:
                        continue
                    seen.add(video.bvid)
                    videos.append(video.to_dict())
                if page < pages:
                    time.sleep(0.4)
        except Exception as exc:
            raise ApiError(502, f"获取热门视频失败：{self._friendly_error(exc)}")
        return {"videos": videos, "total": len(videos)}

    def api_ranking(self, body: dict) -> dict:
        try:
            rid = int(body.get("rid", 0))
        except (TypeError, ValueError):
            raise ApiError(400, "分区 ID 无效")
        if rid < 0 or rid > 9999:
            raise ApiError(400, "分区 ID 无效")
        crawler = self.crawlers.get()
        try:
            videos = crawler.get_ranking(rid, strict=True)
        except Exception as exc:
            raise ApiError(502, f"获取排行榜失败：{self._friendly_error(exc)}")
        return {"videos": [video.to_dict() for video in videos], "total": len(videos)}

    def api_video_info(self, body: dict) -> dict:
        raw = self._require_str(body, "url_or_bvid", max_length=500)
        bvid = extract_bvid(raw) or raw.strip()
        if not BVID_RE.match(bvid):
            raise ApiError(400, "请输入有效的 BV 号或视频链接")
        crawler = self.crawlers.get()
        try:
            info = crawler.get_video_info(bvid, strict=True)
        except Exception as exc:
            raise ApiError(502, f"获取视频信息失败：{self._friendly_error(exc)}")
        if info is None:
            raise ApiError(404, "视频不存在或已被删除")
        return {"video": info.to_dict()}

    def api_audio_formats(self, body: dict) -> dict:
        raw = self._require_str(body, "url_or_bvid", max_length=500)
        bvid = extract_bvid(raw) or raw.strip()
        # URL 作为 key 时必须保留 query：?p=2 这类分 P 参数不同，视频也不同。
        cache_key = bvid if BVID_RE.match(bvid) else raw
        now = time.time()
        with self._audio_lock:
            cached = self._audio_cache.get(cache_key)
            if cached and now - cached[0] < AUDIO_CACHE_TTL:
                return {"audio": cached[1]}

        crawler = self.crawlers.get()
        try:
            info = crawler.get_audio_formats_info(cache_key)
        except Exception as exc:
            log.warning("音频格式检测失败: %s", exc)
            # 失败不缓存：否则一次瞬时网络错误会伪装成「没有音轨」持续 10 分钟。
            message = str(exc).strip() or "未知错误"
            raise ApiError(502, f"音频格式检测失败：{message}")
        if not isinstance(info, dict):
            info = {}
        info.setdefault("dolby_atmos", [])
        info.setdefault("dts", [])
        info.setdefault("aac_320k", None)
        info.setdefault("all_audio", [])
        info.setdefault("has_dolby_atmos", False)
        info.setdefault("has_dts", False)

        with self._audio_lock:
            if len(self._audio_cache) > 100:
                for stale_key in list(self._audio_cache)[:20]:
                    self._audio_cache.pop(stale_key, None)
            self._audio_cache[cache_key] = (now, info)
        return {"audio": info}

    # ---- 下载 ----------------------------------------------------------
    def api_create_downloads(self, body: dict) -> dict:
        task_ids = self.tasks.add(body.get("items"), body.get("options"))
        return {"task_ids": task_ids}

    def api_cancel_download(self, task_id: str) -> dict:
        return self.tasks.cancel(task_id)

    def api_retry_download(self, task_id: str) -> dict:
        return self.tasks.retry(task_id)

    def api_remove_download(self, task_id: str) -> dict:
        return self.tasks.remove(task_id)

    def api_clear_downloads(self, body: dict) -> dict:
        return self.tasks.clear_finished()

    def api_reveal(self, body: dict) -> dict:
        raw_path = body.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ApiError(400, "缺少文件路径")
        target = os.path.abspath(os.path.expanduser(raw_path.strip()))
        allowed = self.tasks.has_path(target) or self._within_download_dir(target)
        if not allowed:
            raise ApiError(400, "仅支持在下载目录或已下载任务中显示文件")
        if not os.path.exists(target):
            raise ApiError(404, "文件不存在")
        try:
            if sys.platform == "darwin":
                subprocess.run(["open", "-R", target], check=False, timeout=10)
            else:
                subprocess.run(
                    ["open", os.path.dirname(target) or target],
                    check=False,
                    timeout=10,
                )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ApiError(500, f"打开文件管理器失败: {exc}")
        return {"revealed": True}

    def _within_download_dir(self, target: str) -> bool:
        download_dir = self.config.get()["download_dir"]
        try:
            base = os.path.realpath(os.path.expanduser(download_dir))
            candidate = os.path.realpath(target)
        except OSError:
            return False
        return candidate == base or candidate.startswith(base + os.sep)

    # ---- 封面代理 ------------------------------------------------------
    @staticmethod
    def _validated_cover_url(raw_url: str) -> str:
        url = raw_url
        if url.startswith("//"):
            url = "https:" + url
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            raise ApiError(400, "封面地址无效")
        host = (parsed.hostname or "").lower()
        if not host or not host.endswith(COVER_ALLOWED_SUFFIXES):
            raise ApiError(403, "不允许的图片域名")
        return url

    def fetch_cover(self, raw_url: str) -> tuple[bytes, str]:
        url = self._validated_cover_url(raw_url)

        now = time.time()
        with self._cover_lock:
            cached = self._cover_cache.get(url)
            if cached and now - cached[0] < COVER_CACHE_TTL:
                self._cover_cache.move_to_end(url)
                return cached[1], cached[2]

        # 不跟随第三方跳转，改成手动逐跳校验域名；同时用流式读取限制体积，
        # 避免上游返回超大响应时先全部读进内存。
        max_bytes = 8 * 1024 * 1024
        current = url
        data = b""
        content_type = ""
        for redirect_count in range(4):
            try:
                resp = requests.get(
                    current,
                    headers={
                        "User-Agent": COVER_UA,
                        "Referer": "https://www.bilibili.com/",
                    },
                    timeout=10,
                    stream=True,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                log.debug("封面下载失败 %s: %s", current, exc)
                raise ApiError(404, "封面下载失败")
            try:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location") or resp.headers.get(
                        "location"
                    )
                    if not location or redirect_count >= 3:
                        raise ApiError(404, "封面重定向次数过多")
                    current = self._validated_cover_url(
                        urllib.parse.urljoin(current, location)
                    )
                    continue
                if resp.status_code != 200:
                    raise ApiError(404, "封面不存在")
                content_type = (
                    (resp.headers.get("Content-Type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                if not content_type.startswith("image/"):
                    raise ApiError(404, "封面不是图片")
                chunks = []
                total = 0
                for chunk in resp.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ApiError(404, "封面为空或过大")
                    chunks.append(chunk)
                data = b"".join(chunks)
                if not data:
                    raise ApiError(404, "封面为空或过大")
                break
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    close()
        else:
            raise ApiError(404, "封面重定向次数过多")

        with self._cover_lock:
            self._cover_cache[url] = (now, data, content_type)
            self._cover_cache.move_to_end(url)
            while len(self._cover_cache) > COVER_CACHE_LIMIT:
                self._cover_cache.popitem(last=False)
        return data, content_type

    # ---- 工具方法 ------------------------------------------------------
    @staticmethod
    def _friendly_error(exc: Exception) -> str:
        return TaskManager._friendly_error(exc)

    @staticmethod
    def _require_str(body: dict, key: str, max_length: int = 500) -> str:
        if not isinstance(body, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        value = body.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ApiError(400, f"缺少参数 {key}")
        value = value.strip()
        if len(value) > max_length:
            raise ApiError(400, f"参数 {key} 过长")
        return value

    @staticmethod
    def _parse_int(body: dict, key: str, default: int, low: int, high: int) -> int:
        value = body.get(key, default)
        if value is None or value == "":
            return default
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ApiError(400, f"参数 {key} 必须是整数")
        if number < low or number > high:
            raise ApiError(400, f"参数 {key} 范围 {low}-{high}")
        return number


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------
class WebRequestHandler(BaseHTTPRequestHandler):
    server_version = f"BiliWeb/{VERSION}"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def log_message(self, fmt, *args):
        if "/api/downloads" in self.path or "/api/cover" in self.path:
            log.debug("%s - %s", self.address_string(), fmt % args)
            return
        log.info("%s - %s", self.address_string(), fmt % args)

    # ---- 分发 ----------------------------------------------------------
    def _dispatch(self, method: str):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            self._validate_host()
            if method == "GET" and path in ("/", "/index.html"):
                self._serve_static("index.html")
            elif path.startswith("/api/"):
                self._handle_api(method, path, query)
            elif method == "GET":
                self._serve_static(path.lstrip("/"))
            else:
                raise ApiError(404, "接口不存在")
        except ApiError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("请求处理异常: %s %s", method, self.path)
            try:
                self._send_json(500, {"ok": False, "error": "服务器内部错误"})
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _handle_api(self, method: str, path: str, query: dict):
        self._validate_api_request(method)
        app = self.app
        if method == "GET":
            if path == "/api/health":
                self._send_json(200, {"ok": True, "data": app.api_health()})
                return
            if path == "/api/config":
                self._send_json(200, {"ok": True, "data": app.config.public_snapshot()})
                return
            if path == "/api/downloads":
                self._send_json(200, {"ok": True, "data": app.tasks.snapshot()})
                return
            if path == "/api/login/status":
                session_id = (query.get("session") or [""])[0].strip()
                if not session_id:
                    raise ApiError(400, "缺少 session 参数")
                self._send_json(
                    200, {"ok": True, "data": app.api_login_status(session_id)}
                )
                return
            if path == "/api/login/account":
                self._send_json(200, {"ok": True, "data": app.api_login_account({})})
                return
            if path == "/api/export":
                self._send_export()
                return
            if path == "/api/cover":
                raw_url = (query.get("url") or [""])[0].strip()
                if not raw_url:
                    raise ApiError(400, "缺少 url 参数")
                data, content_type = app.fetch_cover(raw_url)
                self._send_bytes(200, data, content_type)
                return
            raise ApiError(404, "接口不存在")

        if method != "POST":
            raise ApiError(405, "不支持的请求方法")

        match = re.fullmatch(
            r"/api/downloads/([0-9a-f]{4,32})/(cancel|retry|remove)", path
        )
        if match:
            task_id, action = match.group(1), match.group(2)
            self._read_json_body()
            handler = {
                "cancel": app.api_cancel_download,
                "retry": app.api_retry_download,
                "remove": app.api_remove_download,
            }[action]
            self._send_json(200, {"ok": True, "data": handler(task_id)})
            return

        routes: dict[str, Callable[[dict], Any]] = {
            "/api/config": app.api_update_config,
            "/api/search": app.api_search,
            "/api/up_videos": app.api_up_videos,
            "/api/popular": app.api_popular,
            "/api/ranking": app.api_ranking,
            "/api/video_info": app.api_video_info,
            "/api/audio_formats": app.api_audio_formats,
            "/api/downloads": app.api_create_downloads,
            "/api/downloads/clear": app.api_clear_downloads,
            "/api/reveal": app.api_reveal,
            "/api/login/qrcode": app.api_login_qrcode,
            "/api/login/logout": app.api_login_logout,
        }
        handler = routes.get(path)
        if handler is None:
            raise ApiError(404, "接口不存在")
        body = self._read_json_body()
        self._send_json(200, {"ok": True, "data": handler(body)})

    # ---- 请求来源 / 媒体类型防护 ---------------------------------------
    def _is_loopback_bind(self) -> bool:
        host = str(self.server.server_address[0]).strip("[]").lower()
        return host in LOOPBACK_HOSTNAMES

    def _validate_host(self):
        """默认只监听本机时，拒绝 Host 不是本机地址的请求（防 DNS rebinding）。"""
        if not self._is_loopback_bind():
            # --host 0.0.0.0 / 局域网 IP 时 Host 本来就是任意局域网地址，无法白名单。
            return
        raw_host = (self.headers.get("Host") or "").strip()
        try:
            hostname = (urllib.parse.urlsplit("//" + raw_host).hostname or "").lower()
        except ValueError:
            hostname = ""
        if hostname not in LOOPBACK_HOSTNAMES:
            raise ApiError(403, "Host 校验失败：仅允许通过本机地址访问")

    def _validate_api_request(self, method: str):
        """挡住浏览器里其它网页对 localhost API 的跨站请求。"""
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed = urllib.parse.urlsplit(origin)
            host_header = (self.headers.get("Host") or "").strip().lower()
            hostname = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host_header:
                raise ApiError(403, "拒绝跨站 API 请求")
            if self._is_loopback_bind() and hostname not in LOOPBACK_HOSTNAMES:
                raise ApiError(403, "拒绝跨站 API 请求")

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            raise ApiError(403, "拒绝跨站 API 请求")

        if method == "POST":
            # 浏览器跨站发 JSON 必须先做 CORS 预检；服务端不提供 CORS 头，所以
            # 强制 application/json 会把 HTML 表单 / text/plain 的 CSRF 挡在门外。
            content_type = (
                (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            )
            if content_type != "application/json":
                raise ApiError(415, "POST 接口必须使用 Content-Type: application/json")

    # ---- 请求体 / 响应 -------------------------------------------------
    def _read_json_body(self) -> dict:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return {}
        try:
            length = int(raw_length)
        except ValueError:
            raise ApiError(400, "Content-Length 无效")
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError(413, "请求体过大")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return data

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        extra_headers: Optional[dict] = None,
        cache_control: str = "no-store",
    ):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(data)

    def _serve_static(self, relative_path: str):
        base = self.app.static_dir
        target = (base / relative_path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise ApiError(404, "页面不存在")
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            raise ApiError(404, "页面不存在")
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in (
            "application/javascript",
            "application/json",
        ):
            content_type = f"{content_type}; charset=utf-8"
        try:
            stat_result = target.stat()
            etag = f'"{stat_result.st_mtime_ns:x}-{stat_result.st_size:x}"'
            if (self.headers.get("If-None-Match") or "").strip() == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                return
            data = target.read_bytes()
        except OSError:
            raise ApiError(500, "读取静态文件失败")
        # 静态资源用 no-cache + ETag：浏览器每次会带 If-None-Match 验证，
        # 文件没变时返回 304，不重复传几十 KB 的 JS/CSS。
        self._send_bytes(
            200, data, content_type, {"ETag": etag}, cache_control="no-cache"
        )

    def _send_export(self):
        items = self.app.tasks.export()
        body = json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8")
        filename = (
            "bilibili_downloads_"
            + datetime.now().strftime("%Y%m%d_%H%M%S")
            + ".json"
        )
        self._send_bytes(
            200,
            body,
            "application/json; charset=utf-8",
            {"Content-Disposition": f'attachment; filename="{filename}"'},
        )


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------
def create_app(
    config_path: Optional[str] = None, static_dir: Optional[str] = None
) -> App:
    return App(config_path=config_path, static_dir=static_dir)


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    config_path: Optional[str] = None,
    static_dir: Optional[str] = None,
) -> ThreadingHTTPServer:
    app = create_app(config_path=config_path, static_dir=static_dir)
    httpd = ThreadingHTTPServer((host, int(port)), WebRequestHandler)
    httpd.daemon_threads = True
    httpd.app = app  # type: ignore[attr-defined]
    return httpd


def main(argv=None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="视频爬虫网页版")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument(
        "--config", default=None, help="配置文件路径（默认 config.json）"
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="启动后不自动打开浏览器"
    )
    args = parser.parse_args(argv)

    if not (BASE_DIR / "web" / "index.html").is_file():
        print("❌ 未找到 web/index.html，请确认 web 目录完整。")
        return 1

    try:
        httpd = create_server(args.host, args.port, args.config)
    except OSError as exc:
        print(f"❌ 无法启动服务（端口 {args.port} 可能被占用）: {exc}")
        return 1

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{display_host}:{httpd.server_address[1]}"
    cfg = httpd.app.config.snapshot()  # type: ignore[attr-defined]
    print("=" * 56)
    print("  🎬  视频爬虫网页版已启动")
    print(f"  🌐  地址: {url}")
    print(f"  📁  默认下载目录: {cfg['download_dir']}")
    print(f"  🎞️  ffmpeg: {'可用' if cfg['ffmpeg'] else '不可用（最高 720p）'}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 56)

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 服务已停止")
    finally:
        # 不取消线程池里的任务，非守护工作线程会让进程在退出时一直等待下载结束。
        httpd.app.tasks.shutdown()  # type: ignore[attr-defined]
        httpd.shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
