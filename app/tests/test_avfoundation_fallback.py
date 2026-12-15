"""macOS AVFoundation 视频抽帧兜底回归。

这些测试全部 mock ``cv2.VideoCapture``，不要求 CI 真有可解码的特殊 MP4，
也不会触碰用户素材。覆盖 FFmpeg 优先、macOS 原生兜底、时间点/缩放/LUT、
跨平台隔离，以及详细错误向缩略图任务传播。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from app.media import frames, thumbnails


@pytest.fixture(autouse=True)
def _clear_video_info_cache():
    frames._video_info_cached.cache_clear()
    yield
    frames._video_info_cached.cache_clear()


def _proc(stderr: str, returncode: int = 1):
    return SimpleNamespace(stderr=stderr, stdout="", returncode=returncode)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_complete_ffmpeg_metadata_does_not_open_avfoundation(tmp_path, monkeypatch):
    """``ffmpeg -i`` 正常探测也会返回 1；元数据完整时不能因此重复走 AVF。"""
    src = tmp_path / "normal.mp4"
    src.write_bytes(b"read-only-video")
    stderr = """
      Duration: 00:03:48.000, start: 0.000000, bitrate: 12000 kb/s
      Stream #0:0: Video: h264, yuv420p, 1920x1080, 25 fps, 25 tbr
    """
    monkeypatch.setattr(frames.subprocess, "run", lambda *a, **k: _proc(stderr, 1))

    def unexpected_native(_path):
        raise AssertionError("FFmpeg 元数据完整时不应打开 AVFoundation")

    monkeypatch.setattr(frames, "_video_info_avfoundation", unexpected_native)
    assert frames.video_info(src) == {
        "duration": 228.0,
        "fps": 25.0,
        "width": 1920,
        "height": 1080,
        "timecode": "",
        "fcpxml_timecode": "",
        "has_audio": False,
        "audio_sources": 0,
    }


def test_missing_ffmpeg_metadata_uses_explicit_avfoundation_backend(tmp_path, monkeypatch):
    src = tmp_path / "chnl-v1.mp4"
    src.write_bytes(b"read-only-video")
    monkeypatch.setattr(
        frames.subprocess,
        "run",
        lambda *a, **k: _proc("Unsupported 'chnl' box with version 1\nerror reading header"),
    )
    monkeypatch.setattr(frames, "_avfoundation_backend", lambda: cv2.CAP_AVFOUNDATION)
    state = {"released": False, "backends": []}

    class FakeCapture:
        def __init__(self, path, backend):
            assert path == str(src)
            state["backends"].append(backend)

        def isOpened(self):
            return True

        def get(self, prop):
            return {
                cv2.CAP_PROP_FPS: 25.0,
                cv2.CAP_PROP_FRAME_COUNT: 5700.0,
                cv2.CAP_PROP_FRAME_WIDTH: 1920.0,
                cv2.CAP_PROP_FRAME_HEIGHT: 1080.0,
            }.get(prop, 0.0)

        def set(self, _prop, _value):
            return True

        def read(self):
            return True, np.zeros((1080, 1920, 3), np.uint8)

        def release(self):
            state["released"] = True

    monkeypatch.setattr(frames.cv2, "VideoCapture", FakeCapture)
    assert frames.video_info(src) == {
        "duration": 228.0,
        "fps": 25.0,
        "width": 1920,
        "height": 1080,
    }
    assert state["backends"] == [cv2.CAP_AVFOUNDATION]
    assert state["released"] is True


def test_fallback_seeks_and_caps_frame_without_touching_source(tmp_path, monkeypatch):
    src = tmp_path / "special.mp4"
    dest = tmp_path / "special-thumb.jpg"
    src.write_bytes(b"original-media-must-never-change")
    before_hash = _sha256(src)
    before_mtime = src.stat().st_mtime_ns
    before_names = {p.name for p in tmp_path.iterdir()}
    state = {"sets": [], "released": False}

    monkeypatch.setattr(
        frames,
        "_grab_ffmpeg_detailed",
        lambda *a, **k: (False, "FFmpeg 不兼容该 MP4 的 chnl v1 音轨元数据"),
    )
    monkeypatch.setattr(frames, "_avfoundation_backend", lambda: cv2.CAP_AVFOUNDATION)

    class FakeCapture:
        def __init__(self, path, backend):
            assert path == str(src) and backend == cv2.CAP_AVFOUNDATION

        def isOpened(self):
            return True

        def set(self, prop, value):
            state["sets"].append((prop, value))
            return True

        def get(self, _prop):
            return 25.0

        def read(self):
            return True, np.full((1080, 1920, 3), (20, 100, 220), np.uint8)

        def release(self):
            state["released"] = True

    monkeypatch.setattr(frames.cv2, "VideoCapture", FakeCapture)
    ok, error = frames._grab_detailed(src, 114.0, dest, 1024, None)

    assert ok is True and error == ""
    assert any(
        prop == cv2.CAP_PROP_POS_MSEC and value == pytest.approx(114_000.0)
        for prop, value in state["sets"]
    ), "AVFoundation 必须跳到指定秒数，不能总取首帧"
    image = frames.imread_u(dest)
    assert image is not None and image.shape[:2] == (576, 1024)
    assert _sha256(src) == before_hash
    assert src.stat().st_mtime_ns == before_mtime
    assert {p.name for p in tmp_path.iterdir()} == before_names | {dest.name}
    assert state["released"] is True


def test_lut_fallback_uses_temporary_png_and_existing_filter_chain(tmp_path, monkeypatch):
    src = tmp_path / "log-video.mp4"
    dest = tmp_path / "log-video-thumb.jpg"
    src.write_bytes(b"log-video-read-only")
    lut_filter = "lut3d=file='/tmp/test.cube'"
    calls = []
    native_paths = []

    def fake_ffmpeg(path, ts, output, max_px, selected_lut):
        calls.append((Path(path), ts, Path(output), max_px, selected_lut))
        if Path(path) == src:
            return False, "FFmpeg 不兼容该 MP4 的 chnl v1 音轨元数据"
        native_paths.append(Path(path))
        assert Path(path).suffix == ".png" and Path(path).exists()
        assert ts is None and max_px == 640 and selected_lut == lut_filter
        assert frames.imwrite_u(output, np.full((180, 320, 3), 90, np.uint8))
        return True, ""

    monkeypatch.setattr(frames, "_grab_ffmpeg_detailed", fake_ffmpeg)
    monkeypatch.setattr(frames, "_avfoundation_backend", lambda: cv2.CAP_AVFOUNDATION)

    class FakeCapture:
        def __init__(self, path, backend):
            assert path == str(src) and backend == cv2.CAP_AVFOUNDATION

        def isOpened(self):
            return True

        def set(self, _prop, _value):
            return True

        def get(self, _prop):
            return 25.0

        def read(self):
            return True, np.full((720, 1280, 3), (10, 40, 180), np.uint8)

        def release(self):
            pass

    monkeypatch.setattr(frames.cv2, "VideoCapture", FakeCapture)
    ok, error = frames._grab_detailed(src, 8.25, dest, 640, lut_filter)

    assert ok is True and error == "" and dest.exists()
    assert len(calls) == 2, "先试原视频 FFmpeg，失败后仅处理一张 AVF 临时帧"
    assert native_paths and all(not path.exists() for path in native_paths)
    assert {p.name for p in tmp_path.iterdir()} == {src.name, dest.name}


def test_non_macos_never_invokes_avfoundation(tmp_path, monkeypatch):
    src = tmp_path / "unsupported.mp4"
    dest = tmp_path / "unsupported.jpg"
    src.write_bytes(b"video")
    monkeypatch.setattr(frames.sys, "platform", "linux")
    monkeypatch.setattr(
        frames.subprocess,
        "run",
        lambda *a, **k: _proc("Unsupported 'chnl' box with version 1"),
    )
    monkeypatch.setattr(
        frames,
        "_grab_ffmpeg_detailed",
        lambda *a, **k: (False, "FFmpeg 不兼容该 MP4 的 chnl v1 音轨元数据"),
    )

    def unexpected_capture(*_args, **_kwargs):
        raise AssertionError("非 macOS 不得初始化 AVFoundation")

    monkeypatch.setattr(frames.cv2, "VideoCapture", unexpected_capture)
    assert frames._avfoundation_backend() is None
    assert frames.video_info(src) == {}
    ok, error = frames._grab_detailed(src, 1.0, dest, 1024, None)
    assert ok is False
    assert "chnl v1" in error
    assert not dest.exists()


def test_both_decoder_errors_reach_thumbnail_result(tmp_path, monkeypatch):
    """真实解码原因必须穿过 video_derivative，不能再被泛化文案覆盖。"""
    src = tmp_path / "both-fail.mp4"
    src.write_bytes(b"read-only-video")
    cfg = SimpleNamespace(
        thumbs_dir=tmp_path / "thumbs",
        thumb_max_px=1024,
        max_px=1024,
        sharp_samples=[0.5],
    )
    asset = {"asset_id": "asset_both_fail", "volume_id": "test", "rel_path": src.name, "kind": "video", "facts": {}}
    ffmpeg_error = "FFmpeg 不兼容该 MP4 的 chnl v1 音轨元数据"

    monkeypatch.setattr(thumbnails, "get_cfg", lambda: cfg)
    monkeypatch.setattr(thumbnails.assets_mod, "get", lambda _aid: asset)
    monkeypatch.setattr(thumbnails.assets_mod, "set_facts", lambda *a, **k: None)
    monkeypatch.setattr(thumbnails.volumes, "abspath", lambda _asset: src)
    monkeypatch.setattr(frames, "video_info", lambda _path: {
        "duration": 228.0, "fps": 25.0, "width": 1920, "height": 1080,
    })
    monkeypatch.setattr(frames, "_grab_ffmpeg_detailed", lambda *a, **k: (False, ffmpeg_error))
    monkeypatch.setattr(frames, "_avfoundation_backend", lambda: cv2.CAP_AVFOUNDATION)

    class ClosedCapture:
        def __init__(self, path, backend):
            assert path == str(src) and backend == cv2.CAP_AVFOUNDATION

        def isOpened(self):
            return False

        def release(self):
            pass

    monkeypatch.setattr(frames.cv2, "VideoCapture", ClosedCapture)
    from app.core import folders
    monkeypatch.setattr(folders, "is_hidden_path", lambda *_: False)
    monkeypatch.setattr(thumbnails.inheritance, "effective", lambda *_: {})
    result = thumbnails.generate(asset["asset_id"])

    assert result["ok"] is False
    assert "chnl v1" in result["error"]
    assert "AVFoundation 无法打开" in result["error"]
    assert result["error"] != "缩略图生成失败"
    assert not (cfg.thumbs_dir / f"{asset['asset_id']}.jpg").exists()
