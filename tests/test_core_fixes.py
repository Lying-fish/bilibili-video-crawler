#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 回归测试：格式选择、真实落盘路径、下载错误透传。

这些用例使用 yt-dlp 自己的 build_format_selector 验证格式串的真实语义，
而不是只做字符串包含断言。所有网络/下载均被 mock。
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import yt_dlp  # noqa: E402

import bilibili_crawler  # noqa: E402

REAL_CRAWLER_CLS = bilibili_crawler.BilibiliCrawler


def _video(fid, height, *, fps=30, vcodec="avc1.640028", tbr=None, extra=None):
    data = {
        "format_id": fid,
        "url": f"https://example.invalid/{fid}.mp4",
        "ext": "mp4",
        "vcodec": vcodec,
        "acodec": "none",
        "height": height,
        "width": round(height * 16 / 9 / 2) * 2,
        "fps": fps,
        "tbr": tbr or height * 2.0,
    }
    if extra:
        data.update(extra)
    return data


def _audio(fid, *, acodec="mp4a.40.2", abr=128, ext="m4a", extra=None):
    data = {
        "format_id": fid,
        "url": f"https://example.invalid/{fid}.{ext}",
        "ext": ext,
        "vcodec": "none",
        "acodec": acodec,
        "abr": abr,
        "tbr": abr,
    }
    if extra:
        data.update(extra)
    return data


# 贴近真实 B 站返回：format_id 是 300xx/301xx/302xx，而不是 qn 编号 120/116/80。
BILIBILI_FORMATS = [
    _audio("30216", abr=64),
    _audio("30232", abr=132),
    _audio("30250", acodec="ec-3", abr=1025, ext="m4a"),
    _audio("30280", abr=192),
    _video("30016", 360),
    _video("30032", 480),
    _video("30064", 720),
    _video("30080", 1080),
    _video("30112", 1080, tbr=4000),
    _video("30116", 1080, fps=60, tbr=5000),
    _video("30120", 2160, fps=60, tbr=9000),
    _video("30125", 2160, fps=60, vcodec="hev1.2.4.L153", tbr=8000,
           extra={"dynamic_range": "HDR10"}),
    _video("30127", 4320, fps=60, vcodec="av01.0.08M.08", tbr=12000),
]


def _select(crawler, selector, formats=None):
    ydl = yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True})
    process = ydl.build_format_selector(selector)
    outputs = list(process({"formats": formats or BILIBILI_FORMATS,
                            "incomplete_formats": False}))
    if not outputs:
        return []
    chosen = outputs[-1]
    return chosen.get("requested_formats") or [chosen]


