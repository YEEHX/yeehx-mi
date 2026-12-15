"""Isolated recovery/cancellation regressions: no app startup, real data or AI calls."""
from __future__ import annotations

import errno
import importlib.util
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from app import db as schema_db

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def isolated(tmp_path):
    lock, local, connections = threading.RLock(), threading.local(), []
    path = tmp_path / "isolated.sqlite"

    def connect():
        if not getattr(local, "conn", None):
            local.conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
            local.conn.row_factory = sqlite3.Row
            connections.append(local.conn)
        return local.conn

    connect().executescript(schema_db.SCHEMA)

    def write(fn):
        with lock:
            try:
                value = fn(connect())
                connect().commit()
                return value
            except Exception:
                connect().rollback()
                raise

    database = SimpleNamespace(connect=connect, write=write, now=time.time,
                               jdumps=json.dumps, jloads=lambda value, default=None: json.loads(value) if value else default,
                               init_db=lambda: None)
    manager = _load("isolated_manager", ROOT / "tasks" / "manager.py")
    manager.db = database
    manager._workers = lambda _: 1
    exporter = _load("isolated_exporter", ROOT / "export" / "exporter.py")
    exporter.db, exporter.tasks = database, manager
    exporter.thumbnails = SimpleNamespace(effective_lut=lambda _: None, lut_filter_for=lambda _: None)
    yield manager, exporter, database
    for connection in connections:
        connection.close()


def _task(module, kind="work", items=None, queue="text"):
    tid = module.create_task(queue, kind, "isolated", items or ["item"])
    return tid, dict(module.db.connect().execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone())


def test_cancel_remains_busy_until_running_handler_really_exits(isolated):
    module, _, _ = isolated
    entered, release = threading.Event(), threading.Event()
    module.register("work", lambda *_: (entered.set(), release.wait(3)))
    tid, task = _task(module)
    thread = threading.Thread(target=module.MANAGER._run_task, args=(task,))
    thread.start()
    try:
        assert entered.wait(2)
        assert module.cancel_task(tid)
        assert module.detail(tid)["status"] == "cancelling"
        assert module.busy()
        assert not module.resume_task(tid)
        with pytest.raises(RuntimeError, match="尚未结束"):
            with module.idle_guard():
                pytest.fail("maintenance entered while worker was writing")
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert module.detail(tid)["status"] == "cancelled"
    assert not module.busy()


def test_global_ai_pause_does_not_hide_cancellation(isolated):
    module, _, _ = isolated
    module.register("work", lambda *_: pytest.fail("AI handler must stay paused"))
    module.pause_ai()
    tid, task = _task(module, queue="ai")
    thread = threading.Thread(target=module.MANAGER._run_task, args=(task,))
    thread.start()
    deadline = time.monotonic() + 2
    while not module.detail(tid)["worker_active"] and time.monotonic() < deadline:
        time.sleep(.005)
    module.cancel_task(tid)
    thread.join(2)
    assert not thread.is_alive()
    assert module.detail(tid)["status"] == "cancelled"


def test_cancelled_stale_pump_selection_cannot_restart(isolated):
    module, _, _ = isolated
    module.register("work", lambda *_: pytest.fail("cancelled task restarted"))
    tid, stale = _task(module)
    module.cancel_task(tid)
    module.MANAGER._run_task(stale)
    assert module.detail(tid)["status"] == "cancelled"


def test_checkpoint_keeps_interrupted_item_for_resume(isolated):
    module, _, database = isolated
    tid, task = _task(module)

    def handler(*_):
        module.pause_task(tid)
        module.checkpoint(tid)

    module.register("work", handler)
    module.MANAGER._run_task(task)
    assert module.detail(tid)["status"] == "paused"
    assert database.connect().execute("SELECT status FROM task_items WHERE task_id=?", (tid,)).fetchone()[0] == "pending"
    module.register("work", lambda *_: None)
    assert module.resume_task(tid)
    module.MANAGER._run_task(task)
    assert module.detail(tid)["status"] == "done"
    assert any(row["task_id"] == tid for row in module.snapshot()["completed"])


