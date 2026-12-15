"""v2.2.0 回归：下载/导出落桌面 + 「4K JPG」导出规格。
- 桌面：health 暴露桌面路径；工具栏单张下载显式 jpg4k 并直接落桌面（重名自动 _1）；
  批量 to=desktop 在桌面建「觅影帧_时间戳」文件夹放散帧。
- 4K JPG：image_preset=jpg4k 全部转 JPG；长边>3840 缩到 3840；小图不放大；
  假 .arw（按内容解码兜底链）也能出 JPG；默认 original 行为不变（RAW 原样复制）。
安全：conftest 已把 YEEHX_OUT/DB/DESKTOP 全部指到临时目录，绝不碰真库真桌面。
跑法：YEEHX_MOCK=1 python3 -m pytest app/tests/test_export_desktop_4k.py -q
"""
from __future__ import annotations

import os
import time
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
    """big_pano.jpg 6000×3000（>4K）/ tiny.png 800×600 / shot.arw（其实是 JPEG 字节）。"""
    d = tmp_path_factory.mktemp("导出盘") / "外景"
    d.mkdir(parents=True)
    big = np.full((3000, 6000, 3), 90, np.uint8)
    cv2.putText(big, "PANO", (200, 1500), cv2.FONT_HERSHEY_SIMPLEX, 20, (255, 255, 255), 30)
    assert imwrite_u(str(d / "big_pano.jpg"), big)
    assert imwrite_u(str(d / "tiny.png"), np.full((600, 800, 3), 150, np.uint8))
    ok, buf = cv2.imencode(".jpg", np.full((500, 1000, 3), 60, np.uint8))
    assert ok
    (d / "shot.arw").write_bytes(buf.tobytes())   # 无内嵌预览、rawpy 也解不了 → 走按内容解码兜底
    return d


def _assets(client, media_dir: Path) -> dict[str, dict]:
    d = client.get("/api/fs", params={"dir": str(media_dir)}).json()
    return {a["name"]: a for a in d["assets"]}


def _wait_tasks(client, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not client.get("/api/tasks").json()["active"]:
            return
        time.sleep(0.3)
    raise AssertionError(f"任务超时未完成: {client.get('/api/tasks').json()}")


def _jpg_size(p: Path) -> tuple[int, int]:
    img = cv2.imdecode(np.frombuffer(p.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    assert img is not None, f"{p.name} 应是可解码图片"
    h, w = img.shape[:2]
    return w, h


# ── 桌面默认落点 ──────────────────────────────────────────────────────
def test_health_exposes_desktop(client):
    h = client.get("/api/health").json()
    assert h.get("desktop") == str(FAKE_DESK), "health 应暴露桌面路径（前端预填导出目标用）"


def test_download_single_to_desktop_unique(client, media_dir):
    am = _assets(client, media_dir)
    aid = am["big_pano.jpg"]["asset_id"]
    r1 = client.get(f"/api/asset/{aid}/download",
                    params={"to": "desktop", "preset": "jpg4k"}).json()
    assert r1["ok"] and Path(r1["path"]).exists()
    assert r1["filename"] == "big_pano.jpg"
    assert Path(r1["path"]).parent == FAKE_DESK, "必须落在（假）桌面"
    assert _jpg_size(Path(r1["path"])) == (3840, 1920), "工具栏下载必须固定为 4K JPG"
    r2 = client.get(f"/api/asset/{aid}/download",
                    params={"to": "desktop", "preset": "jpg4k"}).json()
    assert r2["filename"] == "big_pano_1.jpg", "重名应自动 _1，绝不覆盖桌面已有文件"
    assert Path(r2["path"]).exists()


def test_download_stream_unchanged(client, media_dir):
    am = _assets(client, media_dir)
    aid = am["tiny.png"]["asset_id"]
    dl = client.get(f"/api/asset/{aid}/download")   # 不带 to → 手机/浏览器老行为
    assert dl.status_code == 200 and dl.headers["content-type"].startswith("image/")


def test_download_batch_to_desktop_folder(client, media_dir):
    am = _assets(client, media_dir)
    ids = [a["asset_id"] for a in am.values()]
    r = client.post("/api/assets/download_zip",
                    json={"asset_ids": ids, "to": "desktop", "preset": "jpg4k"}).json()
    assert r["ok"] and r["filename"].startswith("觅影帧_")
    folder = Path(r["path"])
    assert folder.parent == FAKE_DESK and folder.is_dir()
    jpgs = list(folder.glob("*.jpg"))
    assert len(jpgs) == r["done"] >= 3, "散帧直接摆在桌面文件夹里，不打 zip"
    sizes = {p.stem: _jpg_size(p) for p in jpgs}
    assert sizes["big_pano"] == (3840, 1920)
    assert sizes["tiny"] == (800, 600), "小图不得为了凑 4K 被放大"
    assert sizes["shot"] == (1000, 500), "RAW 也应解码成 JPG"


def test_download_rejects_unknown_frame_preset(client, media_dir):
    aid = _assets(client, media_dir)["tiny.png"]["asset_id"]
    one = client.get(f"/api/asset/{aid}/download", params={"preset": "4k-jpg"})
    batch = client.post("/api/assets/download_zip",
                        json={"asset_ids": [aid], "preset": "4k-jpg"})
    assert one.status_code == batch.status_code == 400


# ── 4K JPG 导出规格 ───────────────────────────────────────────────────
def test_export_jpg4k(client, media_dir, tmp_path):
    am = _assets(client, media_dir)
    ids = [a["asset_id"] for a in am.values()]
    tgt = tmp_path / "给AI"
    r = client.post("/api/export", json={"type": "image", "asset_ids": ids,
                                         "target": str(tgt),
                                         "options": {"image_preset": "jpg4k"}}).json()
    assert r["ok"]
    _wait_tasks(client)
    names = {p.name for p in tgt.iterdir()}
    assert names == {"big_pano.jpg", "tiny.jpg", "shot.jpg"}, f"全部应转成 JPG，实际: {names}"
    w, h = _jpg_size(tgt / "big_pano.jpg")
    assert max(w, h) == 3840 and (w, h) == (3840, 1920), "超 4K 应等比缩到长边 3840"
    assert _jpg_size(tgt / "tiny.jpg") == (800, 600), "小图只转格式，不放大"
    assert _jpg_size(tgt / "shot.jpg") == (1000, 500), "RAW 兜底链应产出可用 JPG"


def test_export_image_original_unchanged(client, media_dir, tmp_path):
    """默认（不带 image_preset）＝老行为：原分辨率原格式，RAW 原样复制。"""
    am = _assets(client, media_dir)
    ids = [am["big_pano.jpg"]["asset_id"], am["shot.arw"]["asset_id"]]
    tgt = tmp_path / "原样"
    r = client.post("/api/export", json={"type": "image", "asset_ids": ids,
                                         "target": str(tgt), "options": {}}).json()
    assert r["ok"]
    _wait_tasks(client)
    names = {p.name for p in tgt.iterdir()}
    assert names == {"big_pano.jpg", "shot.arw"}, f"老行为不能变，实际: {names}"
    assert (tgt / "big_pano.jpg").stat().st_size == (media_dir / "big_pano.jpg").stat().st_size, "原图应是逐字节复制"
    w, h = _jpg_size(tgt / "big_pano.jpg")
    assert (w, h) == (6000, 3000)
