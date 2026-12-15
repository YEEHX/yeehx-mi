"""Bundle/restore integration on isolated files, including interrupted replacement."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import backup_bundle as bundles

FAKE_MODEL_SECRET = "PRIVATE_MODEL_KEY"
FAKE_EMBED_SECRET = "PRIVATE_EMBED_KEY"
FAKE_EXISTING_SECRET = "LOCAL_EXISTING_SECRET"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    from app import db
    root = tmp_path / "out"
    root.mkdir()
    cfg = SimpleNamespace(
        out_dir=root, db_path=root / "miying.sqlite", base_dir=tmp_path,
        refimg_dir=root / "refimg", thumbs_dir=root / "thumbs",
        app_settings_path=root / "app_settings.json", model_settings_path=root / "model_settings.json",
        luts_user_path=root / "luts_user.json",
    )
    cfg.refimg_dir.mkdir(); cfg.thumbs_dir.mkdir()
    monkeypatch.setenv("YEEHX_DB", str(cfg.db_path))
    (cfg.refimg_dir / "reference.jpg").write_bytes(b"reference resource")
    (cfg.thumbs_dir / "asset.jpg").write_bytes(b"thumbnail resource")
    cube = tmp_path / "user.cube"
    cube.write_text("LUT_3D_SIZE 2\n0 0 0\n")
    cfg._user_luts = lambda: {"user LUT": str(cube)}
    cfg.model_settings = lambda **kw: {
        "provider": "api", "api_model": "test-model", "api_key": FAKE_MODEL_SECRET,
        "embedding_api_key": FAKE_EMBED_SECRET, "api_key_hint": "SECRET_HINT",
        "transcription_model": "test-transcriber",
        "api_base_url": "https://username:PASSWORD@example.test/v1?key=QUERY_SECRET",
    }
    cfg.app_settings_path.write_text(json.dumps({"ui_theme": "gold", "lan_token": "PRIVATE_LAN_TOKEN", "lan_access": True}))
    cfg.model_settings_path.write_text(json.dumps({"api_key": FAKE_EXISTING_SECRET}))
    cfg.luts_user_path.write_text(json.dumps(cfg._user_luts()))
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        conn.executescript(db.SCHEMA)
        conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
        conn.execute("INSERT INTO volumes(volume_id,name) VALUES ('v','Test')")
        conn.execute("INSERT INTO folders(folder_id,volume_id,rel_path,cover_thumb) VALUES ('f','v','clips','asset.jpg')")
        conn.execute("INSERT INTO assets(asset_id,volume_id,folder_id,rel_path,thumb_path,note) VALUES ('a','v','f','clips/a.jpg','asset.jpg','original note')")
        conn.execute("INSERT INTO tasks(task_id,status,title) VALUES ('job','running','old external task')")
        conn.execute("INSERT INTO task_items(task_id,item_key,status) VALUES ('job','a','running')")
        conn.commit()
    return cfg


def _count(cfg):
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        return conn.execute("SELECT count(*) FROM assets").fetchone()[0]


def _stage(cfg, *, thumbs=False):
    made = bundles.create_bundle(cfg, include_thumbnails=thumbs)
    preview = bundles.preview_restore(cfg, made["path"])
    bundles.stage_restore(cfg, preview["preview_id"], confirm="YEEHX")
    return made, preview


def test_bundle_includes_resources_but_no_config_secrets_or_originals(cfg, tmp_path):
    original = tmp_path / "original-film.mp4"
    original.write_bytes(b"ORIGINAL_MUST_NOT_BE_COPIED")
    made = bundles.create_bundle(cfg, destination=tmp_path / "external-backups", include_thumbnails=True)
    with zipfile.ZipFile(made["path"]) as archive:
        names = set(archive.namelist())
        assert {"metadata.sqlite", "refimg/reference.jpg", "thumbs/asset.jpg"} <= names
        assert any(x.startswith("luts/") for x in names)
        assert all("original-film" not in x for x in names)
        settings = archive.read("settings/app.json") + archive.read("settings/model.json")
        assert json.loads(archive.read("settings/model.json"))["transcription_model"] == "test-transcriber"
        for secret in (b"PRIVATE_", b"SECRET_HINT", b"PASSWORD", b"QUERY_SECRET", b"username"):
            assert secret not in settings
    preview = bundles.preview_restore(cfg, made["path"])
    assert preview["summary"]["assets"] == 1
    assert preview["summary"]["credentials_included"] is False


def test_restore_requires_preview_and_explicit_confirmation(cfg):
    made = bundles.create_bundle(cfg)
    preview = bundles.preview_restore(cfg, made["path"])
    with pytest.raises(ValueError):
        bundles.stage_restore(cfg, preview["preview_id"], confirm="")
    with pytest.raises(ValueError):
        bundles.stage_restore(cfg, "0" * 32, confirm="YEEHX")
    assert bundles.pending_restore(cfg) is None


def test_changed_archive_cannot_use_previous_preview(cfg):
    made = bundles.create_bundle(cfg)
    preview = bundles.preview_restore(cfg, made["path"])
    with Path(made["path"]).open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="变化"):
        bundles.stage_restore(cfg, preview["preview_id"], confirm="YEEHX")
    assert _count(cfg) == 1


@pytest.mark.parametrize("thumbs", [False, True])
def test_staging_is_non_destructive_and_startup_restores_cancelled_jobs(cfg, thumbs):
    made, preview = _stage(cfg, thumbs=thumbs)
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        conn.execute("INSERT INTO assets(asset_id,note) VALUES ('new','current extra')")
    (cfg.refimg_dir / "reference.jpg").write_bytes(b"changed after backup")
    assert _count(cfg) == 2 and bundles.pending_restore(cfg)["requires_restart"]
    result = bundles.apply_pending_restore(cfg)
    assert result["ok"] and result["restored"] and _count(cfg) == 1
    assert (cfg.refimg_dir / "reference.jpg").read_bytes() == b"reference resource"
    assert (cfg.thumbs_dir / "asset.jpg").exists() == thumbs
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        assert conn.execute("SELECT status FROM tasks").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT status FROM task_items").fetchone()[0] == "cancelled"
        assert bool(conn.execute("SELECT thumb_path FROM assets").fetchone()[0]) == thumbs
    with closing(sqlite3.connect(result["rollback_database"])) as conn, conn:
        assert conn.execute("SELECT count(*) FROM assets").fetchone()[0] == 2
    app = json.loads(cfg.app_settings_path.read_text())
    assert app["lan_access"] is False and app["lan_write_access"] is False and app["lan_token"] == ""
    assert json.loads(cfg.model_settings_path.read_text())["api_key"] == ""
    luts = json.loads(cfg.luts_user_path.read_text())
    assert Path(luts["user LUT"]).read_text().startswith("LUT_3D_SIZE")
    assert bundles.pending_restore(cfg) is None


def test_retention_only_removes_matching_bundle_files(cfg, tmp_path):
    directory = tmp_path / "backup-target"
    directory.mkdir()
    unrelated = directory / "my-important.zip"
    unrelated.write_bytes(b"keep")
    for _ in range(3):
        made = bundles.create_bundle(cfg, destination=directory, retain=2)
    assert len(list(directory.glob("miying-bundle-*.zip"))) == 2
    assert unrelated.read_bytes() == b"keep" and Path(made["path"]).is_file()


def test_path_traversal_manifest_is_rejected(cfg, tmp_path):
    import hashlib
    path = tmp_path / "malicious.zip"
    data = {"../escape.txt": b"bad", "metadata.sqlite": b"not sqlite",
            "settings/app.json": b"{}", "settings/model.json": b"{}", "settings/luts.json": b"{}"}
    manifest = {"format": bundles.FORMAT, "files": [
        {"name": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        for name, content in data.items()
    ]}
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in data.items():
            archive.writestr(name, content)
        archive.writestr("manifest.json", json.dumps(manifest))
    with pytest.raises(ValueError, match="越界"):
        bundles.preview_restore(cfg, path)
    assert not (tmp_path / "escape.txt").exists() and _count(cfg) == 1


def test_failed_resource_replace_rolls_back_database_and_original_resources(cfg, monkeypatch):
    _stage(cfg)
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        conn.execute("INSERT INTO assets(asset_id) VALUES ('keep-current')")
    before = (cfg.refimg_dir / "reference.jpg").read_bytes()
    replace = bundles.os.replace
    injected = []
    def fail_once(src, dst):
        if Path(dst) == cfg.refimg_dir and not injected:
            injected.append(True)
            raise OSError("injected resource replacement failure")
        return replace(src, dst)
    monkeypatch.setattr(bundles.os, "replace", fail_once)
    with pytest.raises(OSError, match="injected"):
        bundles.apply_pending_restore(cfg)
    assert _count(cfg) == 2
    assert (cfg.refimg_dir / "reference.jpg").read_bytes() == before
    assert bundles.pending_restore(cfg) is None


def test_cancel_staged_restore_keeps_live_database(cfg):
    _stage(cfg)
    bundles.cancel_staged_restore(cfg)
    assert bundles.pending_restore(cfg) is None and _count(cfg) == 1


def test_restore_preview_rejects_newer_database_schema(cfg):
    from app import db
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    with pytest.raises(ValueError, match="更新版本"):
        bundles.create_bundle(cfg)


def test_next_startup_rolls_back_an_interrupted_apply(cfg, monkeypatch):
    _stage(cfg)
    with closing(sqlite3.connect(cfg.db_path)) as conn, conn:
        conn.execute("INSERT INTO assets(asset_id) VALUES ('survives-crash')")
    replace = bundles.os.replace
    def crash(src, dst):
        if Path(dst) == cfg.refimg_dir:
            raise KeyboardInterrupt("simulated process interruption")
        return replace(src, dst)
    monkeypatch.setattr(bundles.os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        bundles.apply_pending_restore(cfg)
    monkeypatch.setattr(bundles.os, "replace", replace)
    result = bundles.apply_pending_restore(cfg)
    assert result["rolled_back"] and _count(cfg) == 2
    assert (cfg.refimg_dir / "reference.jpg").read_bytes() == b"reference resource"
    assert bundles.pending_restore(cfg) is None


def test_member_checksum_mismatch_is_rejected_before_staging(cfg, tmp_path):
    made = bundles.create_bundle(cfg)
    corrupt = tmp_path / "corrupted.zip"
    with zipfile.ZipFile(made["path"]) as original, zipfile.ZipFile(corrupt, "w") as changed:
        for name in original.namelist():
            content = original.read(name)
            if name == "refimg/reference.jpg":
                content = b"X" * len(content)
            changed.writestr(name, content)
    with pytest.raises(ValueError, match="校验失败"):
        bundles.preview_restore(cfg, corrupt)
    assert bundles.pending_restore(cfg) is None and _count(cfg) == 1


def test_backup_bundle_api_preview_stage_and_cancel(cfg, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import backup as routes
    app = FastAPI()
    app.include_router(routes.router)
    monkeypatch.setattr(routes, "get_cfg", lambda: cfg)
    monkeypatch.setattr(routes.db, "_db_path", lambda: cfg.db_path)
    with TestClient(app) as client:
        made = client.post("/api/backup/bundle", json={"include_thumbnails": True})
        assert made.status_code == 200
        preview = client.post("/api/backup/restore/preview", json={"path": made.json()["bundle"]["path"]})
        assert preview.status_code == 200 and preview.json()["summary"]["assets"] == 1
        payload = {"preview_id": preview.json()["preview_id"]}
        assert client.post("/api/backup/restore/stage", json=payload).status_code == 400
        payload["confirm"] = "YEEHX"
        assert client.post("/api/backup/restore/stage", json=payload).status_code == 200
        assert client.get("/api/backup").json()["pending_restore"]["requires_restart"]
        assert client.post("/api/backup/restore/stage", json=payload).status_code == 409
        assert client.delete("/api/backup/restore/stage").status_code == 200
        assert client.get("/api/backup").json()["pending_restore"] is None


def test_backup_bundle_api_rejects_system_destination(cfg, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import backup as routes
    app = FastAPI()
    app.include_router(routes.router)
    monkeypatch.setattr(routes, "get_cfg", lambda: cfg)
    monkeypatch.setattr(routes.db, "_db_path", lambda: cfg.db_path)
    with TestClient(app) as client:
        assert client.post("/api/backup/bundle", json={"destination": str(Path(os.environ.get("SystemRoot", "/etc")) / "miying-backups")}).status_code == 403


def test_restore_targets_confirmed_active_override_not_default_database(cfg, tmp_path, monkeypatch):
    import shutil
    override = tmp_path / "active.sqlite"
    shutil.copy2(cfg.db_path, override)
    with closing(sqlite3.connect(override)) as conn, conn:
        conn.execute("INSERT INTO assets(asset_id) VALUES ('active-only')")
    monkeypatch.setenv("YEEHX_DB", str(override))
    made = bundles.create_bundle(cfg, source=override)
    preview = bundles.preview_restore(cfg, made["path"])
    assert preview["target_database"] == str(override.resolve())
    bundles.stage_restore(cfg, preview["preview_id"], confirm="YEEHX")
    with closing(sqlite3.connect(override)) as conn, conn:
        conn.execute("INSERT INTO assets(asset_id) VALUES ('after-staging')")
    bundles.apply_pending_restore(cfg)
    with closing(sqlite3.connect(override)) as conn, conn:
        assert conn.execute("SELECT count(*) FROM assets").fetchone()[0] == 2
    assert _count(cfg) == 1


def test_restore_refuses_target_switch_after_preview_or_staging(cfg, tmp_path, monkeypatch):
    made = bundles.create_bundle(cfg)
    preview = bundles.preview_restore(cfg, made["path"])
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "unconfirmed.sqlite"))
    with pytest.raises(ValueError, match="目标已变化"):
        bundles.stage_restore(cfg, preview["preview_id"], confirm="YEEHX")
    monkeypatch.setenv("YEEHX_DB", str(cfg.db_path))
    bundles.stage_restore(cfg, preview["preview_id"], confirm="YEEHX")
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "unconfirmed.sqlite"))
    result = bundles.apply_pending_restore(cfg)
    assert result["ok"] is False and result["original_unchanged"] is True
    assert "不一致" in result["error"]
    assert bundles.pending_restore(cfg)["status"] == "failed"
    assert _count(cfg) == 1 and not (tmp_path / "unconfirmed.sqlite").exists()


def test_corrupt_staged_bundle_allows_startup_and_can_be_cancelled(cfg):
    _made, preview = _stage(cfg)
    archive = cfg.out_dir / "restore-staging" / f"{preview['preview_id']}.zip"
    archive.write_bytes(b"damaged staged package")
    before = cfg.db_path.read_bytes()
    result = bundles.apply_pending_restore(cfg)
    assert result["ok"] is False and result["original_unchanged"] is True
    pending = bundles.pending_restore(cfg)
    assert pending["status"] == "failed" and "校验失败" in pending["error"]
    assert pending["requires_restart"] is False and cfg.db_path.read_bytes() == before
    assert bundles.apply_pending_restore(cfg)["status"] == "failed"
    bundles.cancel_staged_restore(cfg)
    assert bundles.pending_restore(cfg) is None


def test_verified_archive_preflight_failure_is_recorded_before_any_live_change(cfg, monkeypatch):
    _stage(cfg)
    before = cfg.db_path.read_bytes()
    def broken(*args):
        raise sqlite3.DatabaseError("damaged database page")
    monkeypatch.setattr(bundles, "_extract_verified", broken)
    result = bundles.apply_pending_restore(cfg)
    assert result["original_unchanged"] and "damaged" in result["error"]
    assert cfg.db_path.read_bytes() == before


def test_rollback_failure_must_stop_startup_and_retain_journal(cfg, monkeypatch):
    _stage(cfg)
    replace = bundles.os.replace
    def crash_replace(src, dst):
        if Path(dst) == cfg.refimg_dir:
            raise OSError("replacement blocked")
        return replace(src, dst)
    def blocked_rollback(_journal):
        raise OSError("rollback blocked")
    monkeypatch.setattr(bundles.os, "replace", crash_replace)
    monkeypatch.setattr(bundles, "_rollback", blocked_rollback)
    with pytest.raises(OSError, match="rollback blocked"):
        bundles.apply_pending_restore(cfg)
    assert bundles.pending_restore(cfg)["status"] == "applying"
    with pytest.raises(OSError, match="rollback blocked"):
        bundles.apply_pending_restore(cfg)


def test_interrupted_restore_without_undo_journal_cannot_claim_safe_startup(cfg):
    _stage(cfg)
    path = cfg.out_dir / "restore-staging/pending.json"
    pending = json.loads(path.read_text())
    pending["status"] = "applying"
    path.write_text(json.dumps(pending))
    with pytest.raises(ValueError, match="回滚记录缺失"):
        bundles.apply_pending_restore(cfg)
    assert bundles.pending_restore(cfg)["status"] == "applying"
