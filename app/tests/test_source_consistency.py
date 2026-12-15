"""Source identity and incremental-scan regressions; fixtures never use the user's out/."""
from __future__ import annotations

import json
import os
import plistlib
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    from app import db, tasks
    monkeypatch.setenv("YEEHX_DB", str(tmp_path / "metadata.sqlite"))
    monkeypatch.setattr(db, "_LOCAL", threading.local())
    monkeypatch.setattr(tasks.MANAGER, "_stop", threading.Event())
    db.init_db()
    yield db
    db.close_local()


def _asset(root, *, rel="clips/a.jpg", data=b"old image"):
    from app.core import assets, folders
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    fid = folders.ensure("test-volume", str(Path(rel).parent))
    st = path.stat()
    aid = assets.upsert("test-volume", fid, rel, path.name, "photo", st.st_size, st.st_mtime,
                        content_id="old-sample", facts={"source_mtime_ns": st.st_mtime_ns})
    return aid, fid, path


def test_reused_mount_path_is_not_the_old_volume(tmp_path, monkeypatch):
    from app.core import volumes
    monkeypatch.setattr(volumes, "get", lambda vid: {"last_mount": str(tmp_path)})
    monkeypatch.setattr(volumes, "peek", lambda path: {"volume_id": "replacement"})
    monkeypatch.setattr(volumes, "_rediscover", lambda vid: None)
    assert volumes.resolve_mount("old-volume", refresh=True) is None


