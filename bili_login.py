#!/usr/bin/env python3
"""B站扫码登录 —— 扫码后自动获取并保存 Cookie。

流程：
1. 调 B 站 passport 接口生成登录二维码（qrcode_key）
2. 前端展示二维码，用户用 B 站手机 App 扫码并确认
3. 后端轮询登录状态，成功后从登录会话的 Cookie 中提取 SESSDATA 等
   写入配置（config.json），并重建爬虫实例使其立即生效

说明：
- 登录会话只保存在内存，5 分钟后清理；二维码由 qrcode 库本地渲染，不依赖外网图片服务
- 不接收账号密码，只走官方扫码登录，安全性由 B 站保障
"""

from __future__ import annotations

import base64
import io
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import qrcode
import requests
from qrcode.constants import ERROR_CORRECT_M

log = logging.getLogger("biliweb.login")

GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

LOGIN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept": "application/json, text/plain, */*",
}

SESSION_TTL = 300  # 登录会话保留 5 分钟
POLL_MIN_INTERVAL = 1.0  # 同一会话的上游轮询节流（秒）
MAX_SESSIONS = 20
QR_BOX_SIZE = 8
QR_EXPIRES_IN = 180

STATUS_WAITING = "waiting"
STATUS_SCANNED = "scanned"
STATUS_SUCCESS = "success"
STATUS_EXPIRED = "expired"
STATUS_ERROR = "error"

# 登录 Cookie 中需要保留的字段（其余 bilibili 域 Cookie 也会一并保留）
IMPORTANT_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")


class LoginError(Exception):
    """登录流程中的可展示错误。"""


class SessionNotFound(LoginError):
    """登录会话不存在或已清理。"""


@dataclass
class LoginSession:
    session_id: str
    qrcode_key: str
    http: requests.Session
    created_at: float = field(default_factory=time.time)
    status: str = STATUS_WAITING
    message: str = "等待扫码"
    account: Optional[dict] = None
    cookie: str = ""
    last_poll: float = 0.0


def build_qr_data_uri(content: str) -> str:
    """把二维码内容渲染成 PNG data URI（本地生成，不依赖外网图片服务）。"""
    qr = qrcode.QRCode(
        error_correction=ERROR_CORRECT_M, box_size=QR_BOX_SIZE, border=2
    )
    qr.add_data(content)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _extract_cookie(session: requests.Session, login_data: dict) -> str:
    """从登录会话 Cookie / 登录成功跳转 URL 中提取完整 Cookie 字符串。"""
    pairs: dict[str, str] = {}

    # 登录成功响应里的 data.url 带 DedeUserID / SESSDATA 等参数（保持原始编码）
    login_url = login_data.get("url") or ""
    if login_url and "?" in login_url:
        query = login_url.split("?", 1)[1]
        for item in query.split("&"):
            if "=" not in item:
                continue
            name, value = item.split("=", 1)
            if name in IMPORTANT_COOKIES and value:
                pairs[name] = value

    # Set-Cookie（requests 已写入 session.cookies）优先
    for cookie in session.cookies:
        domain = (cookie.domain or "").lower()
        if domain and "bilibili.com" not in domain:
            continue
        if cookie.name and cookie.value:
            pairs[cookie.name] = cookie.value

    safe_pairs = []
    for name, value in pairs.items():
        if not name or any(ch in name for ch in ";= \t\r\n"):
            continue
        if any(ch in value for ch in ";\r\n"):
            continue
        safe_pairs.append(f"{name}={value}")
    return "; ".join(safe_pairs)


def extract_sessdata(cookie: str) -> str:
    for pair in cookie.split(";"):
        pair = pair.strip()
        if pair.startswith("SESSDATA="):
            return pair[len("SESSDATA="):]
    return ""


class LoginManager:
    """管理扫码登录会话，成功后自动写入配置。"""

    def __init__(self, config, crawlers):
        self._config = config
        self._crawlers = crawlers
        self._lock = threading.RLock()
        self._sessions: dict[str, LoginSession] = {}

    # ---- 对外接口 -----------------------------------------------------
    def start(self) -> dict:
        """生成新的登录二维码。"""
        http = requests.Session()
        http.headers.update(LOGIN_HEADERS)
        try:
            resp = http.get(GENERATE_URL, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            log.warning("生成登录二维码失败: %s", exc)
            raise LoginError(f"生成二维码失败：{exc}")

        if payload.get("code") != 0:
            raise LoginError(
                f"生成二维码失败：{payload.get('message') or 'B站接口返回异常'}"
            )
        data = payload.get("data") or {}
        qr_url = data.get("url") or ""
        qrcode_key = data.get("qrcode_key") or ""
        if not qr_url or not qrcode_key:
            raise LoginError("生成二维码失败：B站响应缺少必要字段")

        session_id = uuid.uuid4().hex
        session = LoginSession(
            session_id=session_id, qrcode_key=qrcode_key, http=http
        )
        with self._lock:
            self._prune_locked()
            self._sessions[session_id] = session
        log.info("已创建扫码登录会话 %s", session_id[:8])
        return {
            "session_id": session_id,
            "qr": build_qr_data_uri(qr_url),
            "expires_in": QR_EXPIRES_IN,
            "hint": "请使用 B 站手机 App 扫码登录",
        }

    def status(self, session_id: str) -> dict:
        """轮询登录状态；成功时保存 Cookie。"""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise SessionNotFound("登录会话不存在或已过期")
            if session.status in (STATUS_SUCCESS, STATUS_EXPIRED, STATUS_ERROR):
                return self._public(session)
            now = time.time()
            if now - session.created_at > SESSION_TTL:
                session.status = STATUS_EXPIRED
                session.message = "二维码已过期，请刷新二维码"
                return self._public(session)
            if now - session.last_poll < POLL_MIN_INTERVAL:
                return self._public(session)
            session.last_poll = now

        # 网络请求放在锁外，避免阻塞其它会话
        try:
            resp = session.http.get(
                POLL_URL,
                params={"qrcode_key": session.qrcode_key, "source": "main-fe-header"},
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            log.warning("查询登录状态失败: %s", exc)
            return self._set_status(session, STATUS_ERROR, f"查询登录状态失败：{exc}")

        data = payload.get("data") or {}
        code = data.get("code")
        message = data.get("message") or ""

        if code == 0:
            cookie = _extract_cookie(session.http, data)
            if not cookie:
                return self._set_status(
                    session, STATUS_ERROR, "登录成功但未能获取 Cookie，请刷新重试"
                )
            account = self._fetch_account(cookie)
            try:
                self._save_cookie(cookie)
            except LoginError as exc:
                return self._set_status(session, STATUS_ERROR, str(exc))
            with self._lock:
                session.status = STATUS_SUCCESS
                session.message = "登录成功"
                session.account = account
                session.cookie = cookie
            log.info(
                "扫码登录成功，已保存 Cookie（账号: %s）",
                (account or {}).get("uname") or "未知",
            )
            return self._public(session)

        if code == 86101:
            return self._set_status(session, STATUS_WAITING, "等待扫码")
        if code == 86090:
            return self._set_status(session, STATUS_SCANNED, "已扫码，请在手机端确认")
        if code == 86038:
            return self._set_status(session, STATUS_EXPIRED, "二维码已过期，请刷新二维码")
        return self._set_status(
            session, STATUS_ERROR, message or f"登录失败（code={code}）"
        )

    def account(self) -> dict:
        """校验当前配置的 Cookie 对应账号。"""
        cfg = self._config.get()
        cookie = (cfg.get("cookie") or "").strip()
        if not cookie and cfg.get("sessdata"):
            cookie = f"SESSDATA={cfg['sessdata']}"
        if not cookie:
            return {"logged_in": False, "account": None}
        account = self._fetch_account(cookie)
        if account is None:
            return {"logged_in": False, "account": None}
        return {"logged_in": True, "account": account}

    def logout(self) -> dict:
        try:
            self._config.update({"cookie": "", "sessdata": ""})
        except Exception as exc:  # ConfigStore 的校验异常统一转成 LoginError
            raise LoginError(f"退出登录失败：{exc}")
        self._crawlers.invalidate()
        log.info("已退出登录并清空 Cookie")
        return {"logged_in": False}

    # ---- 内部实现 -----------------------------------------------------
    @staticmethod
    def _public(session: LoginSession) -> dict:
        return {
            "status": session.status,
            "message": session.message,
            "logged_in": session.status == STATUS_SUCCESS,
            "account": session.account,
        }

    def _set_status(self, session: LoginSession, status: str, message: str) -> dict:
        with self._lock:
            session.status = status
            session.message = message
            return self._public(session)

    def _prune_locked(self):
        now = time.time()
        stale = [
            sid
            for sid, session in self._sessions.items()
            if now - session.created_at > SESSION_TTL
        ]
        for sid in stale:
            self._sessions.pop(sid, None)
        if len(self._sessions) > MAX_SESSIONS:
            ordered = sorted(
                self._sessions.values(), key=lambda item: item.created_at
            )
            for session in ordered[: len(self._sessions) - MAX_SESSIONS]:
                self._sessions.pop(session.session_id, None)

    def _save_cookie(self, cookie: str):
        sessdata = extract_sessdata(cookie)
        try:
            self._config.update({"cookie": cookie, "sessdata": sessdata})
        except Exception as exc:
            raise LoginError(f"保存 Cookie 失败：{exc}")
        self._crawlers.invalidate()

    @staticmethod
    def _fetch_account(cookie: str) -> Optional[dict]:
        try:
            headers = dict(LOGIN_HEADERS)
            headers["Cookie"] = cookie
            resp = requests.get(NAV_URL, headers=headers, timeout=10)
            payload = resp.json() if resp.status_code == 200 else {}
        except (requests.RequestException, ValueError) as exc:
            log.debug("获取账号信息失败: %s", exc)
            return None
        data = payload.get("data") or {}
        if not data.get("isLogin"):
            return None
        return {
            "mid": data.get("mid", 0),
            "uname": data.get("uname", ""),
            "face": data.get("face", ""),
            "is_login": True,
        }
