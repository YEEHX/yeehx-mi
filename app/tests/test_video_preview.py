"""v2.3.0 视频预览回归：卡片扫视雪碧图 / 原片流媒体(Range) / 服务端逐帧 / 大图导帧。
安全：conftest 已把 YEEHX_OUT/DB/DESKTOP 指到临时目录，绝不碰真库真桌面。
跑法：YEEHX_MOCK=1 python3 -m pytest app/tests/test_video_preview.py -q
"""
from __future__ import annotations

import os
import hashlib
import subprocess
from pathlib import Path

import cv2
from app.media.frames import imwrite_u
import numpy as np
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.filterwarnings("ignore")

FAKE_DESK = Path(os.environ["YEEHX_DESKTOP"])


@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def media_dir(tmp_path_factory) -> Path:
    from app.media import frames
    d = tmp_path_factory.mktemp("预览盘") / "片段"
    d.mkdir(parents=True)
    cmd = [frames.ffmpeg_exe(), "-y", "-v", "error",
           "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
           "-pix_fmt", "yuv420p", str(d / "clip.mp4")]
    subprocess.run(cmd, capture_output=True, timeout=120)
    assert (d / "clip.mp4").exists() and (d / "clip.mp4").stat().st_size > 0
    assert imwrite_u(str(d / "photo.jpg"), np.full((240, 320, 3), 120, np.uint8))
    return d


def _aid(client, media_dir, name) -> str:
    d = client.get("/api/fs", params={"dir": str(media_dir)}).json()
    return next(x for x in d["assets"] if x["name"] == name)["asset_id"]


# ── 逐帧模式的时长来源：detail 的 facts.duration（缩略图阶段记录）──────
def test_detail_has_duration_for_scrub(client, media_dir):
    from app.media import thumbnails
    aid = _aid(client, media_dir, "clip.mp4")
    assert thumbnails.generate(aid)["ok"], "生成缩略图（顺带记录时长）"
    d = client.get(f"/api/asset/{aid}").json()
    assert 2.5 < (d.get("facts") or {}).get("duration", 0) < 3.5, \
        "detail 必须带时长——大图逐帧模式（ProRes/R3D）靠它画进度条"


def test_skim_endpoint_removed(client, media_dir):
    """卡片扫视已撤（v2.4.0）：端点应不存在，确认没有残留。"""
    aid = _aid(client, media_dir, "clip.mp4")
    assert client.get(f"/api/asset/{aid}/skim").status_code == 404


def test_folder_media_filter_has_stable_counts_and_filtered_pagination(client, media_dir):
    all_items = client.get("/api/fs", params={"dir": str(media_dir), "media": "all"}).json()
    assert all_items["kind_counts"] == {"all": 2, "image": 1, "video": 1}
    assert all_items["asset_total"] == 2

    images = client.get("/api/fs", params={
        "dir": str(media_dir), "media": "image", "limit": 1,
    }).json()
    assert images["asset_total"] == 1
    assert images["kind_counts"] == all_items["kind_counts"]
    assert [item["name"] for item in images["assets"]] == ["photo.jpg"]

    videos = client.get("/api/fs", params={
        "dir": str(media_dir), "media": "video", "limit": 1,
    }).json()
    assert videos["asset_total"] == 1
    assert videos["kind_counts"] == all_items["kind_counts"]
    assert [item["name"] for item in videos["assets"]] == ["clip.mp4"]
    assert client.get("/api/fs", params={
        "dir": str(media_dir), "media": "video", "limit": 1, "offset": 1,
    }).json()["assets"] == []
    assert client.get("/api/fs", params={
        "dir": str(media_dir), "media": "audio",
    }).status_code == 400


# ── 原片流媒体（Range 是拖进度条的前提）──────────────────────────────
def test_media_range(client, media_dir):
    aid = _aid(client, media_dir, "clip.mp4")
    full = client.get(f"/api/asset/{aid}/media")
    assert full.status_code == 200 and full.headers["content-type"] == "video/mp4"
    part = client.get(f"/api/asset/{aid}/media", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206, "必须支持 Range/206，否则 <video> 没法拖进度"
    assert len(part.content) == 100
    assert part.headers.get("content-range", "").startswith("bytes 0-99/")


def test_light_video_uses_original_playback(client, media_dir):
    aid = _aid(client, media_dir, "clip.mp4")
    plan = client.get(f"/api/asset/{aid}/playback").json()
    assert plan == {
        "mode": "original", "status": "ready", "reason": "direct",
        "url": f"/api/asset/{aid}/media",
    }


def test_force_query_cannot_generate_preview_or_change_source(client, media_dir):
    """旧页面即使还带 force/retry，也只能得到只读原片地址。"""
    aid = _aid(client, media_dir, "clip.mp4")
    src = media_dir / "clip.mp4"
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    expected = {
        "mode": "original", "status": "ready", "reason": "direct",
        "url": f"/api/asset/{aid}/media",
    }
    for _ in range(3):
        plan = client.get(
            f"/api/asset/{aid}/playback", params={"force": 1, "retry": 1},
        ).json()
        assert plan == expected
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before
    assert not (Path(os.environ["YEEHX_OUT"]) / "playback_proxy").exists()
    assert client.get(f"/api/asset/{aid}/playback_media").status_code == 404


# ── 服务端逐帧（ProRes/R3D 兜底 + LRU）───────────────────────────────
def test_frame_at(client, media_dir):
    aid = _aid(client, media_dir, "clip.mp4")
    r1 = client.get(f"/api/asset/{aid}/frame_at", params={"ts": 0.2, "px": 640})
    r2 = client.get(f"/api/asset/{aid}/frame_at", params={"ts": 2.5, "px": 640})
    assert r1.status_code == r2.status_code == 200
    assert r1.headers["content-type"] == "image/jpeg"
    assert r1.content != r2.content, "不同时间点应是不同画面（testsrc 带走秒表）"
    img = cv2.imdecode(np.frombuffer(r1.content, np.uint8), cv2.IMREAD_COLOR)
    assert img is not None and max(img.shape[:2]) <= 640
    r3 = client.get(f"/api/asset/{aid}/frame_at", params={"ts": 0.2, "px": 640})
    assert r3.content == r1.content, "同参数应命中 LRU（字节一致）"
    pid = _aid(client, media_dir, "photo.jpg")
    assert client.get(f"/api/asset/{pid}/frame_at", params={"ts": 0}).status_code == 400


# ── 大图暂停帧导出：指定 ts + 4K JPG + 落桌面 ────────────────────────
def test_download_frame_at_ts_to_desktop(client, media_dir):
    aid = _aid(client, media_dir, "clip.mp4")
    r = client.get(f"/api/asset/{aid}/download",
                   params={"to": "desktop", "ts": 1.5, "preset": "jpg4k"}).json()
    assert r["ok"] and r["filename"] == "clip_1.50s.jpg"
    p = Path(r["path"])
    assert p.parent == FAKE_DESK and p.exists()
    img = cv2.imdecode(np.frombuffer(p.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    assert img is not None and max(img.shape[:2]) <= 3840
    # 手机/浏览器：同一口子流式下载
    dl = client.get(f"/api/asset/{aid}/download", params={"ts": 1.5, "preset": "jpg4k"})
    assert dl.status_code == 200 and dl.headers["content-type"].startswith("image/")
