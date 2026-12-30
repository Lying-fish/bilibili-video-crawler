"""视频爬虫网页版的核心状态层：配置存储 + 下载任务队列。

从 web_app.py 拆出，便于单独阅读与测试；HTTP 路由、爬虫实例管理仍在 web_app.py。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from bilibili_crawler import DEFAULT_DOWNLOAD_DIR, extract_bvid, find_ffmpeg

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
log = logging.getLogger("biliweb")

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "download_dir": DEFAULT_DOWNLOAD_DIR,
    "cookie": "",
    "sessdata": "",
    "quality": "best",
    "resolution": 1080,
    "dolby": False,
    "concurrency": 3,
}
ALLOWED_QUALITIES = ("best", "worst", "bestvideo", "bestaudio")
ALLOWED_RESOLUTIONS = (0, 480, 720, 1080, 2160, 4320, 9999)
ALLOWED_SEARCH_ORDERS = ("totalrank", "click", "pubdate", "stow", "dm")
TERMINAL_STATUSES = ("done", "error", "cancelled")
MAX_TASKS = 200
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_ITEMS_PER_BATCH = 50
COVER_ALLOWED_SUFFIXES = (".hdslb.com", ".bilibili.com", ".bilivideo.com")
COVER_CACHE_LIMIT = 120
COVER_CACHE_TTL = 3600
AUDIO_CACHE_TTL = 600
COVER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)
BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
LOOPBACK_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}


class ApiError(Exception):
    """带 HTTP 状态码的业务异常。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# 配置持久化
