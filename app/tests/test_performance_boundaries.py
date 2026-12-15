"""Real filesystem/SQLite/decoder checks for the UI performance work."""
from __future__ import annotations

import os
import asyncio
import io
import sqlite3
from contextlib import closing
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

from app import db
from app.core import assets, files, folders, inheritance, search, tags
from app.media import cancellation, metadata


def test_snapshot_reuses_one_scan_and_preserves_sidecar_versions(tmp_path, monkeypatch):
    clips = [tmp_path / f"clip{i}.MP4" for i in range(80)]
    for clip in clips:
        clip.write_bytes(b"video")
    sidecar = tmp_path / "CLIP2.sRt"
    sidecar.write_text("telemetry")
    scans = []
    real_scan = files.os.scandir
    def scan(path):
        scans.append(str(path))
        return real_scan(path)
    monkeypatch.setattr(files.os, "scandir", scan)
    snapshot = files.directory_snapshot(tmp_path)
    before = files.folder_fingerprint(clips, snapshot=snapshot)
    assert files.find_companion(clips[2], snapshot=snapshot) == sidecar
    assert len(scans) == 1
    sidecar.write_text("changed telemetry")
    assert files.folder_fingerprint(clips) != before
    sidecar.unlink()
    absent = files.folder_fingerprint(clips)
    assert absent != before
    sidecar.write_text("telemetry")
    assert files.folder_fingerprint(clips) != absent
    assert len(scans) == 4, "one scan per fingerprint, never one per video"


def test_snapshot_does_not_hide_source_changes_behind_directory_mtime(tmp_path):
    clip = tmp_path / "clip.MP4"
    clip.write_bytes(b"old video")
    before_dir = tmp_path.stat().st_mtime_ns
    before = files.folder_fingerprint([clip])
    original = clip.stat()
    clip.write_bytes(b"changed video")
    os.utime(clip, ns=(original.st_atime_ns, original.st_mtime_ns + 1))
    assert tmp_path.stat().st_mtime_ns == before_dir
    assert files.folder_fingerprint([clip]) != before


@pytest.mark.skipif(not metadata.HAS_EXIFTOOL, reason="real ExifTool unavailable")
def test_real_exif_concurrent_readers_share_process_and_invalidate(tmp_path, monkeypatch):
    image = tmp_path / "image.jpg"
    exif = Image.Exif()
    exif[271] = "OriginalCamera"
    Image.new("RGB", (60, 40), "red").save(image, exif=exif)
    metadata.clear_metadata_cache()
    calls = []
    lock = threading.Lock()
    real_run = subprocess.run
    def counted(*args, **kwargs):
        with lock:
            calls.append(args[0])
        return real_run(*args, **kwargs)
    monkeypatch.setattr(metadata.subprocess, "run", counted)
    barrier = threading.Barrier(8)
    def read():
        barrier.wait()
        return metadata.read_metadata(image)
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda _: read(), range(8)))
    assert len(calls) == 1
    assert all(result["make"] == "OriginalCamera" for result in results)
    results[0]["make"] = "caller mutation"
    assert metadata.read_metadata(image)["make"] == "OriginalCamera"
    before = image.stat()
    exif[271] = "ReplacedCamera"
    Image.new("RGB", (60, 40), "red").save(image, exif=exif)
    os.utime(image, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert metadata.read_metadata(image)["make"] == "ReplacedCamera"
    assert len(calls) == 2, "same size/mtime rewrite still changes ctime"


def test_empty_metadata_is_cached_but_source_replacement_invalidates(tmp_path, monkeypatch):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"invalid")
    metadata.clear_metadata_cache()
    monkeypatch.setattr(metadata, "HAS_EXIFTOOL", False)
    assert metadata.read_metadata(source) == {}
    key = next(reversed(metadata._METADATA_CACHE))
    expiry = metadata._METADATA_CACHE[key][0]
    assert metadata.read_metadata(source) == {}
    assert metadata._METADATA_CACHE[key][0] == expiry
    source.write_bytes(b"replaced")
    assert metadata.read_metadata(source) == {}
    assert next(reversed(metadata._METADATA_CACHE)) != key


@pytest.fixture
def library(tmp_path, monkeypatch):
    db.close_local()
    path = tmp_path / "performance.sqlite"
    monkeypatch.setenv("YEEHX_DB", str(path))
    tags.invalidate_term_cache()
    db.init_db()
    tags.seed_if_empty()
    fid = folders.ensure("performance", "folder")
    aid = assets.upsert("performance", fid, "folder/image.jpg", "image.jpg", "photo", 10, 1)
    inheritance.recompute(aid)
    yield path, fid, aid
    db.close_local()
    tags.invalidate_term_cache()


