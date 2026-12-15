"""导出安全回归：原素材只读、并发重名、失败状态和日志完整性。"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.export import exporter
from app.tasks.manager import TaskManager, _completion_status


def _asset(name: str, kind: str = "photo") -> dict:
    return {"name": name, "kind": kind, "facts": {}, "mtime": 0}


def test_overwrite_option_never_writes_back_to_source(monkeypatch, tmp_path):
    source = tmp_path / "original.jpg"
    source.write_bytes(b"source-original-bytes")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(exporter.thumbnails, "effective_lut", lambda _asset: None)

    def fake_jpg(src, _kind, _lut, dest, **_kwargs):
        dest.write_bytes(src.read_bytes() + b"-derivative")
        return True

    monkeypatch.setattr(exporter.frames, "export_jpg_capped", fake_jpg)
    out, _ = exporter._export_image(
        _asset(source.name), source, tmp_path,
        {"image_preset": "jpg4k", "conflict": "overwrite"},
    )

    assert out == tmp_path / "original_1.jpg"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert out.read_bytes().endswith(b"-derivative")


def test_overwrite_conflict_is_defensively_downgraded_to_rename(tmp_path):
    existing = tmp_path / "clip.mov"
    existing.write_bytes(b"keep")
    assert exporter._resolve_conflict(existing, {"conflict": "overwrite"}) == tmp_path / "clip_1.mov"
    assert existing.read_bytes() == b"keep"


def test_same_name_concurrent_exports_reserve_distinct_paths(monkeypatch, tmp_path):
    src_a, src_b = tmp_path / "a" / "same.mp4", tmp_path / "b" / "same.mp4"
    src_a.parent.mkdir(); src_b.parent.mkdir()
    src_a.write_bytes(b"A" * 8192); src_b.write_bytes(b"B" * 8192)
    target = tmp_path / "target"; target.mkdir()
    monkeypatch.setattr(exporter.thumbnails, "effective_lut", lambda _asset: None)
    real_copy = exporter.shutil.copy2
    barrier = threading.Barrier(2)

    def concurrent_copy(src, dst):
        barrier.wait(timeout=5)
        return real_copy(src, dst)

    monkeypatch.setattr(exporter.shutil, "copy2", concurrent_copy)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda source: exporter._export_original(
                _asset(source.name, "video"), source, target, {"conflict": "rename"},
            )[0],
            (src_a, src_b),
        ))

    assert {p.name for p in results} == {"same.mp4", "same_1.mp4"}
    assert {p.read_bytes() for p in target.iterdir()} == {src_a.read_bytes(), src_b.read_bytes()}


@pytest.mark.parametrize("preset", ["original", "jpg4k"])
def test_failed_frame_generation_removes_partial_and_raises(monkeypatch, tmp_path, preset):
    source = tmp_path / "broken.mp4"
    source.write_bytes(b"not-a-video")
    target = tmp_path / "target"; target.mkdir()
    monkeypatch.setattr(exporter.thumbnails, "effective_lut", lambda _asset: None)

    def fail_with_partial(_src, *_args, **kwargs):
        dest = kwargs.get("dest")
        if dest is None:
            # positional signatures: export_jpg_capped(..., dest, ...), extract_fullres(..., dest, ...)
            dest = _args[2]
        Path(dest).write_bytes(b"partial")
        return False

    if preset == "jpg4k":
        monkeypatch.setattr(exporter.frames, "export_jpg_capped", fail_with_partial)
    else:
        monkeypatch.setattr(exporter.frames, "extract_fullres", fail_with_partial)

    with pytest.raises(RuntimeError, match="生成失败"):
        exporter._export_image(
            _asset(source.name, "video"), source, target,
            {"image_preset": preset, "conflict": "rename"},
        )
    assert list(target.iterdir()) == []


def test_manifest_worker_revalidates_sources(monkeypatch, tmp_path):
    asset = {"asset_id": "a-gone", "volume_id": "v", "rel_path": "gone.mov"}
    monkeypatch.setattr(exporter.assets_mod, "get_many", lambda _ids: [asset])
    monkeypatch.setattr(exporter.volumes, "abspath", lambda _asset: tmp_path / "gone.mov")
    with pytest.raises(RuntimeError, match="已离线、缺失或失效"):
        exporter._validate_manifest_sources(["a-gone"])


def test_task_completion_status_is_not_always_done():
    assert _completion_status(2, 0) == "done"
    assert _completion_status(0, 2) == "failed"
    assert _completion_status(1, 1) == "partial"


def test_task_manager_persists_partial_status():
    db.init_db()
    tid = "task_safety_" + uuid.uuid4().hex
    now = db.now()

    def seed(conn):
        conn.execute(
            "INSERT INTO tasks(task_id,queue,kind,title,total,done,failed,status,created_at,updated_at) "
            "VALUES (?,?,?,?,2,1,1,'running',?,?)",
            (tid, "export", "safety_noop", "safety", now, now),
        )
        conn.executemany(
            "INSERT INTO task_items(task_id,item_key,status) VALUES (?,?,?)",
            [(tid, "ok", "done"), (tid, "bad", "failed")],
        )

    db.write(seed)
    try:
        TaskManager()._complete({"task_id": tid, "kind": "safety_noop"})
        row = db.connect().execute("SELECT status FROM tasks WHERE task_id=?", (tid,)).fetchone()
        assert row[0] == "partial"
    finally:
        def cleanup(conn):
            conn.execute("DELETE FROM task_items WHERE task_id=?", (tid,))
            conn.execute("DELETE FROM tasks WHERE task_id=?", (tid,))
        db.write(cleanup)


def test_export_finalizer_persists_partial_status():
    db.init_db()
    suffix = uuid.uuid4().hex
    tid, ex = "task_export_" + suffix, "ex_safety_" + suffix
    now = db.now()
    params = db.jdumps({"export_id": ex, "type": "original"})

    def seed(conn):
        conn.execute(
            "INSERT INTO exports(id,type,scope_json,target,options_json,total,done,failed,status,log_json,created_at,updated_at) "
            "VALUES (?, 'original', '{}', '', '{}', 2, 0, 0, 'running', '[]', ?, ?)",
            (ex, now, now),
        )
        conn.execute(
            "INSERT INTO tasks(task_id,queue,kind,title,params_json,total,done,failed,status,created_at,updated_at) "
            "VALUES (?, 'export', 'export_run', 'safety', ?, 2, 1, 1, 'running', ?, ?)",
            (tid, params, now, now),
        )
        conn.executemany(
            "INSERT INTO task_items(task_id,item_key,status) VALUES (?,?,?)",
            [(tid, "ok", "done"), (tid, "bad", "failed")],
        )

    db.write(seed)
    try:
        exporter._finalize_export({"task_id": tid, "params_json": params})
        row = db.connect().execute(
            "SELECT status,done,failed FROM exports WHERE id=?", (ex,),
        ).fetchone()
        assert tuple(row) == ("partial", 1, 1)
    finally:
        def cleanup(conn):
            conn.execute("DELETE FROM task_items WHERE task_id=?", (tid,))
            conn.execute("DELETE FROM tasks WHERE task_id=?", (tid,))
        db.write(cleanup)
        db.write(lambda conn: conn.execute("DELETE FROM exports WHERE id=?", (ex,)))


def test_export_log_append_is_transactional_under_concurrency():
    db.init_db()
    ex = "ex_log_" + uuid.uuid4().hex
    now = db.now()
    db.write(lambda conn: conn.execute(
        "INSERT INTO exports(id,type,scope_json,target,options_json,total,done,failed,status,log_json,created_at,updated_at) "
        "VALUES (?, 'original', '{}', '', '{}', 80, 0, 0, 'running', '[]', ?, ?)",
        (ex, now, now),
    ))
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i: exporter._log(ex, {"i": i}), range(80)))
        row = db.connect().execute("SELECT log_json FROM exports WHERE id=?", (ex,)).fetchone()
        log = json.loads(row[0])
        assert len(log) == 80
        assert {x["i"] for x in log} == set(range(80))
    finally:
        db.write(lambda conn: conn.execute("DELETE FROM exports WHERE id=?", (ex,)))


def test_export_api_rejects_regular_file_target(tmp_path):
    from app.main import app

    target = tmp_path / "not-a-folder"
    target.write_text("sentinel", encoding="utf-8")
    with TestClient(app) as client:
        response = client.post("/api/export", json={
            "type": "original", "asset_ids": ["does-not-matter"],
            "target": str(target), "options": {},
        })
    assert response.status_code == 400
    assert "必须是文件夹" in response.json()["detail"]
    assert target.read_text(encoding="utf-8") == "sentinel"


def test_ai_export_api_is_not_exposed(tmp_path):
    from app.main import app

    target = tmp_path / "not-a-folder-ai"
    target.write_text("sentinel", encoding="utf-8")
    with TestClient(app) as client:
        response = client.post("/api/ai_export", json={
            "type": "original", "target": str(target), "keywords": "anything",
        })
    assert response.status_code == 404
    assert target.read_text(encoding="utf-8") == "sentinel"


def test_export_api_rejects_missing_or_unknown_type_before_queueing(tmp_path):
    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as client:
        for payload in ({"target": str(tmp_path)}, {"type": "overwrite", "target": str(tmp_path)}):
            response = client.post("/api/export", json=payload)
            assert response.status_code == 400
            assert "不支持" in response.json()["detail"]


def test_task_api_rejects_unknown_action_instead_of_500():
    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/task/missing/explode")
    assert response.status_code == 400
    assert "pause" in response.json()["detail"]