# ---------------------------------------------------------------------------
class ConfigStore:
    """读写 config.json，负责字段校验与原子落盘。"""

    READ_ONLY_KEYS = (
        "default_download_dir",
        "ffmpeg",
        "download_dir_exists",
        "download_dir_writable",
    )

    def __init__(self, path: Optional[str] = None):
        env_path = os.environ.get("BILI_WEB_CONFIG")
        self.path = Path(path or env_path or DEFAULT_CONFIG_PATH).expanduser().resolve()
        self._lock = threading.RLock()
        self._data = self._load()

    # ---- 读取 ----
    def _load(self) -> dict:
        data = dict(DEFAULT_CONFIG)
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if key not in DEFAULT_CONFIG:
                        continue
                    try:
                        data[key] = self._validate(key, value)
                    except ApiError as exc:
                        log.warning("忽略无效配置 %s: %s", key, exc.message)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("读取配置文件失败（使用默认配置）: %s", exc)
        return data

    def snapshot(self) -> dict:
        with self._lock:
            data = dict(self._data)
        data.update(self._computed())
        return data

    def public_snapshot(self) -> dict:
        """给前端的配置快照：Cookie/SESSDATA 是只写字段，永不回显。"""
        data = self.snapshot()
        data["has_cookie"] = bool(data.get("cookie"))
        data["has_sessdata"] = bool(data.get("sessdata"))
        data["cookie"] = ""
        data["sessdata"] = ""
        return data

    def get(self) -> dict:
        with self._lock:
            return dict(self._data)

    def _computed(self) -> dict:
        download_dir = self._data["download_dir"]
        try:
            exists = os.path.isdir(download_dir)
            writable = os.access(download_dir, os.W_OK) if exists else False
        except OSError:
            exists = writable = False
        return {
            "default_download_dir": DEFAULT_DOWNLOAD_DIR,
            "ffmpeg": find_ffmpeg() is not None,
            "download_dir_exists": exists,
            "download_dir_writable": writable,
        }

    # ---- 写入 ----
    def update(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        # 整个 read-modify-write 都持有同一把锁：否则两个并发保存会各自
        # 基于旧快照写盘，后写的那个会把先写的修改丢掉。
        with self._lock:
            new_data = dict(self._data)
            for key, value in patch.items():
                if key in self.READ_ONLY_KEYS:
                    continue
                if key not in DEFAULT_CONFIG:
                    raise ApiError(400, f"未知配置项: {key}")
                new_data[key] = self._validate(key, value)
            self._save(new_data)
            self._data = new_data
        return self.snapshot()

    def _save(self, data: dict):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 用同目录的临时文件 + O_CREAT 0600 创建：不能先用默认 umask 写
            # 一个可能全局可读的 cookie 文件，等 replace 之后再 chmod。
            fd, tmp_name = tempfile.mkstemp(
                prefix=".config-", suffix=".tmp", dir=str(self.path.parent)
            )
            tmp_path = Path(tmp_name)
            try:
                try:
                    os.fchmod(fd, 0o600)
                except (AttributeError, OSError):
                    pass
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fd = -1
                    json.dump(data, fh, ensure_ascii=False, indent=2)
                os.replace(tmp_path, self.path)
            finally:
                if fd != -1:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            try:
                os.chmod(self.path, 0o600)  # 配置里可能有 Cookie，仅本人可读
            except OSError:
                pass
        except OSError as exc:
            raise ApiError(500, f"保存配置失败: {exc}")

    @staticmethod
    def _validate(key: str, value):
        if key == "download_dir":
            if not isinstance(value, str) or not value.strip():
                raise ApiError(400, "下载目录不能为空")
            text = value.strip()
            if "\x00" in text:
                raise ApiError(400, "下载目录包含非法字符")
            return os.path.expanduser(text)
        if key in ("cookie", "sessdata"):
            if not isinstance(value, str):
                raise ApiError(400, f"{key} 必须是字符串")
            if len(value) > 8192:
                raise ApiError(400, f"{key} 过长")
            return value.strip()
        if key == "quality":
            if value not in ALLOWED_QUALITIES:
                raise ApiError(400, f"画质参数无效，可选: {', '.join(ALLOWED_QUALITIES)}")
            return value
        if key == "resolution":
            try:
                resolution = int(value)
            except (TypeError, ValueError):
                raise ApiError(400, "分辨率必须是整数")
            if resolution not in ALLOWED_RESOLUTIONS:
                raise ApiError(400, "分辨率参数无效")
            return resolution
        if key == "dolby":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            if isinstance(value, int):
                return bool(value)
            raise ApiError(400, "杜比开关必须是布尔值")
        if key == "concurrency":
            try:
                workers = int(value)
            except (TypeError, ValueError):
                raise ApiError(400, "并发数必须是整数")
            if not 1 <= workers <= 8:
                raise ApiError(400, "并发数范围 1-8")
            return workers
        raise ApiError(400, f"未知配置项: {key}")


# ---------------------------------------------------------------------------
# 下载任务
# ---------------------------------------------------------------------------
@dataclass
class DownloadTask:
    id: str
    bvid: str = ""
    url: str = ""
    title: str = ""
    cover: str = ""
    status: str = "queued"
    percent: float = 0.0
    speed: str = ""
    eta: str = ""
    downloaded: int = 0
    total_bytes: int = 0
    path: Optional[str] = None
    error: Optional[str] = None
    warning: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    options: dict = field(default_factory=dict)
    cancel_flag: threading.Event = field(
        default_factory=threading.Event, repr=False, compare=False
    )
    future: Any = field(default=None, repr=False, compare=False)
    # 下载过程中产生的未完成分片文件（取消时清理）
    partial_paths: set = field(default_factory=set, repr=False, compare=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "bvid": self.bvid,
            "url": self.url,
            "title": self.title,
            "cover": self.cover,
            "status": self.status,
            "percent": round(float(self.percent), 2),
            "speed": self.speed,
            "eta": self.eta,
            "downloaded": int(self.downloaded),
            "total_bytes": int(self.total_bytes),
            "path": self.path,
            "error": self.error,
            "warning": self.warning,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "options": dict(self.options),
        }


class TaskManager:
    """线程池下载队列，线程安全。"""

    def __init__(self, config: ConfigStore, crawlers: Any):
        self._config = config
        self._crawlers = crawlers
        self._lock = threading.RLock()
        self._tasks: dict[str, DownloadTask] = {}
        self._executor: Optional[ThreadPoolExecutor] = None
        self._executor_workers = 0
        self._active = 0
        # 已提交到 executor、尚未结束的任务数（排队 + 运行中）。
        # 用它判断线程池能否安全重建（_active 只统计已真正开始运行的）。
        self._unfinished = 0
        self._closed = False

    # ---- 对外接口 -----------------------------------------------------
    def add(self, items, options) -> list[str]:
        cfg = self._config.snapshot()
        normalized_items = self._normalize_items(items)
        resolved_options = self._normalize_options(options, cfg)

        tasks: list[DownloadTask] = []
        for item in normalized_items:
            task = DownloadTask(
                id=uuid.uuid4().hex[:8],
                bvid=item["bvid"],
                url=item["url"],
                title=item["title"],
                cover=item["cover"],
                created_at=time.time(),
                options=dict(resolved_options),
            )
            tasks.append(task)

        with self._lock:
            if self._closed:
                raise ApiError(503, "服务正在关闭，无法添加新任务")

            # 同一视频 + 同一目录的未结束任务直接复用现有 task_id：
            # 两个任务并发写同一个输出文件会相互覆盖/损坏。
            existing_by_key = {
                self._task_key(task): task.id
                for task in self._tasks.values()
                if task.status not in TERMINAL_STATUSES
            }
            accepted: list[DownloadTask] = []
            result_ids: list[str] = []
            for task in tasks:
                key = self._task_key(task)
                duplicate_id = existing_by_key.get(key)
                if duplicate_id:
                    result_ids.append(duplicate_id)
                    continue
                existing_by_key[key] = task.id
                self._tasks[task.id] = task
                accepted.append(task)
                result_ids.append(task.id)

            self._prune_locked()
            if accepted:
                executor = self._ensure_executor_locked(cfg["concurrency"])
                # submit 也必须在锁内完成：否则配置保存可能在“拿到 executor”与
                # “submit”之间把它 shutdown，任务会永远停在 queued。
                for task in accepted:
                    task.future = executor.submit(self._run, task)
                    self._unfinished += 1
            return result_ids

    @staticmethod
    def _task_key(task: DownloadTask) -> tuple[str, str]:
        """任务去重键：优先用 BV 号，其次 URL；不同输出目录允许并存。"""
        identity = task.bvid
        if not identity and task.url:
            identity = extract_bvid(task.url) or task.url
        return (identity or task.url, str(task.options.get("dir") or ""))

    def snapshot(self) -> dict:
        with self._lock:
            tasks = sorted(
                self._tasks.values(), key=lambda item: item.created_at, reverse=True
            )
            summary = {
                status: 0
                for status in (
                    "queued",
                    "downloading",
                    "postprocessing",
                    "done",
                    "error",
                    "cancelled",
                )
            }
            for task in tasks:
                summary[task.status] = summary.get(task.status, 0) + 1
            summary["total"] = len(tasks)
            return {"tasks": [task.to_dict() for task in tasks], "summary": summary}

    def cancel(self, task_id: str) -> dict:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise ApiError(404, "任务不存在")
            if task.status in TERMINAL_STATUSES:
                raise ApiError(400, "任务已结束，无法取消")
            task.cancel_flag.set()
            if task.status == "queued" and task.future is not None:
                if task.future.cancel():
                    task.status = "cancelled"
                    task.finished_at = time.time()
                    self._unfinished = max(0, self._unfinished - 1)
            return {"cancelled": True}

    def retry(self, task_id: str) -> dict:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise ApiError(404, "任务不存在")
            if task.status not in ("error", "cancelled"):
                raise ApiError(400, "只有失败或已取消的任务可以重试")
            if self._closed:
                raise ApiError(503, "服务正在关闭，无法重试任务")
            key = self._task_key(task)
            for other in self._tasks.values():
                if (
                    other.id != task.id
                    and other.status not in TERMINAL_STATUSES
                    and self._task_key(other) == key
                ):
                    raise ApiError(400, "已有相同视频的下载任务正在进行，请先取消它")
            task.status = "queued"
            task.percent = 0.0
            task.speed = ""
            task.eta = ""
            task.downloaded = 0
            task.total_bytes = 0
            task.path = None
            task.error = None
            task.started_at = None
            task.finished_at = None
            task.cancel_flag = threading.Event()
            task.partial_paths.clear()
            task.warning = None
            executor = self._ensure_executor_locked(
                self._config.snapshot()["concurrency"]
            )
            task.future = executor.submit(self._run, task)
            self._unfinished += 1
            log.info("任务重试: %s (%s)", task.title, task.id)
            return {"task": task.to_dict()}

    def remove(self, task_id: str) -> dict:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise ApiError(404, "任务不存在")
            if task.status not in TERMINAL_STATUSES:
                raise ApiError(400, "任务正在进行中，无法移除")
            self._tasks.pop(task_id, None)
            return {"removed": True}

    def clear_finished(self) -> dict:
        with self._lock:
            finished_ids = [
                task.id
                for task in self._tasks.values()
                if task.status in TERMINAL_STATUSES
            ]
            for task_id in finished_ids:
                self._tasks.pop(task_id, None)
            return {"removed": len(finished_ids)}

    def export(self) -> list[dict]:
        with self._lock:
            tasks = sorted(
                self._tasks.values(),
                key=lambda item: item.finished_at or item.created_at,
            )
            return [
                {
                    "title": task.title,
                    "bvid": task.bvid,
                    "url": task.url,
                    "path": task.path,
                    "finished_at": task.finished_at,
                    "options": dict(task.options),
                }
                for task in tasks
                if task.status == "done"
            ]

    def has_path(self, path: str) -> bool:
        target = os.path.abspath(os.path.expanduser(path))
        with self._lock:
            return any(
                task.status == "done"
                and task.path
                and os.path.abspath(task.path) == target
                for task in self._tasks.values()
            )

    def on_config_changed(self):
        """并发数变化后，空闲时重建线程池。"""
        with self._lock:
            if self._unfinished == 0 and self._executor is not None:
                self._executor.shutdown(wait=False)
                self._executor = None
                self._executor_workers = 0

    def shutdown(self):
        """停止接收新任务，取消排队/运行中的任务并关闭线程池。"""
        with self._lock:
            self._closed = True
            executor = self._executor
            self._executor = None
            self._executor_workers = 0
            for task in list(self._tasks.values()):
                if task.status in TERMINAL_STATUSES:
                    continue
                task.cancel_flag.set()
                if (
                    task.status == "queued"
                    and task.future is not None
                    and task.future.cancel()
                ):
                    task.status = "cancelled"
                    task.finished_at = time.time()
                    self._unfinished = max(0, self._unfinished - 1)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    # ---- 内部实现 -----------------------------------------------------
    def _ensure_executor_locked(self, workers: int) -> ThreadPoolExecutor:
        workers = max(1, int(workers))
        if self._executor is None or (
            self._executor_workers != workers and self._unfinished == 0
        ):
            if self._executor is not None:
                self._executor.shutdown(wait=False)
            self._executor = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="bili-dl"
            )
            self._executor_workers = workers
        return self._executor

    def _prune_locked(self):
        if len(self._tasks) <= MAX_TASKS:
            return
        removable = sorted(
            (
                task
                for task in self._tasks.values()
                if task.status in TERMINAL_STATUSES
            ),
            key=lambda item: item.created_at,
        )
        for task in removable[: len(self._tasks) - MAX_TASKS]:
            self._tasks.pop(task.id, None)

    @staticmethod
    def _normalize_items(items) -> list[dict]:
        if not isinstance(items, list) or not items:
            raise ApiError(400, "请至少选择一个视频")
        if len(items) > MAX_ITEMS_PER_BATCH:
            raise ApiError(400, f"单次最多下载 {MAX_ITEMS_PER_BATCH} 个视频")
        normalized = []
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                raise ApiError(400, f"第 {index} 个视频参数无效")
            bvid = str(item.get("bvid") or "").strip()
            url = str(item.get("url") or "").strip()
            if not bvid and not url:
                raise ApiError(400, f"第 {index} 个视频缺少 bvid/url")
            if bvid and not BVID_RE.match(bvid):
                raise ApiError(400, f"第 {index} 个视频 BV 号无效: {bvid}")
            if not bvid and not url.startswith(("http://", "https://")):
                raise ApiError(400, f"第 {index} 个视频 URL 无效")
            title = str(item.get("title") or "")[:200]
            cover = str(item.get("cover") or "")[:2048]
            normalized.append(
                {"bvid": bvid, "url": url, "title": title, "cover": cover}
            )
        return normalized

    @staticmethod
    def _normalize_options(options, cfg: dict) -> dict:
        options = options or {}
        if not isinstance(options, dict):
            raise ApiError(400, "options 必须是 JSON 对象")

        resolution = options.get("resolution", cfg["resolution"])
        try:
            resolution = int(resolution)
        except (TypeError, ValueError):
            raise ApiError(400, "分辨率参数无效")
        if resolution not in ALLOWED_RESOLUTIONS:
            raise ApiError(400, "分辨率参数无效")

        dolby = options.get("dolby", cfg["dolby"])
        if isinstance(dolby, str):
            dolby = dolby.strip().lower() in ("1", "true", "yes", "on")
        dolby = bool(dolby)

        quality = options.get("quality") or cfg["quality"]
        if quality not in ALLOWED_QUALITIES:
            quality = "best"
        if resolution == 0:
            quality = "bestaudio"

        download_dir = options.get("dir") or cfg["download_dir"]
        if not isinstance(download_dir, str) or not download_dir.strip():
            raise ApiError(400, "下载目录不能为空")
        download_dir = os.path.abspath(os.path.expanduser(download_dir.strip()))
        try:
            os.makedirs(download_dir, exist_ok=True)
        except OSError as exc:
            raise ApiError(400, f"无法创建下载目录 {download_dir}: {exc}")
        if not os.access(download_dir, os.W_OK):
            raise ApiError(400, f"下载目录不可写: {download_dir}")

        return {
            "quality": quality,
            "resolution": resolution,
            "dolby": dolby,
            "dir": download_dir,
        }

    def _run(self, task: DownloadTask):
        with self._lock:
            if task.cancel_flag.is_set():
                task.status = "cancelled"
                task.finished_at = time.time()
                self._unfinished = max(0, self._unfinished - 1)
                return
            task.status = "downloading"
            task.started_at = time.time()
            self._active += 1

        path: Optional[str] = None
        error: Optional[str] = None

        def on_progress(progress: dict):
            try:
                self._apply_progress(task, progress)
            except Exception:  # 进度更新异常不能影响下载
                log.exception("更新下载进度失败")

        def is_cancelled() -> bool:
            return task.cancel_flag.is_set()

        try:
            crawler = self._crawlers.get()
            prefer_dolby = bool(task.options.get("dolby"))
            dolby_atmos_id: Optional[str] = None
            warning: Optional[str] = None
            if prefer_dolby:
                # 先查视频是否真的提供杜比音轨，避免静默回退成普通音频
                try:
                    dolby_status = crawler.get_dolby_status(task.bvid or task.url)
                except Exception as exc:
                    log.debug("杜比状态检测异常 [%s]: %s", task.id, exc)
                    dolby_status = {}
                if dolby_status.get("available") and dolby_status.get("format_id"):
                    dolby_atmos_id = str(dolby_status["format_id"])
                else:
                    prefer_dolby = False
                    warning = dolby_status.get("message") or (
                        "未检测到可用的杜比全景声音轨，已回退标准音频"
                    )
                with self._lock:
                    task.warning = warning
            path = crawler.download_video(
                task.bvid or task.url,
                task.options["dir"],
                task.options["quality"],
                task.options["resolution"],
                prefer_dolby,
                progress_callback=on_progress,
                cancel_check=is_cancelled,
                dolby_atmos_id=dolby_atmos_id,
            )
        except Exception as exc:
            error = self._friendly_error(exc)
            log.error("下载任务异常 [%s]: %s", task.id, exc)
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
                self._unfinished = max(0, self._unfinished - 1)
                task.finished_at = time.time()
                task.speed = ""
                task.eta = ""
                if task.cancel_flag.is_set():
                    task.status = "cancelled"
                    task.error = None
                    task.path = None
                    self._cleanup_partials(task)
                elif path:
                    task.status = "done"
                    task.path = os.path.abspath(path)
                    task.percent = 100.0
                else:
                    task.status = "error"
                    task.error = error or "下载失败，请检查网络或视频是否需要登录 Cookie"
                log.info(
                    "任务结束 [%s] %s: %s",
                    task.id,
                    task.status,
                    task.path or task.error or "",
                )
                self._prune_locked()

    def _apply_progress(self, task: DownloadTask, progress: dict):
        if not isinstance(progress, dict):
            return
        with self._lock:
            # 记录 yt-dlp 正在写入的临时分片路径，取消时清理
            filename = progress.get("filename")
            if isinstance(filename, str) and filename.endswith(
                (".part", ".ytdl", ".temp", ".tmp")
            ):
                task.partial_paths.add(filename)
            info = progress.get("info_dict") or {}
            title = info.get("title") if isinstance(info, dict) else None
            if title and (
                task.title in ("", task.bvid, task.url) or task.title.startswith("http")
            ):
                task.title = str(title)[:120]

            if progress.get("status") == "finished":
                task.status = "postprocessing"
                task.percent = 100.0
                total = progress.get("total_bytes")
                if total:
                    task.total_bytes = int(total)
                return

            downloaded = progress.get("downloaded_bytes") or 0
            total = (
                progress.get("total_bytes")
                or progress.get("total_bytes_estimate")
                or 0
            )
            task.downloaded = int(downloaded or 0)
            if total:
                task.total_bytes = int(total)

            percent: Optional[float] = None
            raw_percent = progress.get("_percent_str")
            if raw_percent:
                match = re.search(r"(\d+(?:\.\d+)?)", str(raw_percent))
                if match:
                    percent = float(match.group(1))
            if percent is None and task.total_bytes:
                percent = task.downloaded * 100.0 / task.total_bytes
            if percent is not None:
                task.percent = min(100.0, max(0.0, percent))

            speed = str(progress.get("_speed_str") or "").strip()
            eta = str(progress.get("_eta_str") or "").strip()
            task.speed = "" if speed in ("N/A", "Unknown") else speed
            task.eta = "" if eta in ("N/A", "Unknown") else eta
            if task.status == "queued":
                task.status = "downloading"

    @staticmethod
    def _cleanup_partials(task: DownloadTask):
        """取消任务后删除 yt-dlp 未完成的临时分片，避免下载目录残留 .part 文件。"""
        for raw_path in list(task.partial_paths):
            try:
                if os.path.isfile(raw_path):
                    os.remove(raw_path)
                    log.info("已清理未完成分片: %s", raw_path)
            except OSError as exc:
                log.debug("清理分片失败 %s: %s", raw_path, exc)
        task.partial_paths.clear()

    @staticmethod
    def _friendly_error(exc: Exception) -> str:
        text = str(exc).strip()
        if isinstance(exc, PermissionError) or "Permission denied" in text:
            return f"没有写入权限: {text}"
        if "No space left" in text:
            return "磁盘空间不足"
        if "412" in text or "-799" in text or "风控" in text or "限流" in text:
            return (
                "B站接口触发风控/限流，请稍后重试；"
                f"在设置中填写 Cookie 可降低触发概率（{text}）"
            )
        return f"下载失败: {text}" if text else "下载失败"