def test_uuid_cache_expires_when_mount_device_changes(tmp_path, monkeypatch):
    from app.core import volumes
    signature = [1, 1]
    calls = []
    monkeypatch.setattr(volumes, "_UUID_CACHE", {})
    monkeypatch.setattr(volumes, "_mount_signature", lambda p: tuple(signature))
    monkeypatch.setattr(volumes.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(volumes.shutil, "which", lambda cmd: "/mock/diskutil")
    def run(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(returncode=0, stdout=plistlib.dumps({"VolumeUUID": f"disk-{signature[0]}"}))
    monkeypatch.setattr(volumes.subprocess, "run", run)
    assert volumes._mac_volume_uuid(tmp_path) == "disk-1"
    assert volumes._mac_volume_uuid(tmp_path) == "disk-1"
    signature[0] = 2
    assert volumes._mac_volume_uuid(tmp_path) == "disk-2"
    assert len(calls) == 2


def test_capacity_name_fallback_is_not_proof_for_destructive_cleanup(tmp_path, monkeypatch):
    from app.core import volumes
    monkeypatch.setattr(volumes, "get", lambda vid: {"last_mount": str(tmp_path), "uuid": None})
    monkeypatch.setattr(volumes, "peek", lambda path: {"volume_id": "fallback-volume"})
    assert volumes.resolve_mount("fallback-volume") == tmp_path
    assert volumes.resolve_mount("fallback-volume", refresh=True) is None


def test_cleanup_keeps_metadata_when_disk_drops_mid_task(isolated_db, tmp_path, monkeypatch):
    from app.core import assets, volumes
    from app.scan import scanner
    aid, fid, source = _asset(tmp_path)
    source.unlink()
    calls = []
    def resolve(*args, **kwargs):
        calls.append(1)
        return tmp_path if len(calls) == 1 else None
    monkeypatch.setattr(volumes, "resolve_mount", resolve)
    monkeypatch.setattr(scanner, "repair_folder_covers", lambda *a, **kw: {})
    scanner._h_cleanup({}, fid)
    assert assets.get(aid) is not None


def test_permission_failure_is_not_confirmed_deletion(tmp_path, monkeypatch):
    from app.scan import scanner
    from app.core import volumes
    original = Path.stat
    target = tmp_path / "private.jpg"
    def stat(path, *args, **kwargs):
        if path == target:
            raise PermissionError("denied")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(volumes, "resolve_mount", lambda *a, **kw: tmp_path)
    assert not scanner._confirmed_missing("test", tmp_path, "private.jpg")


def test_sample_includes_remaining_tail_between_eight_and_sixteen_mb(tmp_path):
    from app.core import files
    first, second = tmp_path / "a.mp4", tmp_path / "b.mp4"
    common = b"h" * (8 * 1024 * 1024)
    first.write_bytes(common + b"a" * (4 * 1024 * 1024))
    second.write_bytes(common + b"b" * (4 * 1024 * 1024))
    assert files.content_id_ex(first)[0] != files.content_id_ex(second)[0]


def test_move_requires_trusted_full_digest_not_sample_match(tmp_path, monkeypatch):
    from app.core import assets, files, volumes
    from app.scan import scanner
    source = tmp_path / "new.jpg"
    source.write_bytes(b"new bytes")
    candidate = {"asset_id": "old", "volume_id": "test", "rel_path": "old.jpg", "facts": {}}
    monkeypatch.setattr(assets, "find_by_content", lambda cid: [candidate])
    monkeypatch.setattr(volumes, "resolve_mount", lambda *a, **kw: tmp_path)
    assert scanner._find_moved("same-sample", source) is None
    candidate["facts"]["content_sha256"] = "sha256:" + "0" * 64
    assert scanner._find_moved("same-sample", source) is None
    candidate["facts"]["content_sha256"] = files.full_content_id_ex(source)[0]
    assert scanner._find_moved("same-sample", source)["asset_id"] == "old"
    monkeypatch.setattr(assets, "find_by_content", lambda cid: [candidate, dict(candidate, asset_id="other")])
    assert scanner._find_moved("same-sample", source) is None


def test_folder_fingerprint_tracks_each_file_nanosecond_mtime(tmp_path):
    from app.core.files import folder_fingerprint
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"a"); b.write_bytes(b"b")
    os.utime(a, ns=(100_000_000_000, 100_000_000_000))
    os.utime(b, ns=(500_000_000_000, 500_000_000_000))
    before = folder_fingerprint([a, b])
    # NTFS timestamps have 100-ns resolution.
    changed = 100_000_000_000 + (100 if os.name == 'nt' else 1)
    os.utime(a, ns=(changed, changed))
    assert a.stat().st_mtime_ns != 100_000_000_000
    assert folder_fingerprint([a, b]) != before


@pytest.mark.parametrize("locked", [False, True])
def test_replacement_invalidates_derivatives_and_preserves_human_work(isolated_db, tmp_path, locked):
    from app.core import assets, inheritance, semantic
    aid, fid, source = _asset(tmp_path)
    conn = isolated_db.connect()
    for tid in ("manual-tag", "reviewed-tag", "ai-tag"):
        conn.execute("INSERT INTO tags(id,name) VALUES (?,?)", (tid, tid))
    conn.executemany("INSERT INTO asset_tags(asset_id,tag_id,source) VALUES (?,?,?)", [
        (aid, "manual-tag", "manual"), (aid, "reviewed-tag", "ai_reviewed"), (aid, "ai-tag", "ai"),
    ])
    conn.execute("UPDATE assets SET thumb_path='old.jpg',desc_ai='old AI',status='tagged',"
                 "note='human note',score=5,locked=? WHERE asset_id=?", (int(locked), aid))
    conn.commit()
    semantic.upsert_embeddings([{"asset_id": aid, "vector": [1, 0]}], model="test")
    inheritance.recompute(aid)
    assets.upsert("test-volume", fid, "clips/a.jpg", "a.jpg", "photo", 20, 200,
                  content_id="new-sample", facts={"source_mtime_ns": 200_000_000_000})
    row = assets.get(aid)
    assert row["thumb_path"] == "old.jpg"
    assert row["facts"]["preview_stale"] is True
    assert row["score"] == 5 and row["note"] == "human note"
    tag_sources = {r[0]: r[1] for r in conn.execute("SELECT tag_id,source FROM asset_tags WHERE asset_id=?", (aid,))}
    assert tag_sources["manual-tag"] == "manual" and tag_sources["reviewed-tag"] == "ai_reviewed"
    if locked:
        assert row["desc_ai"] == "old AI" and row["locked"]
        assert row["facts"]["locked_source_changed"]
    else:
        assert row["desc_ai"] == "" and row["status"] == "pending"
        assert "ai-tag" not in tag_sources
    assert conn.execute("SELECT count(*) FROM asset_embedding_dirty WHERE asset_id=?", (aid,)).fetchone()[0] == 1


def test_manual_description_survives_source_replacement(isolated_db, tmp_path):
    from app.core import assets
    aid, fid, source = _asset(tmp_path)
    assets.set_description(aid, desc_ai="manually edited", manual=True)
    assets.upsert("test-volume", fid, "clips/a.jpg", "a.jpg", "photo", 50, 200, content_id="new")
    assert assets.get(aid)["desc_ai"] == "manually edited"


def test_scanner_scope_treats_wildcards_literally(isolated_db, tmp_path, monkeypatch):
    from app import tasks
    from app.core import volumes
    from app.scan import scanner
    wanted, _, _ = _asset(tmp_path, rel="A_B/keep.jpg")
    other, _, _ = _asset(tmp_path, rel="AXB/leave.jpg")
    rows = scanner._assets_for_scope({"volume_id": "test-volume", "rel_path": "A_B"})
    assert [r["asset_id"] for r in rows] == [wanted]
    created = []
    monkeypatch.setattr(tasks, "create_task", lambda *a, **kw: created.append(a) or "task")
    monkeypatch.setattr(volumes, "resolve_mount", lambda *a, **kw: tmp_path)
    scanner.fill_thumbs("test-volume", "A_B")
    assert created[0][1] == "preview_tree" and created[0][3] == ["A_B"]
    from app.media.saved_previews import scope_assets
    assert [a["asset_id"] for a in scope_assets("test-volume", "A_B")] == [wanted]
    assert other not in created[0][3]


def test_discovery_skips_link_cycles_and_outside_files(tmp_path):
    from app.scan import scanner
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir(); outside.mkdir()
    (root / "real.jpg").write_bytes(b"x")
    (outside / "private.jpg").write_bytes(b"x")
    (root / "cycle").symlink_to(root, target_is_directory=True)
    (root / "escape").symlink_to(outside, target_is_directory=True)
    (root / "alias.jpg").symlink_to(outside / "private.jpg")
    assert scanner.enumerate_media_folders(tmp_path, root) == ["root"]
    assert scanner._media_files(root) == [root / "real.jpg"]
    with pytest.raises(ValueError):
        scanner.enumerate_media_folders(root, outside)


def test_import_enqueues_discovery_without_walking_http_request(tmp_path, monkeypatch):
    from app import tasks
    from app.core import volumes
    from app.scan import scanner
    monkeypatch.setattr(volumes, "identify", lambda path: {
        "volume_id": "test", "mount": str(tmp_path), "rel_path": "", "name": "Test",
    })
    monkeypatch.setattr(scanner, "enumerate_media_folders", lambda *a, **kw: pytest.fail("synchronous discovery"))
    jobs = []
    monkeypatch.setattr(tasks, "create_task", lambda *a, **kw: jobs.append((a, kw)) or "queued")
    result = scanner.quick_import(str(tmp_path))
    assert result["discovering"] and result["folders"] == 0 and result["task_id"] == "queued"
    assert jobs[0][0][1] == "quick_tree"


def test_discovery_checkpoint_propagates_cancellation(tmp_path):
    from app import tasks
    from app.scan import scanner
    def cancelled():
        raise tasks.TaskInterrupted("cancelled")
    with pytest.raises(tasks.TaskInterrupted):
        scanner.enumerate_media_folders(tmp_path, tmp_path, checkpoint=cancelled)
