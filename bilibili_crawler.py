#!/usr/bin/env python3
"""
B站视频爬虫 — 支持搜索、UP主视频列表、热门视频、排行榜、视频下载等功能。
"""

import os
import re
import sys
import html
import json
import glob
import time
import uuid
import base64
import random
import string
import hashlib
import shutil
import logging
import threading
import urllib.parse
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Callable, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import yt_dlp

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
# 只取 logger，不在 import 时 basicConfig（否则会覆盖 web_app.main 的日志配置）。
log = logging.getLogger("bilibili")


class DownloadError(RuntimeError):
    """下载失败；message 可直接展示给用户。"""


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

# Safari macOS UA — B站会向 Safari 推送 HEVC/Dolby Atmos(E-AC-3) 流，
# 因为 Safari 原生支持这些编解码器，而 Chrome 不支持。
SAFARI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Version/18.0 Safari/605.1.15"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

API_TIMEOUT = 30
PAGE_SIZE = 30

# B站风控/限流错误码：-412 被拦截，-799 请求过于频繁，-352 风控校验失败
BILIBILI_RISK_CODES = (-412, -799, -352)

# WBI 签名混淆表（B站前端固定算法）
WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]

# 默认下载路径（跨平台，可在设置或 config.json 中修改）
DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads" / "视频爬虫")

# ffmpeg 候选路径：Finder / .command 启动时 PATH 可能不含 conda / homebrew
FFMPEG_CANDIDATES = (
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/opt/anaconda3/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)


def find_ffmpeg() -> Optional[str]:
    """查找 ffmpeg 可执行文件，找不到返回 None。"""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in FFMPEG_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def parse_duration(value) -> int:
    """把 'mm:ss' / 'hh:mm:ss' / 纯数字 统一解析为秒。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if not value:
        return 0
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    try:
        nums = [int(part) for part in text.split(":")]
    except ValueError:
        return 0
    total = 0
    for num in nums:
        total = total * 60 + num
    return total


def safe_int(value, default: int = 0) -> int:
    """宽松地转换成 int，失败时返回默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def clean_text(value) -> str:
    """把接口返回的文本统一成无 HTML 实体/标签的纯文本。"""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------
@dataclass
class VideoInfo:
    """视频信息"""
    bvid: str = ""
    title: str = ""
    desc: str = ""
    cover: str = ""
    duration: int = 0
    view: int = 0
    like: int = 0
    coin: int = 0
    favorite: int = 0
    share: int = 0
    danmaku: int = 0
    reply: int = 0
    pubdate: int = 0
    owner_name: str = ""
    owner_mid: int = 0
    owner_face: str = ""
    cid: int = 0
    url: str = ""

    @property
    def video_url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_api(data: dict) -> "VideoInfo":
        stat = data.get("stat", {})
        owner = data.get("owner", {})
        return VideoInfo(
            bvid=data.get("bvid", ""),
            title=clean_text(data.get("title", "")),
            desc=clean_text(data.get("desc", "")),
            cover=data.get("pic", ""),
            duration=data.get("duration", 0),
            view=stat.get("view", 0),
            like=stat.get("like", 0),
            coin=stat.get("coin", 0),
            favorite=stat.get("favorite", 0),
            share=stat.get("share", 0),
            danmaku=stat.get("danmaku", 0),
            reply=stat.get("reply", 0),
            pubdate=data.get("pubdate", 0),
            owner_name=clean_text(owner.get("name", "")),
            owner_mid=owner.get("mid", 0),
            owner_face=owner.get("face", ""),
            cid=data.get("cid", 0),
        )

    @staticmethod
    def from_search_api(item: dict) -> "VideoInfo":
        title = clean_text(item.get("title", ""))
        return VideoInfo(
            bvid=item.get("bvid", ""),
            title=title,
            desc=clean_text(item.get("description", "")),
            cover=item.get("pic", "") or "",
            duration=parse_duration(item.get("duration")),
            view=safe_int(item.get("play")),
            like=safe_int(item.get("like")),
            favorite=safe_int(item.get("favorites")),
            danmaku=safe_int(item.get("video_review")),
            reply=safe_int(item.get("review")),
            pubdate=safe_int(item.get("senddate") or item.get("pubdate")),
            owner_name=clean_text(item.get("author", "")),
            owner_mid=safe_int(item.get("mid")),
            owner_face=item.get("uface") or item.get("upic") or "",
        )

    @staticmethod
    def from_space_api(item: dict) -> "VideoInfo":
        """解析 UP 主空间投稿列表条目（字段与视频详情不同）。"""
        return VideoInfo(
            bvid=item.get("bvid", ""),
            title=clean_text(item.get("title", "")),
            desc=clean_text(item.get("description", "")),
            cover=item.get("pic", "") or "",
            duration=parse_duration(item.get("length") or item.get("duration")),
            view=safe_int(item.get("play")),
            danmaku=safe_int(item.get("video_review")),
            reply=safe_int(item.get("comment")),
            pubdate=safe_int(item.get("created")),
            owner_name=clean_text(item.get("author", "")),
            owner_mid=safe_int(item.get("mid")),
        )


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def extract_bvid(url: str) -> Optional[str]:
    """从各种B站URL中提取 BV 号"""
    patterns = [
        r"BV[a-zA-Z0-9]{10}",
        r"bvid=([a-zA-Z0-9]+)",
        r"/video/([a-zA-Z0-9]+)",
        r"b23\.tv/([a-zA-Z0-9]+)",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1) if "BV" not in pat else m.group(0)
    return None