class FormatSelectorResolutionTests(unittest.TestCase):
    """防回归：4K / 最高可用 不能因为 '/' 优先级而退化成纯音频。"""

    def setUp(self):
        self.crawler = REAL_CRAWLER_CLS()
        patcher = mock.patch.object(
            REAL_CRAWLER_CLS, "_has_ffmpeg", staticmethod(lambda: True)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_av_pair(self, requested, *, max_height=None):
        video = [f for f in requested if f.get("vcodec") not in (None, "none")]
        audio = [f for f in requested if f.get("acodec") not in (None, "none")]
        self.assertTrue(video, msg=f"未选中视频流: {[f.get('format_id') for f in requested]}")
        self.assertTrue(audio, msg=f"未选中音频流: {[f.get('format_id') for f in requested]}")
        if max_height is not None:
            self.assertLessEqual(video[0]["height"], max_height)

    def test_capped_resolutions_select_video_and_audio(self):
        for resolution in (480, 720, 1080, 2160, 4320):
            with self.subTest(resolution=resolution):
                selector = self.crawler._build_format("best", resolution, False, None)
                requested = _select(self.crawler, selector)
                self._assert_av_pair(requested, max_height=resolution)

    def test_4k_and_best_available_do_not_fall_back_to_audio_only(self):
        for resolution, expected_max in ((2160, 2160), (9999, 4320)):
            with self.subTest(resolution=resolution):
                selector = self.crawler._build_format("best", resolution, False, None)
                requested = _select(self.crawler, selector)
                self._assert_av_pair(requested)
                self.assertEqual(len(requested), 2)
                video = [f for f in requested if f.get("vcodec") != "none"][0]
                self.assertEqual(video["height"], expected_max)

    def test_1080_cap_never_returns_higher_video(self):
        selector = self.crawler._build_format("best", 1080, False, None)
        requested = _select(self.crawler, selector)
        video = [f for f in requested if f.get("vcodec") != "none"][0]
        self.assertLessEqual(video["height"], 1080)

    def test_dolby_format_selects_dolby_audio_with_video(self):
        selector = self.crawler._build_format("best", 1080, True, "30250")
        requested = _select(self.crawler, selector)
        self._assert_av_pair(requested, max_height=1080)
        self.assertIn("30250", [f["format_id"] for f in requested])

    def test_audio_only_selectors_unchanged(self):
        self.assertEqual(
            self.crawler._build_format("bestaudio", 0, True, "30250"),
            "30250/bestaudio",
        )
        self.assertEqual(
            self.crawler._build_format("bestaudio", 0, False, None), "bestaudio"
        )
        self.assertEqual(self.crawler._build_format("best", 0, False, None), "bestaudio")

    def test_missing_30280_uses_best_audio_but_keeps_video(self):
        formats = [f for f in BILIBILI_FORMATS if f["format_id"] != "30280"]
        selector = self.crawler._build_format("best", 1080, False, None)
        requested = _select(self.crawler, selector, formats)
        self._assert_av_pair(requested, max_height=1080)


class _FakeYoutubeDL:
    """模拟 extract_info(download=False) + download() + post_hooks 的真实流程。"""

    instances = []
    title = "测试/标题:带?符号 | 杜比"
    video_id = "BV1xx411c7mD"
    actual_name = "测试⧸标题：带？符号 ｜ 杜比 [BV1xx411c7mD].mp4"
    raise_on_download = None
    write_file = True
    prepared_name = None

    def __init__(self, opts):
        self.opts = opts
        self.instance_no = len(type(self).instances)
        type(self).instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def extract_info(self, url, download=False):
        return {"title": type(self).title, "id": type(self).video_id, "ext": "mp4"}

    def prepare_filename(self, info):
        if type(self).prepared_name is not None:
            return type(self).prepared_name
        raise AttributeError("prepare_filename unavailable in this fake")

    def download(self, urls):
        cls = type(self)
        if cls.raise_on_download is not None:
            raise cls.raise_on_download
        outdir = Path(self.opts["outtmpl"]).parent
        path = outdir / cls.actual_name
        if cls.write_file:
            path.write_bytes(b"fake video data")
        for hook in self.opts.get("post_hooks", []):
            hook(str(path))


class DownloadPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bili_path_test_")
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out"
        self.out.mkdir()
        _FakeYoutubeDL.instances = []

    def _patch(self):
        return mock.patch.object(bilibili_crawler.yt_dlp, "YoutubeDL", _FakeYoutubeDL)

    def test_post_hook_path_wins_over_mismatched_glob(self):
        """标题含 '/' ':' '?' 时，旧 glob 会拼出不存在的路径；现在返回 yt-dlp 的真实路径。"""
        crawler = REAL_CRAWLER_CLS()
        with self._patch(), mock.patch.object(
            REAL_CRAWLER_CLS, "_has_ffmpeg", staticmethod(lambda: True)
        ):
            result = crawler.download_video(
                "BV1xx411c7mD", str(self.out), "best", 1080
            )
        self.assertEqual(
            result, str(self.out / _FakeYoutubeDL.actual_name)
        )
        self.assertTrue(os.path.isfile(result))
        fake = _FakeYoutubeDL.instances[0]
        self.assertTrue(fake.opts.get("post_hooks"), "必须注册 post_hooks 捕获真实路径")
        # 旧实现用 _sanitize_filename 拼出来的名字确实和真实文件不同（回归前提）
        old_guess = os.path.join(
            str(self.out),
            f"{REAL_CRAWLER_CLS._sanitize_filename(_FakeYoutubeDL.title)} "
            f"[{_FakeYoutubeDL.video_id}].mp4",
        )
        self.assertFalse(os.path.exists(old_guess))

    def test_unresolvable_path_raises_instead_of_marking_done(self):
        _FakeYoutubeDL.write_file = False
        self.addCleanup(setattr, _FakeYoutubeDL, "write_file", True)
        crawler = REAL_CRAWLER_CLS()
        with self._patch(), mock.patch.object(
            REAL_CRAWLER_CLS, "_has_ffmpeg", staticmethod(lambda: True)
        ):
            with self.assertRaises(bilibili_crawler.DownloadError):
                crawler.download_video("BV1xx411c7mD", str(self.out), "best", 1080)

    def test_download_exception_is_wrapped_with_real_message(self):
        _FakeYoutubeDL.raise_on_download = RuntimeError("HTTP Error 403: Forbidden")
        self.addCleanup(setattr, _FakeYoutubeDL, "raise_on_download", None)
        crawler = REAL_CRAWLER_CLS()
        with self._patch(), mock.patch.object(
            REAL_CRAWLER_CLS, "_has_ffmpeg", staticmethod(lambda: True)
        ):
            with self.assertRaises(bilibili_crawler.DownloadError) as ctx:
                crawler.download_video("BV1xx411c7mD", str(self.out), "best", 1080)
        self.assertIn("403", str(ctx.exception))

    def test_missing_captured_candidate_falls_through_to_existing_guess(self):
        """captured 路径不存在时不能直接返回；带 [BV...] 的旧式兜底必须正确转义。"""
        crawler = REAL_CRAWLER_CLS()
        info = {"id": "BV1xx411c7mD", "ext": "mp4"}
        real = self.out / "whatever [BV1xx411c7mD].mp4"
        real.write_bytes(b"x")
        result = crawler._resolve_downloaded_path(
            None, info, str(self.out), "whatever", [str(self.out / "missing.mp4")]
        )
        self.assertEqual(result, str(real))


class CrawlerHttpLockTests(unittest.TestCase):
    """共享 requests.Session 的并发访问必须被 _http_lock 串行化。"""

    def test_http_get_serializes_concurrent_requests(self):
        crawler = REAL_CRAWLER_CLS()
        state = {"active": 0, "peak": 0}

        class FakeSession:
            headers = {}

            def get(self, url, **kwargs):
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                time.sleep(0.05)
                state["active"] -= 1
                return "ok"

        crawler.session = FakeSession()
        barrier = threading.Barrier(4)
        errors = []

        def worker():
            barrier.wait()
            try:
                self.assertEqual(crawler._http_get("https://example.invalid"), "ok")
            except Exception as exc:  # pragma: no cover - 失败时由断言呈现
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(state["peak"], 1, msg="同一 Session 的并发请求必须串行")


if __name__ == "__main__":
    unittest.main(verbosity=2)
