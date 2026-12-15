"""Local semantic maintenance is automatic, incremental and cancellable."""
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, tasks
from app.core import assets, folders, semantic, semantic_service as service
from app.routers.semantic import router
from app.tests.test_semantic_service import _one_click_cfg, _select_embedding


@pytest.fixture
def library(tmp_path, request):
    # Older TestClient fixtures can leave the scheduler on a different DB.
    # Stop it before rebinding the clock/DB and restore it after fixture teardown.
    if service._AUTO_THREAD and service._AUTO_THREAD.is_alive():
        service.stop_auto_index()
        request.addfinalizer(service.start_auto_index)
    monkeypatch = request.getfixturevalue('monkeypatch')
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'library.sqlite'))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.embedding_model = 'local-text'
    cfg.embedding_base_url = 'http://127.0.0.1:11434/v1'
    cfg.embedding_provider = 'local'
    cfg.semantic_search_enabled = True
    monkeypatch.setattr(service, 'get_cfg', lambda: cfg)
    monkeypatch.setattr(service, '_AUTO_WAKE', __import__('threading').Event())
    calls = []
    def embedder(*args, **kwargs):
        def run(texts):
            if kwargs.get('checkpoint'):
                kwargs['checkpoint']()
            calls.append(texts)
            return {'ok': True, 'model': cfg.embedding_model, 'vectors': [[1., 0.] for _ in texts]}
        return run
    monkeypatch.setattr(service, '_embedder', embedder)
    yield cfg, calls
    db.close_local()


def add(name, *, folder='folder'):
    fid = folders.ensure('vol', folder)
    return assets.upsert('vol', fid, f'{folder}/{name}.mov', f'{name}.mov', 'video', 1, 1)


def finish(task_id):
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone())
    items = db.connect().execute('SELECT item_key FROM task_items WHERE task_id=?', (task_id,)).fetchall()
    for row in items:
        service._handle_index_batch(task, row[0])
    db.write(lambda conn: conn.execute("UPDATE tasks SET status='done' WHERE task_id=?", (task_id,)))
    return task


def test_existing_library_and_later_dirty_assets_are_filled_without_manual_index(library):
    cfg, calls = library
    old = add('old'); later = add('later')
    hidden = add('private', folder='hidden')
    folders.set_meta(assets.get(hidden)['folder_id'], hidden=1)
    first = service.auto_index_tick()
    assert first['count'] == 2
    task = finish(first['task_id'])
    assert json.loads(task['params_json'])['automatic'] is True
    assert len(calls) == 1 and service.status()['complete']
    assert service.auto_index_tick()['state'] == 'ready'
    assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 1
    assets.set_fields(old, note='new meaning')
    # Existing metadata hooks mark a revision and dirty bit; unchanged rows stay clean.
    second = service.auto_index_tick()
    assert second['count'] == 1
    finish(second['task_id'])
    assert len(calls) == 2 and 'new meaning' in calls[-1][0]
    assert not db.connect().execute('SELECT 1 FROM asset_embedding_dirty').fetchone()
    assert service.status()['indexed'] == 2 and assets.get(later)


def test_simultaneous_passes_share_one_task(library):
    add('one')
    def tick():
        try:
            return service.auto_index_tick()
        finally:
            db.close_local()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: tick(), range(4)))
    assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 1


def test_disable_stops_auto_queue_keeps_vectors_and_manual_tasks(library):
    cfg, calls = library
    first = add('first')
    queued = service.auto_index_tick(); finish(queued['task_id'])
    add('next')
    queued = service.auto_index_tick()
    manual = service.start_index([first])
    cfg.semantic_search_enabled = False
    service.settings_changed()
    assert tasks.detail(queued['task_id'])['status'] == 'cancelled'
    assert tasks.detail(manual['task_id'])['status'] == 'pending'
    assert service.auto_index_tick()['state'] == 'off'
    assert service.status()['indexed'] == 1 and len(calls) == 1
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (queued['task_id'],)).fetchone())
    with pytest.raises(tasks.TaskInterrupted):
        service._handle_index_batch(task, json.dumps([first]))
    assert len(calls) == 1
    cfg.semantic_search_enabled = True
    # An existing explicit task can finish before automatic work continues.
    finish(manual['task_id'])
    assert service.auto_index_tick()['state'] == 'indexing'


