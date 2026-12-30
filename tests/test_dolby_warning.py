#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「杜比全景声静默回退提示」测试（tests/test_dolby_warning.py）。

背景：未登录 B 站账号时官方 playurl 会对支持杜比的视频返回
`dash.dolby.audio = null`（需登录/大会员），旧实现静默回退标准音频。
本次改动：
- crawler.get_dolby_status(bv) 返回 {supported, available, format_id, need_login, flac, message}
- TaskManager 在 options.dolby=true 时先探测：可用→prefer_dolby=True + dolby_atmos_id；
  不可用→prefer_dolby=False + task.warning=可读提示（任务仍可成功）
- DownloadTask.to_dict 增加 warning（默认 None），retry 时清空

测试分三层：
1) get_dolby_status 解析：mock 官方 view + playurl HTTP 响应（不联网）；
2) 下载任务 warning 行为：mock crawler.get_dolby_status / download_video + 临时配置（不真实下载）；
3) 真实只读冒烟（默认 skip，设置 BILI_REAL_SMOKE=1 时执行，不下载）。
"""

import http.client
import importlib
import inspect
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import requests  # noqa: E402

import bilibili_crawler  # noqa: E402
from bilibili_crawler import DEFAULT_DOWNLOAD_DIR, DEFAULT_HEADERS  # noqa: E402

# 必须在其它测试模块 patch BilibiliCrawler 之前捕获真实类，供解析单测使用
REAL_CRAWLER_CLS = bilibili_crawler.BilibiliCrawler

log = logging.getLogger("dolby-warning-tests")

CONFIG_ENV_VARS = ("BILI_WEB_CONFIG", "BILI_CONFIG_PATH", "BILIBILI_WEB_CONFIG", "WEB_APP_CONFIG")


# ---------------------------------------------------------------------------
# 官方 playurl 假 HTTP（unit：get_dolby_status 解析）
# ---------------------------------------------------------------------------
class FakeHttpResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.headers = {}
        self.encoding = "utf-8"

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    @property
    def text(self):
        return json.dumps(self.payload, ensure_ascii=False)


class FakeHttpSession:
    """替换 BilibiliCrawler.session：所有请求由 handler 返回，不发真实网络。"""

    def __init__(self, handler):
        self.headers = dict(DEFAULT_HEADERS)
        self._handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)

    def close(self):
        return None


def _view_payload(cid=123456):
    return {
        "code": 0,
        "message": "0",
        "data": {"bvid": "BV1mTgKzMEBG", "cid": cid, "pages": [{"cid": cid}]},
    }


def _playurl_payload(dolby_type=0, dolby_audio=None, flac_display=False):
    return {
        "code": 0,
        "message": "0",
        "data": {
            "dash": {
                "dolby": {"type": dolby_type, "audio": dolby_audio},
                "flac": (
                    {"display": True, "audio": None} if flac_display else None
                ),
            }
        },
    }


def make_http_handler(playurl_payload=None, view_payload=None, playurl_error=None):
    view_payload = view_payload if view_payload is not None else _view_payload()

    def handler(url, kwargs):
        if "finger/spi" in url:
            return FakeHttpResponse(
                {"code": 0, "data": {"b_3": "fake_buvid3", "b_4": "fake_buvid4"}}
            )
        if "web-interface/view" in url:
            return FakeHttpResponse(view_payload)
        if "player/playurl" in url:
            if playurl_error is not None:
                raise playurl_error
            return FakeHttpResponse(playurl_payload or _playurl_payload())
        return FakeHttpResponse({"code": 0, "data": {}})

    return handler


def make_real_crawler(handler, cookie="", sessdata=""):
    crawler = REAL_CRAWLER_CLS(cookie=cookie, sessdata=sessdata)
    crawler.session = FakeHttpSession(handler)
    return crawler


# ---------------------------------------------------------------------------
# 下载任务 mock crawler
# ---------------------------------------------------------------------------
class ApiFakeCrawler:
    default_status = {
        "supported": True,
        "available": False,
        "format_id": None,
        "need_login": True,
        "flac": True,
        "message": (
            "该视频支持杜比全景声，但需要登录 B 站账号（通常需大会员）才能获取，"
            "已回退标准音频"
        ),
    }
    dolby_status = None
    dolby_error = None
    download_mode = "fast"
    download_calls = []
    dolby_status_calls = []
    instances = []
    _lock = threading.Lock()
    _counter = 0

    def __init__(self, cookie="", sessdata=""):
        self.cookie = cookie
        self.sessdata = sessdata
        self.session = SimpleNamespace(headers={})
        type(self).instances.append(self)

    @classmethod
    def reset(cls):
        cls.dolby_status = dict(cls.default_status)
        cls.dolby_error = None
        cls.download_mode = "fast"
        cls.download_calls = []
        cls.dolby_status_calls = []
        cls.instances = []
        cls._counter = 0

    @staticmethod
    def _has_ffmpeg():
        return True

    def get_dolby_status(self, url_or_bvid):
        with type(self)._lock:
            type(self).dolby_status_calls.append(str(url_or_bvid))
        error = type(self).dolby_error
        if isinstance(error, Exception):
            raise error
        status = type(self).dolby_status
        if callable(status):
            return status(url_or_bvid)
        return dict(status or {})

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
        if type(self).download_mode == "fail":
            return None
        if not output_dir:
            raise AssertionError("测试要求传入 output_dir（临时目录）")
        out = Path(str(output_dir))
        if DEFAULT_DOWNLOAD_DIR in str(out) or "/Volumes/资料" in str(out):
            raise AssertionError("测试禁止写入真实下载目录")
        out.mkdir(parents=True, exist_ok=True)
        with type(self)._lock:
            type(self)._counter += 1
            n = type(self)._counter
        path = out / f"dolby_fake_{n}.mp4"
        path.write_bytes(b"fake audio content")
        return str(path)


# ---------------------------------------------------------------------------
# 后端导入 / 测试服务
# ---------------------------------------------------------------------------
_BACKEND = {}


def _import_web_app():
    if "web_app" not in sys.modules:
        importlib.invalidate_caches()
        importlib.import_module("web_app")
    return sys.modules["web_app"]


def _patch_config_paths(web_app, config_path):
    target = str(config_path)
    patchers = []
    for name, value in list(vars(web_app).items()):
        if name.startswith("__") or not isinstance(value, (str, Path)):
            continue
        text = str(value)
        if "config" not in (name + text).lower():
            continue
        if text.lower().endswith("config.json") or "json" in text.lower():
            new = Path(target) if isinstance(value, Path) else str(target)
            patchers.append(mock.patch.object(web_app, name, new))
    for patcher in patchers:
        patcher.start()
    return patchers


def _start_test_server(web_app, config_path):
    factory = getattr(web_app, "create_server", None)
    if not callable(factory):
        raise AssertionError("web_app.py 未导出 create_server")
    params = inspect.signature(factory).parameters
    kwargs = {}
    if "host" in params:
        kwargs["host"] = "127.0.0.1"
    if "port" in params:
        kwargs["port"] = 0
    if "config_path" in params:
        kwargs["config_path"] = str(config_path)
    server = factory(**kwargs)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        name="dolby-test-http",
        daemon=True,
    )
    thread.start()
    return server, thread


def _stop_server(server, thread):
    if server is not None:
        app = getattr(server, "app", None)
        tasks = getattr(app, "tasks", None) if app is not None else None
        shutdown = getattr(tasks, "shutdown", None) if tasks is not None else None
        if callable(shutdown):
            try:
                shutdown()
            except Exception:  # noqa: BLE001
                pass
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    if thread is not None and thread.is_alive():
        thread.join(timeout=5.0)


def setUpModule():  # noqa: N802
    crawler_patch = mock.patch.object(
        bilibili_crawler, "BilibiliCrawler", ApiFakeCrawler
    )
    crawler_patch.start()
    _BACKEND["crawler_patch"] = crawler_patch

    # 防真实网络兜底（本模块所有真实 HTTP 都已被 fake 替换）。
    # 例外：BILI_REAL_SMOKE=1 时 RealDolbyStatusSmokeTests 需要真实网络只读探测。
    real_smoke = os.environ.get("BILI_REAL_SMOKE") == "1"
    guards = []
    if not real_smoke:
        guard = mock.MagicMock(side_effect=AssertionError("杜比测试禁止真实网络请求"))
        guards = [
            mock.patch.object(requests.Session, "get", guard),
            mock.patch.object(requests, "get", guard),
            mock.patch.object(requests, "post", guard),
        ]
        for patcher in guards:
            patcher.start()
    _BACKEND["request_guards"] = guards

    module_tmp = tempfile.TemporaryDirectory(prefix="bili_dolby_test_")
    _BACKEND["module_tmp"] = module_tmp
    config_path = Path(module_tmp.name) / "config.json"
    _BACKEND["config_path"] = config_path

    saved_env = {}
    for var in CONFIG_ENV_VARS:
        saved_env[var] = os.environ.get(var)
        os.environ[var] = str(config_path)
    _BACKEND["saved_env"] = saved_env

    try:
        web_app = _import_web_app()
    except Exception:  # noqa: BLE001
        import traceback

        _BACKEND["import_error"] = traceback.format_exc()
        return

    _BACKEND["web_app"] = web_app
    if hasattr(web_app, "BilibiliCrawler"):
        attr_patch = mock.patch.object(web_app, "BilibiliCrawler", ApiFakeCrawler)
        attr_patch.start()
        _BACKEND["webapp_crawler_patch"] = attr_patch
    _BACKEND["config_patchers"] = _patch_config_paths(web_app, config_path)


def tearDownModule():  # noqa: N802
    for key in ("webapp_crawler_patch", "crawler_patch"):
        patcher = _BACKEND.get(key)
        if patcher is not None:
            try:
                patcher.stop()
            except Exception:  # noqa: BLE001
                pass
    for patcher in _BACKEND.get("config_patchers", []):
        try:
            patcher.stop()
        except Exception:  # noqa: BLE001
            pass
    for patcher in _BACKEND.get("request_guards", []):
        try:
            patcher.stop()
        except Exception:  # noqa: BLE001
            pass
    for var, old in _BACKEND.get("saved_env", {}).items():
        if old is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = old
    tmp = _BACKEND.get("module_tmp")
    if tmp is not None:
        tmp.cleanup()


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
            raise AssertionError(f"响应不是 JSON（Content-Type={ctype!r}）")
        return json.loads(self.text)


class HttpClient:
    def __init__(self, host, port, timeout=10.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    def request(self, method, path, json_body=None, timeout=None):
        headers = {}
        body = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        conn = http.client.HTTPConnection(
            self.host, self.port, timeout=timeout or self.timeout
        )
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return HttpResponse(resp.status, dict(resp.getheaders()), data)
        finally:
            conn.close()

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post_json(self, path, body=None):
        return self.request("POST", path, json_body=body if body is not None else {})


# ---------------------------------------------------------------------------
# 1. get_dolby_status 解析（mock 官方 view + playurl）
# ---------------------------------------------------------------------------
class DolbyStatusParsingTests(unittest.TestCase):
    maxDiff = None

    def _status(self, playurl_payload, cookie="", view_payload=None, playurl_error=None):
        handler = make_http_handler(
            playurl_payload=playurl_payload,
            view_payload=view_payload,
            playurl_error=playurl_error,
        )
        crawler = make_real_crawler(handler, cookie=cookie)
        return crawler.get_dolby_status("BV1mTgKzMEBG"), crawler

    def assert_status_contract(self, result):
        self.assertIsInstance(result, dict)
        self.assertEqual(
            set(result.keys()),
            {"supported", "available", "format_id", "need_login", "flac", "message"},
            msg=f"get_dolby_status 返回字段不符合约定：{result!r}",
        )
        for key in ("supported", "available", "need_login", "flac"):
            self.assertIsInstance(result[key], bool, msg=f"{key} 应为 bool")
        self.assertTrue(
            result["format_id"] is None or isinstance(result["format_id"], str)
        )
        self.assertIsInstance(result["message"], str)

    def test_supported_but_unavailable_anonymous(self):
        # 真实样本：BV1mTgKzMEBG 匿名 → dolby.type=2、audio=null、flac.display=true
        result, crawler = self._status(
            _playurl_payload(dolby_type=2, dolby_audio=None, flac_display=True)
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], True)
        self.assertIs(result["available"], False)
        self.assertIsNone(result["format_id"])
        self.assertIs(result["need_login"], True)
        self.assertIs(result["flac"], True)
        self.assertIn("杜比", result["message"])
        self.assertIn("登录", result["message"])
        self.assertIn("回退", result["message"])

        # 官方 playurl 请求应带 Safari UA + fnval=4048
        playurl_calls = [c for c in crawler.session.calls if "player/playurl" in c[0]]
        self.assertEqual(len(playurl_calls), 1, msg="应请求一次官方 playurl")
        _, kwargs = playurl_calls[0]
        self.assertEqual(kwargs.get("params", {}).get("fnval"), 4048)
        headers = kwargs.get("headers") or {}
        self.assertIn("Safari", headers.get("User-Agent", ""))
        self.assertEqual(kwargs.get("params", {}).get("bvid"), "BV1mTgKzMEBG")

    def test_supported_but_unavailable_logged_in(self):
        result, _ = self._status(
            _playurl_payload(dolby_type=2, dolby_audio=None, flac_display=True),
            cookie="SESSDATA=fake_sessdata; bili_jct=fake",
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], True)
        self.assertIs(result["available"], False)
        self.assertIs(result["need_login"], False)
        self.assertIn("回退", result["message"])
        self.assertIn("大会员", result["message"])

    def test_plain_video_not_supported(self):
        result, _ = self._status(
            _playurl_payload(dolby_type=0, dolby_audio=None, flac_display=False)
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], False)
        self.assertIs(result["available"], False)
        self.assertIs(result["need_login"], False)
        self.assertIs(result["flac"], False)
        self.assertIn("没有杜比", result["message"])
        self.assertIn("回退", result["message"])

    def test_dolby_available_returns_format_id(self):
        result, _ = self._status(
            _playurl_payload(
                dolby_type=2,
                dolby_audio=[
                    {
                        "id": 30250,
                        "baseUrl": "https://example.invalid/dolby.m4a",
                        "bandwidth": 448000,
                        "codecs": "ec-3",
                    }
                ],
            )
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], True)
        self.assertIs(result["available"], True)
        self.assertEqual(result["format_id"], "30250")
        self.assertIs(result["need_login"], False)
        self.assertIn("杜比", result["message"])

    def test_flac_only_supported_but_unavailable(self):
        result, _ = self._status(
            _playurl_payload(dolby_type=0, dolby_audio=None, flac_display=True)
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], True)
        self.assertIs(result["available"], False)
        self.assertIs(result["flac"], True)
        self.assertIs(result["need_login"], True)
        self.assertIn("登录", result["message"])

    def test_invalid_bvid_returns_readable_message(self):
        crawler = make_real_crawler(make_http_handler())
        result = crawler.get_dolby_status("not-a-bvid")
        self.assert_status_contract(result)
        self.assertIs(result["supported"], False)
        self.assertIn("无法识别", result["message"])
        self.assertEqual(crawler.session.calls, [], msg="非法 BV 号不应发起网络请求")

    def test_playurl_failure_graceful(self):
        result, _ = self._status(
            None, playurl_error=requests.RequestException("模拟 playurl 网络异常")
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], False)
        self.assertIs(result["available"], False)
        self.assertIn("失败", result["message"])
        self.assertIn("回退", result["message"])

    def test_missing_cid_graceful(self):
        result, crawler = self._status(
            _playurl_payload(dolby_type=2),
            view_payload={"code": 0, "data": {"bvid": "BV1mTgKzMEBG", "cid": 0, "pages": []}},
        )
        self.assert_status_contract(result)
        self.assertIs(result["supported"], False)
        self.assertIn("失败", result["message"])
        self.assertFalse(
            [c for c in crawler.session.calls if "player/playurl" in c[0]],
            msg="没有 cid 时不应请求 playurl",
        )

    def test_cid_falls_back_to_pages(self):
        result, crawler = self._status(
            _playurl_payload(dolby_type=2, dolby_audio=None, flac_display=True),
            view_payload={
                "code": 0,
                "data": {"bvid": "BV1mTgKzMEBG", "cid": 0, "pages": [{"cid": 987654}]},
            },
        )
        self.assert_status_contract(result)
        playurl_calls = [c for c in crawler.session.calls if "player/playurl" in c[0]]
        self.assertEqual(len(playurl_calls), 1)
        self.assertEqual(playurl_calls[0][1].get("params", {}).get("cid"), 987654)


# ---------------------------------------------------------------------------
# 2. 下载任务 warning 行为（mock crawler + 临时配置）
# ---------------------------------------------------------------------------
class DolbyWarningApiTestBase(unittest.TestCase):
    def setUp(self):
        if "import_error" in _BACKEND:
            self.fail(
                "web_app.py 无法导入（杜比测试）：\n"
                + _BACKEND["import_error"].strip().splitlines()[-1]
            )
        self.web_app = _BACKEND["web_app"]
        self.tmpdir = tempfile.TemporaryDirectory(prefix="bili_dolby_case_")
        self.addCleanup(self.tmpdir.cleanup)
        self.download_dir = Path(self.tmpdir.name) / "downloads"
        self.download_dir.mkdir()
        self.config_path = _BACKEND["config_path"]
        self.write_config_file()
        ApiFakeCrawler.reset()
        self._server = None
        self._thread = None
        self.addCleanup(self._stop_server)
        self._start_server()

    def tearDown(self):
        self._stop_server()

    # ---- 服务 / 配置 ----------------------------------------------------
    def write_config_file(self):
        data = {
            "download_dir": str(self.download_dir),
            "cookie": "",
            "sessdata": "",
            "quality": "best",
            "resolution": 1080,
            "dolby": False,
            "concurrency": 3,
        }
        self.config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return data

    def _host_port(self):
        addr = self._server.server_address
        host = addr[0]
        if not host or host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return host, int(addr[1])

    def _start_server(self):
        self._server, self._thread = _start_test_server(
            self.web_app, self.config_path
        )
        client = HttpClient(*self._host_port())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if client.get("/api/health", timeout=1.0).status:
                    break
            except OSError:
                pass
            time.sleep(0.02)
        else:
            self.fail("测试服务 5s 内不可访问 /api/health")
        self.http = HttpClient(*self._host_port())

    def _stop_server(self):
        if self._server is not None:
            _stop_server(self._server, self._thread)
            self._server = None
            self._thread = None

    # ---- HTTP 辅助 ------------------------------------------------------
    def json_body(self, resp):
        ctype = resp.header("Content-Type") or ""
        self.assertIn("application/json", ctype.lower())
        return json.loads(resp.text)

    def assert_api_ok(self, resp, expected_status=200):
        self.assertEqual(
            resp.status, expected_status, msg=f"HTTP {resp.status}: {resp.text[:500]}"
        )
        payload = self.json_body(resp)
        self.assertIs(payload.get("ok"), True, msg=str(payload)[:500])
        return payload.get("data")

    def submit_download(self, options=None, items=None):
        items = items or [
            {
                "bvid": "BV1mTgKzMEBG",
                "url": "https://www.bilibili.com/video/BV1mTgKzMEBG",
                "title": "杜比测试视频",
                "cover": "//i0.hdslb.com/bfs/archive/test.jpg",
            }
        ]
        opts = {"dir": str(self.download_dir)}
        if options:
            opts.update(options)
        data = self.assert_api_ok(
            self.http.post_json("/api/downloads", {"items": items, "options": opts})
        )
        return data["task_ids"]

    def get_tasks(self):
        data = self.assert_api_ok(self.http.get("/api/downloads"))
        return data["tasks"], data["summary"]

    def find_task(self, task_id):
        tasks, _ = self.get_tasks()
        for task in tasks:
            if task.get("id") == task_id:
                return task
        return None

    def wait_task_status(self, task_id, expected, timeout=8.0):
        expected = set(expected)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.find_task(task_id)
            if task is not None and task.get("status") in expected:
                return task
            time.sleep(0.03)
        task = self.find_task(task_id)
        self.fail(f"任务 {task_id} 未进入 {sorted(expected)}，当前：{task!r}")

    def retry(self, task_id):
        return self.assert_api_ok(
            self.http.post_json(f"/api/downloads/{task_id}/retry", {})
        )


class DolbyWarningDownloadTests(DolbyWarningApiTestBase):
    def test_supported_unavailable_sets_warning_and_falls_back(self):
        ApiFakeCrawler.dolby_status = {
            "supported": True,
            "available": False,
            "format_id": None,
            "need_login": True,
            "flac": True,
            "message": (
                "该视频支持杜比全景声，但需要登录 B 站账号（通常需大会员）才能获取，"
                "已回退标准音频"
            ),
        }
        task_ids = self.submit_download({"dolby": True})
        task = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)

        self.assertEqual(task.get("status"), "done")
        self.assertIsInstance(task.get("warning"), str)
        self.assertIn("杜比", task["warning"])
        self.assertIn("登录", task["warning"])
        self.assertIn("回退", task["warning"])
        # 回退时不再改写用户请求值：options.dolby 仍为 True（是否真正使用杜比以
        # warning 为准；这样 retry 会重新探测，用户登录后重试可拿到杜比）
        self.assertIs(task["options"].get("dolby"), True)

        self.assertEqual(len(ApiFakeCrawler.dolby_status_calls), 1)
        self.assertIn("BV1mTgKzMEBG", ApiFakeCrawler.dolby_status_calls[0])
        calls = ApiFakeCrawler.download_calls
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["prefer_dolby_atmos"], False)
        self.assertIsNone(calls[0]["dolby_atmos_id"])
        self.assertIn("BV1mTgKzMEBG", str(calls[0]["url_or_bvid"]))

    def test_no_dolby_supported_false_warning(self):
        FakeMessage = "该视频没有杜比全景声音轨，已回退标准音频"
        ApiFakeCrawler.dolby_status = {
            "supported": False,
            "available": False,
            "format_id": None,
            "need_login": False,
            "flac": False,
            "message": FakeMessage,
        }
        task_ids = self.submit_download({"dolby": True})
        task = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertEqual(task.get("warning"), FakeMessage)
        self.assertIn("没有杜比", task["warning"])
        self.assertIs(ApiFakeCrawler.download_calls[0]["prefer_dolby_atmos"], False)

    def test_dolby_available_no_warning_and_uses_id(self):
        ApiFakeCrawler.dolby_status = {
            "supported": True,
            "available": True,
            "format_id": "30250",
            "need_login": False,
            "flac": False,
            "message": "已获取杜比全景声音轨",
        }
        task_ids = self.submit_download({"dolby": True})
        task = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertIsNone(task.get("warning"), msg="杜比可用时不应出现 warning")
        self.assertIs(task["options"].get("dolby"), True)
        calls = ApiFakeCrawler.download_calls
        self.assertIs(calls[0]["prefer_dolby_atmos"], True)
        self.assertEqual(calls[0]["dolby_atmos_id"], "30250")

    def test_dolby_off_skips_probe_and_no_warning(self):
        task_ids = self.submit_download({"dolby": False})
        task = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertIsNone(task.get("warning"))
        self.assertEqual(ApiFakeCrawler.dolby_status_calls, [])
        self.assertIs(ApiFakeCrawler.download_calls[0]["prefer_dolby_atmos"], False)

    def test_warning_returned_by_downloads_api_and_default_none(self):
        # 普通任务（未勾选杜比）：warning 字段存在且为 None
        ids_normal = self.submit_download({"dolby": False})
        self.wait_task_status(ids_normal[0], {"done"}, timeout=10.0)
        normal = self.find_task(ids_normal[0])
        self.assertIn("warning", normal, msg="DownloadTask.to_dict 必须包含 warning 字段")
        self.assertIsNone(normal["warning"])

        # 杜比回退任务：warning 随 GET /api/downloads 返回
        ApiFakeCrawler.dolby_status = {
            "supported": True,
            "available": False,
            "format_id": None,
            "need_login": True,
            "flac": True,
            "message": "该视频支持杜比全景声，但需要登录 B 站账号（通常需大会员）才能获取，已回退标准音频",
        }
        ids_dolby = self.submit_download({"dolby": True})
        self.wait_task_status(ids_dolby[0], {"done"}, timeout=10.0)
        dolby_task = self.find_task(ids_dolby[0])
        self.assertIsInstance(dolby_task.get("warning"), str)
        self.assertIn("杜比", dolby_task["warning"])

        tasks, summary = self.get_tasks()
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["done"], 2)

    def test_retry_clears_warning_and_reprobes(self):
        ApiFakeCrawler.dolby_status = {
            "supported": True,
            "available": False,
            "format_id": None,
            "need_login": True,
            "flac": True,
            "message": "首次：该视频支持杜比全景声，但需要登录后获取，已回退标准音频",
        }
        ApiFakeCrawler.download_mode = "fail"
        task_ids = self.submit_download({"dolby": True})
        failed = self.wait_task_status(task_ids[0], {"error"}, timeout=10.0)
        self.assertIsInstance(failed.get("warning"), str, msg="失败前也应保留 warning")
        self.assertIs(
            failed["options"].get("dolby"),
            True,
            msg="回退不应改写用户请求的 options.dolby",
        )
        self.assertEqual(len(ApiFakeCrawler.dolby_status_calls), 1)

        # retry：保留 dolby=True → 重新探测；第二次已登录/有权限 → 偏好生效且 warning 清空
        ApiFakeCrawler.download_mode = "fast"
        ApiFakeCrawler.dolby_status = {
            "supported": True,
            "available": True,
            "format_id": "30250",
            "need_login": False,
            "flac": False,
            "message": "已获取杜比全景声音轨",
        }
        data = self.retry(task_ids[0])
        task = data.get("task")
        self.assertEqual(task.get("id"), task_ids[0])
        self.assertIsNone(task.get("warning"), msg="retry 后 warning 应清空")
        self.assertIs(
            task.get("options", {}).get("dolby"),
            True,
            msg="retry 应保留用户 dolby 请求以便重新探测",
        )
        done = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertIsNone(done.get("warning"), msg="retry 完成后 warning 仍应为空")
        self.assertGreaterEqual(
            len(ApiFakeCrawler.dolby_status_calls),
            2,
            msg="retry 时应重新探测杜比（保留 dolby=True 后生效）",
        )
        last_call = ApiFakeCrawler.download_calls[-1]
        self.assertIs(last_call["prefer_dolby_atmos"], True)
        self.assertEqual(last_call["dolby_atmos_id"], "30250")

    def test_probe_exception_falls_back_with_warning(self):
        ApiFakeCrawler.dolby_error = RuntimeError("模拟 playurl 探测异常")
        task_ids = self.submit_download({"dolby": True})
        task = self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertEqual(task.get("status"), "done", msg="探测异常不应导致任务失败")
        self.assertIsInstance(task.get("warning"), str)
        self.assertIn("回退", task["warning"])
        self.assertIs(ApiFakeCrawler.download_calls[0]["prefer_dolby_atmos"], False)

    def test_probe_receives_bvid_when_url_also_present(self):
        ApiFakeCrawler.dolby_status = {
            "supported": False,
            "available": False,
            "format_id": None,
            "need_login": False,
            "flac": False,
            "message": "该视频没有杜比全景声音轨，已回退标准音频",
        }
        task_ids = self.submit_download({"dolby": True})
        self.wait_task_status(task_ids[0], {"done"}, timeout=10.0)
        self.assertTrue(ApiFakeCrawler.dolby_status_calls)
        self.assertIn("BV1mTgKzMEBG", ApiFakeCrawler.dolby_status_calls[0])


# ---------------------------------------------------------------------------
# 2.5 _build_format / yt-dlp cookiejar / get_audio_formats_info 解析
# ---------------------------------------------------------------------------
SENTINEL_JAR = object()


def make_fake_ytdl_class(info, on_download=None):
    """构造可捕获 opts / cookiejar 的 YoutubeDL 替身类。"""
    instances = []

    class FakeYoutubeDL:
        def __init__(self, opts):
            self.opts = opts
            self.cookiejar = SENTINEL_JAR
            self._info = info
            self.download_calls = 0
            instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def extract_info(self, url, download=False):
            return self._info

        def download(self, urls):
            self.download_calls += 1
            if on_download is not None:
                on_download(self)

    FakeYoutubeDL.instances = instances
    return FakeYoutubeDL


class BuildFormatTests(unittest.TestCase):
    def setUp(self):
        self.crawler = REAL_CRAWLER_CLS()
        patcher = mock.patch.object(
            REAL_CRAWLER_CLS, "_has_ffmpeg", staticmethod(lambda: True)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_bestaudio_with_dolby_returns_30250_selector(self):
        # 「仅音频 + 杜比」必须优先杜比音轨，而不是提前返回 bestaudio（会选到 FLAC）
        fmt = self.crawler._build_format("bestaudio", 0, True, "30250")
        self.assertEqual(fmt, "30250/bestaudio")

    def test_bestaudio_without_dolby_returns_bestaudio(self):
        self.assertEqual(
            self.crawler._build_format("bestaudio", 0, False, None), "bestaudio"
        )

    def test_1080p_with_dolby_contains_30250(self):
        fmt = self.crawler._build_format("best", 1080, True, "30250")
        self.assertIn("bestvideo[height<=1080]", fmt)
        self.assertIn("30250", fmt)
        self.assertNotIn("30251", fmt, msg="指定了 dolby_atmos_id 时不应回退到 FLAC")

    def test_1080p_without_dolby_uses_standard_audio(self):
        fmt = self.crawler._build_format("best", 1080, False, None)
        self.assertIn("30280/bestaudio", fmt)
        self.assertNotIn("30250", fmt)


class CookiejarInjectionTests(unittest.TestCase):
    """验证 yt-dlp Cookie 通过 cookiejar 注入（不再用已弃用的 http_headers.Cookie）。"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="bili_cookiejar_test_")
        self.addCleanup(self.tmpdir.cleanup)
        self.out_dir = Path(self.tmpdir.name) / "out"
        self.out_dir.mkdir()

    def test_build_ytdlp_cookiejar_with_cookie(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        crawler = REAL_CRAWLER_CLS(cookie="SESSDATA=fake_sessdata; bili_jct=fake_jct; DedeUserID=123")
        jar = crawler._build_ytdlp_cookiejar()
        self.assertIsInstance(jar, YoutubeDLCookieJar)
        names = {cookie.name for cookie in jar}
        self.assertIn("SESSDATA", names)
        self.assertIn("bili_jct", names)
        self.assertIn("DedeUserID", names)
        for cookie in jar:
            if cookie.name == "SESSDATA":
                self.assertEqual(cookie.value, "fake_sessdata")
                self.assertIn("bilibili.com", cookie.domain)

    def test_build_ytdlp_cookiejar_without_cookie(self):
        crawler = REAL_CRAWLER_CLS()
        self.assertIsNone(crawler._build_ytdlp_cookiejar())

    def test_build_ytdlp_cookiejar_with_sessdata_only(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        crawler = REAL_CRAWLER_CLS(sessdata="fake_sessdata_only")
        jar = crawler._build_ytdlp_cookiejar()
        self.assertIsInstance(jar, YoutubeDLCookieJar)
        self.assertIn("SESSDATA", {cookie.name for cookie in jar})

    def _formats_info(self):
        return {
            "formats": [
                {
                    "format_id": "30250",
                    "acodec": "ec-3",
                    "vcodec": "none",
                    "ext": "m4a",
                    "abr": 1025,
                    "format_note": "杜比全景声",
                    "format": "30250 - ec-3",
                },
                {
                    "format_id": "30251",
                    "acodec": "flac",
                    "vcodec": "none",
                    "ext": "flac",
                    "abr": 1411,
                    "format_note": "Hi-Res 无损",
                    "format": "30251 - flac",
                },
                {
                    "format_id": "30280",
                    "acodec": "mp4a.40.2",
                    "vcodec": "none",
                    "ext": "m4a",
                    "abr": 320,
                    "format_note": "320kbps",
                    "format": "30280 - mp4a.40.2",
                },
            ]
        }

    def test_get_audio_formats_info_injects_cookiejar_and_parses_dolby(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        fake_cls = make_fake_ytdl_class(self._formats_info())
        crawler = REAL_CRAWLER_CLS(cookie="SESSDATA=fake_sessdata; bili_jct=fake_jct")
        with mock.patch.object(bilibili_crawler.yt_dlp, "YoutubeDL", fake_cls):
            info = crawler.get_audio_formats_info("BV1mTgKzMEBG")
            dolby_id = crawler.get_dolby_atmos_format_id("BV1mTgKzMEBG")

        self.assertIs(info["has_dolby_atmos"], True)
        self.assertIs(info["has_dts"], False)
        self.assertEqual(len(info["all_audio"]), 3)
        dolby = [f for f in info["all_audio"] if f["format_id"] == "30250"]
        self.assertTrue(dolby, msg="登录态 formats 应解析出 30250 杜比音轨")
        self.assertEqual(dolby[0]["codec"], "ec-3")
        self.assertEqual(dolby[0]["bitrate"], 1025)
        self.assertIn(
            "30280", {f["format_id"] for f in info["all_audio"]}
        )
        self.assertEqual(dolby_id, "30250")

        ydl = fake_cls.instances[0]
        self.assertIsInstance(ydl.cookiejar, YoutubeDLCookieJar, msg="应注入 yt-dlp cookiejar")
        opts = ydl.opts
        self.assertNotIn("Cookie", opts.get("http_headers") or {}, msg="不应再用已弃用的 http_headers.Cookie")
        self.assertNotIn("cookiefile", opts, msg="不应生成临时 Cookie 文件")

    def test_get_audio_formats_info_without_cookie_does_not_inject(self):
        fake_cls = make_fake_ytdl_class(self._formats_info())
        crawler = REAL_CRAWLER_CLS()
        with mock.patch.object(bilibili_crawler.yt_dlp, "YoutubeDL", fake_cls):
            crawler.get_audio_formats_info("BV1mTgKzMEBG")
        self.assertIs(fake_cls.instances[0].cookiejar, SENTINEL_JAR)
        self.assertNotIn(
            "Cookie", fake_cls.instances[0].opts.get("http_headers") or {}
        )

    def test_download_video_injects_cookiejar_and_uses_dolby_format(self):
        from yt_dlp.cookies import YoutubeDLCookieJar

        info = {"title": "杜比测试视频", "id": "BV1mTgKzMEBG", "ext": "m4a"}
        safe_title = REAL_CRAWLER_CLS._sanitize_filename(info["title"])
        target = self.out_dir / f"{safe_title} [{info['id']}].m4a"

        def on_download(_ydl):
            target.write_bytes(b"fake dolby audio")

        fake_cls = make_fake_ytdl_class(info, on_download=on_download)
        crawler = REAL_CRAWLER_CLS(cookie="SESSDATA=fake_sessdata; bili_jct=fake_jct")
        with mock.patch.object(bilibili_crawler.yt_dlp, "YoutubeDL", fake_cls):
            result = crawler.download_video(
                "BV1mTgKzMEBG",
                str(self.out_dir),
                quality="bestaudio",
                max_resolution=0,
                prefer_dolby_atmos=True,
                dolby_atmos_id="30250",
            )

        self.assertEqual(result, str(target))
        ydl = fake_cls.instances[0]
        self.assertIsInstance(ydl.cookiejar, YoutubeDLCookieJar)
        self.assertEqual(ydl.opts.get("format"), "30250/bestaudio")
        self.assertNotIn("Cookie", ydl.opts.get("http_headers") or {})
        self.assertNotIn("cookiefile", ydl.opts)


# ---------------------------------------------------------------------------
# 3. 真实只读冒烟（默认跳过；BILI_REAL_SMOKE=1 时执行，只读不下载）
# ---------------------------------------------------------------------------
@unittest.skipUnless(
    os.environ.get("BILI_REAL_SMOKE") == "1",
    "真实只读冒烟默认跳过（设置 BILI_REAL_SMOKE=1 且联网时执行）",
)
class RealDolbyStatusSmokeTests(unittest.TestCase):
    def test_bv1mtgkzmebg_supported_but_unavailable_anonymous(self):
        crawler = REAL_CRAWLER_CLS()
        result = crawler.get_dolby_status("BV1mTgKzMEBG")
        self.assertIs(result["supported"], True)
        self.assertIs(result["available"], False)
        self.assertIs(result["need_login"], True)
        self.assertIn("杜比", result["message"])

    def test_bv1xx411c7md_not_supported(self):
        crawler = REAL_CRAWLER_CLS()
        result = crawler.get_dolby_status("BV1xx411c7mD")
        self.assertIs(result["supported"], False)
        self.assertIs(result["available"], False)
        self.assertIn("没有杜比", result["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