def test_late_pause_cannot_be_overwritten_by_remaining_items(isolated, monkeypatch):
    module, _, _ = isolated
    module.register('work', lambda *_: pytest.fail('stopped worker should not execute'))
    tid, task = _task(module)
    module.MANAGER._stop.set()
    original = module.MANAGER._task_status
    injected = []
    def status(identifier):
        value = original(identifier)
        if value == 'running' and not injected:
            injected.append(True)
            module.pause_task(identifier)
        return value
    monkeypatch.setattr(module.MANAGER, '_task_status', status)
    module.MANAGER._run_task(task)
    assert module.detail(tid)['status'] == 'paused'


def test_idempotent_followup_does_not_duplicate_completed_task(isolated):
    module, _, database = isolated
    kwargs = dict(queue="ai", kind="work", title="followup", items=["a"], idempotency_key="parent:ai")
    tid = module.create_task(**kwargs)
    module.MANAGER._set_status(tid, "done")
    assert module.create_task(**kwargs) == tid
    assert module.detail(tid)["status"] == "done"
    assert database.connect().execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


def test_idle_guard_blocks_new_task_admission(isolated):
    module, _, _ = isolated
    requested, created = threading.Event(), threading.Event()

    def submit():
        requested.set()
        _task(module)
        created.set()

    with module.idle_guard():
        thread = threading.Thread(target=submit)
        thread.start()
        assert requested.wait(1)
        assert not created.wait(.05)
    thread.join(2)
    assert created.is_set()


def test_parent_retry_only_appends_new_children(isolated):
    module, _, database = isolated
    kwargs = dict(queue="ai", kind="work", title="followup", idempotency_key="parent:ai")
    tid = module.create_task(items=["old"], **kwargs)
    module.MANAGER._mark_item(tid, "old", "done")
    module.MANAGER._set_status(tid, "done")
    assert module.create_task(items=["old", "new"], **kwargs) == tid
    rows = dict(database.connect().execute("SELECT item_key,status FROM task_items WHERE task_id=?", (tid,)).fetchall())
    assert rows == {"old": "done", "new": "pending"}
    assert module.detail(tid)["total"] == 2
    assert module.detail(tid)["status"] == "pending"


def _export_options(database, ex="export-test"):
    now = time.time()
    database.write(lambda conn: conn.execute(
        "INSERT INTO exports(id,type,scope_json,target,options_json,total,done,failed,status,log_json,created_at,updated_at) "
        "VALUES (?, 'original', '{}', '', '{}', 1, 0, 0, 'pending', '[]', ?, ?)", (ex, now, now)))
    return {"_export_id": ex, "_item_key": "asset", "conflict": "rename"}


def test_crash_after_output_commit_reuses_journaled_file(isolated, tmp_path):
    _, exporter, database = isolated
    options = _export_options(database)
    src, out = tmp_path / "source.mov", tmp_path / "out.mov"
    src.write_bytes(b"original-content")
    copies = []

    def produce(path):
        copies.append(path)
        exporter._copy_complete(src, path)

    first = exporter._write_output(out, options, src, "copy", produce)
    second = exporter._write_output(out, options, src, "copy", produce)
    assert first == second == out
    assert len(copies) == 1
    assert out.read_bytes() == src.read_bytes()
    assert not list(tmp_path.glob(".miying-export-*"))


def test_render_failure_never_publishes_final_filename(isolated, tmp_path):
    _, exporter, _ = isolated

    def broken(path):
        path.write_bytes(b"half-a-video")
        assert not (tmp_path / "out.mp4").exists()
        raise RuntimeError("render failed")

    with pytest.raises(RuntimeError, match="render failed"):
        exporter._write_output(tmp_path / "out.mp4", {}, None, "render", broken)
    assert not (tmp_path / "out.mp4").exists()
    assert not list(tmp_path.glob(".miying-export-*"))


def test_atomic_publish_never_overwrites_external_race(isolated, tmp_path):
    _, exporter, _ = isolated
    target = tmp_path / "out.jpg"

    def external_race(staging):
        staging.write_bytes(b"ours")
        target.write_bytes(b"other-app")

    with pytest.raises(RuntimeError, match="其他程序占用"):
        exporter._write_output(target, {}, None, "race", external_race)
    assert target.read_bytes() == b"other-app"


def test_atomic_publish_supports_no_hardlink_filesystems(isolated, tmp_path, monkeypatch):
    _, exporter, _ = isolated
    staging, destination = tmp_path / "staging", tmp_path / "destination"
    staging.write_bytes(b"complete")

    def no_links(*_):
        raise OSError(errno.EOPNOTSUPP, "no hardlinks")

    monkeypatch.setattr(exporter.os, "link", no_links)
    exporter._publish_file(staging, destination)
    assert destination.read_bytes() == b"complete"
    staging.write_bytes(b"another")
    with pytest.raises(FileExistsError):
        exporter._publish_file(staging, destination)
    assert destination.read_bytes() == b"complete"


