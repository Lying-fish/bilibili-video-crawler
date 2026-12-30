#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""web_app.py（B站视频爬虫网页版后端）的自动化接口测试。

覆盖 docs/WEB_UI_API.md 契约：
- 配置读写与校验（含持久化到临时配置文件）
- /api/health
- 查询类端点（search / up_videos / popular / ranking / video_info / audio_formats）
- 下载任务全流程（创建 / 进度 / 完成 / 失败 / 取消 / 重试 / 清理 / 移除 / 汇总 / 排序）
- /api/export 附件、/api/reveal 路径校验、/api/cover 图片代理与域名白名单
- 静态页面与路径穿越防护、非法 JSON / 未知路由 / 参数校验

安全约束（务必保持）：
- 不联网：BilibiliCrawler 全量替换为 FakeCrawler；requests / yt_dlp 有“禁止真实网络”守卫；
- 不真实下载：download_video 全部 mock，仅在临时目录写假文件；
- 不写真实下载目录：所有下载目录、配置文件均在 tempfile.TemporaryDirectory 内；
- 可重复：每个测试独立临时目录 + 独立 HTTP 服务（默认 port 0），结束 shutdown。

服务启动方式按后端实际导出适配：优先 `web_app.create_server(host=..., port=0, config_path=...)`，
也兼容 `create_app` / `make_server` 等导出名及多种调用签名。
"""

import http.client
import inspect
import itertools
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import requests  # noqa: E402  仅用于 mock 代理；测试全程禁止真实网络

from bilibili_crawler import DEFAULT_DOWNLOAD_DIR, VideoInfo  # noqa: E402

log = logging.getLogger("webapp-tests")

# 契约常量
ALLOWED_RESOLUTIONS = {0, 480, 720, 1080, 2160, 4320, 9999}
ALLOWED_QUALITIES = {"best", "worst", "bestvideo", "bestaudio"}
ALLOWED_STATUSES = {
    "queued",
    "downloading",
    "postprocessing",
    "done",
    "error",
    "cancelled",
}
TERMINAL_STATUSES = {"done", "error", "cancelled"}
SUMMARY_KEYS = {
    "queued",
    "downloading",
    "postprocessing",
    "done",
    "error",
    "cancelled",
    "total",
}

# 可能用于覆盖配置路径的环境变量（实现支持其一即可）
CONFIG_ENV_VARS = (
    "BILI_WEB_CONFIG",
    "BILI_CONFIG_PATH",
    "BILIBILI_WEB_CONFIG",
    "WEB_APP_CONFIG",
    "BILI_CONFIG",
)
# 可能用于服务工厂的参数名
SERVER_FACTORY_NAMES = ("create_server", "create_app", "make_server", "build_server")
CONFIG_PARAM_NAMES = (
    "config_path",
    "config_file",
    "config_file_path",
    "config_json",
    "config",
)
PORT_ATTR_NAMES = ("PORT", "DEFAULT_PORT", "WEB_PORT", "SERVER_PORT")

# 假下载文件的兜底目录：万一后端没把 output_dir 传进来而落到真实下载目录，
# 我们绝不写真实磁盘，改写到这个临时目录并记录告警供测试断言。
_FALLBACK_TMP = tempfile.TemporaryDirectory(prefix="bili_fake_download_fallback_")
FALLBACK_DOWNLOAD_DIR = Path(_FALLBACK_TMP.name)


# ---------------------------------------------------------------------------
# 测试数据构造
# ---------------------------------------------------------------------------
def make_bvid(n: int = 1) -> str:
    """生成符合 BV 号格式（BV + 10 位）的唯一 bvid。"""
    return "BV1xx411c%03d" % (n % 1000)


def make_video(bvid: str = "BV1xx411c7mD", **overrides) -> VideoInfo:
    kwargs = dict(
        bvid=bvid,
        title=f"测试视频 {bvid}",
        desc="这是测试简介",
        cover="//i0.hdslb.com/bfs/archive/test_cover.jpg",
        duration=2055,
        view=123456,
        like=100,
        coin=10,
        favorite=20,
        share=3,
        danmaku=50,
        reply=8,
        pubdate=1700000000,
        owner_name="测试UP主",
        owner_mid=2,
        owner_face="//i0.hdslb.com/bfs/face/test_face.jpg",
        cid=0,
        url=f"https://www.bilibili.com/video/{bvid}",
    )
    kwargs.update(overrides)
    return VideoInfo(**kwargs)


def make_download_item(n: int = 1, bvid: str = None, include_url: bool = True) -> dict:
    bvid = bvid or make_bvid(n)
    item = {
        "bvid": bvid,
        "title": f"下载测试视频 {n}",
        "cover": "//i0.hdslb.com/bfs/archive/test_cover.jpg",
    }
    if include_url:
        item["url"] = f"https://www.bilibili.com/video/{bvid}"
    return item


def make_audio_formats() -> dict:
    return {
        "dolby_atmos": [
            {
                "format_id": "30250",
                "codec": "ec-3",
                "ext": "m4a",
                "bitrate": 448,
                "desc": "杜比全景声",
                "format": "30250 - ec-3",
            }
        ],
        "dts": [],
        "aac_320k": {
            "format_id": "30280",
            "codec": "mp4a.40.2",
            "ext": "m4a",
            "bitrate": 320,
            "desc": "320kbps",
            "format": "30280 - mp4a.40.2",
        },
        "all_audio": [
            {
                "format_id": "30280",
                "codec": "mp4a.40.2",
                "ext": "m4a",
                "bitrate": 320,
                "desc": "320kbps",
                "format": "30280 - mp4a.40.2",
            },
            {
                "format_id": "30250",
                "codec": "ec-3",
                "ext": "m4a",
                "bitrate": 448,
                "desc": "杜比全景声",
                "format": "30250 - ec-3",
            },
        ],
        "has_dolby_atmos": True,
        "has_dts": False,
    }


def config_file_data(download_dir, **overrides) -> dict:
    data = {
        "download_dir": str(download_dir),
        "cookie": "",
        "sessdata": "",
        "quality": "best",
        "resolution": 1080,
        "dolby": False,
        "concurrency": 3,
    }
    data.update(overrides)
    return data


def _find_key(obj, key):
    """在嵌套 dict/list 中查找第一个 key 的值（用于兼容配置文件结构）。"""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


# ---------------------------------------------------------------------------
# FakeCrawler：替代真实的 BilibiliCrawler，永不联网
# ---------------------------------------------------------------------------
class FakeCrawler:
    """BilibiliCrawler 的测试替身。"""

    calls = []
    instances = []
    download_calls = []
    search_results = {}
    up_results = []
    popular_results = []
    ranking_results = []
    video_info_result = None
    audio_info = None
    # 杜比检测结果（TaskManager 在 options.dolby=true 时会查询；默认不可用）
    dolby_status = None
    dolby_status_error = None
    download_mode = "fast"
    download_sequence = []
    download_error = None
    hold_started = threading.Event()
    hold_stop = threading.Event()
    unsafe_download_dirs = []
    last_partial_paths = []
    _lock = threading.Lock()
    _file_counter = itertools.count(1)

    def __init__(self, cookie="", sessdata=""):
        self.cookie = cookie
        self.sessdata = sessdata
        self.session = SimpleNamespace(headers={})
        type(self).instances.append(self)

    # ---- 测试控制 -------------------------------------------------------
    @classmethod
    def reset(cls):
        cls.calls = []
        cls.instances = []
        cls.download_calls = []
        # 每页 20 条（与 B 站 page_size 对齐，便于测试多页合并逻辑）
        cls.search_results = {
            page: [make_video(make_bvid(page * 100 + i)) for i in range(20)]
            for page in range(1, 6)
        }
        cls.up_results = [make_video(make_bvid(6)), make_video(make_bvid(7))]
        cls.popular_results = [make_video(make_bvid(8)), make_video(make_bvid(9))]
        cls.ranking_results = [
            make_video(make_bvid(10)),
            make_video(make_bvid(11)),
            make_video(make_bvid(12)),
        ]
        cls.video_info_result = make_video("BV1xx411c7mD")
        cls.audio_info = make_audio_formats()
        cls.dolby_status = {
            "supported": True,
            "available": False,
            "format_id": None,
            "need_login": True,
            "flac": True,
            "message": "该视频支持杜比全景声，但需要登录 B 站账号（通常需大会员）才能获取，已回退标准音频",
        }
        cls.dolby_status_error = None
        cls.download_mode = "fast"
        cls.download_sequence = []
        cls.download_error = None
        cls.hold_started = threading.Event()
        cls.hold_stop = threading.Event()
        cls.unsafe_download_dirs = []
        cls.last_partial_paths = []
        cls._file_counter = itertools.count(1)

    @classmethod
    def release_all(cls):
        cls.hold_stop.set()

    @classmethod
    def record(cls, method, **params):
        with cls._lock:
            cls.calls.append({"method": method, "params": params})

    @classmethod
    def calls_of(cls, method):
        return [c["params"] for c in cls.calls if c["method"] == method]

    @classmethod
    def next_download_mode(cls):
        with cls._lock:
            if cls.download_sequence:
                return cls.download_sequence.pop(0)
            return cls.download_mode

    # ---- 查询类方法（签名与真实 crawler 对齐） --------------------------
    def search(
        self,
        keyword,
        page=1,
        page_size=20,
        order="totalrank",
        duration=0,
        tids=0,
        strict=True,
    ):
        self.record(
            "search",
            keyword=keyword,
            page=page,
            page_size=page_size,
            order=order,
            strict=strict,
        )
        results = type(self).search_results
        if isinstance(results, Exception):
            raise results
        if callable(results):
            return results(keyword, page, order)
        if isinstance(results, dict):
            return list(results.get(page, []))
        return list(results or [])

    def get_up_videos(self, mid, page=1, page_size=30, strict=True):
        self.record(
            "get_up_videos", mid=mid, page=page, page_size=page_size, strict=strict
        )
        return list(type(self).up_results or [])

    def get_popular(self, pn=1, ps=20, strict=True):
        self.record("get_popular", pn=pn, ps=ps, strict=strict)
        results = type(self).popular_results
        if isinstance(results, Exception):
            raise results
        if callable(results):
            return results(pn)
        if isinstance(results, dict):
            return list(results.get(pn, []))
        return list(results or [])

    def get_ranking(self, rid=0, day=3, strict=True):
        self.record("get_ranking", rid=rid, day=day, strict=strict)
        results = type(self).ranking_results
        if isinstance(results, Exception):
            raise results
        if callable(results):
            return results(rid)
        return list(results or [])

    def get_video_info(self, bvid, strict=True):
        self.record("get_video_info", bvid=bvid, strict=strict)
        result = type(self).video_info_result
        if isinstance(result, Exception):
            raise result
        return result

    def batch_get_video_info(self, bvids, max_workers=5):
        self.record("batch_get_video_info", bvids=list(bvids or []))
        infos = [self.get_video_info(b) for b in (bvids or [])]
        return [i for i in infos if i]

    def get_audio_formats_info(self, url_or_bvid):
        self.record("get_audio_formats_info", url_or_bvid=url_or_bvid)
        result = type(self).audio_info
        if callable(result):
            result = result(url_or_bvid)
        if isinstance(result, Exception):
            raise result
        return deepcopy(result)

    def get_dolby_status(self, url_or_bvid):
        """官方 playurl 杜比状态检测（TaskManager options.dolby=true 时调用）。"""
        self.record("get_dolby_status", url_or_bvid=url_or_bvid)
        error = type(self).dolby_status_error
        if isinstance(error, Exception):
            raise error
        status = type(self).dolby_status
        if callable(status):
            return status(url_or_bvid)
        if status is None:
            return {
                "supported": False,
                "available": False,
                "format_id": None,
                "need_login": False,
                "flac": False,
                "message": "该视频没有杜比全景声音轨，已回退标准音频",
            }
        return dict(status)

    def get_dolby_atmos_format_id(self, url_or_bvid):
        self.record("get_dolby_atmos_format_id", url_or_bvid=url_or_bvid)
        return "30250"

    def has_dolby_atmos(self, url_or_bvid):
        self.record("has_dolby_atmos", url_or_bvid=url_or_bvid)
        return True

    def _has_ffmpeg(self):
        return True

    # ---- 下载 -----------------------------------------------------------
    def download_video(
        self,
        url_or_bvid=None,
        output_dir=None,
        quality="best",
        max_resolution=1080,
        prefer_dolby_atmos=False,
        progress_callback=None,
        cancel_check=None,
        dolby_atmos_id=None,
        **extra,
    ):
        # 兼容后端可能使用的不同关键字命名（Lead 建议的 fake 签名含
        # url / resolution / dolby，而真实 crawler 为 url_or_bvid /
        # max_resolution / prefer_dolby_atmos；两种都接受）。
        if url_or_bvid is None and "url" in extra:
            url_or_bvid = extra.pop("url")
        if "url_or_bvid" in extra:
            url_or_bvid = extra.pop("url_or_bvid")
        if "resolution" in extra:
            max_resolution = extra.pop("resolution")
        if "dolby" in extra:
            prefer_dolby_atmos = extra.pop("dolby")
        params = {
            "url_or_bvid": url_or_bvid,
            "output_dir": output_dir,
            "quality": quality,
            "max_resolution": max_resolution,
            "prefer_dolby_atmos": prefer_dolby_atmos,
            "progress_callback": progress_callback,
            "cancel_check": cancel_check,
            "dolby_atmos_id": dolby_atmos_id,
            "extra": extra,
        }
        with type(self)._lock:
            type(self).download_calls.append(params)
        if type(self).download_error is not None:
            raise RuntimeError(type(self).download_error)
        mode = type(self).next_download_mode()
        if mode == "fail":
            return self._download_fail(progress_callback)
        if mode == "hold":
            return self._download_hold(progress_callback, cancel_check, output_dir)
        if mode == "slow":
            return self._download_slow(progress_callback, cancel_check, output_dir)
        return self._download_fast(progress_callback, cancel_check, output_dir)

    def batch_download(
        self,
        urls_or_bvids,
        output_dir=None,
        quality="best",
        max_workers=3,
        max_resolution=1080,
        prefer_dolby_atmos=False,
        **extra,
    ):
        self.record("batch_download", urls=list(urls_or_bvids or []))
        results = []
        for url in urls_or_bvids or []:
            path = self.download_video(
                url,
                output_dir=output_dir,
                quality=quality,
                max_resolution=max_resolution,
                prefer_dolby_atmos=prefer_dolby_atmos,
            )
            if path:
                results.append(path)
        return results

    # ---- 假下载实现 -----------------------------------------------------
    @staticmethod
    def _safe_output_dir(output_dir, url_or_bvid):
        text = str(output_dir) if output_dir is not None else ""
        if (
            not text
            or text.rstrip("/") == DEFAULT_DOWNLOAD_DIR.rstrip("/")
            or DEFAULT_DOWNLOAD_DIR in text
            or "/Volumes/资料" in text
        ):
            with FakeCrawler._lock:
                FakeCrawler.unsafe_download_dirs.append(
                    {"output_dir": output_dir, "url_or_bvid": url_or_bvid}
                )
            return FALLBACK_DOWNLOAD_DIR
        out = Path(text)
        out.mkdir(parents=True, exist_ok=True)
        return out

    @classmethod
    def _write_fake_file(cls, output_dir, url_or_bvid):
        out = cls._safe_output_dir(output_dir, url_or_bvid)
        with cls._lock:
            n = next(cls._file_counter)
        path = out / f"fake_video_{n}.mp4"
        path.write_bytes(b"fake video content for tests")
        return path

    @staticmethod
    def _download_fast(progress_callback, cancel_check, output_dir):
        _emit_progress(
            progress_callback,
            {
                "status": "downloading",
                "percent": 42.5,
                "_percent_str": " 42.5%",
                "speed": "5.2MiB/s",
                "_speed_str": " 5.2MiB/s ",
                "eta": "00:12",
                "_eta_str": " 00:12 ",
                "downloaded": 12345678,
                "downloaded_bytes": 12345678,
                "total_bytes": 29000000,
            },
        )
        path = FakeCrawler._write_fake_file(output_dir, "fast")
        _emit_progress(
            progress_callback,
            {
                "status": "finished",
                "percent": 100.0,
                "_percent_str": "100%",
                "filename": str(path),
                "downloaded": 29000000,
                "downloaded_bytes": 29000000,
                "total_bytes": 29000000,
            },
        )
        return str(path)

    @staticmethod
    def _download_slow(progress_callback, cancel_check, output_dir):
        _emit_progress(
            progress_callback,
            {
                "status": "downloading",
                "percent": 42.5,
                "_percent_str": " 42.5%",
                "speed": "5.2MiB/s",
                "_speed_str": " 5.2MiB/s ",
                "eta": "00:12",
                "_eta_str": " 00:12 ",
                "downloaded": 12345678,
                "downloaded_bytes": 12345678,
                "total_bytes": 29000000,
            },
        )
        time.sleep(0.20)
        if _is_cancelled(cancel_check):
            return None
        _emit_progress(
            progress_callback,
            {
                "status": "downloading",
                "percent": 90.0,
                "_percent_str": " 90.0%",
                "speed": "6.0MiB/s",
                "_speed_str": " 6.0MiB/s ",
                "eta": "00:02",
                "_eta_str": " 00:02 ",
                "downloaded": 26000000,
                "downloaded_bytes": 26000000,
                "total_bytes": 29000000,
            },
        )
        time.sleep(0.05)
        if _is_cancelled(cancel_check):
            return None
        path = FakeCrawler._write_fake_file(output_dir, "slow")
        _emit_progress(
            progress_callback,
            {
                "status": "finished",
                "percent": 100.0,
                "_percent_str": "100%",
                "filename": str(path),
                "downloaded": 29000000,
                "downloaded_bytes": 29000000,
                "total_bytes": 29000000,
            },
        )
        return str(path)

    @staticmethod
    def _download_fail(progress_callback):
        _emit_progress(
            progress_callback,
            {
                "status": "downloading",
                "percent": 10.0,
                "_percent_str": " 10.0%",
                "downloaded": 1000,
                "downloaded_bytes": 1000,
                "total_bytes": 29000000,
            },
        )
        return None

    @staticmethod
    def _download_hold(progress_callback, cancel_check, output_dir=None):
        """阻塞式假下载：在下载目录写一个 .part 临时分片并上报 filename。

        用于验证契约外的增强行为：取消任务时后端清理 yt-dlp 未完成分片、
        retry 时清空分片记录。
        """
        FakeCrawler.hold_started.set()
        out = FakeCrawler._safe_output_dir(output_dir, "hold")
        with FakeCrawler._lock:
            n = next(FakeCrawler._file_counter)
        partial = out / f"fake_video_{n}.mp4.part"
        partial.write_bytes(b"partial download content")
        FakeCrawler.last_partial_paths.append(str(partial))
        _emit_progress(
            progress_callback,
            {
                "status": "downloading",
                "filename": str(partial),
                "percent": 1.0,
                "_percent_str": " 1.0%",
                "speed": "",
                "_speed_str": " ",
                "eta": "",
                "_eta_str": " ",
                "downloaded": 100,
                "downloaded_bytes": 100,
                "total_bytes": 29000000,
            },
        )
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if _is_cancelled(cancel_check):
                return None
            if FakeCrawler.hold_stop.wait(0.02):
                return None
        return None


def _is_cancelled(cancel_check) -> bool:
    if cancel_check is None:
        return False
    if hasattr(cancel_check, "is_set"):
        try:
            return bool(cancel_check.is_set())
        except Exception:
            return False
    if callable(cancel_check):
        try:
            return bool(cancel_check())
        except Exception:
            return False
    return False


def _emit_progress(callback, payload: dict):
    """按多种约定调用后端的进度回调，兼容 dict / 关键字 / 位置参数。"""
    if callback is None:
        return
    payload = dict(payload)
    attempts = []

    # 约定 1：callback(dict) —— yt-dlp 风格 hook dict
    try:
        callback(payload)
        return
    except TypeError as exc:
        attempts.append(exc)

    # 约定 2：callback(**payload 的子集) —— 关键字参数
    try:
        try:
            sig = inspect.signature(callback)
            names = set(sig.parameters)
            has_varkw = any(
                p.kind == p.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            names, has_varkw = set(), False
        if has_varkw:
            callback(**payload)
            return
        kwargs = {k: v for k, v in payload.items() if k in names}
        if kwargs:
            callback(**kwargs)
            return
    except TypeError as exc:
        attempts.append(exc)

    # 约定 3：callback(status, percent, speed, eta, ...) 位置参数
    positional_variants = [
        (payload.get("percent", 0.0), payload.get("speed", ""), payload.get("eta", "")),
        (
            payload.get("status", "downloading"),
            payload.get("percent", 0.0),
            payload.get("speed", ""),
            payload.get("eta", ""),
        ),
        (
            payload.get("percent", 0.0),
            payload.get("downloaded", 0),
            payload.get("total_bytes", 0),
        ),
    ]
    for args in positional_variants:
        try:
            callback(*args)
            return
        except TypeError as exc:
            attempts.append(exc)

    raise AssertionError(f"无法调用后端的 progress_callback（已尝试多种约定）: {attempts!r}")


# ---------------------------------------------------------------------------
# 服务启动适配层
# ---------------------------------------------------------------------------
def _import_web_app():
    import importlib

    if "web_app" not in sys.modules:
        importlib.invalidate_caches()
        importlib.import_module("web_app")
    return sys.modules["web_app"]


def _find_server_factory(web_app):
    for name in SERVER_FACTORY_NAMES:
        fn = getattr(web_app, name, None)
        if callable(fn):
            return name, fn
    return None, None


def _factory_accepts_config(web_app) -> bool:
    _, factory = _find_server_factory(web_app)
    if factory is None:
        return False
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return False
    return any(name in params for name in CONFIG_PARAM_NAMES)


def _coerce_like(old_value, new_value):
    if isinstance(old_value, Path):
        return Path(new_value)
    return type(old_value)(new_value)


def _patch_config_paths(web_app, config_path):
    """把 web_app 模块/类里硬编码的 config.json 路径替换为测试临时路径。"""
    patchers = []
    target = str(config_path)

    def consider(name, value):
        if not isinstance(value, (str, Path)):
            return
        text = str(value)
        if "config" not in (name + text).lower():
            return
        if not (text.lower().endswith("config.json") or "json" in text.lower()):
            return
        patchers.append(mock.patch.object(web_app, name, _coerce_like(value, target)))

    for name, value in list(vars(web_app).items()):
        if name.startswith("__"):
            continue
        if isinstance(value, (str, Path)):
            consider(name, value)
        elif inspect.isclass(value) and getattr(value, "__module__", None) == web_app.__name__:
            for attr, val in list(vars(value).items()):
                if isinstance(val, (str, Path)) and "config" in attr.lower():
                    patchers.append(
                        mock.patch.object(value, attr, _coerce_like(val, target))
                    )

    for patcher in patchers:
        patcher.start()
    return patchers


def _unwrap_server(result):
    def is_server(obj):
        return callable(getattr(obj, "serve_forever", None)) and hasattr(
            obj, "server_address"
        )

    if result is None:
        return None
    if is_server(result):
        return result
    if isinstance(result, (tuple, list)):
        for item in result:
            if is_server(item):
                return item
    for attr in ("server", "httpd", "http_server", "app"):
        obj = getattr(result, attr, None)
        if is_server(obj):
            return obj
    return None


def _start_test_server(web_app, config_path):
    name, factory = _find_server_factory(web_app)
    if factory is None:
        raise AssertionError(
            "web_app.py 未导出可用于测试的服务工厂（期望 create_server/create_app 等，"
            f"实际导出名：{[n for n in dir(web_app) if not n.startswith('_')][:40]}）"
        )

    try:
        sig = inspect.signature(factory)
        params = sig.parameters
    except (TypeError, ValueError):
        params = {}
    has_varkw = any(p.kind == p.VAR_KEYWORD for p in params.values())

    host = "127.0.0.1"
    port = 0
    cfg_name = next((n for n in CONFIG_PARAM_NAMES if n in params), None)

    def build_kwargs(include_config=True):
        kwargs = {}
        if "host" in params:
            kwargs["host"] = host
        if "port" in params:
            kwargs["port"] = port
        if include_config and cfg_name:
            kwargs[cfg_name] = str(config_path)
        elif include_config and has_varkw:
            kwargs["config_path"] = str(config_path)
        return kwargs

    attempts = []
    result = None

    # 若工厂不接受 port 参数，尝试把模块级端口常量临时改为 0
    port_patchers = []
    if "port" not in params and not has_varkw:
        for attr in PORT_ATTR_NAMES:
            if hasattr(web_app, attr) and isinstance(getattr(web_app, attr), int):
                p = mock.patch.object(web_app, attr, 0)
                p.start()
                port_patchers.append(p)

    call_variants = [
        lambda: factory(**build_kwargs(True)),
        lambda: factory(**build_kwargs(False)),
        lambda: factory(host, port),
        lambda: factory(port),
        lambda: factory(),
    ]
    for variant in call_variants:
        try:
            result = variant()
            if result is not None:
                break
        except TypeError as exc:
            attempts.append(repr(exc))
            continue
        except OSError as exc:
            attempts.append(repr(exc))
            continue

    for p in port_patchers:
        p.stop()

    server = _unwrap_server(result)
    if server is None:
        raise AssertionError(
            "无法创建测试 HTTP 服务：create_server/create_app 返回对象不是可 serve 的服务。"
            f"工厂={name}，返回值={result!r}，尝试记录={attempts}"
        )

    thread = None
    if hasattr(server, "serve_forever"):
        # 约定：create_server 返回未启动的 ThreadingHTTPServer，由测试在后台线程启动
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="test-http-server",
            daemon=True,
        )
        thread.start()
    elif hasattr(server, "start"):
        server.start()

    return server, thread


def _server_host_port(server):
    addr = getattr(server, "server_address", None)
    if not addr:
        raise AssertionError(f"服务对象没有 server_address：{server!r}")
    host = addr[0]
    port = int(addr[1])
    if not host or host in ("0.0.0.0", "::", "::0", ""):
        host = "127.0.0.1"
    return host, port


def _stop_server_handles(server, thread):
    if server is not None:
        # 先停下载线程池，避免测试结束后残留 worker 线程
        app = getattr(server, "app", None)
        tasks = getattr(app, "tasks", None) if app is not None else None
        stop_tasks = getattr(tasks, "shutdown", None) if tasks is not None else None
        if callable(stop_tasks):
            try:
                stop_tasks()
            except Exception as exc:  # noqa: BLE001
                log.debug("tasks.shutdown() 异常: %r", exc)
        try:
            server.shutdown()
        except Exception as exc:  # noqa: BLE001
            log.debug("server.shutdown() 异常: %r", exc)
        try:
            server.server_close()
        except Exception as exc:  # noqa: BLE001
            log.debug("server.server_close() 异常: %r", exc)
    if thread is not None and thread.is_alive():
        thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------
class HttpResponse:
    def __init__(self, status, headers, body):
        self.status = status
        self._headers = {str(k).lower(): str(v) for k, v in headers.items()}
        self.body = body

    def header(self, name, default=None):
        return self._headers.get(name.lower(), default)

    @property
    def text(self):
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        ctype = self.header("Content-Type") or ""
        if "application/json" not in ctype.lower():
            raise AssertionError(
                f"响应不是 JSON（Content-Type={ctype!r}）：{self.text[:500]!r}"
            )
        return json.loads(self.text)


class HttpClient:
    def __init__(self, host, port, timeout=10.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    def request(
        self,
        method,
        path,
        json_body=None,
        raw_body=None,
        headers=None,
        timeout=None,
    ):
        hdrs = dict(headers or {})
        body = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        elif raw_body is not None:
            body = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        conn = http.client.HTTPConnection(
            self.host, self.port, timeout=timeout or self.timeout
        )
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return HttpResponse(resp.status, dict(resp.getheaders()), data)
        finally:
            conn.close()

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post_json(self, path, body=None):
        return self.request("POST", path, json_body=body if body is not None else {})

    def post_raw(self, path, raw):
        return self.request("POST", path, raw_body=raw)


# ---------------------------------------------------------------------------
# 后端模块初始化 / 全局测试环境
# ---------------------------------------------------------------------------
_BACKEND = {}


def setUpModule():  # noqa: N802 - unittest 约定
    # 1) 在任何地方 import web_app 之前先替换 BilibiliCrawler，杜绝真实网络
    import bilibili_crawler

    crawler_patch = mock.patch.object(bilibili_crawler, "BilibiliCrawler", FakeCrawler)
    crawler_patch.start()
    _BACKEND["crawler_patch"] = crawler_patch

    # 2) 测试专用临时配置目录（整个测试模块共用，路径可由实现注入）
    module_tmp = tempfile.TemporaryDirectory(prefix="bili_webapp_module_")
    _BACKEND["module_tmp"] = module_tmp
    config_path = Path(module_tmp.name) / "config.json"
    _BACKEND["config_path"] = config_path
    probe_download_dir = Path(module_tmp.name) / "probe_downloads"
    probe_download_dir.mkdir()
    _BACKEND["probe_download_dir"] = probe_download_dir

    # 3) 环境变量兜底（实现若支持 env 覆盖则自动隔离）
    saved_env = {}
    for var in CONFIG_ENV_VARS:
        saved_env[var] = os.environ.get(var)
        os.environ[var] = str(config_path)
    _BACKEND["saved_env"] = saved_env

    # 4) 导入后端并替换配置路径常量
    try:
        web_app = _import_web_app()
    except Exception:  # noqa: BLE001
        import traceback

        _BACKEND["import_error"] = traceback.format_exc()
        return

    _BACKEND["web_app"] = web_app
    # web_app 可能已被其它测试模块（如 test_login）导入过，模块级 name 可能指向
    # 那个模块的 FakeCrawler；这里强制替换成本模块的 FakeCrawler，避免相互污染。
    if hasattr(web_app, "BilibiliCrawler"):
        crawler_attr_patch = mock.patch.object(
            web_app, "BilibiliCrawler", FakeCrawler
        )
        crawler_attr_patch.start()
        _BACKEND["webapp_crawler_attr_patch"] = crawler_attr_patch
    patchers = _patch_config_paths(web_app, config_path)
    _BACKEND["config_patchers"] = patchers
    _BACKEND["structural_config_support"] = bool(patchers) or _factory_accepts_config(
        web_app
    )

    # 5) 实际探测配置注入是否生效（写入标记 -> 启动服务 -> GET 配置）
    probe_ok = False
    try:
        config_path.write_text(
            json.dumps(
                config_file_data(probe_download_dir, cookie="__probe_marker__"),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        server, thread = _start_test_server(web_app, config_path)
        try:
            client = HttpClient(*_server_host_port(server))
            resp = client.get("/api/config")
            payload = resp.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            # GET /api/config 不再回显明文 cookie，只暴露 has_cookie 布尔值。
            probe_ok = (
                isinstance(data, dict)
                and data.get("has_cookie") is True
                and data.get("cookie") == ""
            )
        finally:
            _stop_server_handles(server, thread)
    except Exception:  # noqa: BLE001
        log.debug("配置注入探测失败", exc_info=True)
    _BACKEND["config_probe_ok"] = probe_ok
    _BACKEND["config_injection_supported"] = bool(
        _BACKEND["structural_config_support"] or probe_ok
    )


def tearDownModule():  # noqa: N802 - unittest 约定
    attr_patch = _BACKEND.get("webapp_crawler_attr_patch")
    if attr_patch is not None:
        try:
            attr_patch.stop()
        except Exception:  # noqa: BLE001
            pass
    for patcher in _BACKEND.get("config_patchers", []):
        try:
            patcher.stop()
        except Exception:  # noqa: BLE001
            pass
    crawler_patch = _BACKEND.get("crawler_patch")
    if crawler_patch is not None:
        try:
            crawler_patch.stop()
        except Exception:  # noqa: BLE001
            pass
    saved_env = _BACKEND.get("saved_env", {})
    for var, old in saved_env.items():
        if old is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = old
    module_tmp = _BACKEND.get("module_tmp")
    if module_tmp is not None:
        module_tmp.cleanup()
    _FALLBACK_TMP.cleanup()


class WebAppTestCase(unittest.TestCase):
    """所有后端用例的基类：每个测试一套临时目录 + 独立 HTTP 服务。"""

    INITIAL_CONCURRENCY = 3

    # ---- 生命周期 -------------------------------------------------------
    def setUp(self):
        if "import_error" in _BACKEND:
            self.fail(
                "web_app.py 无法导入，后端尚未实现或存在导入错误：\n"
                + _BACKEND["import_error"].strip().splitlines()[-1]
            )
        self.web_app = _BACKEND["web_app"]
        self.tmpdir = tempfile.TemporaryDirectory(prefix="bili_webapp_test_")
        self.addCleanup(self.tmpdir.cleanup)
        self.download_dir = Path(self.tmpdir.name) / "downloads"
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = _BACKEND["config_path"]
        self.write_config_file()
        FakeCrawler.reset()

        # requests / yt_dlp 安全守卫：测试中任何真实网络请求立即失败
        guard = mock.MagicMock(
            side_effect=AssertionError("测试禁止真实网络请求（requests 已被禁用）")
        )
        ytdlp_guard = mock.MagicMock(
            side_effect=AssertionError("测试禁止真实调用 yt_dlp（已被禁用）")
        )
        self._guard_patchers = [
            mock.patch("requests.get", guard),
            mock.patch.object(requests.Session, "get", guard),
            mock.patch("yt_dlp.YoutubeDL", ytdlp_guard),
        ]
        for patcher in self._guard_patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        self._server = None
        self._server_thread = None
        self.addCleanup(self._stop_server)
        self._start_server()
        self.http = HttpClient(*_server_host_port(self._server))
        self.config_injection_supported = _BACKEND.get(
            "config_injection_supported", False
        )

    def tearDown(self):
        FakeCrawler.release_all()
        self._stop_server()

    # ---- 服务 / 配置 ----------------------------------------------------
    def write_config_file(self, **overrides):
        data = config_file_data(
            self.download_dir, concurrency=self.INITIAL_CONCURRENCY
        )
        data.update(overrides)
        self.config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return data

    def _start_server(self):
        self._server, self._server_thread = _start_test_server(
            self.web_app, self.config_path
        )
        # 等待服务真正可访问
        host, port = _server_host_port(self._server)
        client = HttpClient(host, port)
        last_error = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                resp = client.get("/api/health", timeout=1.0)
                if resp.status:
                    return
            except OSError as exc:
                last_error = exc
            time.sleep(0.02)
        self.fail(
            f"测试服务启动后 5s 内无法访问 /api/health：{last_error!r}；"
            f"服务对象={self._server!r}"
        )

    def _stop_server(self):
        if self._server is not None:
            _stop_server_handles(self._server, self._server_thread)
            self._server = None
            self._server_thread = None

    def restart_server(self):
        self._stop_server()
        self._start_server()
        self.http = HttpClient(*_server_host_port(self._server))

    def require_config_injection(self):
        if not self.config_injection_supported:
            self.fail(
                "web_app.py 未提供可注入的配置路径（create_server(..., config_path=...) / "
                "模块级 CONFIG_FILE 常量 / 环境变量均未生效）。\n"
                "为遵守“不修改真实 config.json”的测试约束，无法继续该用例。"
                "请 Lead 增加配置路径注入能力（并在完成后重跑）。"
            )

    # ---- API 断言辅助 ---------------------------------------------------
    def json_body(self, resp):
        ctype = resp.header("Content-Type") or ""
        self.assertIn(
            "application/json",
            ctype.lower(),
            f"响应不是 JSON（Content-Type={ctype!r}）：{resp.text[:400]!r}",
        )
        self.assertIn(
            "charset=utf-8",
            ctype.lower(),
            f"JSON 响应缺少 charset=utf-8（契约要求 application/json; charset=utf-8）：{ctype!r}",
        )
        try:
            return json.loads(resp.text)
        except json.JSONDecodeError as exc:
            self.fail(f"响应 JSON 解析失败：{exc}；body={resp.text[:500]!r}")

    def assert_status(self, resp, expected):
        self.assertEqual(
            resp.status,
            expected,
            msg=f"期望 HTTP {expected}，实际 {resp.status}；body={resp.text[:600]!r}",
        )

    def assert_api_ok(self, resp, expected_status=200):
        self.assert_status(resp, expected_status)
        payload = self.json_body(resp)
        self.assertIs(
            payload.get("ok"), True, msg=f"期望 ok=true，实际 {payload!r}"[:800]
        )
        return payload.get("data")

    def assert_api_error(self, resp, expected_status=None):
        if expected_status is not None:
            self.assert_status(resp, expected_status)
        else:
            self.assertGreaterEqual(
                resp.status,
                400,
                msg=f"错误响应应为 4xx/5xx，实际 {resp.status}；body={resp.text[:600]!r}",
            )
        payload = self.json_body(resp)
        self.assertIs(payload.get("ok"), False, msg=f"错误响应 ok 应为 false：{payload!r}")
        error = payload.get("error")
        self.assertIsInstance(error, str, msg=f"错误响应缺少字符串 error：{payload!r}")
        self.assertTrue(error.strip(), msg="错误响应的 error 不能为空")
        return payload

    def get_config(self):
        return self.assert_api_ok(self.http.get("/api/config"))

    def configure(self, **fields):
        self.require_config_injection()
        return self.assert_api_ok(self.http.post_json("/api/config", fields))

    # ---- 轮询辅助 -------------------------------------------------------
    def wait_until(self, predicate, timeout=8.0, interval=0.03, desc="条件"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(interval)
        self.fail(f"等待超时（{timeout:.1f}s）：{desc}")

    def get_downloads(self):
        data = self.assert_api_ok(self.http.get("/api/downloads"))
        self.assertIn("tasks", data, msg=f"GET /api/downloads 缺少 tasks：{data!r}")
        self.assertIn("summary", data, msg=f"GET /api/downloads 缺少 summary：{data!r}")
        tasks = data["tasks"]
        summary = data["summary"]
        self.assertIsInstance(tasks, list)
        self.assertIsInstance(summary, dict)
        for key in SUMMARY_KEYS:
            self.assertIn(key, summary, msg=f"summary 缺少 {key!r}：{summary!r}")
            self.assertIsInstance(summary[key], int, msg=f"summary[{key!r}] 应为整数")
        self.assertEqual(
            summary["total"],
            len(tasks),
            msg=f"summary.total({summary['total']}) != len(tasks)({len(tasks)})",
        )
        return tasks, summary

    def find_task(self, task_id):
        tasks, _ = self.get_downloads()
        for task in tasks:
            if task.get("id") == task_id:
                return task
        return None

    def wait_task_status(self, task_id, expected, timeout=8.0):
        expected = set(expected) if not isinstance(expected, set) else expected

        def check():
            task = self.find_task(task_id)
            if task is not None and task.get("status") in expected:
                return task
            return None

        return self.wait_until(
            check,
            timeout=timeout,
            desc=f"任务 {task_id} 进入状态 {sorted(expected)}",
        )

    def submit_downloads(self, items, options=None, expected_status=200):
        body = {"items": items}
        if options is not None:
            body["options"] = options
        data = self.assert_api_ok(
            self.http.post_json("/api/downloads", body), expected_status
        )
        self.assertIn("task_ids", data, msg=f"POST /api/downloads 缺少 task_ids：{data!r}")
        task_ids = data["task_ids"]
        self.assertIsInstance(task_ids, list)
        self.assertEqual(len(task_ids), len(items))
        for task_id in task_ids:
            self.assertIsInstance(task_id, str)
            self.assertTrue(task_id)
        return task_ids

    def wait_all_terminal(self, task_ids, timeout=10.0):
        deadline = time.monotonic() + timeout
        last = {}
        while time.monotonic() < deadline:
            tasks, _ = self.get_downloads()
            last = {t.get("id"): t.get("status") for t in tasks}
            if all(last.get(tid) in TERMINAL_STATUSES for tid in task_ids):
                return tasks
            time.sleep(0.03)
        self.fail(f"等待任务结束超时，最后状态：{last!r}")


# ---------------------------------------------------------------------------
# 1. 健康检查 + 静态文件 + 路径穿越
# ---------------------------------------------------------------------------
class HealthAndStaticTests(WebAppTestCase):
    def test_health(self):
        data = self.assert_api_ok(self.http.get("/api/health"))
        self.assertIsInstance(data, dict)
        self.assertEqual(data.get("status"), "ok")
        self.assertIsInstance(data.get("version"), str)
        self.assertTrue(data.get("version"))
        self.assertIsInstance(data.get("ffmpeg"), bool)
        self.assertIsInstance(data.get("download_dir_exists"), bool)

    def test_index_html_served(self):
        resp = self.http.get("/")
        self.assert_status(resp, 200)
        ctype = (resp.header("Content-Type") or "").lower()
        self.assertIn("text/html", ctype, msg=f"GET / Content-Type 错误：{ctype!r}")
        self.assertIn("<html", resp.text.lower(), msg="GET / 返回内容不是 HTML 页面")
        self.assertIn("</html>", resp.text.lower())

    def test_static_assets_served(self):
        js = self.http.get("/app.js")
        self.assert_status(js, 200)
        self.assertIn(
            "javascript",
            (js.header("Content-Type") or "").lower(),
            msg=f"GET /app.js Content-Type 错误：{js.header('Content-Type')!r}",
        )
        self.assertGreater(len(js.body), 100, msg="/app.js 内容过短")

        css = self.http.get("/style.css")
        self.assert_status(css, 200)
        self.assertIn(
            "text/css",
            (css.header("Content-Type") or "").lower(),
            msg=f"GET /style.css Content-Type 错误：{css.header('Content-Type')!r}",
        )
        self.assertGreater(len(css.body), 100, msg="/style.css 内容过短")

        for name, resp in (("app.js", js), ("style.css", css)):
            cache = (resp.header("Cache-Control") or "").lower()
            self.assertTrue(
                any(token in cache for token in ("no-store", "no-cache", "max-age=0")),
                msg=f"静态资源 {name} 应无缓存，实际 Cache-Control={cache!r}",
            )

    def test_static_etag_revalidation_returns_304(self):
        first = self.http.get("/app.js")
        etag = first.header("ETag")
        self.assertTrue(etag, msg="静态资源应提供 ETag")
        again = self.http.get("/app.js", headers={"If-None-Match": etag})
        self.assert_status(again, 304)
        self.assertEqual(again.body, b"")

    def test_path_traversal_blocked(self):
        attacks = [
            "/../etc/passwd",
            "/..%2f..%2fetc/passwd",
            "/%2e%2e/%2e%2e/etc/passwd",
            "/style.css/../../etc/passwd",
            "/app.js/../../../etc/passwd",
            "/..%5c..%5cetc%5cpasswd",
            "/%2e%2e%2fweb_app.py",
        ]
        for path in attacks:
            resp = self.http.get(path)
            self.assertIn(
                resp.status,
                (400, 403, 404),
                msg=f"路径穿越 {path!r} 未被拒绝（HTTP {resp.status}）",
            )
            self.assertNotIn(
                "root:", resp.text, msg=f"路径穿越 {path!r} 泄露了系统文件内容"
            )
            self.assertNotIn(
                "import ", resp.text, msg=f"路径穿越 {path!r} 泄露了源码"
            )

    def test_unknown_route_returns_404_json(self):
        for resp in (
            self.http.get("/api/not_exists"),
            self.http.post_json("/api/not_exists", {}),
            self.http.get("/no-such-static-file.svg"),
        ):
            self.assert_status(resp, 404)
            self.assert_api_error(resp, expected_status=404)


# ---------------------------------------------------------------------------
# 2. 配置接口
# ---------------------------------------------------------------------------
class ConfigApiTests(WebAppTestCase):
    def test_get_config_structure(self):
        data = self.get_config()
        self.assertIsInstance(data, dict)
        self.assertIsInstance(data.get("download_dir"), str)
        self.assertIsInstance(data.get("cookie"), str)
        self.assertIsInstance(data.get("sessdata"), str)
        self.assertEqual(data.get("cookie"), "")
        self.assertEqual(data.get("sessdata"), "")
        self.assertIsInstance(data.get("has_cookie"), bool)
        self.assertIsInstance(data.get("has_sessdata"), bool)
        self.assertIn(data.get("quality"), ALLOWED_QUALITIES)
        self.assertIn(data.get("resolution"), ALLOWED_RESOLUTIONS)
        self.assertIsInstance(data.get("dolby"), bool)
        self.assertIn(data.get("concurrency"), range(1, 9))
        self.assertIsInstance(data.get("default_download_dir"), str)
        self.assertTrue(data.get("default_download_dir"))
        self.assertIsInstance(data.get("ffmpeg"), bool)
        self.assertIsInstance(data.get("download_dir_exists"), bool)
        self.assertIsInstance(data.get("download_dir_writable"), bool)

    def test_get_config_defaults(self):
        # 全新临时配置：默认画质/分辨率/杜比/并发应在契约范围内
        self.write_config_file()
        self.restart_server()
        data = self.get_config()
        self.assertEqual(data.get("quality"), "best")
        self.assertEqual(data.get("resolution"), 1080)
        self.assertIs(data.get("dolby"), False)
        self.assertIn(data.get("concurrency"), range(1, 9))

    def test_post_config_partial_update(self):
        before = self.get_config()
        data = self.configure(resolution=720)
        self.assertEqual(data.get("resolution"), 720)
        # 未提供的字段保持不变
        for field in ("download_dir", "cookie", "sessdata", "dolby", "concurrency"):
            self.assertEqual(
                data.get(field), before.get(field), msg=f"部分更新不应改动字段 {field}"
            )
        # 再 GET 一次确认已生效
        self.assertEqual(self.get_config().get("resolution"), 720)

    def test_post_config_cookie_sessdata(self):
        data = self.configure(cookie="SESSDATA=abc; bili_jct=def", sessdata="xyz")
        # Cookie/SESSDATA 是只写字段：响应与 GET 都不回显明文。
        self.assertEqual(data.get("cookie"), "")
        self.assertEqual(data.get("sessdata"), "")
        self.assertIs(data.get("has_cookie"), True)
        self.assertIs(data.get("has_sessdata"), True)
        again = self.get_config()
        self.assertEqual(again.get("cookie"), "")
        self.assertEqual(again.get("sessdata"), "")
        self.assertIs(again.get("has_cookie"), True)
        self.assertIs(again.get("has_sessdata"), True)
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(_find_key(raw, "cookie"), "SESSDATA=abc; bili_jct=def")
        self.assertEqual(_find_key(raw, "sessdata"), "xyz")

    def test_post_config_invalid_values_rejected(self):
        before = self.get_config()
        cases = [
            # 分辨率枚举外的值 / 非数字
            {"resolution": 12345},
            {"resolution": 2161},
            {"resolution": 1.5},
            {"resolution": "abc"},
            {"resolution": None},
            # 并发范围 1-8
            {"concurrency": 0},
            {"concurrency": 9},
            {"concurrency": -1},
            {"concurrency": "abc"},
            {"concurrency": None},
            # 画质枚举
            {"quality": "ultra"},
            {"quality": None},
            # 布尔类型 / 目录类型 / Cookie 类型
            {"dolby": ["yes"]},
            {"dolby": {"value": True}},
            {"dolby": None},
            {"download_dir": 123},
            {"download_dir": ""},
            {"cookie": 123},
            {"cookie": ["x"]},
            {"sessdata": ["x"]},
        ]
        for body in cases:
            with self.subTest(body=body):
                resp = self.http.post_json("/api/config", body)
                self.assert_api_error(resp, expected_status=400)
        # 非法请求不应污染现有配置
        after = self.get_config()
        for field in ("resolution", "concurrency", "quality", "download_dir", "cookie"):
            self.assertEqual(
                after.get(field), before.get(field), msg=f"非法请求改动了配置字段 {field}"
            )

    def test_post_config_accepts_numeric_strings(self):
        # 实现允许数字字符串的宽松转换（int("720")），不属于契约违反；
        # 这里确认转换后值正确，同时不破坏配置。
        data = self.configure(resolution="720", concurrency="2")
        self.assertEqual(data.get("resolution"), 720)
        self.assertEqual(data.get("concurrency"), 2)
        self.assertEqual(self.get_config().get("resolution"), 720)

    def test_post_config_empty_object(self):
        resp = self.http.post_json("/api/config", {})
        if resp.status == 200:
            data = self.assert_api_ok(resp)
            self.assertIsInstance(data, dict)
            self.assertIn("download_dir", data)
        else:
            self.assert_api_error(resp)
            self.assertIn(resp.status, (400, 422))

    def test_post_config_unknown_field_not_crash(self):
        resp = self.http.post_json("/api/config", {"__unknown_field__": 1})
        self.assertNotEqual(
            resp.status, 500, msg=f"未知字段不应导致 500：{resp.text[:400]!r}"
        )
        # 忽略或显式拒绝均可接受，但响应必须是契约格式
        if resp.status == 200:
            self.assert_api_ok(resp)
        else:
            self.assert_api_error(resp)

    def test_post_config_illegal_json(self):
        resp = self.http.post_raw("/api/config", "{not valid json")
        self.assert_api_error(resp, expected_status=400)

    def test_config_persisted_to_file_and_reloaded(self):
        self.require_config_injection()
        marker = "__persist_cookie__"
        self.configure(cookie=marker, resolution=2160, concurrency=2)
        self.assertTrue(
            self.config_path.is_file(), msg=f"配置未持久化到文件：{self.config_path}"
        )
        self.assertNotEqual(
            self.config_path.resolve(),
            (PROJECT_ROOT / "config.json").resolve(),
            msg="测试配置路径不能是项目真实 config.json",
        )
        raw_text = self.config_path.read_text(encoding="utf-8")
        self.assertIn(marker, raw_text, msg="配置文件未写入 cookie")
        raw = json.loads(raw_text)
        self.assertEqual(_find_key(raw, "cookie"), marker)
        self.assertEqual(_find_key(raw, "resolution"), 2160)
        self.assertEqual(_find_key(raw, "concurrency"), 2)
        # 重新创建服务后应能从配置文件恢复
        self.restart_server()
        data = self.get_config()
        self.assertEqual(data.get("cookie"), "")
        self.assertIs(data.get("has_cookie"), True)
        self.assertEqual(data.get("resolution"), 2160)
        self.assertEqual(data.get("concurrency"), 2)

    def test_config_file_permissions_are_private_after_save(self):
        self.configure(cookie="SESSDATA=secret_marker")
        mode = self.config_path.stat().st_mode & 0o777
        self.assertEqual(oct(mode), oct(0o600), msg="含 Cookie 的配置必须为 0600")
        leftovers = list(self.config_path.parent.glob(".config-*.tmp"))
        self.assertEqual(leftovers, [], msg="原子写临时文件不应残留")


# ---------------------------------------------------------------------------
# 3. 查询类接口
# ---------------------------------------------------------------------------
class QueryApiTests(WebAppTestCase):
    def test_search_validation(self):
        for body in ({}, {"keyword": ""}, {"keyword": "   "}, {"keyword": 123}):
            with self.subTest(body=body):
                self.assert_api_error(
                    self.http.post_json("/api/search", body), expected_status=400
                )
        for pages in (0, 6, -1, "abc"):
            with self.subTest(pages=pages):
                self.assert_api_error(
                    self.http.post_json(
                        "/api/search", {"keyword": "python", "pages": pages}
                    ),
                    expected_status=400,
                )

    def test_search_basic_and_params(self):
        data = self.assert_api_ok(
            self.http.post_json(
                "/api/search",
                {"keyword": "python教程", "pages": 1, "order": "click"},
            )
        )
        self.assertIsInstance(data, dict)
        videos = data.get("videos")
        self.assertIsInstance(videos, list)
        self.assertTrue(videos, msg="search 应返回视频列表")
        self.assertEqual(data.get("total"), len(videos))
        self.assertGreaterEqual(len(FakeCrawler.calls_of("search")), 1)
        calls = FakeCrawler.calls_of("search")
        self.assertTrue(
            any(c.get("keyword") == "python教程" for c in calls),
            msg=f"search 未把 keyword 传给 crawler：{calls!r}",
        )
        self.assertTrue(
            any(c.get("order") == "click" for c in calls),
            msg=f"search 未把 order 传给 crawler：{calls!r}",
        )

    def test_search_pages_merged_and_deduplicated(self):
        data = self.assert_api_ok(
            self.http.post_json("/api/search", {"keyword": "python", "pages": 2})
        )
        videos = data["videos"]
        self.assertEqual(data.get("total"), len(videos))
        bvids = [v.get("bvid") for v in videos]
        self.assertEqual(len(bvids), len(set(bvids)), msg="多页搜索结果未去重")
        pages = sorted(c.get("page") for c in FakeCrawler.calls_of("search"))
        self.assertIn(1, pages)
        self.assertIn(2, pages, msg=f"pages=2 时应请求第 1、2 页：{pages!r}")

    def test_video_info_shape(self):
        data = self.assert_api_ok(
            self.http.post_json("/api/search", {"keyword": "python"})
        )
        video = data["videos"][0]
        for field in ("bvid", "title", "cover", "duration", "view", "owner_name", "url"):
            self.assertIn(field, video, msg=f"VideoInfo 缺少字段 {field!r}")
        self.assertIsInstance(video["bvid"], str)
        self.assertIsInstance(video["title"], str)
        self.assertIsInstance(video["cover"], str)
        self.assertIsInstance(video["duration"], int)
        self.assertIsInstance(video["view"], int)
        self.assertIsInstance(video["owner_name"], str)

    def test_search_failure_returns_readable_error(self):
        FakeCrawler.search_results = RuntimeError("412 风控拦截")
        resp = self.http.post_json("/api/search", {"keyword": "python"})
        payload = self.assert_api_error(resp)  # 允许任意 4xx/5xx
        self.assertIn(
            "搜索",
            payload["error"],
            msg=f"搜索失败应返回可读中文错误，实际：{payload['error']!r}",
        )

    def test_up_videos_by_space_url(self):
        data = self.assert_api_ok(
            self.http.post_json(
                "/api/up_videos",
                {
                    "url_or_mid": "https://space.bilibili.com/546195",
                    "pages": 2,
                },
            )
        )
        videos = data.get("videos")
        self.assertIsInstance(videos, list)
        self.assertTrue(videos)
        self.assertEqual(data.get("total"), len(videos))
        self.assertEqual(str(data.get("mid")), "546195")
        calls = FakeCrawler.calls_of("get_up_videos") + FakeCrawler.calls_of(
            "get_up_all_videos"
        )
        self.assertTrue(calls, msg="UP 主视频接口未调用 crawler")
        self.assertTrue(
            any(str(c.get("mid")) == "546195" for c in calls),
            msg=f"未把解析出的 mid=546195 传给 crawler：{calls!r}",
        )

    def test_up_videos_by_bare_mid(self):
        data = self.assert_api_ok(
            self.http.post_json("/api/up_videos", {"url_or_mid": "546195"})
        )
        self.assertTrue(data.get("videos"))
        self.assertEqual(str(data.get("mid")), "546195")

    def test_up_videos_validation(self):
        for body in ({}, {"url_or_mid": ""}):
            with self.subTest(body=body):
                self.assert_api_error(
                    self.http.post_json("/api/up_videos", body), expected_status=400
                )
        for pages in (0, 11, "abc"):
            with self.subTest(pages=pages):
                self.assert_api_error(
                    self.http.post_json(
                        "/api/up_videos", {"url_or_mid": "546195", "pages": pages}
                    ),
                    expected_status=400,
                )

    def test_popular(self):
        data = self.assert_api_ok(self.http.post_json("/api/popular", {}))
        videos = data.get("videos")
        self.assertIsInstance(videos, list)
        self.assertTrue(videos)
        self.assertEqual(data.get("total"), len(videos))
        self.assertTrue(FakeCrawler.calls_of("get_popular"))

    def test_ranking(self):
        data = self.assert_api_ok(self.http.post_json("/api/ranking", {"rid": 0}))
        videos = data.get("videos")
        self.assertIsInstance(videos, list)
        self.assertTrue(videos)
        self.assertEqual(data.get("total"), len(videos))
        self.assertIn(0, [c.get("rid") for c in FakeCrawler.calls_of("get_ranking")])

        data3 = self.assert_api_ok(self.http.post_json("/api/ranking", {"rid": 3}))
        self.assertTrue(data3.get("videos"))
        self.assertIn(3, [c.get("rid") for c in FakeCrawler.calls_of("get_ranking")])

    def test_ranking_invalid_rid(self):
        resp = self.http.post_json("/api/ranking", {"rid": "abc"})
        if resp.status == 200:
            # 实现若容错默认 0 也必须返回正常结构
            data = self.assert_api_ok(resp)
            self.assertIn("videos", data)
        else:
            self.assert_api_error(resp)

    def test_video_info(self):
        data = self.assert_api_ok(
            self.http.post_json("/api/video_info", {"url_or_bvid": "BV1xx411c7mD"})
        )
        video = data.get("video")
        self.assertIsInstance(video, dict)
        self.assertEqual(video.get("bvid"), "BV1xx411c7mD")
        self.assertTrue(video.get("title"))
        self.assertTrue(
            str(video.get("url", "")).startswith("https://www.bilibili.com/video/")
        )
        self.assertTrue(FakeCrawler.calls_of("get_video_info"))

    def test_video_info_by_url(self):
        data = self.assert_api_ok(
            self.http.post_json(
                "/api/video_info",
                {"url_or_bvid": "https://www.bilibili.com/video/BV1xx411c7mD"},
            )
        )
        self.assertEqual(data["video"].get("bvid"), "BV1xx411c7mD")
        calls = FakeCrawler.calls_of("get_video_info")
        self.assertTrue(
            any("BV1xx411c7mD" in str(c.get("bvid")) for c in calls),
            msg=f"未从 URL 解析出 BV 号传给 crawler：{calls!r}",
        )

    def test_video_info_validation(self):
        for body in ({}, {"url_or_bvid": ""}, {"url_or_bvid": 123}):
            with self.subTest(body=body):
                self.assert_api_error(
                    self.http.post_json("/api/video_info", body), expected_status=400
                )

    def test_video_info_not_found(self):
        FakeCrawler.video_info_result = None
        resp = self.http.post_json("/api/video_info", {"url_or_bvid": "BV1xx411c7mD"})
        if resp.status == 200:
            # 契约未明确 HTTP 码，但必须是 ok=false + 可读错误
            payload = self.json_body(resp)
            self.assertIs(payload.get("ok"), False)
            self.assertIsInstance(payload.get("error"), str)
            self.assertTrue(payload["error"].strip())
        else:
            self.assert_api_error(resp)

    def test_audio_formats_shape(self):
        data = self.assert_api_ok(
            self.http.post_json(
                "/api/audio_formats", {"url_or_bvid": "BV1xx411c7mD"}
            )
        )
        audio = data.get("audio")
        self.assertIsInstance(audio, dict)
        for key in (
            "dolby_atmos",
            "dts",
            "aac_320k",
            "all_audio",
            "has_dolby_atmos",
            "has_dts",
        ):
            self.assertIn(key, audio, msg=f"audio 缺少字段 {key!r}")
        self.assertIsInstance(audio["dolby_atmos"], list)
        self.assertIsInstance(audio["dts"], list)
        self.assertIsInstance(audio["all_audio"], list)
        self.assertIs(audio["has_dolby_atmos"], True)
        self.assertIs(audio["has_dts"], False)
        self.assertEqual(audio["dolby_atmos"][0]["format_id"], "30250")
        calls = FakeCrawler.calls_of("get_audio_formats_info")
        self.assertTrue(calls, msg="audio_formats 接口未调用 crawler")

    def test_audio_formats_failure_returns_error_and_is_not_cached(self):
        FakeCrawler.audio_info = RuntimeError("yt-dlp 提取失败")
        resp = self.http.post_json(
            "/api/audio_formats", {"url_or_bvid": "BV1xx411c7mD"}
        )
        payload = self.assert_api_error(resp, expected_status=502)
        self.assertIn("音频格式检测失败", payload.get("error", ""))
        # 失败结果不能被缓存：修好上游后下一次请求应立即成功。
        FakeCrawler.audio_info = make_audio_formats()
        data = self.assert_api_ok(
            self.http.post_json(
                "/api/audio_formats", {"url_or_bvid": "BV1xx411c7mD"}
            )
        )
        self.assertIs((data.get("audio") or {}).get("has_dolby_atmos"), True)


# ---------------------------------------------------------------------------
# 4. 下载任务全流程
# ---------------------------------------------------------------------------
class DownloadApiTests(WebAppTestCase):
    def test_create_download_and_complete(self):
        items = [make_download_item(1), make_download_item(2)]
        started = time.monotonic()
        task_ids = self.submit_downloads(
            items,
            {
                "resolution": 1080,
                "dolby": False,
                "dir": str(self.download_dir),
            },
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, msg="POST /api/downloads 应立即返回，不应等待下载完成")

        seen_statuses = set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            tasks, summary = self.get_downloads()
            for task in tasks:
                seen_statuses.add(task.get("status"))
            if all(
                {t.get("id"): t.get("status") for t in tasks}.get(tid)
                in TERMINAL_STATUSES
                for tid in task_ids
            ):
                break
            time.sleep(0.03)
        else:
            self.fail(f"下载任务未在超时内结束，已见状态：{seen_statuses!r}")

        tasks, summary = self.get_downloads()
        self.assertEqual(summary["done"], 2)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["error"], 0)
        self.assertEqual(summary["cancelled"], 0)
        by_id = {t.get("id"): t for t in tasks}
        for task_id in task_ids:
            task = by_id[task_id]
            self.assertEqual(task.get("status"), "done")
            self.assertAlmostEqual(float(task.get("percent")), 100.0, places=1)
            self.assertIsNone(task.get("error"))
            path = task.get("path")
            self.assertIsInstance(path, str, msg="done 任务必须有 path")
            self.assertTrue(
                path.startswith(str(self.download_dir)),
                msg=f"下载路径 {path!r} 不在指定目录 {self.download_dir!r}",
            )
            self.assertTrue(Path(path).is_file(), msg=f"下载文件不存在：{path}")
            self.assertIsInstance(task.get("finished_at"), (int, float))
            self.assertIsInstance(task.get("created_at"), (int, float))

        # 参数传递：每个任务都调用了 download_video，且目录/分辨率/杜比/回调正确
        calls = FakeCrawler.download_calls
        self.assertGreaterEqual(len(calls), 2, msg=f"download_video 调用次数不足：{calls!r}")
        for call in calls:
            self.assertEqual(call["output_dir"], str(self.download_dir))
            self.assertEqual(call["max_resolution"], 1080)
            self.assertIs(call["prefer_dolby_atmos"], False)
            self.assertTrue(
                callable(call["progress_callback"]),
                msg="download_video 必须传入 progress_callback",
            )
        self.assertFalse(
            FakeCrawler.unsafe_download_dirs,
            msg=f"检测到下载目录为空/真实路径，已拦截：{FakeCrawler.unsafe_download_dirs!r}",
        )

    def test_download_task_fields(self):
        task_ids = self.submit_downloads(
            [make_download_item(1)],
            {"dir": str(self.download_dir)},
        )
        task = self.wait_until(
            lambda: self.find_task(task_ids[0]), desc="任务出现在列表中"
        )
        for field in (
            "id",
            "bvid",
            "url",
            "title",
            "cover",
            "status",
            "percent",
            "speed",
            "eta",
            "downloaded",
            "total_bytes",
            "path",
            "error",
            "created_at",
            "started_at",
            "finished_at",
            "options",
            "warning",
        ):
            self.assertIn(field, task, msg=f"DownloadTask 缺少字段 {field!r}")
        self.assertIsNone(task.get("warning"), msg="未勾选杜比时 warning 应为 None")
        self.assertIn(task["status"], ALLOWED_STATUSES)
        self.assertIsInstance(task["percent"], (int, float))
        self.assertGreaterEqual(float(task["percent"]), 0.0)
        self.assertLessEqual(float(task["percent"]), 100.0)
        self.assertIsInstance(task["speed"], str)
        self.assertIsInstance(task["eta"], str)
        self.assertIsInstance(task["downloaded"], int)
        self.assertIsInstance(task["total_bytes"], int)
        self.assertIsInstance(task["options"], dict)
        self.assertIsInstance(task["bvid"], str)
        self.assertIsInstance(task["url"], str)
        # 契约不变：对外 DownloadTask 不应暴露内部字段
        self.assertNotIn(
            "partial_paths", task, msg="DownloadTask.to_dict 不应暴露内部 partial_paths 字段"
        )

    def test_new_tasks_listed_first(self):
        ids1 = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        time.sleep(0.05)
        ids2 = self.submit_downloads(
            [make_download_item(2)], {"dir": str(self.download_dir)}
        )
        tasks, _ = self.get_downloads()
        ids_in_list = [t.get("id") for t in tasks]
        self.assertEqual(
            ids_in_list,
            [ids2[0], ids1[0]],
            msg=f"任务列表应为新任务在前，实际：{ids_in_list!r}",
        )

    def test_bvid_priority_over_url(self):
        item = make_download_item(1)
        item["url"] = "https://www.bilibili.com/video/BV1xx411c7mD"
        self.submit_downloads([item], {"dir": str(self.download_dir)})
        # 下载在 worker 线程里异步启动，submission 返回时不一定已调用 download_video。
        self.wait_until(
            lambda: FakeCrawler.download_calls,
            timeout=5.0,
            desc="download_video 被调用",
        )
        calls = FakeCrawler.download_calls
        self.assertTrue(calls, msg="未调用 download_video")
        self.assertIn(
            item["bvid"],
            str(calls[0]["url_or_bvid"]),
            msg=f"item 同时含 bvid/url 时应优先 bvid，实际传给爬虫：{calls[0]['url_or_bvid']!r}",
        )

    def test_download_validation(self):
        cases = [
            {},
            {"items": []},
            {"items": "not-a-list"},
            {"items": [{}]},
            {"items": [{"title": "缺 url/bvid"}]},
            {"items": [{"bvid": ""}]},
            {"items": [make_download_item(1)], "options": {"resolution": 123}},
            {"items": [make_download_item(1)], "options": {"dir": 123}},
            {"items": [make_download_item(1)], "options": "bad"},
        ]
        for body in cases:
            with self.subTest(body=str(body)[:80]):
                resp = self.http.post_json("/api/downloads", body)
                self.assert_api_error(resp, expected_status=400)
        # 超过 50 项
        too_many = [make_download_item(i) for i in range(1, 52)]
        self.assert_api_error(
            self.http.post_json(
                "/api/downloads",
                {"items": too_many, "options": {"dir": str(self.download_dir)}},
            ),
            expected_status=400,
        )

    def test_download_defaults_from_config(self):
        self.configure(
            download_dir=str(self.download_dir),
            resolution=720,
            dolby=True,
            concurrency=2,
        )
        # 杜比可用：TaskManager 先探测到 available=True，才以 prefer_dolby=True 下载
        FakeCrawler.dolby_status = {
            "supported": True,
            "available": True,
            "format_id": "30250",
            "need_login": False,
            "flac": False,
            "message": "已获取杜比全景声音轨",
        }
        task_ids = self.submit_downloads([make_download_item(1)], options={})
        task = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertIsNone(task.get("warning"))
        calls = FakeCrawler.download_calls
        self.assertTrue(calls)
        call = calls[0]
        self.assertEqual(
            str(Path(call["output_dir"]).resolve()),
            str(self.download_dir.resolve()),
            msg="未使用配置中的默认下载目录",
        )
        self.assertEqual(call["max_resolution"], 720)
        self.assertIs(call["prefer_dolby_atmos"], True)
        self.assertEqual(call["dolby_atmos_id"], "30250")
        self.assertTrue(FakeCrawler.calls_of("get_dolby_status"))
        self.assertFalse(FakeCrawler.unsafe_download_dirs)

    def test_download_progress_visible(self):
        FakeCrawler.download_mode = "slow"
        tasks_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        observed = {}

        def saw_downloading():
            task = self.find_task(tasks_ids[0])
            if task is None:
                return None
            observed.update(task)
            if task.get("status") in ("downloading", "postprocessing"):
                return task
            return None

        self.wait_until(saw_downloading, timeout=6.0, desc="观察 downloading 状态")
        self.assertIn(
            observed.get("status"), ("downloading", "postprocessing", "done")
        )
        percent = float(observed.get("percent"))
        self.assertGreaterEqual(percent, 0.0)
        self.assertLessEqual(percent, 100.0)
        # 假下载提供了速度/ETA，契约要求展示
        self.assertIsInstance(observed.get("speed"), str)
        self.assertIsInstance(observed.get("eta"), str)

        task = self.wait_task_status(tasks_ids[0], {"done"}, timeout=8.0)
        self.assertAlmostEqual(float(task.get("percent")), 100.0, places=1)
        progress_calls = [c for c in FakeCrawler.download_calls]
        self.assertTrue(progress_calls[0]["progress_callback"] is not None)

    def test_download_failure_sets_error(self):
        FakeCrawler.download_mode = "fail"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        task = self.wait_task_status(task_ids[0], {"error"}, timeout=8.0)
        self.assertEqual(task.get("status"), "error")
        self.assertIsNone(task.get("path"))
        error = task.get("error")
        self.assertIsInstance(error, str)
        self.assertTrue(error.strip(), msg="失败任务必须提供可读中文错误信息")
        _, summary = self.get_downloads()
        self.assertEqual(summary["error"], 1)
        self.assertEqual(summary["done"], 0)

    def test_download_exception_message_reaches_task_error(self):
        """download_video 抛异常时，任务 error 必须保留原始原因，而不是通用兜底文案。"""
        FakeCrawler.download_error = "HTTP Error 403: Forbidden (BV1xx411c7mD)"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        task = self.wait_task_status(task_ids[0], {"error"}, timeout=8.0)
        self.assertIn("403", task.get("error") or "")
        self.assertIn("Forbidden", task.get("error") or "")

    def test_duplicate_active_download_reuses_existing_task(self):
        """同一视频 + 同一目录在下载中再次提交，应复用任务而不是并发写同一文件。"""
        FakeCrawler.download_mode = "hold"
        item = make_download_item(1)
        ids = self.submit_downloads([item], {"dir": str(self.download_dir)})
        self.wait_until(
            FakeCrawler.hold_started.is_set, timeout=5.0, desc="下载进入 hold"
        )
        ids2 = self.submit_downloads([item], {"dir": str(self.download_dir)})
        self.assertEqual(ids2, ids)
        tasks, _ = self.get_downloads()
        self.assertEqual(sum(1 for t in tasks if t.get("bvid") == item["bvid"]), 1)
        self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{ids[0]}/cancel", {})
        )
        self.wait_task_status(ids[0], {"cancelled"}, timeout=5.0)

    def test_duplicate_to_another_directory_is_not_deduplicated(self):
        FakeCrawler.download_mode = "hold"
        item = make_download_item(1)
        other_dir = Path(self.tmpdir.name) / "downloads_other"
        other_dir.mkdir(exist_ok=True)
        ids = self.submit_downloads([item], {"dir": str(self.download_dir)})
        self.wait_until(
            FakeCrawler.hold_started.is_set, timeout=5.0, desc="下载进入 hold"
        )
        ids2 = self.submit_downloads([item], {"dir": str(other_dir)})
        self.assertNotEqual(ids2[0], ids[0])
        for task_id in (ids[0], ids2[0]):
            self.assert_api_ok(
                self.http.post_json(f"/api/downloads/{task_id}/cancel", {})
            )
            self.wait_task_status(task_id, {"cancelled"}, timeout=5.0)

    def test_shutdown_cancels_running_tasks_and_is_idempotent(self):
        FakeCrawler.download_mode = "hold"
        ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_until(
            FakeCrawler.hold_started.is_set, timeout=5.0, desc="下载进入 hold"
        )
        tasks = self._server.app.tasks
        tasks.shutdown()
        tasks.shutdown()  # 幂等：tearDown 还会再调用一次
        task = self.wait_task_status(ids[0], {"cancelled"}, timeout=5.0)
        self.assertIsNone(task.get("path"))

    def test_cancel_downloading(self):
        FakeCrawler.download_mode = "hold"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_task_status(task_ids[0], {"downloading"}, timeout=5.0)
        data = self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/cancel", {})
        )
        self.assertIs(data.get("cancelled"), True)
        task = self.wait_task_status(task_ids[0], {"cancelled"}, timeout=5.0)
        self.assertEqual(task.get("status"), "cancelled")
        self.assertIsNone(task.get("path"))
        _, summary = self.get_downloads()
        self.assertEqual(summary["cancelled"], 1)

    def test_cancel_cleans_partial_files(self):
        """契约外增强：取消任务时清理 yt-dlp 未完成的 .part/.ytdl 分片。"""
        FakeCrawler.download_mode = "hold"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_task_status(task_ids[0], {"downloading"}, timeout=5.0)

        def partial_created():
            if not FakeCrawler.last_partial_paths:
                return None
            path = Path(FakeCrawler.last_partial_paths[-1])
            return path if path.is_file() else None

        partial_path = self.wait_until(
            partial_created, timeout=5.0, desc="假下载创建 .part 分片"
        )
        self.assertTrue(
            partial_path.name.endswith(".part"), msg=f"分片文件名异常：{partial_path}"
        )
        self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/cancel", {})
        )
        self.wait_task_status(task_ids[0], {"cancelled"}, timeout=5.0)
        self.assertFalse(
            partial_path.exists(),
            msg=f"取消任务后应清理未完成分片，但仍存在：{partial_path}",
        )

    def test_retry_after_cancel_does_not_delete_stale_partial(self):
        """retry 时清空 partial_paths，避免误删与旧分片同路径的历史文件。"""
        FakeCrawler.download_mode = "hold"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_task_status(task_ids[0], {"downloading"}, timeout=5.0)
        self.wait_until(
            lambda: FakeCrawler.last_partial_paths,
            timeout=5.0,
            desc="首次下载创建分片",
        )
        first_partial = Path(FakeCrawler.last_partial_paths[-1])
        self.http.post_json(f"/api/downloads/{task_ids[0]}/cancel", {})
        self.wait_task_status(task_ids[0], {"cancelled"}, timeout=5.0)
        self.assertFalse(first_partial.exists(), msg="首次取消应删除分片")

        # 重新放一个同路径文件（模拟历史残留），retry 清空记录后不应被误删
        first_partial.write_bytes(b"stale marker")
        self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/retry", {})
        )
        self.wait_task_status(task_ids[0], {"downloading"}, timeout=5.0)

        def second_partial_created():
            paths = FakeCrawler.last_partial_paths
            return Path(paths[-1]) if len(paths) >= 2 else None

        second_partial = self.wait_until(
            second_partial_created, timeout=5.0, desc="retry 后创建新的分片"
        )
        self.assertNotEqual(first_partial, second_partial)
        self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/cancel", {})
        )
        self.wait_task_status(task_ids[0], {"cancelled"}, timeout=5.0)
        self.assertTrue(
            first_partial.exists(),
            msg="retry 未清空旧分片记录，误删了与旧分片同路径的文件",
        )
        self.assertFalse(
            second_partial.exists(), msg="再次取消应清理本次下载产生的分片"
        )

    def test_cancel_queued(self):
        # 依据配置并发数提交 N+2 个阻塞任务，必然有任务停留在 queued
        config = self.get_config()
        concurrency = int(config.get("concurrency") or 1)
        concurrency = max(1, min(concurrency, 8))
        FakeCrawler.download_mode = "hold"
        items = [make_download_item(i) for i in range(1, concurrency + 3)]
        task_ids = self.submit_downloads(
            items, {"dir": str(self.download_dir)}
        )

        def find_queued():
            tasks, _ = self.get_downloads()
            for task in tasks:
                if task.get("status") == "queued":
                    return task
            return None

        queued = self.wait_until(
            find_queued,
            timeout=6.0,
            desc=f"并发数={concurrency} 时出现 queued 任务",
        )
        data = self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{queued['id']}/cancel", {})
        )
        self.assertIs(data.get("cancelled"), True)
        task = self.wait_task_status(queued["id"], {"cancelled"}, timeout=5.0)
        self.assertEqual(task.get("status"), "cancelled")

    def test_retry_failed_task(self):
        FakeCrawler.download_mode = "fail"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        failed = self.wait_task_status(task_ids[0], {"error"}, timeout=8.0)
        self.assertIsInstance(failed.get("error"), str)

        FakeCrawler.download_mode = "fast"
        data = self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/retry", {})
        )
        task = data.get("task")
        self.assertIsInstance(task, dict, msg="retry 应返回 task 对象")
        self.assertEqual(task.get("id"), task_ids[0], msg="retry 应复用同一 task id")
        self.assertIn(task.get("status"), ("queued", "downloading"))
        done = self.wait_task_status(task_ids[0], {"done"}, timeout=8.0)
        self.assertEqual(done.get("status"), "done")
        self.assertIsNone(done.get("error"))
        self.assertTrue(Path(done["path"]).is_file())

    def test_retry_unknown_task_404(self):
        self.assert_api_error(
            self.http.post_json("/api/downloads/not-a-real-id/retry", {}),
            expected_status=404,
        )

    def test_clear_finished_tasks(self):
        FakeCrawler.download_sequence = ["fast", "fail"]
        task_ids = self.submit_downloads(
            [make_download_item(1), make_download_item(2)],
            {"dir": str(self.download_dir)},
        )
        tasks = self.wait_all_terminal(task_ids, timeout=10.0)
        statuses = {t["id"]: t for t in tasks}
        self.assertEqual(
            sorted(statuses[tid]["status"] for tid in task_ids),
            sorted(["done", "error"]),
            msg=f"应为一个成功一个失败，实际：{[statuses[tid]['status'] for tid in task_ids]}",
        )
        done_task = next(t for t in tasks if t["status"] == "done")
        done_path = Path(done_task["path"])

        data = self.assert_api_ok(self.http.post_json("/api/downloads/clear", {}))
        self.assertEqual(data.get("removed"), 2)
        tasks, summary = self.get_downloads()
        self.assertEqual(tasks, [])
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["done"], 0)
        self.assertEqual(summary["error"], 0)
        # clear 不删除已下载文件
        self.assertTrue(done_path.is_file(), msg="clear 不应删除已下载文件")

    def test_clear_does_not_remove_active_tasks(self):
        FakeCrawler.download_sequence = ["fast", "hold"]
        task_ids = self.submit_downloads(
            [make_download_item(1), make_download_item(2)],
            {"dir": str(self.download_dir)},
        )

        def one_done_one_active():
            tasks, _ = self.get_downloads()
            done = [t for t in tasks if t["status"] == "done"]
            active = [t for t in tasks if t["status"] in ("downloading", "queued")]
            if done and active:
                return done[0], active[0]
            return None

        done_task, active_task = self.wait_until(
            one_done_one_active, timeout=8.0, desc="一个任务完成、另一个仍在进行"
        )
        data = self.assert_api_ok(self.http.post_json("/api/downloads/clear", {}))
        self.assertEqual(data.get("removed"), 1)
        remaining = [t.get("id") for t in self.get_downloads()[0]]
        self.assertEqual(remaining, [active_task["id"]])
        # 清理：取消仍在进行中的任务
        self.http.post_json(f"/api/downloads/{active_task['id']}/cancel", {})
        self.assertIsNotNone(done_task)

    def test_remove_single_finished_task(self):
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_task_status(task_ids[0], {"done"}, timeout=8.0)
        data = self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/remove", {})
        )
        self.assertIs(data.get("removed"), True)
        self.assertEqual(self.get_downloads()[0], [])
        self.assert_api_error(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/remove", {}),
            expected_status=404,
        )

    def test_remove_active_task_rejected(self):
        FakeCrawler.download_mode = "hold"
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_task_status(task_ids[0], {"downloading"}, timeout=5.0)
        self.assert_api_error(
            self.http.post_json(f"/api/downloads/{task_ids[0]}/remove", {}),
            expected_status=400,
        )
        self.assertIsNotNone(self.find_task(task_ids[0]))

    def test_cancel_and_remove_unknown_404(self):
        for endpoint in ("cancel", "retry", "remove"):
            with self.subTest(endpoint=endpoint):
                self.assert_api_error(
                    self.http.post_json(f"/api/downloads/nope-{endpoint}/{endpoint}", {}),
                    expected_status=404,
                )

    def test_summary_reflects_states(self):
        FakeCrawler.download_mode = "hold"
        ids = self.submit_downloads(
            [make_download_item(1), make_download_item(2)],
            {"dir": str(self.download_dir)},
        )
        self.wait_task_status(ids[0], {"downloading"}, timeout=5.0)
        tasks, summary = self.get_downloads()
        self.assertEqual(summary["total"], 2)
        self.assertEqual(
            summary["downloading"] + summary["queued"],
            2,
            msg=f"汇总与任务状态不一致：{summary!r} / {tasks!r}",
        )
        for tid in ids:
            self.http.post_json(f"/api/downloads/{tid}/cancel", {})

    def test_export_attachment(self):
        task_ids = self.submit_downloads(
            [make_download_item(1), make_download_item(2)],
            {"dir": str(self.download_dir), "resolution": 1080},
        )
        self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.wait_task_status(task_ids[1], {"done"}, timeout=10.0)
        tasks, _ = self.get_downloads()
        paths = {t["id"]: t["path"] for t in tasks}

        resp = self.http.get("/api/export")
        self.assert_status(resp, 200)
        disposition = resp.header("Content-Disposition") or ""
        self.assertIn("attachment", disposition.lower(), msg="export 应作为附件下载")
        self.assertRegex(
            disposition,
            r"bilibili_downloads_\d{8}_\d{6}\.json",
            msg=f"export 文件名不符合契约：{disposition!r}",
        )
        payload = resp.json()
        self.assertIsInstance(payload, list, msg="export 内容应为 JSON 数组")
        self.assertEqual(len(payload), 2)
        got_paths = set()
        for record in payload:
            for field in ("title", "bvid", "url", "path", "finished_at", "options"):
                self.assertIn(field, record, msg=f"export 记录缺少字段 {field!r}")
            self.assertIsInstance(record["finished_at"], (int, float))
            got_paths.add(record["path"])
            self.assertTrue(
                Path(record["path"]).is_file(), msg=f"export 中 path 不存在：{record['path']}"
            )
        self.assertEqual(got_paths, {p for p in paths.values() if p})

    def test_export_excludes_credentials(self):
        self.require_config_injection()
        self.configure(cookie="SESSDATA=super_secret_cookie_value")
        task_ids = self.submit_downloads(
            [make_download_item(1)], {"dir": str(self.download_dir)}
        )
        self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        resp = self.http.get("/api/export")
        self.assert_status(resp, 200)
        text = resp.text
        self.assertNotIn("super_secret_cookie_value", text, msg="export 泄露了 Cookie")
        self.assertNotIn("SESSDATA", text, msg="export 泄露了 SESSDATA")
        self.assertNotIn("sessdata", text.lower(), msg="export 泄露了 sessdata 字段")


# ---------------------------------------------------------------------------
# 5. /api/reveal 路径校验
# ---------------------------------------------------------------------------
class RevealTests(WebAppTestCase):
    def _patch_subprocess(self):
        """屏蔽真实 Finder 调用，并记录调用参数。"""
        mock_sub = mock.MagicMock()
        for name in ("run", "call", "check_call", "check_output", "Popen"):
            getattr(mock_sub, name).return_value.returncode = 0
        mock_sub.call.return_value = 0
        mock_sub.check_call.return_value = 0

        patchers = []
        if hasattr(self.web_app, "subprocess"):
            patchers.append(mock.patch.object(self.web_app, "subprocess", mock_sub))
        for name in ("run", "call", "check_call", "check_output", "Popen"):
            if hasattr(self.web_app, name):
                patchers.append(mock.patch.object(self.web_app, name, getattr(mock_sub, name)))
        # 兜底：直接屏蔽全局 subprocess.run/Popen（不改变行为，仅防真实弹窗）
        patchers.append(mock.patch("subprocess.run", mock_sub.run))
        patchers.append(mock.patch("subprocess.Popen", mock_sub.Popen))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return mock_sub

    def _subprocess_was_called(self, mock_sub):
        return any(
            getattr(mock_sub, name).called
            for name in ("run", "call", "check_call", "check_output", "Popen")
        )

    def _subprocess_args_text(self, mock_sub):
        chunks = []
        for name in ("run", "call", "check_call", "check_output", "Popen"):
            called = getattr(mock_sub, name)
            for call in called.call_args_list:
                chunks.append(repr(call))
        return "\n".join(chunks)

    def test_reveal_inside_download_dir(self):
        self.configure(download_dir=str(self.download_dir))
        target = self.download_dir / "视频 [BV1xx411c7mD].mp4"
        target.write_bytes(b"fake")
        mock_sub = self._patch_subprocess()
        data = self.assert_api_ok(
            self.http.post_json("/api/reveal", {"path": str(target)})
        )
        self.assertIs(data.get("revealed"), True)
        self.assertTrue(
            self._subprocess_was_called(mock_sub), msg="reveal 应调用系统命令打开 Finder"
        )
        self.assertIn(str(target), self._subprocess_args_text(mock_sub))

    def test_reveal_rejects_outside_path(self):
        self.configure(download_dir=str(self.download_dir))
        for path in (
            "/etc/passwd",
            str(self.download_dir.parent / "outside.mp4"),
            str(Path("/tmp") / "outside.mp4"),
        ):
            with self.subTest(path=path):
                mock_sub = self._patch_subprocess()
                resp = self.http.post_json("/api/reveal", {"path": path})
                self.assert_api_error(resp, expected_status=400)
                self.assertFalse(
                    self._subprocess_was_called(mock_sub),
                    msg=f"非法路径 {path!r} 不应调用系统命令",
                )

    def test_reveal_rejects_traversal(self):
        self.configure(download_dir=str(self.download_dir))
        traversal = str(self.download_dir / ".." / ".." / "etc" / "passwd")
        mock_sub = self._patch_subprocess()
        self.assert_api_error(
            self.http.post_json("/api/reveal", {"path": traversal}),
            expected_status=400,
        )
        self.assertFalse(self._subprocess_was_called(mock_sub))

    def test_reveal_validation(self):
        for body in ({}, {"path": ""}, {"path": 123}):
            with self.subTest(body=body):
                self.assert_api_error(
                    self.http.post_json("/api/reveal", body), expected_status=400
                )


# ---------------------------------------------------------------------------
# 6. /api/cover 图片代理
# ---------------------------------------------------------------------------
class CoverProxyTests(WebAppTestCase):
    IMAGE_BYTES = b"\xff\xd8\xff\xe0fake-jpeg-content-for-tests"

    def _fake_image_response(
        self, content=None, ctype="image/jpeg", status=200, raise_exc=None
    ):
        content = content if content is not None else self.IMAGE_BYTES
        resp = mock.MagicMock()
        resp.status_code = status
        resp.ok = status < 400
        resp.content = content
        resp.headers = {
            "Content-Type": ctype,
            "Content-Length": str(len(content)),
        }
        if raise_exc is not None:
            resp.raise_for_status.side_effect = raise_exc
        else:
            resp.raise_for_status.return_value = None
        resp.iter_content.return_value = iter([content])
        return resp

    def _patch_http(self, response=None, exc=None):
        fake_get = mock.MagicMock()
        if exc is not None:
            fake_get.side_effect = exc
        else:
            fake_get.return_value = response
        # 注意：web_app 里是 `import requests`，web_app.requests 与 requests 是同一模块。
        # 只替换 get 方法，保留 requests.RequestException 等真实类，避免影响异常处理逻辑。
        patchers = [
            mock.patch("requests.get", fake_get),
            mock.patch.object(requests.Session, "get", fake_get),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return fake_get

    def _cover(self, url):
        return self.http.get("/api/cover?url=" + quote(url, safe=""))

    def test_cover_whitelisted_domains(self):
        for url in (
            "https://i0.hdslb.com/bfs/archive/xxx.jpg",
            "https://i1.hdslb.com/bfs/face/abc.png",
            "https://api.bilibili.com/x/space/face.jpg",
            "https://upos-sz-mirror.bilivideo.com/bfs/archive/abc.jpg",
            "http://i2.hdslb.com/bfs/archive/def.jpg",
        ):
            with self.subTest(url=url):
                fake_get = self._patch_http(
                    self._fake_image_response(ctype="image/jpeg")
                )
                resp = self._cover(url)
                self.assert_status(resp, 200)
                self.assertEqual(resp.body, self.IMAGE_BYTES)
                ctype = (resp.header("Content-Type") or "").lower()
                self.assertTrue(
                    ctype.startswith("image/"), msg=f"封面 Content-Type 应为 image/*：{ctype!r}"
                )
                self.assertTrue(fake_get.called, msg="封面代理应请求上游图片")

    def test_cover_protocol_relative_url(self):
        url = "//i0.hdslb.com/bfs/archive/xxx.jpg"
        fake_get = self._patch_http(self._fake_image_response())
        resp = self._cover(url)
        self.assert_status(resp, 200)
        self.assertEqual(resp.body, self.IMAGE_BYTES)
        called_url = str(fake_get.call_args)
        self.assertIn(
            "https://i0.hdslb.com",
            called_url,
            msg=f"协议相对地址应补全 https 后请求上游：{called_url}",
        )

    def test_cover_non_whitelist_returns_403(self):
        # 域名白名单：*.hdslb.com / *.bilibili.com / *.bilivideo.com 之外一律拒绝
        for url in (
            "https://evil.example.com/image.jpg",
            "https://i0.hdslb.com.evil.example.com/image.jpg",
            "https://evil.example.com/i0.hdslb.com/image.jpg",
            "http://127.0.0.1:8080/internal",
        ):
            with self.subTest(url=url):
                fake_get = self._patch_http(self._fake_image_response())
                resp = self._cover(url)
                self.assert_status(resp, 403)
                self.assertFalse(
                    fake_get.called, msg=f"非白名单域名 {url!r} 不应发起上游请求"
                )

    def test_cover_invalid_scheme_rejected(self):
        # 非 http(s) 协议必须拒绝（400/403 均可，但不能发起请求）
        for url in ("file:///etc/passwd", "ftp://i0.hdslb.com/x.jpg"):
            with self.subTest(url=url):
                fake_get = self._patch_http(self._fake_image_response())
                resp = self._cover(url)
                self.assertIn(
                    resp.status,
                    (400, 403),
                    msg=f"非法协议 {url!r} 应被拒绝，实际 HTTP {resp.status}",
                )
                self.assertFalse(fake_get.called)

    def test_cover_upstream_failure_returns_404(self):
        fake_get = self._patch_http(exc=requests.RequestException("boom"))
        resp = self._cover("https://i0.hdslb.com/bfs/archive/xxx.jpg")
        self.assert_status(resp, 404)

        fake_get2 = self._patch_http(
            self._fake_image_response(status=500)
        )
        resp2 = self._cover("https://i0.hdslb.com/bfs/archive/yyy.jpg")
        self.assert_status(resp2, 404)

    def test_cover_missing_url_400(self):
        resp = self.http.get("/api/cover")
        self.assert_api_error(resp, expected_status=400)


# ---------------------------------------------------------------------------
# 7. 通用错误处理
# ---------------------------------------------------------------------------
class ErrorHandlingTests(WebAppTestCase):
    def test_invalid_json_bodies(self):
        for path in ("/api/config", "/api/search", "/api/downloads", "/api/popular"):
            with self.subTest(path=path):
                resp = self.http.post_raw(path, "{this is not json")
                self.assert_api_error(resp, expected_status=400)

    def test_json_wrong_type_body(self):
        for path in ("/api/search", "/api/downloads", "/api/config"):
            with self.subTest(path=path):
                resp = self.http.post_raw(path, "[1, 2, 3]")
                self.assertNotEqual(resp.status, 500)
                if resp.status == 200:
                    # 数组不是合法请求体，实现应拒绝；若接受也不能 5xx
                    self.fail(f"请求体为数组时不应返回 200：{path}")
                self.assert_api_error(resp)

    def test_unknown_routes(self):
        for method, path in (
            ("GET", "/api/nope"),
            ("POST", "/api/nope"),
            ("GET", "/api/downloads/nope/totally-unknown"),
        ):
            with self.subTest(method=method, path=path):
                if method == "GET":
                    resp = self.http.get(path)
                else:
                    resp = self.http.post_json(path, {})
                self.assert_status(resp, 404)
                self.assert_api_error(resp, expected_status=404)

    def test_wrong_method_not_5xx(self):
        resp = self.http.get("/api/downloads")
        self.assert_status(resp, 200)  # GET 是合法方法
        for method, path in (("GET", "/api/search"), ("GET", "/api/downloads/clear")):
            with self.subTest(method=method, path=path):
                r = self.http.request(method, path)
                self.assertIn(
                    r.status,
                    (400, 404, 405),
                    msg=f"{method} {path} 应返回 4xx，实际 {r.status}",
                )

    def test_health_no_method_side_effect(self):
        # API 响应统一 JSON
        for path in ("/api/health", "/api/config", "/api/downloads"):
            with self.subTest(path=path):
                resp = self.http.get(path)
                self.assert_api_ok(resp)


class RequestSecurityTests(WebAppTestCase):
    """CSRF / DNS rebinding / Cookie 回显防护。"""

    def _origin(self):
        host, port = _server_host_port(self._server)
        return f"http://{host}:{port}"

    def test_post_requires_json_content_type(self):
        before = self.get_config().get("resolution")
        resp = self.http.request(
            "POST",
            "/api/config",
            raw_body=json.dumps({"resolution": 720}),
            headers={"Content-Type": "text/plain"},
        )
        self.assert_api_error(resp, expected_status=415)
        self.assertEqual(self.get_config().get("resolution"), before)

    def test_cross_origin_post_is_rejected(self):
        before = self.get_config().get("resolution")
        resp = self.http.request(
            "POST",
            "/api/config",
            json_body={"resolution": 720},
            headers={"Origin": "https://evil.example"},
        )
        self.assert_api_error(resp, expected_status=403)
        self.assertEqual(self.get_config().get("resolution"), before)

    def test_same_origin_post_is_allowed(self):
        resp = self.http.request(
            "POST",
            "/api/config",
            json_body={"resolution": 720},
            headers={"Origin": self._origin()},
        )
        data = self.assert_api_ok(resp)
        self.assertEqual(data.get("resolution"), 720)

    def test_cross_site_fetch_metadata_is_rejected(self):
        resp = self.http.request(
            "GET", "/api/config", headers={"Sec-Fetch-Site": "cross-site"}
        )
        self.assert_api_error(resp, expected_status=403)

    def test_foreign_host_header_is_rejected_on_loopback_bind(self):
        resp = self.http.request(
            "GET", "/api/health", headers={"Host": "evil.example"}
        )
        self.assert_api_error(resp, expected_status=403)

    def test_config_response_never_contains_secret_marker(self):
        marker = "SESSDATA=super_secret_cookie_value"
        self.configure(cookie=marker, sessdata="super_secret_sessdata")
        for resp in (
            self.http.get("/api/config"),
            self.http.post_json("/api/config", {"resolution": 720}),
        ):
            self.assertNotIn("super_secret_cookie_value", resp.text)
            self.assertNotIn("super_secret_sessdata", resp.text)
            self.assertIn("has_cookie", resp.text)
            self.assertIn("has_sessdata", resp.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
