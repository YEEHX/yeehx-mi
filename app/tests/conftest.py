"""冒烟测试环境：mock AI、独立数据目录，绝不碰真实 out/。
必须在任何 app 模块导入前设好环境变量（pytest 会先加载 conftest）。"""
import os
import tempfile
from pathlib import Path

import pytest

os.environ["YEEHX_MOCK"] = "1"
_tmp = tempfile.mkdtemp(prefix="miying_test_")
os.environ["YEEHX_OUT"] = _tmp
os.environ["YEEHX_DB"] = str(Path(_tmp) / "test.sqlite")
# 「存到桌面」类接口统一改写到假桌面——测试绝不写真实桌面
os.environ["YEEHX_DESKTOP"] = str(Path(_tmp) / "desktop")
# 3-1/3-3 白名单只放行 /Volumes 和用户目录；测试素材在系统临时目录里，显式加白
os.environ["YEEHX_FS_ROOTS"] = os.pathsep.join(dict.fromkeys(
    [tempfile.gettempdir(), "/tmp", "/private/var/folders", "/private/tmp"]))


@pytest.fixture
def isolated_job_modules(tmp_path):
    """Run durable job tests against their own real DB and task manager.

    A suite-level TestClient may already have started the application's pumps.
    Rebinding global app.db/config or leaving deliberately paused jobs in that
    shared database would race those pumps and block unrelated maintenance tests.
    Only these separately loaded module instances use the per-test database.
    """
    import importlib.util
    import threading
    from types import SimpleNamespace

    root = Path(__file__).resolve().parents[1]
    instances = []

    def load(path):
        spec = importlib.util.spec_from_file_location(f"isolated_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def create(job_module):
        out = tmp_path / f"job-state-{len(instances)}"
        out.mkdir()
        cfg = SimpleNamespace(out_dir=out, db_path=out / "test.sqlite")
        database = load(root / "db.py")
        database._db_path = lambda: cfg.db_path
        database.get_cfg = lambda: cfg
        connect = database.connect
        connections, lock = [], threading.Lock()

        def tracked_connect():
            connection = connect()
            with lock:
                if connection not in connections:
                    connections.append(connection)
            return connection

        database.connect = tracked_connect
        database.init_db()
        manager = load(root / "tasks" / "manager.py")
        manager.db = database
        manager._workers = lambda _: 1
        jobs = load(Path(job_module.__file__))
        jobs.db, jobs.tasks = database, manager
        jobs.get_cfg = lambda: cfg
        jobs.register()
        instances.append((manager, jobs, connections))
        return database, manager, jobs

    yield create
    for manager, jobs, connections in instances:
        manager.MANAGER.stop()
        for thread in manager.MANAGER._threads:
            thread.join(2)
            assert not thread.is_alive(), "isolated job worker did not stop"
        assert not manager.MANAGER._active, "isolated job left an active worker"
        if hasattr(jobs, "IMAGES"):
            jobs.IMAGES.clear()
        for connection in connections:
            connection.close()


@pytest.fixture
def identifiable_test_volume(monkeypatch, tmp_path_factory):
    """Give the temporary test disk a stable ID when the OS exposes none.

    Rename and removal tests require a verifiable mount. On CI hosts with
    neither DiskArbitration nor a Windows GUID, production deliberately
    refuses to transfer annotations or drop records on a fingerprint alone.
    Unknown-identity behavior is covered separately in test_source_consistency.
    """
    from app.core import volumes
    mount = volumes.find_mount_point(tmp_path_factory.getbasetemp().resolve())
    original = volumes._volume_uuid
    if not original(mount):
        monkeypatch.setattr(volumes, "_volume_uuid", lambda p: (
            "test-temp-volume" if p == mount else original(p)
        ))
