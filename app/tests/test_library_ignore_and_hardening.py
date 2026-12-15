"""Regression coverage for ignored app-library bundles and API/project hardening."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import db
from app.core import assets, files, folders, inheritance, projects, volumes
from app.scan import scanner


class _ClassifyCfg:
    film_folder_keywords: list[str] = []
    timelapse_min_frames = 3


def test_host_app_libraries_are_not_media_or_scanned(tmp_path):
    for ext in sorted(files.IGNORED_LIBRARY_EXT):
        library = tmp_path / f"Client{ext.upper()}"
        inside = library / "Original Media" / "private.mov"
        inside.parent.mkdir(parents=True)
        inside.write_bytes(b"must-not-be-scanned")
        assert files.is_ignored_library(library)
        assert not files.is_media(library)

    libraries = list(tmp_path.iterdir())
    assert files.classify(tmp_path, libraries, _ClassifyCfg()) == []
    assert scanner._media_files(tmp_path) == []
    assert scanner.enumerate_media_folders(tmp_path, tmp_path) == []


def test_raw_jpg_pair_and_timelapse_register_only_the_exported_representative(tmp_path):
    raw = tmp_path / "IMG_9001.ARW"
    jpg = tmp_path / "IMG_9001.JPG"
    raw.write_bytes(b"raw-source")
    jpg.write_bytes(b"jpg-primary")
    pair = files.classify(tmp_path, [raw, jpg], _ClassifyCfg())
    assert len(pair) == 1
    assert pair[0]["primary"] == jpg
    assert pair[0]["files"] == [jpg]
    assert pair[0]["kind"] == "photo"
    assert raw not in pair[0].values()

    frames = []
    for index in range(1, 4):
        frame = tmp_path / f"TL_{index:04d}.jpg"
        frame.write_bytes(str(index).encode())
        frames.append(frame)
    timeline = files.classify(tmp_path, frames, _ClassifyCfg())
    assert len(timeline) == 1
    assert timeline[0]["kind"] == "timelapse"
    assert timeline[0]["primary"] == frames[1]
    assert timeline[0]["files"] == [frames[1]]
    assert timeline[0]["extra"]["frame_count"] == 3
    assert timeline[0]["extra"]["representation"] == "middle_frame_only"


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "library-ignore.sqlite"))
    db.init_db()
    yield tmp_path
    db.close_local()


def test_legacy_library_asset_cleanup_only_changes_metadata(isolated_db):
    root = isolated_db / "media"
    library = root / "Client.photoslibrary"
    inner = library / "originals" / "do-not-touch.mov"
    inner.parent.mkdir(parents=True)
    inner.write_bytes(b"original-package-content")
    normal = root / "normal.jpg"
    normal.write_bytes(b"normal")
    before = inner.read_bytes()

    volumes.register("vol-ignore", name="ignore", mount=str(root))
    folder_id = folders.ensure("vol-ignore", "")
    legacy_id = assets.upsert(
        "vol-ignore", folder_id, library.name, library.name, "package", 0, 1,
    )
    normal_id = assets.upsert(
        "vol-ignore", folder_id, normal.name, normal.name, "photo", normal.stat().st_size, 2,
    )
    inheritance.recompute_many([legacy_id, normal_id])
    project_id = projects.create("旧工程包引用")["project_id"]
    projects.add_items(project_id, [legacy_id, normal_id])

    db.write(db._migration_v5)

    assert assets.get(legacy_id) is None
    assert assets.get(normal_id) is not None
    assert inner.read_bytes() == before
    assert library.is_dir()
    stale = {item["asset_id"]: item for item in projects.list_items(project_id)}
    assert stale[legacy_id]["exists"] is False
    assert stale[normal_id]["exists"] is True
    assert db.connect().execute(
        "SELECT 1 FROM assets_fts WHERE asset_id=?", (legacy_id,)
    ).fetchone() is None


def test_filesystem_browser_hides_and_refuses_library_bundles(isolated_db):
    from app import main as main_mod

    root = isolated_db / "browse"
    root.mkdir()
    ordinary = root / "Ordinary Folder"
    ordinary.mkdir()
    library = root / "Edit.fcpbundle"
    (library / "Original Media").mkdir(parents=True)
    (library / "Original Media" / "hidden.mov").write_bytes(b"hidden")

    listing = main_mod.api_fs(dir=str(root), limit=240, offset=0)
    assert [item["name"] for item in listing["subdirs"]] == [ordinary.name]
    assert listing["direct_media"] == 0
    with pytest.raises(HTTPException) as exc:
        main_mod.api_fs(dir=str(library), limit=240, offset=0)
    assert exc.value.status_code == 404


def test_migration_snapshot_is_private(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("CREATE TABLE assets(asset_id TEXT PRIMARY KEY)")
        conn.commit()
        backup_root = tmp_path / "private-out"
        monkeypatch.setattr(db, "get_cfg", lambda: SimpleNamespace(out_dir=backup_root))
        snapshot = db._migration_backup(conn, 4, 5)

    assert snapshot is not None and snapshot.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
        assert stat.S_IMODE(snapshot.parent.stat().st_mode) == 0o700


def test_empty_json_api_requests_are_client_errors():
    from app.main import app

    paths = [
        "/api/tags",
        "/api/tag/missing/alias",
        "/api/tag/missing/ref_asset",
        "/api/tag/missing/ref_file",
        "/api/categories",
        "/api/scan/cleanup",
    ]
    with TestClient(app, raise_server_exceptions=False) as client:
        for path in paths:
            response = client.post(path, json={})
            assert response.status_code == 400, (path, response.status_code, response.text)


def test_projects_js_avoids_inline_multiline_note_and_guards_async_pages():
    script = (Path(__file__).parents[1] / "web" / "projects.js").read_text(encoding="utf-8")
    assert "projectEdit('${esc(PROJECT_CURRENT)}')" in script
    assert "projectEdit('${esc(PROJECT_CURRENT)}','${esc(p.name)}'" not in script
    assert "PROJECT_LOAD_SEQ" in script
    assert "PROJECT_CURRENT!==pid" in script
    assert "navSeq!==NAVSEQ" in script