def test_lut_failure_is_explicit_and_does_not_copy_original(isolated, tmp_path):
    _, exporter, _ = isolated
    source = tmp_path / "src.mp4"
    source.write_bytes(b"source")
    target = tmp_path / "target"
    target.mkdir()
    exporter.thumbnails.effective_lut = lambda _: "example"
    exporter.thumbnails.lut_filter_for = lambda _: "lut3d=example"
    exporter._ffmpeg_burn = lambda *_: False
    asset = {"name": "src.mp4", "kind": "video", "facts": {}, "mtime": 0}
    with pytest.raises(RuntimeError, match="烧录失败"):
        exporter._export_original(asset, source, target, {"burn_lut": True})
    assert list(target.iterdir()) == []


@pytest.fixture
def mcp_module(monkeypatch, tmp_path):
    fake = ModuleType("fastmcp")
    fake.FastMCP = lambda *_: SimpleNamespace(tool=lambda: (lambda function: function))
    monkeypatch.setitem(sys.modules, "fastmcp", fake)
    module = _load("isolated_mcp", ROOT / "mcp_server.py")
    module.MCP_OUT = tmp_path / "mcp"
    module.PREVIEW_DIR = module.MCP_OUT / "preview"
    module.PROXY_DIR = module.MCP_OUT / "proxy"
    module.ensure_app = lambda: {}
    module._agent_asset = lambda _: {}
    module._post = lambda *_: {"ok": True, "task_id": "task-test", "count": 1}
    return module


@pytest.mark.parametrize("status,label", [("failed", "导出失败"), ("partial", "导出部分成功"),
                                          ("cancelled", "导出已取消"), ("done", "导出完成")])
def test_mcp_reports_durable_terminal_outcome(mcp_module, tmp_path, status, label):
    row = {"task_id": "task-test", "status": status, "done": 0 if status == "failed" else 1, "failed": 1 if status == "failed" else 0}
    observed = []

    def get(path, **_):
        observed.append(path)
        return SimpleNamespace(json=lambda: row)

    mcp_module._get = get
    result = mcp_module.miying_export(str(tmp_path), "asset")
    assert result.startswith(label)
    assert observed == ["/api/task/task-test"]


def test_mcp_missing_task_does_not_claim_success(mcp_module, tmp_path):
    mcp_module._get = lambda *_args, **_kwargs: SimpleNamespace(json=lambda: {})
    result = mcp_module.miying_export(str(tmp_path), "asset")
    assert "无法确认" in result
    assert "导出完成" not in result


def test_mcp_proxy_concurrent_requests_share_validated_result(mcp_module, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"original")
    transcodes = []

    def fake_run(command, **_):
        if "-frames:v" not in command:
            transcodes.append(command)
            Path(command[-1]).write_bytes(b"complete-video")
        return SimpleNamespace(returncode=0)

    mcp_module.subprocess = SimpleNamespace(run=fake_run, SubprocessError=RuntimeError)
    mcp_module._ffmpeg = lambda: "fake-ffmpeg"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(lambda _: mcp_module._get_proxy("asset", source), range(2)))
    assert outputs[0] == outputs[1]
    assert len(transcodes) == 1
    # An externally truncated proxy fails the receipt check and is regenerated.
    outputs[0].write_bytes(b"broken")
    mcp_module._get_proxy("asset", source)
    assert len(transcodes) == 2
    assert outputs[0].read_bytes() == b"complete-video"


def test_proxy_failed_validation_never_becomes_sendable(mcp_module, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"original")

    def fake_run(command, **_):
        Path(command[-1]).write_bytes(b"partial")
        return SimpleNamespace(returncode=0)

    mcp_module.subprocess = SimpleNamespace(run=fake_run)
    mcp_module._ffmpeg = lambda: "fake-ffmpeg"
    mcp_module._validate_proxy = lambda _: False
    with pytest.raises(RuntimeError, match="校验失败"):
        mcp_module._get_proxy("asset", source)
    assert not list(mcp_module.PROXY_DIR.glob("*.mp4"))
    assert not list(mcp_module.PROXY_DIR.glob("*.json"))
