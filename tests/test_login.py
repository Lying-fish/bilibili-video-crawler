#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B站扫码登录 API 测试（tests/test_login.py）。

对应 docs/WEB_UI_API.md「登录（扫码自动获取 Cookie）」章节：
- POST /api/login/qrcode：返回 session_id + PNG data URI 二维码（PIL 可打开）、expires_in、hint；
  上游失败返回 ok:false；不泄漏 qrcode_key。
- GET /api/login/status?session=：waiting/scanned/success/expired/error 状态映射；
  未知/非法/超长 session → 404；同会话 ≥1s 节流（重复请求走缓存，不重复调用上游）。
- success：自动把 Cookie/SESSDATA 写入配置文件、CrawlerService.invalidate 被调用、
  account 返回 {mid, uname, face, is_login}；QR 会话 5 分钟 TTL 清理。
- GET /api/login/account：已登录/未登录/Cookie 缺失/nav 网络异常；
- POST /api/login/logout：清空 cookie/sessdata 并重建爬虫；
- 安全：响应不回显 Cookie/qrcode_key，account 字段不含敏感信息。

安全约束：不联网、不真实扫码——通过 mock `requests.Session` 替换 B站 passport/nav 上游；
配置写入 tempfile 临时路径（显式 config_path 注入），不碰真实 config.json / 下载目录。
"""

import base64
import http.client
import inspect
import io
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote, urlencode

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import requests  # noqa: E402  仅用于构造 fake 上游；测试禁止真实网络

log = logging.getLogger("login-tests")

ACCOUNT_FIELDS = {"mid", "uname", "face", "is_login"}
CONFIG_ENV_VARS = ("BILI_WEB_CONFIG", "BILI_CONFIG_PATH", "BILIBILI_WEB_CONFIG", "WEB_APP_CONFIG")

# 假上游使用的固定字面量（用于泄漏断言）
FAKE_QRCODE_KEY = "FAKE_QR_KEY_123"
FAKE_COOKIES = {
    "DedeUserID": "123456",
    "DedeUserID__ckMd5": "abcdef123456",
    "SESSDATA": "fake_sessdata_value",
    "bili_jct": "fake_bili_jct",
    "sid": "fake_sid",
}
FAKE_MID = 123456
FAKE_UNAME = "测试用户"
FAKE_FACE = "https://i0.hdslb.com/bfs/face/test_face.jpg"


# ---------------------------------------------------------------------------
# Fake 上游 HTTP（替换 requests.Session / requests.get / requests.post）
# ---------------------------------------------------------------------------
def _make_cookie_jar(values=None):
    """构造真实的 requests CookieJar（bili_login._extract_cookie 会迭代它）。"""
    jar = requests.cookies.RequestsCookieJar()
    for name, value in (values or {}).items():
        jar.set_cookie(
            requests.cookies.create_cookie(
                name=name, value=value, domain=".bilibili.com", path="/"
            )
        )
    return jar


class FakeHeaders:
    """大小写不敏感、支持 getlist 的响应头（模拟 requests/urllib3）。"""

    def __init__(self, items=None):
        self._items = {}
        for key, value in (items or {}).items():
            values = value if isinstance(value, (list, tuple)) else [value]
            self._items.setdefault(key.lower(), []).extend(str(v) for v in values)

    def get(self, key, default=None):
        values = self._items.get(key.lower())
        return ", ".join(values) if values else default

    def getlist(self, key):
        return list(self._items.get(key.lower(), []))

    def __getitem__(self, key):
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __contains__(self, key):
        return key.lower() in self._items

    def items(self):
        for key, values in self._items.items():
            yield key, ", ".join(values)

    def keys(self):
        return [key for key, _ in self.items()]


class FakeResponse:
    def __init__(self, payload=None, status_code=200, headers=None, cookies=None, content=b""):
        self.payload = payload
        self.status_code = status_code
        self.ok = status_code < 400
        self.headers = FakeHeaders(
            headers or {"Content-Type": "application/json; charset=utf-8"}
        )
        if cookies is None:
            self.cookies = _make_cookie_jar()
        elif isinstance(cookies, dict):
            self.cookies = _make_cookie_jar(cookies)
        else:
            self.cookies = cookies
        self._content = content if content else json.dumps(payload or {}).encode("utf-8")
        self.url = ""
        self.history = []
        self.encoding = "utf-8"
        self.raw = SimpleNamespace(headers=self.headers)

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    @property
    def text(self):
        return self._content.decode("utf-8", errors="replace")

    @property
    def content(self):
        return self._content


class FakeUpstream:
    """B站 passport/nav 上游的假实现（类级状态，每个测试 reset）。

    真实 B站二维码轮询响应中，状态码在 data.code（0/86101/86090/86038），
    顶层 code 始终为 0；这里按真实结构构造。
    """

    _lock = threading.Lock()
    generate_response = None
    generate_error = None
    poll_response = None
    poll_error = None
    poll_set_cookies = None
    nav_response = None
    nav_error = None
    generate_calls = 0
    poll_calls = 0
    nav_calls = 0

    @classmethod
    def reset(cls):
        with cls._lock:
            cls.generate_response = {
                "code": 0,
                "message": "0",
                "data": {
                    "url": "https://account.bilibili.com/h5/passport/login",
                    "qrcode_key": FAKE_QRCODE_KEY,
                },
            }
            cls.generate_error = None
            cls.poll_response = {
                "code": 0,
                "message": "0",
                "data": {"code": 86101, "message": "等待扫码"},
            }
            cls.poll_error = None
            cls.poll_set_cookies = None
            cls.nav_response = {
                "code": 0,
                "message": "0",
                "data": {"isLogin": False, "mid": 0, "uname": "", "face": ""},
            }
            cls.nav_error = None
            cls.generate_calls = 0
            cls.poll_calls = 0
            cls.nav_calls = 0

    # ---- 常用上游响应构造 ---------------------------------------------
    @classmethod
    def set_poll_code(cls, code, message=""):
        with cls._lock:
            cls.poll_set_cookies = None
            cls.poll_response = {
                "code": 0,
                "message": "0",
                "data": {"code": int(code), "message": message},
            }

    @classmethod
    def set_poll_success(cls, cookie_values=None):
        values = dict(cookie_values or FAKE_COOKIES)
        login_url = "https://passport.biligame.com/crossDomain?" + urlencode(values)
        payload = {
            "code": 0,
            "message": "0",
            "data": {
                "code": 0,
                "message": "",
                "url": login_url,
                "refresh_token": "fake_refresh_token",
                "timestamp": int(time.time()),
                "cookie_info": {
                    "cookies": [{"name": k, "value": v} for k, v in values.items()],
                    "domains": [".bilibili.com", ".biligame.com"],
                },
            },
        }
        set_cookies = [
            f"{k}={v}; Path=/; Domain=.bilibili.com" for k, v in values.items()
        ]
        with cls._lock:
            cls.poll_response = payload
            cls.poll_set_cookies = set_cookies

    @classmethod
    def set_nav_logged_in(
        cls, logged_in=True, mid=FAKE_MID, uname=FAKE_UNAME, face=FAKE_FACE
    ):
        with cls._lock:
            cls.nav_response = {
                "code": 0,
                "message": "0",
                "data": {
                    "isLogin": bool(logged_in),
                    "mid": mid if logged_in else 0,
                    "uname": uname if logged_in else "",
                    "face": face if logged_in else "",
                    "email_verified": 1,
                    "money": 0,
                },
            }

    @classmethod
    def _response_for(
        cls, payload, extra_headers=None, cookies=None, status_code=200, set_cookies=None
    ):
        headers = dict(extra_headers or {})
        if set_cookies:
            headers["Set-Cookie"] = list(set_cookies)
        cookie_jar = cookies if cookies is not None else _make_cookie_jar()
        return FakeResponse(
            payload, status_code=status_code, headers=headers, cookies=cookie_jar
        )

    @classmethod
    def handle(cls, method, url, session=None, **kwargs):
        url = str(url)
        with cls._lock:
            if "qrcode/generate" in url or "qrcode/gen" in url:
                cls.generate_calls += 1
                if cls.generate_error is not None:
                    raise cls.generate_error
                payload = json.loads(json.dumps(cls.generate_response))
                data = payload.setdefault("data", {})
                data["url"] = f"{data.get('url', '')}?seq={cls.generate_calls}"
                return cls._response_for(payload)
            if "qrcode/poll" in url or "qrcode/check" in url:
                cls.poll_calls += 1
                if cls.poll_error is not None:
                    raise cls.poll_error
                response = cls._response_for(
                    cls.poll_response, set_cookies=cls.poll_set_cookies
                )
                if session is not None and cls.poll_set_cookies:
                    for cookie in response.cookies:
                        session.cookies.set_cookie(cookie)
                return response
            if "web-interface/nav" in url:
                cls.nav_calls += 1
                if cls.nav_error is not None:
                    raise cls.nav_error
                return cls._response_for(cls.nav_response)
            if "passport-login/web/cookie/info" in url:
                return cls._response_for(
                    {"code": 0, "data": {"refresh": False, "timestamp": int(time.time())}}
                )
            # 其他未知请求：返回空成功，避免真实网络
            return cls._response_for({"code": 0, "data": {}})


class FakeSession:
    """替换 requests.Session：所有请求转到 FakeUpstream。"""

    instances = []

    def __init__(self, *args, **kwargs):
        self.headers = {}
        self.cookies = _make_cookie_jar()
        self.params = {}
        FakeSession.instances.append(self)

    def get(self, url, **kwargs):
        return FakeUpstream.handle("GET", url, session=self, **kwargs)

    def post(self, url, **kwargs):
        return FakeUpstream.handle("POST", url, session=self, **kwargs)

    def request(self, method, url, **kwargs):
        return FakeUpstream.handle(method, url, session=self, **kwargs)

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _fake_requests_get(url, **kwargs):
    return FakeUpstream.handle("GET", url, session=None, **kwargs)


def _fake_requests_post(url, **kwargs):
    return FakeUpstream.handle("POST", url, session=None, **kwargs)


class FakeCrawler:
    """避免真实 BilibiliCrawler 被实例化（登录测试只需其 invalidate）。"""

    def __init__(self, cookie="", sessdata=""):
        self.cookie = cookie
        self.sessdata = sessdata
        self.session = SimpleNamespace(headers={})

    @staticmethod
    def _has_ffmpeg():
        return True


# ---------------------------------------------------------------------------
# 后端导入 / 测试服务
# ---------------------------------------------------------------------------
_BACKEND = {}


def _import_backend():
    import bili_login

    import web_app

    return bili_login, web_app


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
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs = {}
    if "host" in params:
        kwargs["host"] = "127.0.0.1"
    if "port" in params:
        kwargs["port"] = 0
    if "config_path" in params:
        kwargs["config_path"] = str(config_path)
    if "static_dir" in params:
        kwargs["static_dir"] = str(PROJECT_ROOT / "web")
    server = factory(**kwargs)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        name="login-test-http",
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
    import bilibili_crawler

    crawler_patch = mock.patch.object(
        bilibili_crawler, "BilibiliCrawler", FakeCrawler
    )
    crawler_patch.start()
    _BACKEND["crawler_patch"] = crawler_patch

    module_tmp = tempfile.TemporaryDirectory(prefix="bili_login_test_")
    _BACKEND["module_tmp"] = module_tmp
    config_path = Path(module_tmp.name) / "config.json"
    _BACKEND["config_path"] = config_path
    _BACKEND["tmpdir_name"] = module_tmp.name

    saved_env = {}
    for var in CONFIG_ENV_VARS:
        saved_env[var] = os.environ.get(var)
        os.environ[var] = str(config_path)
    _BACKEND["saved_env"] = saved_env

    # 在任何 backend import 之前替换 requests，杜绝真实网络
    session_patch = mock.patch.object(requests, "Session", FakeSession)
    get_patch = mock.patch.object(requests, "get", _fake_requests_get)
    post_patch = mock.patch.object(requests, "post", _fake_requests_post)
    for patch in (session_patch, get_patch, post_patch):
        patch.start()
    _BACKEND["request_patches"] = [session_patch, get_patch, post_patch]

    try:
        bili_login, web_app = _import_backend()
    except Exception:  # noqa: BLE001
        import traceback

        _BACKEND["import_error"] = traceback.format_exc()
        return

    _BACKEND["bili_login"] = bili_login
    _BACKEND["web_app"] = web_app
    _BACKEND["config_patchers"] = _patch_config_paths(web_app, config_path)


def tearDownModule():  # noqa: N802
    for patcher in _BACKEND.get("config_patchers", []):
        try:
            patcher.stop()
        except Exception:  # noqa: BLE001
            pass
    for patcher in _BACKEND.get("request_patches", []):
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
            raise AssertionError(f"响应不是 JSON（Content-Type={ctype!r}）：{self.text[:400]!r}")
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
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout or self.timeout)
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
# 测试基类
# ---------------------------------------------------------------------------
class LoginTestBase(unittest.TestCase):
    def setUp(self):
        if "import_error" in _BACKEND:
            self.fail(
                "bili_login.py / web_app.py 无法导入，扫码登录后端尚未实现或导入失败：\n"
                + _BACKEND["import_error"].strip().splitlines()[-1]
            )
        self.web_app = _BACKEND["web_app"]
        self.bili_login = _BACKEND["bili_login"]
        self.tmpdir = tempfile.TemporaryDirectory(prefix="bili_login_case_")
        self.addCleanup(self.tmpdir.cleanup)
        self.download_dir = Path(self.tmpdir.name) / "downloads"
        self.download_dir.mkdir()
        self.config_path = _BACKEND["config_path"]
        self.write_config_file()
        FakeUpstream.reset()
        FakeSession.instances = []
        self._server = None
        self._thread = None
        self.addCleanup(self._stop_server)
        self._start_server()
        self.http = HttpClient(*self._host_port())

    def tearDown(self):
        self._stop_server()

    # ---- 服务 / 配置 ----------------------------------------------------
    def write_config_file(self, **overrides):
        data = {
            "download_dir": str(self.download_dir),
            "cookie": "",
            "sessdata": "",
            "quality": "best",
            "resolution": 1080,
            "dolby": False,
            "concurrency": 3,
        }
        data.update(overrides)
        self.config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return data

    def _host_port(self):
        host, port = self._server.server_address[0], int(self._server.server_address[1])
        if not host or host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return host, port

    def _start_server(self):
        self._server, self._thread = _start_test_server(self.web_app, self.config_path)
        host, port = self._host_port()
        client = HttpClient(host, port)
        deadline = time.monotonic() + 5.0
        last = None
        while time.monotonic() < deadline:
            try:
                if client.get("/api/health", timeout=1.0).status:
                    return
            except OSError as exc:
                last = exc
            time.sleep(0.02)
        self.fail(f"测试服务 5s 内不可访问 /api/health：{last!r}")

    def _stop_server(self):
        if self._server is not None:
            _stop_server(self._server, self._thread)
            self._server = None
            self._thread = None

    # ---- HTTP 断言 ------------------------------------------------------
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
            f"JSON 响应缺少 charset=utf-8：{ctype!r}",
        )
        try:
            return json.loads(resp.text)
        except json.JSONDecodeError as exc:
            self.fail(f"响应 JSON 解析失败：{exc}；body={resp.text[:400]!r}")

    def assert_api_ok(self, resp, expected_status=200):
        self.assertEqual(
            resp.status, expected_status, msg=f"HTTP {resp.status}；body={resp.text[:500]!r}"
        )
        payload = self.json_body(resp)
        self.assertIs(payload.get("ok"), True, msg=f"期望 ok=true：{payload!r}"[:600])
        return payload.get("data")

    def assert_api_error(self, resp, expected_status=None):
        if expected_status is not None:
            self.assertEqual(
                resp.status, expected_status, msg=f"HTTP {resp.status}；body={resp.text[:500]!r}"
            )
        else:
            self.assertGreaterEqual(
                resp.status, 400, msg=f"期望 4xx/5xx；HTTP {resp.status}；body={resp.text[:500]!r}"
            )
        payload = self.json_body(resp)
        self.assertIs(payload.get("ok"), False, msg=f"期望 ok=false：{payload!r}"[:600])
        error = payload.get("error")
        self.assertIsInstance(error, str)
        self.assertTrue(error.strip(), msg="error 不能为空")
        return payload

    # ---- 登录 API 辅助 --------------------------------------------------
    def post_qrcode(self):
        return self.http.post_json("/api/login/qrcode", {})

    def start_login(self):
        resp = self.post_qrcode()
        data = self.assert_api_ok(resp)
        self.assertIsInstance(data, dict)
        session_id = data.get("session_id")
        self.assertIsInstance(session_id, str)
        self.assertTrue(session_id)
        return session_id, data, resp

    def get_status(self, session_id):
        return self.http.get(
            "/api/login/status?session=" + quote(str(session_id), safe="")
        )

    def status_data(self, session_id, expected_status=200):
        return self.assert_api_ok(self.get_status(session_id), expected_status)

    def get_account(self):
        return self.http.get("/api/login/account")

    def account_data(self, expected_status=200):
        return self.assert_api_ok(self.get_account(), expected_status)

    def post_logout(self):
        return self.http.post_json("/api/login/logout", {})

    def get_config(self):
        return self.assert_api_ok(self.http.get("/api/config"))

    def set_config(self, **fields):
        return self.assert_api_ok(self.http.post_json("/api/config", fields))

    def config_file_json(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    # ---- 其他辅助 -------------------------------------------------------
    def assert_account_shape(self, account):
        self.assertIsInstance(account, dict, msg=f"account 应为 dict：{account!r}")
        self.assertEqual(
            set(account.keys()),
            ACCOUNT_FIELDS,
            msg=f"account 字段应仅 {sorted(ACCOUNT_FIELDS)}，实际 {sorted(account.keys())}",
        )
        self.assertIsInstance(account["mid"], (int, str))
        self.assertIsInstance(account["uname"], str)
        self.assertIsInstance(account["face"], str)
        self.assertIs(account["is_login"], True)

    def assert_not_login(self, data):
        self.assertIs(data.get("logged_in"), False, msg=f"应未登录：{data!r}")
        self.assertIsNone(data.get("account"), msg=f"未登录时 account 应为 null：{data!r}")

    def assert_no_secret_leak(self, resp, secrets=None):
        text = resp.text
        secrets = list(secrets or [])
        secrets.extend(
            [
                FAKE_COOKIES["SESSDATA"],
                FAKE_COOKIES["bili_jct"],
                FAKE_QRCODE_KEY,
                "SESSDATA=",
                "qrcode_key",
            ]
        )
        for secret in secrets:
            self.assertNotIn(
                secret, text, msg=f"登录响应泄漏敏感数据 {secret!r}：{text[:400]!r}"
            )

    @contextmanager
    def patch_invalidate(self):
        calls = []
        real = self.web_app.CrawlerService.invalidate

        def counting(instance_self):
            calls.append(1)
            return real(instance_self)

        with mock.patch.object(self.web_app.CrawlerService, "invalidate", counting):
            yield calls

    def decode_qr(self, qr_data_uri):
        from PIL import Image

        prefix = "data:image/png;base64,"
        self.assertTrue(
            qr_data_uri.startswith(prefix),
            msg=f"qr 应以 {prefix!r} 开头，实际：{str(qr_data_uri)[:80]!r}",
        )
        raw = base64.b64decode(qr_data_uri[len(prefix):], validate=False)
        self.assertGreater(len(raw), 100, msg="二维码 PNG 数据过小")
        image = Image.open(io.BytesIO(raw))
        image.load()
        self.assertEqual(image.format, "PNG")
        self.assertGreater(image.width, 0)
        self.assertGreater(image.height, 0)
        return image


# ---------------------------------------------------------------------------
# 1. POST /api/login/qrcode
# ---------------------------------------------------------------------------
class LoginQrcodeTests(LoginTestBase):
    def test_qrcode_response_contract(self):
        session_id, data, resp = self.start_login()
        self.assertIsInstance(session_id, str)
        self.assertGreaterEqual(len(session_id), 8, msg="session_id 过短，可能不安全")
        self.assertNotEqual(session_id, FAKE_QRCODE_KEY)
        self.assertRegex(
            session_id,
            r"^[0-9a-fA-F]+$",
            msg=f"session_id 格式可疑：{session_id!r}",
        )

        qr = data.get("qr")
        self.assertIsInstance(qr, str)
        image = self.decode_qr(qr)
        self.assertGreaterEqual(image.width, 100, msg="二维码尺寸过小")

        expires_in = data.get("expires_in")
        self.assertIsInstance(expires_in, int)
        self.assertGreater(expires_in, 0)
        self.assertLessEqual(expires_in, 600)
        hint = data.get("hint")
        self.assertIsInstance(hint, str)
        self.assertTrue(hint.strip(), msg="hint 不能为空")

        # 安全：不泄漏 qrcode_key
        self.assert_no_secret_leak(resp)
        self.assertNotEqual(data.get("qrcode_key"), FAKE_QRCODE_KEY)

    def test_qrcode_upstream_failure_returns_error(self):
        FakeUpstream.generate_error = requests.RequestException("模拟 B站接口不可用")
        resp = self.post_qrcode()
        payload = self.assert_api_error(resp)
        self.assertNotIn("Traceback", resp.text)
        self.assertTrue(payload["error"].strip())

    def test_qrcode_generates_new_session_each_call(self):
        sid1, data1, _ = self.start_login()
        sid2, data2, _ = self.start_login()
        self.assertNotEqual(sid1, sid2, msg="每次调用应生成新的登录会话")
        self.assertEqual(FakeUpstream.generate_calls, 2)
        self.assertNotEqual(data1.get("qr"), data2.get("qr"))

    def test_qrcode_response_is_json_and_no_cookie(self):
        resp = self.post_qrcode()
        self.assert_api_ok(resp)
        self.assertNotIn("SESSDATA", resp.text)


# ---------------------------------------------------------------------------
# 2. GET /api/login/status
# ---------------------------------------------------------------------------
class LoginStatusTests(LoginTestBase):
    def test_waiting_mapping(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_code(86101)
        data = self.status_data(sid)
        self.assertEqual(data.get("status"), "waiting")
        self.assertIsInstance(data.get("message"), str)
        self.assert_not_login(data)

    def test_scanned_mapping(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_code(86090)
        data = self.status_data(sid)
        self.assertEqual(data.get("status"), "scanned")
        self.assertTrue(data.get("message"))
        self.assert_not_login(data)

    def test_expired_mapping(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_code(86038)
        data = self.status_data(sid)
        self.assertEqual(data.get("status"), "expired")
        self.assertTrue(data.get("message"))
        self.assert_not_login(data)

    def test_error_mapping_on_upstream_exception(self):
        sid, _, _ = self.start_login()
        FakeUpstream.poll_error = requests.RequestException("模拟轮询网络错误")
        resp = self.get_status(sid)
        data = self.assert_api_ok(resp)
        self.assertEqual(data.get("status"), "error")
        self.assertIsInstance(data.get("message"), str)
        self.assertTrue(data["message"].strip())
        self.assert_not_login(data)
        # 上游异常也不应导致 500
        self.assertEqual(resp.status, 200)

    def test_unknown_session_404(self):
        resp = self.get_status("0123456789abcdef")
        self.assert_api_error(resp, expected_status=404)

    def test_invalid_or_overlong_session_404(self):
        for session_id in (
            "not-a-valid-session",
            "../" * 20 + "etc/passwd",
            "x" * 600,
            "中文会话id",
        ):
            with self.subTest(session_id=session_id[:40]):
                resp = self.get_status(session_id)
                self.assertIn(
                    resp.status,
                    (400, 404),
                    msg=f"非法 session 应 4xx，实际 HTTP {resp.status}",
                )
                payload = self.json_body(resp)
                self.assertIs(payload.get("ok"), False)

    def test_missing_session_parameter(self):
        resp = self.http.get("/api/login/status")
        self.assertIn(resp.status, (400, 404))
        payload = self.json_body(resp)
        self.assertIs(payload.get("ok"), False)

    def test_throttle_within_1s(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_code(86101)
        data1 = self.status_data(sid)
        self.assertEqual(data1.get("status"), "waiting")
        self.assertEqual(FakeUpstream.poll_calls, 1)

        # 1s 内重复轮询：命中缓存，不应再调用上游
        for _ in range(3):
            data = self.status_data(sid)
            self.assertEqual(data.get("status"), "waiting")
        self.assertEqual(
            FakeUpstream.poll_calls,
            1,
            msg=f"1s 内重复轮询不应重复调用上游，实际调用 {FakeUpstream.poll_calls} 次",
        )

        # 超过节流窗口后应重新请求上游
        time.sleep(1.1)
        FakeUpstream.set_poll_code(86090)
        data = self.status_data(sid)
        self.assertEqual(data.get("status"), "scanned")
        self.assertEqual(
            FakeUpstream.poll_calls,
            2,
            msg=f"超过 1s 后应重新请求上游，实际调用 {FakeUpstream.poll_calls} 次",
        )

    def test_status_does_not_leak_qrcode_key(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_code(86101)
        resp = self.get_status(sid)
        self.assert_api_ok(resp)
        self.assert_no_secret_leak(resp)

    def test_qr_session_ttl_cleanup(self):
        """QR 会话 5 分钟 TTL：超过 TTL 的会话会被清理（404）或返回 expired。"""
        sid_old, _, _ = self.start_login()
        manager = self._server.app.login
        self.assertIn(sid_old, manager._sessions)
        # 直接把会话创建时间拨老 5 分钟以上（created_at 的默认工厂在模块导入时
        # 就绑定了原始 time.time，无法通过 patch time.time 影响它）
        manager._sessions[sid_old].created_at = time.time() - 301

        # 新建会话时触发惰性清理
        sid_new, _, _ = self.start_login()
        self.assertNotIn(
            sid_old,
            manager._sessions,
            msg="创建新会话时应清理超过 5 分钟 TTL 的旧会话",
        )
        self.assert_api_error(self.get_status(sid_old), expected_status=404)
        self.assertEqual(self.status_data(sid_new).get("status"), "waiting")

        # 过期但尚未被清理的会话：轮询返回 expired（可读提示）或 404 都符合契约
        sid_stale, _, _ = self.start_login()
        manager._sessions[sid_stale].created_at = time.time() - 301
        resp = self.get_status(sid_stale)
        if resp.status == 200:
            self.assertEqual(self.assert_api_ok(resp).get("status"), "expired")
        else:
            self.assert_api_error(resp, expected_status=404)

    def test_status_does_not_leak_qrcode_key(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_code(86101)
        resp = self.get_status(sid)
        self.assert_api_ok(resp)
        self.assert_no_secret_leak(resp)


# ---------------------------------------------------------------------------
# 3. 登录成功：Cookie 持久化 + 爬虫重建 + account
# ---------------------------------------------------------------------------
class LoginSuccessTests(LoginTestBase):
    def _login_success(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_success()
        FakeUpstream.set_nav_logged_in(True)
        with self.patch_invalidate() as invalidates:
            data = self.status_data(sid)
        return sid, data, invalidates

    def test_success_status_contract(self):
        sid, data, _ = self._login_success()
        self.assertEqual(data.get("status"), "success")
        self.assertIs(data.get("logged_in"), True)
        self.assertTrue(data.get("message"))
        account = data.get("account")
        self.assert_account_shape(account)
        self.assertEqual(str(account["mid"]), str(FAKE_MID))
        self.assertEqual(account["uname"], FAKE_UNAME)
        self.assertTrue(account["face"])

    def test_success_persists_cookie_to_config(self):
        sid, data, invalidates = self._login_success()
        self.assertGreaterEqual(len(invalidates), 1, msg="登录成功后应重建爬虫实例")

        cfg = self.get_config()
        # Cookie/SESSDATA 只写不回显：API 仅给 has_* 标记，明文只存在磁盘配置中。
        self.assertEqual(cfg.get("cookie"), "")
        self.assertEqual(cfg.get("sessdata"), "")
        self.assertIs(cfg.get("has_cookie"), True)
        self.assertIs(cfg.get("has_sessdata"), True)

        raw = self.config_path.read_text(encoding="utf-8")
        self.assertIn("fake_sessdata_value", raw, msg="Cookie 未持久化到配置文件")
        on_disk = self.config_file_json()
        self.assertIn("fake_sessdata_value", on_disk.get("cookie", ""))
        self.assertIn("fake_sessdata_value", on_disk.get("sessdata", ""))

    def test_success_account_endpoint_after_login(self):
        self._login_success()
        resp = self.get_account()
        data = self.assert_api_ok(resp)
        self.assertIs(data.get("logged_in"), True)
        self.assert_account_shape(data.get("account"))
        self.assertEqual(data["account"]["uname"], FAKE_UNAME)
        self.assert_no_secret_leak(resp)

    def test_success_response_does_not_echo_cookie(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_success()
        FakeUpstream.set_nav_logged_in(True)
        resp = self.get_status(sid)
        self.assert_api_ok(resp)
        self.assert_no_secret_leak(resp)

    def test_status_after_success_flow_is_consistent(self):
        sid, data, _ = self._login_success()
        # 再次拉取配置与 account，确认登录态持续有效
        cfg = self.get_config()
        self.assertIs(cfg.get("has_cookie"), True)
        self.assertEqual(cfg.get("cookie"), "")
        self.assertIs(self.account_data().get("logged_in"), True)


# ---------------------------------------------------------------------------
# 4. GET /api/login/account
# ---------------------------------------------------------------------------
class LoginAccountTests(LoginTestBase):
    def test_account_logged_in(self):
        self.set_config(
            cookie="SESSDATA=fake_sessdata_value; bili_jct=fake_bili_jct",
            sessdata="fake_sessdata_value",
        )
        FakeUpstream.set_nav_logged_in(True)
        resp = self.get_account()
        data = self.assert_api_ok(resp)
        self.assertIs(data.get("logged_in"), True)
        account = data.get("account")
        self.assert_account_shape(account)
        self.assertEqual(str(account["mid"]), str(FAKE_MID))
        self.assertEqual(account["uname"], FAKE_UNAME)
        self.assertEqual(account["face"], FAKE_FACE)
        self.assert_no_secret_leak(resp)

    def test_account_not_logged_in(self):
        self.set_config(
            cookie="SESSDATA=fake_sessdata_value", sessdata="fake_sessdata_value"
        )
        FakeUpstream.set_nav_logged_in(False)
        data = self.account_data()
        self.assert_not_login(data)

    def test_account_without_cookie(self):
        self.set_config(cookie="", sessdata="")
        FakeUpstream.set_nav_logged_in(True)  # 即使上游异常地返回已登录，也不应视为已登录
        data = self.account_data()
        self.assert_not_login(data)

    def test_account_nav_network_error(self):
        self.set_config(
            cookie="SESSDATA=fake_sessdata_value", sessdata="fake_sessdata_value"
        )
        FakeUpstream.nav_error = requests.RequestException("模拟 nav 网络异常")
        resp = self.get_account()
        data = self.assert_api_ok(resp, expected_status=200)
        self.assert_not_login(data)

    def test_account_does_not_echo_cookie(self):
        self.set_config(
            cookie="SESSDATA=fake_sessdata_value; bili_jct=fake_bili_jct",
            sessdata="fake_sessdata_value",
        )
        FakeUpstream.set_nav_logged_in(True)
        resp = self.get_account()
        self.assert_api_ok(resp)
        self.assert_no_secret_leak(resp)


# ---------------------------------------------------------------------------
# 5. POST /api/login/logout
# ---------------------------------------------------------------------------
class LoginLogoutTests(LoginTestBase):
    def test_logout_clears_cookie_and_invalidates_crawler(self):
        self.set_config(
            cookie="SESSDATA=fake_sessdata_value; bili_jct=fake_bili_jct",
            sessdata="fake_sessdata_value",
        )
        self.assertIs(self.get_config().get("has_cookie"), True)
        with self.patch_invalidate() as invalidates:
            resp = self.post_logout()
            data = self.assert_api_ok(resp)
        self.assertIs(data.get("logged_in"), False)
        self.assertGreaterEqual(len(invalidates), 1, msg="退出登录后应重建爬虫实例")

        cfg = self.get_config()
        self.assertEqual(cfg.get("cookie"), "")
        self.assertEqual(cfg.get("sessdata"), "")
        self.assertIs(cfg.get("has_cookie"), False)
        self.assertIs(cfg.get("has_sessdata"), False)
        on_disk = self.config_file_json()
        self.assertEqual(on_disk.get("cookie"), "")
        self.assertEqual(on_disk.get("sessdata"), "")

        FakeUpstream.set_nav_logged_in(False)
        self.assert_not_login(self.account_data())

    def test_logout_when_not_logged_in(self):
        resp = self.post_logout()
        data = self.assert_api_ok(resp)
        self.assertIs(data.get("logged_in"), False)
        cfg = self.get_config()
        self.assertEqual(cfg.get("cookie"), "")
        self.assertEqual(cfg.get("sessdata"), "")

    def test_logout_does_not_echo_cookie(self):
        secret = "SESSDATA=secret_should_not_echo"
        self.set_config(cookie=secret, sessdata="secret_should_not_echo")
        resp = self.post_logout()
        self.assert_api_ok(resp)
        self.assertNotIn("secret_should_not_echo", resp.text)
        self.assertNotIn("SESSDATA", resp.text)


# ---------------------------------------------------------------------------
# 6. 安全 / 边界
# ---------------------------------------------------------------------------
class LoginSecurityTests(LoginTestBase):
    def test_login_flow_never_leaks_qrcode_key(self):
        sid, _, qrcode_resp = self.start_login()
        self.assert_no_secret_leak(qrcode_resp)
        FakeUpstream.set_poll_code(86101)
        status_resp = self.get_status(sid)
        self.assert_no_secret_leak(status_resp)
        self.assertNotIn("qrcode_key", status_resp.text)

    def test_account_fields_whitelist_in_status_success(self):
        sid, _, _ = self.start_login()
        FakeUpstream.set_poll_success()
        FakeUpstream.set_nav_logged_in(True)
        resp = self.get_status(sid)
        data = self.assert_api_ok(resp)
        self.assert_account_shape(data.get("account"))
        # 除 account 白名单字段外，不允许出现 cookie/sessdata/token 字段
        for forbidden in ("cookie", "sessdata", "SESSDATA", "refresh_token", "token"):
            self.assertNotIn(
                forbidden,
                json.dumps(data, ensure_ascii=False),
                msg=f"登录状态响应不应包含敏感字段 {forbidden!r}",
            )

    def test_unknown_session_cannot_read_account_data(self):
        resp = self.get_status("fedcba9876543210")
        self.assert_api_error(resp, expected_status=404)
        self.assertNotIn("uname", resp.text)

    def test_qrcode_upstream_data_not_exposed(self):
        resp = self.post_qrcode()
        data = self.assert_api_ok(resp)
        dumped = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("qrcode_key", dumped)
        self.assertNotIn(FAKE_QRCODE_KEY, dumped)
        # 允许 qr 图像，但不允许直接暴露 B站登录 URL/refresh token
        self.assertNotIn("refresh_token", dumped)


if __name__ == "__main__":
    unittest.main(verbosity=2)