def test_facet_cache_invalidation_for_local_worker_and_external_writes(library):
    path, fid, aid = library
    first = search.search_facets()
    assert first["total"] == 1
    first["facets"]["score"].append({"name": "caller mutation"})
    assert search.search_facets()["facets"]["score"] == []
    assets.set_fields(aid, score=4)
    assert search.search_facets()["facets"]["score"][0]["value"] == "4"
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(lambda: assets.set_fields(aid, score=2)).result()
    assert search.search_facets()["facets"]["score"][0]["value"] == "2"
    with closing(sqlite3.connect(path)) as external, external:
        external.execute("UPDATE assets SET score=5 WHERE asset_id=?", (aid,))
    assert search.search_facets()["facets"]["score"][0]["value"] == "5"
    folders.set_meta(fid, hidden=1)
    assert search.search_facets()["total"] == 0


def test_second_stage_matches_full_search_and_respects_media(library):
    from app.main import api_search
    full = api_search({"q": "image", "media": "image"})
    fast = api_search({"q": "image", "media": "image", "with_facets": False})
    sidebar = api_search({"q": "image", "media": "image", "facets_only": True})
    assert "facets" not in fast and "assets" not in sidebar
    assert full["assets"] == fast["assets"]
    assert full["total"] == sidebar["total"]
    assert full["facets"] == sidebar["facets"]
    assert api_search({"q": "image", "media": "video", "facets_only": True})["total"] == 0


def test_cancel_only_terminates_owned_preview_child(tmp_path):
    cancelled_pid = tmp_path / "cancelled.pid"
    kept_pid = tmp_path / "kept.pid"
    cancel = threading.Event()
    keep = threading.Event()
    def run(path, event):
        with cancellation.scope(event):
            return cancellation.run([
                sys.executable, "-c",
                "import os,time,pathlib;pathlib.Path(__import__('sys').argv[1]).write_text(str(os.getpid()));time.sleep(3)",
                str(path),
            ], capture_output=True, timeout=5)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(run, cancelled_pid, cancel)
        second = workers.submit(run, kept_pid, keep)
        deadline = time.monotonic() + 3
        while not (cancelled_pid.exists() and kept_pid.exists()):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        cancel.set()
        with pytest.raises(cancellation.PreviewCancelled):
            first.result(timeout=2)
        with pytest.raises(ProcessLookupError):
            os.kill(int(cancelled_pid.read_text()), 0)
        os.kill(int(kept_pid.read_text()), 0)
        assert second.result(timeout=5).returncode == 0


def test_frame_http_handler_disconnect_stops_decoder(tmp_path, monkeypatch):
    from app import main
    from app.routers import previews as preview_routes
    from fastapi import HTTPException
    source = tmp_path / "source.mp4"; source.write_bytes(b"source")
    monkeypatch.setattr(main.A, "get", lambda _: {"asset_id": "asset", "kind": "video", "volume_id": "v", "rel_path": "source.mp4"})
    monkeypatch.setattr(preview_routes.assets, "get", main.A.get)
    monkeypatch.setattr(preview_routes.volumes, "abspath", lambda _: source)
    monkeypatch.setattr(folders, "is_hidden_path", lambda *_: False)
    pid_file = tmp_path / "frame.pid"
    def decode(*args, **kwargs):
        cancellation.run([
            sys.executable, "-c",
            "import os,time,pathlib;pathlib.Path(__import__('sys').argv[1]).write_text(str(os.getpid()));time.sleep(10)",
            str(pid_file),
        ], capture_output=True, timeout=15)
    monkeypatch.setattr(preview_routes.previews, "render_to", decode)
    class Request:
        async def is_disconnected(self):
            return pid_file.exists()
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.api_asset_frame_at("asset", Request(), 0, 640))
    assert caught.value.status_code == 499
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_real_frame_cache_invalidates_source_rewrite_with_preserved_mtime(library, tmp_path, monkeypatch):
    from app import main
    from app.media import frames, previews
    _, _, aid = library
    source = tmp_path / "clip.mp4"
    def make_video(color):
        subprocess.run([
            frames.ffmpeg_exe(), "-y", "-v", "error", "-f", "lavfi", "-i",
            f"color=c={color}:s=64x48:d=0.2", "-pix_fmt", "yuv420p", str(source),
        ], capture_output=True, check=True, timeout=10)
    make_video("red")
    assets.set_fields(aid, kind="video", lut=main.thumbnails.NONE_LUT)
    monkeypatch.setattr(main.volumes, "abspath", lambda _: source)
    first = previews.render(assets.get(aid), source, ts=0, px=320)
    assert previews.render(assets.get(aid), source, ts=0, px=320).data == first.data
    original = source.stat()
    make_video("blue")
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    second = previews.render(assets.get(aid), source, ts=0, px=320)
    assert second.data != first.data
    red = Image.open(io.BytesIO(first.data)).getpixel((0, 0))
    blue = Image.open(io.BytesIO(second.data)).getpixel((0, 0))
    assert red[0] > red[2] and blue[2] > blue[0]
    assert first.cached is False and second.cached is False