def extract_mid(url: str) -> Optional[str]:
    """从UP主空间URL中提取 mid"""
    patterns = [
        r"space\.bilibili\.com/(\d+)",
        r"mid=(\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def format_number(n: int) -> str:
    """格式化大数字，如 12345 -> 1.2万"""
    if n >= 100000000:
        return f"{n / 100000000:.1f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def format_duration(seconds: int) -> str:
    """格式化时长"""
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# ---------------------------------------------------------------------------
# 核心爬虫类
# ---------------------------------------------------------------------------
class BilibiliCrawler:
    """B站视频爬虫"""

    def __init__(self, cookie: str = "", sessdata: str = ""):
        """
        Args:
            cookie: 完整的 Cookie 字符串
            sessdata: B站 SESSDATA（会自动构建 cookie）
        """
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        # requests.Session 本身不是线程安全的；Web 端会把同一个 crawler 同时用于
        # 搜索请求与多个下载线程的杜比检测。所有对 session 的读写都用这把锁串行化，
        # 避免刷新 buvid / 修改 Cookie 头时其他线程正好在发请求。
        self._http_lock = threading.RLock()

        self._raw_cookie = cookie or ""
        self._sessdata = sessdata or ""
        if cookie:
            self.session.headers["Cookie"] = cookie
        elif sessdata:
            self.session.headers["Cookie"] = f"SESSDATA={sessdata}"

        # B站搜索/UP主列表等接口需要 buvid3 指纹 Cookie，缺失会被风控 412
        self._buvid_lock = threading.Lock()
        self._buvid_ready = False
        self._wbi_lock = threading.Lock()
        self._wbi_key = ""
        self._wbi_key_time = 0.0
        self._ffmpeg_path = find_ffmpeg()

    # ---- 内部辅助 -------------------------------------------------------
    def _http_get(self, url: str, **kwargs):
        with self._http_lock:
            return self.session.get(url, **kwargs)

    def _cookie_header(self) -> str:
        with self._http_lock:
            return self.session.headers.get("Cookie", "") or ""

    def _has_cookie(self, name: str) -> bool:
        return f"{name}=" in self._cookie_header()

    def _set_cookie(self, name: str, value: str):
        """写入 Cookie 请求头（不存在则追加，存在则替换）。"""
        if not value:
            return
        with self._http_lock:
            pairs = [p.strip() for p in self._cookie_header().split(";") if p.strip()]
            pairs = [p for p in pairs if not p.startswith(f"{name}=")]
            pairs.append(f"{name}={value}")
            self.session.headers["Cookie"] = "; ".join(pairs)

    def _remove_cookie(self, name: str):
        with self._http_lock:
            pairs = [p.strip() for p in self._cookie_header().split(";") if p.strip()]
            pairs = [p for p in pairs if not p.startswith(f"{name}=")]
            if pairs:
                self.session.headers["Cookie"] = "; ".join(pairs)
            else:
                self.session.headers.pop("Cookie", None)

    def _build_ytdlp_cookiejar(self):
        """把当前 Cookie 注入成 yt-dlp 的 cookiejar。

        新版 yt-dlp 已弃用 ``http_headers.Cookie`` 传 Cookie：这种方式会把 Cookie
        只绑定到下载域名，导致 api.bilibili.com 的请求变成匿名请求——登录用户也会
        因此拿不到杜比全景声 / 高码率音轨（表现为静默回退到普通 AAC）。
        这里统一构造 YoutubeDLCookieJar 并注入，保证 API 请求也带登录态。
        """
        cookie = self._cookie_header()
        if not cookie.strip():
            return None
        try:
            from http.cookiejar import Cookie
            from yt_dlp.cookies import YoutubeDLCookieJar

            jar = YoutubeDLCookieJar()
            for pair in cookie.split(";"):
                pair = pair.strip()
                if not pair or "=" not in pair:
                    continue
                name, value = pair.split("=", 1)
                name, value = name.strip(), value.strip()
                if not name or any(ch in name for ch in "\t\r\n ;="):
                    continue
                if any(ch in value for ch in "\t\r\n"):
                    continue
                jar.set_cookie(
                    Cookie(
                        0, name, value, None, False,
                        ".bilibili.com", True, True, "/", True,
                        True, None, True, None, None, {},
                    )
                )
            return jar
        except Exception as exc:  # 构造失败不阻塞下载，退回匿名请求
            log.warning("构建 yt-dlp Cookie 失败: %s", exc)
            return None

    def _ensure_buvid(self):
        """确保请求头里带 buvid3 / buvid4 指纹 Cookie。"""
        if self._buvid_ready:
            return
        with self._buvid_lock:
            if self._buvid_ready:
                return
            if not self._has_cookie("buvid3"):
                buvid3 = buvid4 = ""
                try:
                    resp = self._http_get(
                        "https://api.bilibili.com/x/frontend/finger/spi",
                        timeout=8,
                    )
                    finger = (resp.json() or {}).get("data") or {}
                    buvid3 = finger.get("b_3") or ""
                    buvid4 = finger.get("b_4") or ""
                except Exception as exc:  # 网络异常时用随机指纹兜底
                    log.debug("获取 buvid 指纹失败: %s", exc)
                if not buvid3:
                    buvid3 = uuid.uuid4().hex.upper() + "infoc"
                self._set_cookie("buvid3", buvid3)
                if buvid4:
                    self._set_cookie("buvid4", buvid4)
            self._buvid_ready = True

    def _refresh_buvid(self):
        """清除并重新获取 buvid 指纹（风控 412 后重试用）。"""
        with self._buvid_lock:
            self._remove_cookie("buvid3")
            self._remove_cookie("buvid4")
            self._buvid_ready = False
        self._ensure_buvid()

    @staticmethod
    def _is_412(exc: Exception) -> bool:
        response = getattr(exc, "response", None)
        return getattr(response, "status_code", None) == 412

    def _get_wbi_key(self) -> str:
        """获取（并缓存）WBI 签名密钥，失败返回空串。"""
        now = time.time()
        if self._wbi_key and now - self._wbi_key_time < 3600:
            return self._wbi_key
        with self._wbi_lock:
            if self._wbi_key and time.time() - self._wbi_key_time < 3600:
                return self._wbi_key
            try:
                self._ensure_buvid()
                resp = self._http_get(
                    "https://api.bilibili.com/x/web-interface/nav", timeout=10
                )
                wbi_img = (resp.json() or {}).get("data", {}).get("wbi_img", {}) or {}
                img_key = (wbi_img.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
                sub_key = (wbi_img.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
                raw_key = img_key + sub_key
                self._wbi_key = "".join(
                    raw_key[i] for i in WBI_MIXIN_KEY_ENC_TAB
                )[:32]
                self._wbi_key_time = time.time()
            except Exception as exc:
                log.debug("获取 WBI key 失败: %s", exc)
                self._wbi_key = ""
            return self._wbi_key

    def _sign_wbi(self, params: dict) -> dict:
        """按 B站 WBI 算法给查询参数加 wts / w_rid 签名。"""
        signed = dict(params)
        signed["wts"] = int(time.time())
        signed = {
            key: "".join(ch for ch in str(value) if ch not in "!'()*")
            for key, value in signed.items()
        }
        query = urllib.parse.urlencode(sorted(signed.items()))
        wbi_key = self._get_wbi_key()
        if wbi_key:
            signed["w_rid"] = hashlib.md5((query + wbi_key).encode()).hexdigest()
        return signed

    def _get(self, url: str, **kwargs) -> dict:
        """发送 GET 请求并返回 JSON。

        自动补充 buvid 指纹；遇到 412 / -799(请求过于频繁) 时退避重试。
        """
        kwargs.setdefault("timeout", API_TIMEOUT)
        self._ensure_buvid()
        attempts = 0
        while True:
            attempts += 1
            try:
                resp = self._http_get(url, **kwargs)
                resp.raise_for_status()
                data = resp.json()
            except requests.HTTPError as exc:
                if not self._is_412(exc) or attempts > 3:
                    raise
                log.warning("接口触发 B 站风控(412)，刷新指纹后重试: %s", url)
                self._refresh_buvid()
                time.sleep(1.0)
                continue
            code = data.get("code")
            if code in BILIBILI_RISK_CODES and attempts <= 3:
                wait = 1.5 * attempts
                log.warning(
                    "接口触发风控/限流 code=%s，刷新指纹并等待 %.1fs 后重试: %s",
                    code,
                    wait,
                    url,
                )
                # 限流可能针对 buvid 指纹，换一个指纹再试
                self._refresh_buvid()
                time.sleep(wait)
                continue
            if code != 0:
                raise RuntimeError(
                    f"API 错误 code={code}: {data.get('message', '未知')}"
                )
            return data.get("data", {})

    # ---- 视频信息 -------------------------------------------------------
    def get_video_info(self, bvid: str, strict: bool = False) -> Optional[VideoInfo]:
        """获取单个视频详细信息"""
        url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
        try:
            data = self._get(url)
            info = VideoInfo.from_api(data)
            info.url = f"https://www.bilibili.com/video/{bvid}"
            return info
        except Exception as e:
            log.error("获取视频信息失败 [%s]: %s", bvid, e)
            if strict:
                raise
            return None

    def batch_get_video_info(self, bvids: list, max_workers: int = 5) -> list[VideoInfo]:
        """并发获取多个视频信息"""
        results = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(self.get_video_info, bv): bv for bv in bvids}
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    results.append(res)
        return results

    # ---- 搜索 -----------------------------------------------------------
    def search(
        self,
        keyword: str,
        page: int = 1,
        page_size: int = 20,
        order: str = "totalrank",
        duration: int = 0,
        tids: int = 0,
        strict: bool = False,
    ) -> list[VideoInfo]:
        """
        搜索视频

        Args:
            keyword:   搜索关键词
            page:      页码
            page_size: 每页数量 (最大 50)
            order:     排序方式: totalrank(综合) / click(播放) / pubdate(最新) /
                       stow(收藏) / dm(弹幕)
            duration:  时长筛选: 0=全部, 1=<10min, 2=10-30min, 3=30-60min, 4=>60min
            tids:      分区 ID，0 为全部
        """
        url = "https://api.bilibili.com/x/web-interface/search/type"
        params = {
            "search_type": "video",
            "keyword": keyword,
            "page": page,
            "page_size": min(page_size, 50),
            "order": order,
            "duration": duration,
            "tid": tids,
        }
        try:
            data = self._get(url, params=params)
            results = []
            for item in data.get("result", []):
                results.append(VideoInfo.from_search_api(item))
            return results
        except Exception as e:
            log.error("搜索失败: %s", e)
            if strict:
                raise
            return []

    # ---- UP主视频列表 ---------------------------------------------------
    def get_up_videos(
        self, mid: str, page: int = 1, page_size: int = 30, strict: bool = False
    ) -> list[VideoInfo]:
        """获取 UP 主投稿视频列表（WBI 签名，兼容新版风控）"""
        referer = f"https://space.bilibili.com/{mid}/video"
        query = {
            "keyword": "",
            "mid": mid,
            "order": "pubdate",
            "order_avoided": "true",
            "platform": "web",
            "pn": page,
            "ps": min(page_size, 50),
            "tid": 0,
            "web_location": 1550101,
            "dm_img_list": "[]",
            "dm_img_str": base64.b64encode(
                "".join(random.choices(string.printable, k=random.randint(16, 64))).encode()
            )[:-2].decode(),
            "dm_cover_img_str": base64.b64encode(
                "".join(random.choices(string.printable, k=random.randint(32, 128))).encode()
            )[:-2].decode(),
            "dm_img_inter": '{"ds":[],"wh":[6093,6631,31],"of":[430,760,380]}',
        }
        try:
            data = self._get(
                "https://api.bilibili.com/x/space/wbi/arc/search",
                params=self._sign_wbi(query),
                headers={"Referer": referer},
            )
            vlist = data.get("list", {}).get("vlist", [])
            return [VideoInfo.from_space_api(v) for v in vlist]
        except Exception as e:
            log.warning("WBI 接口获取 UP 主视频失败，尝试旧接口: %s", e)
            try:
                data = self._get(
                    "https://api.bilibili.com/x/space/arc/search",
                    params={
                        "mid": mid,
                        "ps": min(page_size, 50),
                        "pn": page,
                        "order": "pubdate",
                    },
                    headers={"Referer": referer},
                )
                vlist = data.get("list", {}).get("vlist", [])
                return [VideoInfo.from_space_api(v) for v in vlist]
            except Exception as e2:
                log.error("获取UP主视频列表失败 [mid=%s]: %s", mid, e2)
                if strict:
                    raise
                return []

    def get_up_all_videos(self, mid: str, max_pages: int = 5) -> list[VideoInfo]:
        """获取 UP 主多页视频（按页顺序，遇到空页提前结束）"""
        all_videos: list[VideoInfo] = []
        for pn in range(1, max_pages + 1):
            videos = self.get_up_videos(mid, pn, PAGE_SIZE)
            if not videos:
                break
            all_videos.extend(videos)
            if len(videos) < PAGE_SIZE:
                break
            time.sleep(0.6)  # 控制请求频率，避免 -799 限流
        return all_videos

    # ---- 热门视频 -------------------------------------------------------
    def get_popular(self, pn: int = 1, ps: int = 20, strict: bool = False) -> list[VideoInfo]:
        """获取热门视频"""
        url = "https://api.bilibili.com/x/web-interface/popular"
        params = {"pn": pn, "ps": min(ps, 50)}
        try:
            data = self._get(url, params=params)
            results = []
            for item in data.get("list", []):
                results.append(VideoInfo.from_api(item))
            return results
        except Exception as e:
            log.error("获取热门视频失败: %s", e)
            if strict:
                raise
            return []

    # ---- 排行榜 ---------------------------------------------------------
    def get_ranking(self, rid: int = 0, day: int = 3, strict: bool = False) -> list[VideoInfo]:
        """
        获取排行榜
        Args:
            rid: 分区ID，0=全站
            day: 3=三日榜, 7=周榜
        """
        url = "https://api.bilibili.com/x/web-interface/ranking/v2"
        params = {"rid": rid, "type": "all"}
        try:
            data = self._get(url, params=params)
            results = []
            for item in data.get("list", []):
                results.append(VideoInfo.from_api(item))
            return results
        except Exception as e:
            log.error("获取排行榜失败: %s", e)
            if strict:
                raise
            return []

    # ---- 音频格式检测 ---------------------------------------------------
    def get_audio_formats_info(self, url_or_bvid: str) -> dict:
        """
        查询视频的可用音频格式，返回详细信息。

        B站会根据 User-Agent 判断客户端能力：
        - Safari UA → 可能返回 Dolby Atmos (E-AC-3) / HEVC
        - Chrome UA → 通常不会返回 Dolby Atmos
        因此本方法会先用 Safari UA 检测，未登录时回退到默认 UA。

        Returns:
            {
                "dolby_atmos": [{"format_id": "30250", "codec": "ec-3", "desc": "杜比全景声", ...}, ...],
                "dts": [{"format_id": "30251", ...}, ...],
                "aac_320k": {"format_id": "30280", ...},
                "all_audio": [...],
                "has_dolby_atmos": True/False,
                "has_dts": True/False,
            }
        """
        if not url_or_bvid.startswith("http"):
            url_or_bvid = f"https://www.bilibili.com/video/{url_or_bvid}"

        # 构建需要尝试的 UA 列表：优先 Safari（可触发杜比流），回退默认
        ua_list = [SAFARI_HEADERS, DEFAULT_HEADERS]
        cookie_jar = self._build_ytdlp_cookiejar()

        result = {
            "dolby_atmos": [],
            "dts": [],
            "aac_320k": None,
            "all_audio": [],
            "has_dolby_atmos": False,
            "has_dts": False,
        }

        dolby_keywords = ["dolby", "atmos", "杜比", "全景声", "ec-3", "eac3", "ddp"]
        dts_keywords = ["dts", "dts-x", "dtsx"]

        for headers in ua_list:
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 30,
                "http_headers": dict(headers),
            }
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    if cookie_jar is not None:
                        ydl.cookiejar = cookie_jar
                    info = ydl.extract_info(url_or_bvid, download=False)
                    formats = info.get("formats", [])

                    for fmt in formats:
                        note = (fmt.get("format_note", "") or "").lower()
                        acodec = (fmt.get("acodec", "") or "").lower()
                        fmt_id = fmt.get("format_id", "")
                        abr = fmt.get("abr") or fmt.get("tbr") or 0
                        ext = fmt.get("ext", "")

                        audio_info = {
                            "format_id": fmt_id,
                            "codec": acodec,
                            "ext": ext,
                            "bitrate": int(abr) if abr else 0,
                            "desc": fmt.get("format_note", ""),
                            "format": fmt.get("format", ""),
                        }

                        has_audio = acodec != "none" and (
                            fmt.get("vcodec", "") == "none" or fmt.get("acodec", "") != "none"
                        )

                        if has_audio and fmt.get("vcodec", "") == "none":
                            result["all_audio"].append(audio_info)

                            if "aac" in acodec and abr and int(abr) >= 300:
                                result["aac_320k"] = audio_info

                            is_dolby = any(kw in note or kw in acodec for kw in dolby_keywords)
                            if is_dolby:
                                result["dolby_atmos"].append(audio_info)

                            is_dts = any(kw in note or kw in acodec for kw in dts_keywords)
                            if is_dts:
                                result["dts"].append(audio_info)

                        elif has_audio and any(kw in note for kw in dolby_keywords):
                            result["dolby_atmos"].append(audio_info)

                    result["has_dolby_atmos"] = len(result["dolby_atmos"]) > 0
                    result["has_dts"] = len(result["dts"]) > 0

                    # Safari UA 成功获取到格式就直接返回
                    if result["all_audio"]:
                        return result

            except Exception as e:
                ua_label = "Safari" if headers is SAFARI_HEADERS else "默认"
                log.debug("使用 %s UA 获取音频格式失败: %s", ua_label, e)
                continue

        log.error("所有 UA 均无法获取音频格式信息")
        return result

    def get_dolby_atmos_format_id(self, url_or_bvid: str) -> Optional[str]:
        """
        获取杜比全景声音轨的 format_id，没有则返回 None。
        优先返回纯音频流ID，其次返回包含杜比的音视频流ID。
        """
        info = self.get_audio_formats_info(url_or_bvid)
        if not info["has_dolby_atmos"]:
            return None

        # 优先纯音频流
        for fmt in info["dolby_atmos"]:
            if fmt.get("codec", "") != "none":
                return fmt["format_id"]

        # 回退：任何包含杜比的格式
        return info["dolby_atmos"][0]["format_id"]

    def get_dolby_status(self, url_or_bvid: str) -> dict:
        """检测视频的杜比全景声支持情况（官方 playurl 接口，速度快）。

        B站对杜比/Hi-Res 音轨有登录与大会员权限要求：未登录时接口会返回
        ``dash.dolby.audio = null``，但 ``dash.dolby.type`` / ``dash.flac.display``
        仍可反映视频本身是否支持杜比。

        Returns:
            {
                "supported": 视频本身是否标记支持杜比全景声,
                "available": 当前请求是否可获取杜比音轨（已登录且有权限）,
                "format_id": 可获取时的音轨 format_id（如 "30250"）,
                "need_login": 是否因未登录而拿不到杜比音轨,
                "flac": 视频是否支持 Hi-Res 无损,
                "message": 可直接展示给用户的中文提示,
            }
        """
        result = {
            "supported": False,
            "available": False,
            "format_id": None,
            "need_login": False,
            "flac": False,
            "message": "",
        }
        text = (url_or_bvid or "").strip()
        bvid = extract_bvid(text) or (text if text.startswith("BV") else "")
        if not bvid:
            result["message"] = "无法识别视频 BV 号，已回退标准音频"
            return result

        try:
            view = self._get(
                "https://api.bilibili.com/x/web-interface/view",
                params={"bvid": bvid},
            )
            cid = view.get("cid") or 0
            if not cid:
                pages = view.get("pages") or []
                cid = (pages[0] or {}).get("cid", 0) if pages else 0
            if not cid:
                raise RuntimeError("未获取到 cid")

            # 杜比音轨需要 Safari UA 才会被 B站下发
            headers = dict(SAFARI_HEADERS)
            cookie_header = self._cookie_header()
            if cookie_header:
                headers["Cookie"] = cookie_header
            data = self._get(
                "https://api.bilibili.com/x/player/playurl",
                params={"bvid": bvid, "cid": cid, "fnval": 4048, "fnver": 0, "fourk": 1},
                headers=headers,
            )
        except Exception as exc:
            log.debug("杜比全景声状态检测失败: %s", exc)
            result["message"] = "杜比全景声状态检测失败，已回退标准音频"
            return result

        dash = data.get("dash") or {}
        dolby = dash.get("dolby") or {}
        dolby_audio = dolby.get("audio") or []
        flac = dash.get("flac") or {}
        flac_display = bool(flac.get("display"))
        result["flac"] = flac_display

        if dolby_audio:
            first = dolby_audio[0] or {}
            format_id = str(first.get("id") or "")
            if format_id:
                result.update(
                    supported=True,
                    available=True,
                    format_id=format_id,
                    message="已获取杜比全景声音轨",
                )
                return result

        supported = bool(dolby.get("type") or 0) or flac_display
        if not supported:
            result["message"] = "该视频没有杜比全景声音轨，已回退标准音频"
            return result

        logged_in = bool(
            self._raw_cookie
            or self._sessdata
            or self._has_cookie("SESSDATA")
        )
        result.update(supported=True, need_login=not logged_in)
        if logged_in:
            result["message"] = (
                "该视频支持杜比全景声，但当前账号无法获取（通常需要 B 站大会员），"
                "已回退标准音频"
            )
        else:
            result["message"] = (
                "该视频支持杜比全景声，但需要登录 B 站账号（通常需大会员）才能获取，"
                "已回退标准音频"
            )
        return result

    def has_dolby_atmos(self, url_or_bvid: str) -> bool:
        """快速检查视频是否支持杜比全景声"""
        info = self.get_audio_formats_info(url_or_bvid)
        return info["has_dolby_atmos"]

    def print_audio_formats(self, url_or_bvid: str):
        """打印可用音频格式列表"""
        info = self.get_audio_formats_info(url_or_bvid)
        print("\n  🎵 可用音频格式:")
        print(f"  {'─' * 50}")

        if not info["all_audio"]:
            print("    (未找到纯音频流，音频可能内嵌在视频流中)")
        else:
            for fmt in info["all_audio"]:
                tag = ""
                if fmt in info["dolby_atmos"]:
                    tag = " 🎧 杜比全景声"
                elif fmt in info["dts"]:
                    tag = " 🎧 DTS"
                elif fmt == info.get("aac_320k"):
                    tag = " ⭐ 高品质"
                print(f"    ID:{fmt['format_id']:<8} {fmt['codec']:<12} "
                      f"{fmt['bitrate']}kbps  {fmt['desc']}{tag}")

        if info["has_dolby_atmos"]:
            print("\n  ✅ 该视频支持杜比全景声！")
        elif info["has_dts"]:
            print("\n  ✅ 该视频支持 DTS 环绕声！")
        else:
            print("\n  ℹ️  未检测到杜比全景声或 DTS 音轨")

    # ---- 视频下载 -------------------------------------------------------
    @staticmethod
    def _has_ffmpeg() -> bool:
        """检查 ffmpeg 是否可用（含常见安装路径兜底）"""
        return find_ffmpeg() is not None

    @staticmethod
    def _ffmpeg_location() -> Optional[str]:
        """返回 ffmpeg 二进制路径，供 yt-dlp 合并音视频流使用。"""
        return find_ffmpeg()

    def _build_format(
        self, quality: str, max_resolution: int,
        prefer_dolby_atmos: bool = False,
        dolby_atmos_id: Optional[str] = None,
    ) -> str:
        """
        构建 yt-dlp format 字符串，自动适配有无 ffmpeg 的情况。

        max_resolution 分辨率对照:
          0     = 仅音频
          480   = 480p
          720   = 720p
          1080  = 1080p（默认）
          2160  = 4K
          4320  = 8K
          9999  = 最高可用（含 4K/8K/HDR/杜比视界）

        有 ffmpeg: bestvideo+bestaudio（分离流下载后合并）
        无 ffmpeg: B站内置音视频格式兜底
        """
        if quality != "best":
            # 仅音频模式下若用户指定了杜比音轨，优先用杜比（否则 yt-dlp 可能选 FLAC/AAC）
            if prefer_dolby_atmos and dolby_atmos_id and quality == "bestaudio":
                return f"{dolby_atmos_id}/bestaudio"
            return quality

        if not self._has_ffmpeg():
            # B站 ID: 64=720p, 32=480p, 16=360p（均含音频）
            log.warning("ffmpeg 未安装，将下载内置音视频流（最高 720p）。安装 ffmpeg 后可获得高清画质。")
            if max_resolution >= 720 or max_resolution == 9999:
                return "64/32/16/best"
            elif max_resolution >= 480:
                return "32/16/best"
            else:
                return "16/best"

        if max_resolution == 0:
            # 仅音频模式：如果启用了杜比，优先选杜比音轨
            if prefer_dolby_atmos:
                return f"{dolby_atmos_id or '30250'}/30280/bestaudio"
            return "bestaudio"

        # 构建音频选择部分
        if prefer_dolby_atmos and dolby_atmos_id:
            # 优先杜比全景声音轨，回退到 320k AAC，再回退到最佳音频
            audio_selector = f"{dolby_atmos_id}/30280/bestaudio"
            log.info("🎧 已启用杜比全景声音轨偏好 (format_id=%s)", dolby_atmos_id)
        elif prefer_dolby_atmos:
            # 用户想用杜比但没指定 ID，尝试常见 B站杜比 format ID
            audio_selector = "30250/30251/30280/bestaudio"
            log.info("🎧 尝试杜比全景声 (30250/30251)...")
        else:
            audio_selector = "30280/bestaudio"

        # 不再把 B 站清晰度编号（120/116/112/80...）当作 yt-dlp 的 format_id：
        # 它们是 qn 值，而 yt-dlp 的 DASH format_id 形如 30016/30032/30080/30280。
        # 用 height 过滤选视频，再严格与音频成对组合。
        if max_resolution == 9999:
            video_selector = "bestvideo"
            fallback_selector = "best"
        else:
            video_selector = f"bestvideo[height<={max_resolution}]"
            # 无 ffmpeg 时才会走到这里（前面已返回内置音视频流兜底），
            # 这个分支只为兼容直接调用 _build_format 的场景。
            fallback_selector = f"best[height<={max_resolution}]"

        # 语义提醒：yt-dlp 里 `+` 的优先级高于 `/`。必须给音频候选整体加括号，
        # 否则 `video+30280/bestaudio` 会把 bestaudio 拆成独立的纯音频候选。
        return f"({video_selector}+({audio_selector}))/{fallback_selector}"

    def download_video(
        self,
        url_or_bvid: str,
        output_dir: str = DEFAULT_DOWNLOAD_DIR,
        quality: str = "best",
        max_resolution: int = 1080,
        prefer_dolby_atmos: bool = False,
        progress_callback: Optional[Callable[[dict], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        dolby_atmos_id: Optional[str] = None,
    ) -> Optional[str]:
        """
        下载单个视频

        Args:
            url_or_bvid:        视频URL或BV号
            output_dir:         保存目录
            quality:            best / worst / bestvideo / bestaudio
            max_resolution:     最高分辨率限制
            prefer_dolby_atmos: 是否优先下载杜比全景声音轨
            progress_callback:  进度回调（可选；传入后由调用方接管进度展示，不再打印到终端）
            cancel_check:       取消检查回调，返回 True 时中止下载（可选）

        Returns:
            下载的文件路径；取消时返回 None。其它失败抛出 DownloadError
            （保留 yt-dlp 的原始错误信息，供任务队列展示）。
        """
        if not url_or_bvid.startswith("http"):
            url_or_bvid = f"https://www.bilibili.com/video/{url_or_bvid}"

        Path(output_dir).mkdir(parents=True, exist_ok=True)

        # 如果用户要求杜比全景声，先检测是否可用（调用方可预先检测并传入 format_id）
        if prefer_dolby_atmos and dolby_atmos_id is None:
            dolby_atmos_id = self.get_dolby_atmos_format_id(url_or_bvid)
        if prefer_dolby_atmos:
            if dolby_atmos_id:
                log.info("🎧 使用杜比全景声音轨: format_id=%s", dolby_atmos_id)
            else:
                log.warning("⚠️  未检测到杜比全景声音轨，将回退到标准音频")

        format_str = self._build_format(quality, max_resolution, prefer_dolby_atmos, dolby_atmos_id)
        log.info("下载格式: %s", format_str)

        # 杜比全景声需要 Safari UA 才能触发 B站 推送 E-AC-3 流
        download_headers = dict(SAFARI_HEADERS) if prefer_dolby_atmos else dict(DEFAULT_HEADERS)

        def _callback_progress_hook(d: dict):
            if cancel_check is not None and cancel_check():
                raise yt_dlp.utils.DownloadCancelled("用户已取消下载")
            if progress_callback is not None:
                progress_callback(d)

        progress_hooks = (
            [_callback_progress_hook]
            if (progress_callback is not None or cancel_check is not None)
            else [self._progress_hook]
        )

        # post_hooks 在合并/移动完成后由 yt-dlp 调用，拿到的是最终文件路径。
        # 不要再根据标题自行拼文件名：yt-dlp 的 sanitize 规则与本文件的
        # _sanitize_filename 不同（如 "/"→"⧸"、":"→"："），标题含这些字符时
        # glob 会匹配不到，旧的 fallback 甚至会返回一个不存在的路径。
        captured_paths: list[str] = []

        def _post_hook(path):
            if isinstance(path, str) and path:
                captured_paths.append(path)

        ydl_opts = {
            "format": format_str,
            "outtmpl": os.path.join(output_dir, "%(title).100s [%(id)s].%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": progress_hooks,
            "post_hooks": [_post_hook],
            "merge_output_format": "mp4",
            "socket_timeout": 60,
            "retries": 5,
            "fragment_retries": 10,
            "http_headers": download_headers,
            "extractor_args": {
                "bilibili": {
                    "prefer_mobile": True,
                }
            },
        }

        ffmpeg_path = self._ffmpeg_location()
        if ffmpeg_path:
            ydl_opts["ffmpeg_location"] = ffmpeg_path

        cookie_jar = self._build_ytdlp_cookiejar()

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                if cookie_jar is not None:
                    ydl.cookiejar = cookie_jar
                info = ydl.extract_info(url_or_bvid, download=False)
                title = info.get("title", "video")[:100]
                log.info("开始下载: %s", title)
                ydl.download([url_or_bvid])

                filepath = self._resolve_downloaded_path(
                    ydl, info, output_dir, title, captured_paths
                )
                log.info("下载完成: %s", filepath)
                return filepath
        except yt_dlp.utils.DownloadCancelled:
            log.info("下载已取消: %s", url_or_bvid)
            return None
        except DownloadError:
            raise
        except Exception as e:
            log.error("下载失败: %s", e)
            raise DownloadError(str(e).strip() or e.__class__.__name__) from e

    def _resolve_downloaded_path(
        self,
        ydl,
        info: dict,
        output_dir: str,
        title: str,
        captured_paths: list[str],
    ) -> str:
        """按可信度从高到低确认真正落盘的文件路径。"""
        info = info if isinstance(info, dict) else {}
        candidates: list[str] = list(reversed(captured_paths))
        candidates.append(info.get("filepath"))
        for entry in info.get("requested_downloads") or []:
            if isinstance(entry, dict):
                candidates.append(entry.get("filepath"))

        prepare = getattr(ydl, "prepare_filename", None)
        if callable(prepare):
            try:
                prepared = prepare(info)
            except Exception:
                prepared = None
            if isinstance(prepared, str) and prepared:
                candidates.append(prepared)
                candidates.extend(
                    glob.glob(glob.escape(os.path.splitext(prepared)[0]) + ".*")
                )

        # 最后才用旧式 glob 兜底，兼容 mock/旧版 yt-dlp 没有触发 post_hooks 的情况。
        safe_title = self._sanitize_filename(str(title)[:100])
        video_id = info.get("id", "")
        if safe_title and video_id:
            # glob 会把 "[BV...]" 当字符集，必须转义，否则含 [id] 的模板永远匹配不到。
            pattern = os.path.join(
                output_dir, glob.escape(f"{safe_title} [{video_id}]") + ".*"
            )
            candidates.extend(
                sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
            )

        for raw in candidates:
            if isinstance(raw, str) and raw and os.path.isfile(raw):
                return os.path.abspath(raw)
        raise DownloadError("下载已完成，但未能确认输出文件路径（文件可能被移动或重命名）")

    def batch_download(
        self,
        urls_or_bvids: list,
        output_dir: str = DEFAULT_DOWNLOAD_DIR,
        quality: str = "best",
        max_workers: int = 3,
        max_resolution: int = 1080,
        prefer_dolby_atmos: bool = False,
    ) -> list[str]:
        """并发批量下载"""
        results = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    self.download_video, u, output_dir, quality, max_resolution, prefer_dolby_atmos
                ): u
                for u in urls_or_bvids
            }
            for fut in as_completed(futures):
                try:
                    path = fut.result()
                except Exception as exc:  # 单个任务失败不应拖垮整批下载
                    log.error("批量下载中的单个任务失败: %s", exc)
                    continue
                if path:
                    results.append(path)
        return results

    # ---- 辅助 -----------------------------------------------------------
    @staticmethod
    def _progress_hook(d: dict):
        if d["status"] == "downloading":
            pct = d.get("_percent_str", "N/A").strip()
            speed = d.get("_speed_str", "N/A").strip()
            eta = d.get("_eta_str", "N/A").strip()
            bar_len = 30
            try:
                pct_f = float(pct.replace("%", ""))
                filled = int(bar_len * pct_f / 100)
                bar = "█" * filled + "░" * (bar_len - filled)
            except ValueError:
                bar = "?" * bar_len
            sys.stdout.write(f"\r  [{bar}] {pct}  {speed}  ETA {eta}    ")
            sys.stdout.flush()
        elif d["status"] == "finished":
            sys.stdout.write("\n")

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        """清理文件名中的非法字符"""
        return re.sub(r'[<>:"/\\|?*]', "_", name).strip()

    @staticmethod
    def print_video_list(videos: list[VideoInfo], max_items: int = 20):
        """打印视频列表"""
        if not videos:
            print("  (无结果)")
            return
        print(f"\n  {'序号':<5} {'标题':<40} {'UP主':<16} {'播放':<10} {'时长':<8}")
        print(f"  {'-'*5} {'-'*38} {'-'*16} {'-'*10} {'-'*8}")
        for i, v in enumerate(videos[:max_items], 1):
            title = v.title[:38]
            owner = v.owner_name[:14]
            plays = format_number(v.view)
            dur = format_duration(v.duration) if v.duration else "-"
            print(f"  {i:<5} {title:<40} {owner:<16} {plays:<10} {dur:<8}")
        if len(videos) > max_items:
            print(f"  ... 还有 {len(videos) - max_items} 条结果未显示")


# ---------------------------------------------------------------------------
# 交互式命令行
# ---------------------------------------------------------------------------
class InteractiveCLI:
    """交互式命令行界面"""

    def __init__(self):
        self.crawler: Optional[BilibiliCrawler] = None
        self.saved_videos: list[VideoInfo] = []

    def run(self):
        print("=" * 56)
        print("  🎬  B站视频爬虫 v2.0")
        print("=" * 56)

        cookie = input("\n请输入Cookie（可留空直接回车）: ").strip()
        self.crawler = BilibiliCrawler(cookie=cookie)
        if cookie:
            print("  ✅ Cookie 已设置")
        else:
            print("  ⚠️  未设置 Cookie，部分功能可能受限")

        while True:
            self._show_menu()
            choice = input("\n请选择操作 (1-0): ").strip()

            if choice == "1":
                self._do_search()
            elif choice == "2":
                self._do_up_videos()
            elif choice == "3":
                self._do_popular()
            elif choice == "4":
                self._do_ranking()
            elif choice == "5":
                self._do_video_info()
            elif choice == "6":
                self._do_audio_formats()
            elif choice == "7":
                self._do_download()
            elif choice == "8":
                self._do_batch_download()
            elif choice == "9":
                self._do_export()
            elif choice == "0":
                print("\n  感谢使用，再见！👋")
                break
            else:
                print("  ❌ 无效选择，请重新输入")

    def _show_menu(self):
        print(f"\n{'─' * 56}")
        print("  📋 功能菜单:")
        print("     1. 搜索视频          2. UP主视频列表")
        print("     3. 热门视频          4. 排行榜")
        print("     5. 视频详情          6. 🎧 查看音频格式")
        print("     7. 下载单个视频      8. 批量下载")
        print("     9. 导出结果JSON      0. 退出")
        print(f"{'─' * 56}")

    def _do_search(self):
        keyword = input("  搜索关键词: ").strip()
        if not keyword:
            print("  ❌ 关键词不能为空")
            return
        pages = input("  页数 (默认1): ").strip()
        pages = int(pages) if pages.isdigit() else 1

        order_map = {"1": "totalrank", "2": "click", "3": "pubdate", "4": "stow", "5": "dm"}
        print("  排序: 1-综合 2-播放 3-最新 4-收藏 5-弹幕")
        order_choice = input("  排序方式 (默认1): ").strip()
        order = order_map.get(order_choice, "totalrank")

        print("\n  🔍 搜索中...")
        all_results = []
        for pn in range(1, pages + 1):
            results = self.crawler.search(keyword, page=pn, order=order)
            if not results:
                break
            all_results.extend(results)

        self.saved_videos = all_results
        print(f"\n  📊 搜索「{keyword}」共找到 {len(all_results)} 条结果")
        BilibiliCrawler.print_video_list(all_results)

    def _do_up_videos(self):
        url = input("  UP主空间URL或mid: ").strip()
        mid = extract_mid(url) or url
        if not mid.isdigit():
            bvid = extract_bvid(url)
            if bvid:
                info = self.crawler.get_video_info(bvid)
                if info:
                    mid = str(info.owner_mid)
                    print(f"  检测到 UP主: {info.owner_name} (mid={mid})")
        if not mid or not mid.isdigit():
            print("  ❌ 无法获取UP主ID")
            return

        pages = input("  获取页数 (默认3): ").strip()
        pages = int(pages) if pages.isdigit() else 3

        print("\n  🔍 获取UP主视频中...")
        videos = self.crawler.get_up_all_videos(mid, max_pages=pages)
        self.saved_videos = videos
        print(f"\n  📊 共找到 {len(videos)} 个视频")
        BilibiliCrawler.print_video_list(videos)

    def _do_popular(self):
        pages = input("  获取页数 (默认1): ").strip()
        pages = int(pages) if pages.isdigit() else 1

        print("\n  🔍 获取热门视频中...")
        all_results = []
        for pn in range(1, pages + 1):
            results = self.crawler.get_popular(pn=pn)
            if not results:
                break
            all_results.extend(results)

        self.saved_videos = all_results
        print(f"\n  🔥 热门视频 共 {len(all_results)} 条")
        BilibiliCrawler.print_video_list(all_results)

    def _do_ranking(self):
        print("  分区ID: 0=全站 1=动画 3=音乐 4=游戏 5=娱乐 ...")
        rid = input("  分区ID (默认0): ").strip()
        rid = int(rid) if rid.isdigit() else 0

        print("\n  🔍 获取排行榜中...")
        results = self.crawler.get_ranking(rid=rid)
        self.saved_videos = results
        print(f"\n  🏆 排行榜 共 {len(results)} 条")
        BilibiliCrawler.print_video_list(results)

    def _do_video_info(self):
        url = input("  视频URL或BV号: ").strip()
        bvid = extract_bvid(url) or url
        print("\n  🔍 获取视频信息中...")
        info = self.crawler.get_video_info(bvid)
        if info:
            print(f"\n  {'='*50}")
            print(f"  📺 {info.title}")
            print(f"  {'='*50}")
            print(f"  BV号:     {info.bvid}")
            print(f"  UP主:     {info.owner_name}")
            print(f"  播放:     {format_number(info.view)}")
            print(f"  点赞:     {format_number(info.like)}")
            print(f"  投币:     {format_number(info.coin)}")
            print(f"  收藏:     {format_number(info.favorite)}")
            print(f"  弹幕:     {format_number(info.danmaku)}")
            print(f"  评论:     {format_number(info.reply)}")
            print(f"  时长:     {format_duration(info.duration)}")
            if info.desc:
                desc = info.desc[:200]
                print(f"  简介:     {desc}")
        else:
            print("  ❌ 获取失败")

    def _do_audio_formats(self):
        """查看视频的可用音频格式，包括杜比全景声"""
        url = input("  视频URL或BV号: ").strip()
        if not url:
            print("  ❌ 输入不能为空")
            return
        print("\n  🔍 检测音频格式中...")
        self.crawler.print_audio_formats(url)

    def _do_download(self):
        url = input("  视频URL或BV号: ").strip()
        output_dir = input(f"  保存目录 (默认 {DEFAULT_DOWNLOAD_DIR}): ").strip() or DEFAULT_DOWNLOAD_DIR
        print("  画质选择:")
        print("    1. 默认 1080p  (推荐，兼容性最好)")
        print("    2. 4K           (需登录Cookie)")
        print("    3. 8K           (需登录Cookie)")
        print("    4. 最高可用     (含 HDR / 杜比视界，需登录Cookie)")
        print("    5. 720p")
        print("    6. 480p")
        print("    7. 仅音频")
        qc = input("  选择 (默认1): ").strip()
        quality_map = {
            "1": "best", "2": "best", "3": "best", "4": "best",
            "5": "best", "6": "best", "7": "bestaudio",
        }
        res_map = {
            "1": 1080, "2": 2160, "3": 4320, "4": 9999,
            "5": 720, "6": 480, "7": 0,
        }
        quality = quality_map.get(qc, "best")
        max_res = res_map.get(qc, 1080)

        # 高码率提示
        if max_res >= 2160:
            print("  ⚠️  4K/8K/HDR 需要登录 Cookie 才能获取，未登录将回退到 1080p")

        # 杜比全景声选项
        prefer_dolby = False
        if self.crawler._has_ffmpeg():
            print("\n  🎧 杜比全景声:")
            print("    1. 标准音频 (默认)")
            print("    2. 优先使用杜比全景声 (Dolby Atmos)")
            dolby_choice = input("  选择 (默认1): ").strip()
            if dolby_choice == "2":
                prefer_dolby = True
        else:
            print("  ⚠️  未检测到 ffmpeg，无法使用杜比全景声功能")
            print("     安装方式: brew install ffmpeg (macOS)")

        print("\n  ⬇️  正在下载...")
        try:
            path = self.crawler.download_video(
                url, output_dir, quality, max_res, prefer_dolby
            )
        except DownloadError as exc:
            print(f"  ❌ 下载失败: {exc}")
            return
        if path:
            print(f"  ✅ 下载成功: {path}")
        else:
            print("  ❌ 下载失败")

    def _do_batch_download(self):
        if not self.saved_videos:
            print("  ❌ 没有已保存的视频列表，请先搜索或获取UP主视频")
            return

        print(f"  当前有 {len(self.saved_videos)} 个视频")
        sel = input("  输入要下载的序号（如 1,3,5-8 或 all）: ").strip()
        selected = self._parse_selection(sel, len(self.saved_videos))
        if not selected:
            print("  ❌ 无效选择")
            return

        output_dir = input(f"  保存目录 (默认 {DEFAULT_DOWNLOAD_DIR}): ").strip() or DEFAULT_DOWNLOAD_DIR
        max_workers = input("  并发数 (默认3): ").strip()
        max_workers = int(max_workers) if max_workers.isdigit() else 3

        print("  画质: 1-1080p(默认) 2-4K 3-8K 4-最高可用 5-720p 6-480p")
        qc = input("  选择 (默认1): ").strip()
        res_map2 = {"1": 1080, "2": 2160, "3": 4320, "4": 9999, "5": 720, "6": 480}
        max_res = res_map2.get(qc, 1080)

        # 杜比全景声选项
        prefer_dolby = False
        if self.crawler._has_ffmpeg():
            print("\n  🎧 杜比全景声:")
            print("    1. 标准音频 (默认)")
            print("    2. 优先使用杜比全景声 (Dolby Atmos)")
            dolby_choice = input("  选择 (默认1): ").strip()
            if dolby_choice == "2":
                prefer_dolby = True

        urls = [self.saved_videos[i].video_url for i in selected]
        print(f"\n  ⬇️  开始批量下载 {len(urls)} 个视频...")
        results = self.crawler.batch_download(urls, output_dir, max_workers=max_workers,
                                              max_resolution=max_res, prefer_dolby_atmos=prefer_dolby)
        print(f"\n  ✅ 成功下载 {len(results)}/{len(urls)} 个视频")

    def _do_export(self):
        if not self.saved_videos:
            print("  ❌ 没有已保存的视频列表")
            return
        filename = input("  导出文件名 (默认 videos.json): ").strip() or "videos.json"
        data = [v.to_dict() for v in self.saved_videos]
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"  ✅ 已导出 {len(data)} 条记录到 {filename}")

    @staticmethod
    def _parse_selection(sel: str, total: int) -> list[int]:
        """解析选择字符串，如 '1,3,5-8' 或 'all'"""
        if sel.lower() == "all":
            return list(range(total))
        indices = set()
        parts = sel.replace("，", ",").split(",")
        for p in parts:
            p = p.strip()
            if "-" in p:
                a, b = p.split("-", 1)
                try:
                    indices.update(range(int(a) - 1, min(int(b), total)))
                except ValueError:
                    continue
            else:
                try:
                    idx = int(p) - 1
                    if 0 <= idx < total:
                        indices.add(idx)
                except ValueError:
                    continue
        return sorted(indices)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    cli = InteractiveCLI()
    cli.run()


if __name__ == "__main__":
    main()