@pytest.mark.parametrize('endpoint', ['https://api.example.test/v1', 'http://192.168.1.20:11434/v1', 'http://localhost.evil.test/v1'])
def test_remote_enable_never_probes_or_sends_and_explicit_index_remains(library, monkeypatch, endpoint):
    cfg, calls = library
    add('private-note')
    _select_embedding(cfg, base_url=endpoint)
    cfg.semantic_search_enabled = False
    monkeypatch.setattr(service, '_test_profile', lambda *a, **k: pytest.fail('remote probe'))
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        result = client.post('/api/semantic/enable')
        assert result.status_code == 200, result.text
        assert result.json()['auto_index']['state'] == 'remote_blocked'
        current = client.get('/api/semantic/status').json()
        assert current['enabled'] is True and current['auto_index']['state'] == 'remote_blocked'
        assert service.auto_index_tick()['state'] == 'remote_blocked'
        assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 0
        explicit = client.post('/api/semantic/index', json={})
        assert explicit.status_code == 200 and explicit.json()['count'] == 1
    assert not calls
    assert tasks.detail(explicit.json()['task_id'])['params']['automatic'] is False


def test_model_switch_cancels_only_auto_and_waits_before_repeating_failures(library):
    cfg, calls = library
    add('one')
    queued = service.auto_index_tick()
    _select_embedding(cfg, model='local-text-v2')
    replaced = service.auto_index_tick()
    assert replaced['task_id'] != queued['task_id']
    assert tasks.detail(queued['task_id'])['status'] == 'cancelled'
    db.write(lambda conn: conn.execute("UPDATE tasks SET status='failed',updated_at=? WHERE task_id=?", (time.time(), replaced['task_id'])))
    assert service.auto_index_tick()['state'] == 'retry_wait'
    assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 2
    db.write(lambda conn: conn.execute('UPDATE tasks SET updated_at=0 WHERE task_id=?', (replaced['task_id'],)))
    assert service.auto_index_tick()['state'] == 'indexing'


def test_disable_during_setup_does_not_reenable_or_save_model(library, monkeypatch):
    cfg, _ = library
    cfg.semantic_search_enabled = False
    queued = tasks.create_task('text', service.SETUP_TASK_KIND, 'prepare', ['model'], params={'automatic': True})
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (queued,)).fetchone())
    monkeypatch.setattr(service, '_pull_local_model', lambda *a: pytest.fail('disabled setup must not download'))
    with pytest.raises(tasks.TaskInterrupted):
        service._handle_setup(task, 'model')
    assert cfg.semantic_search_enabled is False
    assert tasks.detail(queued)['status'] == 'cancelled'


def test_real_embedder_checks_each_subrequest_and_does_not_follow_redirects(library, monkeypatch):
    # Exercise the actual request wrapper, not the fixture's fake embedder.
    import importlib.util
    spec = importlib.util.spec_from_file_location('semantic_service_request_test', service.__file__)
    actual = importlib.util.module_from_spec(spec); spec.loader.exec_module(actual)
    cfg, _ = library
    fixed = service.connections.config_for('embedding', cfg=cfg)
    sent = []
    monkeypatch.setattr(actual, '_foreground_ai_running', lambda: False)
    def request(url, **kwargs):
        sent.append(kwargs)
        assert kwargs['allow_redirects'] is False
        cfg.semantic_search_enabled = False
        return type('Response', (), {'status_code': 200, 'json': lambda self: {'data': [{'index': i, 'embedding': [1, 0]} for i in range(len(kwargs['json']['input']))]}})()
    monkeypatch.setattr(actual.requests, 'post', request)
    def guard():
        if not cfg.semantic_search_enabled:
            raise tasks.TaskInterrupted('disabled')
    run = actual._embedder(fixed, checkpoint=guard)
    with pytest.raises(tasks.TaskInterrupted):
        run(['metadata'] * (actual.embeddings.DEFAULT_BATCH_SIZE + 1))
    assert len(sent) == 1


def test_background_scheduler_wakes_when_enabled_without_status_polling(library, monkeypatch):
    cfg, _ = library
    add('existing')
    cfg.semantic_search_enabled = False
    service._profile(cfg)
    monkeypatch.setattr(service, 'AUTO_INDEX_INTERVAL', 0.02)
    service.start_auto_index()
    try:
        time.sleep(0.04)
        assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 0
        cfg.semantic_search_enabled = True
        service.settings_changed()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not db.connect().execute('SELECT 1 FROM tasks').fetchone():
            time.sleep(0.01)
        task = db.connect().execute('SELECT task_id FROM tasks').fetchone()
        assert task is not None
        finish(task['task_id'])
        add('newly-imported')
        while time.monotonic() < deadline and db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] < 2:
            time.sleep(0.01)
        assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 2
        cfg.semantic_search_enabled = False
        service.settings_changed()
        assert not db.connect().execute("SELECT 1 FROM tasks WHERE status='pending'").fetchone()
    finally:
        service.stop_auto_index()
    assert not service._AUTO_THREAD.is_alive()


def test_model_download_stream_closes_when_disabled(library, monkeypatch):
    cfg, _ = library
    closed = []
    monkeypatch.setattr(service, '_ensure_ollama_running', lambda: True)
    class Response:
        status_code = 200
        def iter_lines(self):
            yield b'{"status":"downloading"}'
            cfg.semantic_search_enabled = False
            yield b'{"status":"downloading"}'
            pytest.fail('download should stop at next checkpoint')
        def close(self):
            closed.append(True)
    def request(_url, **kwargs):
        assert kwargs['stream'] and kwargs['json']['stream']
        assert kwargs['timeout'][1] <= 30
        return Response()
    monkeypatch.setattr(service.requests, 'post', request)
    def guard():
        if not cfg.semantic_search_enabled:
            raise tasks.TaskInterrupted('disabled')
    with pytest.raises(tasks.TaskInterrupted):
        service._pull_local_model('local-text', checkpoint=guard)
    assert closed == [True]


@pytest.mark.parametrize('action', ['pause', 'cancel', 'disable'])
def test_setup_interrupted_during_model_test_cannot_save_or_start_index(tmp_path, monkeypatch, action):
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'prepare.sqlite'))
    db.init_db()
    cfg = _one_click_cfg(tmp_path)
    cfg.semantic_search_enabled = True
    monkeypatch.setattr(service, 'get_cfg', lambda: cfg)
    tid = tasks.create_task('text', service.SETUP_TASK_KIND, 'prepare', ['local-text'], params={'automatic': True})
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    monkeypatch.setattr(service, '_installed_ollama_embedding_model', lambda: 'local-text')
    monkeypatch.setattr(service, 'ensure_index', lambda **kwargs: pytest.fail('interrupted setup must not start indexing'))
    def tested(profile, **kwargs):
        if action == 'pause':
            tasks.pause_task(tid)
        elif action == 'cancel':
            tasks.cancel_task(tid)
        else:
            cfg.semantic_search_enabled = False
            service.settings_changed()
        return {'ok': True, 'model': profile['model']}
    monkeypatch.setattr(service, '_test_profile', tested)
    try:
        with pytest.raises(tasks.TaskInterrupted):
            service._handle_setup(task, 'local-text')
        assert not cfg.model_routes.get('embedding')
        assert not cfg.embedding_model
        assert tasks.detail(tid)['status'] == ('paused' if action == 'pause' else 'cancelled')
        assert db.connect().execute('SELECT count(*) FROM tasks').fetchone()[0] == 1
    finally:
        db.close_local()
