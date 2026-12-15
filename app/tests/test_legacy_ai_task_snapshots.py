"""Released task rows without immutable credentials must not use today's route."""
import json

import pytest
from PIL import Image

from app import config, db, tasks
from app.ai import connections
from app.core import assets, folders, volumes
from app.scan import tagging, scanner


@pytest.fixture
def asset(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'legacy-task.sqlite'))
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path / 'out'))
    cfg = config.Config({}, tmp_path)
    cfg.save_model_settings({'connections': [{'id': 'saved', 'name': '已保存打标连接',
        'provider': 'local', 'base_url': 'http://127.0.0.1:1234/v1', 'api_key': 'fixed-key',
        'model': 'saved-vision', 'models': ['saved-vision', 'changed-vision'], 'models_source': 'fetched'}],
        'model_routes': {'tagging': {'connection_id': 'saved', 'model': 'saved-vision'}}})
    monkeypatch.setattr(config, '_CFG', cfg)
    db.init_db()
    source = tmp_path / 'frame.jpg'
    Image.new('RGB', (160, 120), 'gold').save(source)
    fid = folders.ensure('legacy-vol', '')
    aid = assets.upsert('legacy-vol', fid, source.name, source.name, 'photo',
                        source.stat().st_size, source.stat().st_mtime)
    monkeypatch.setattr(volumes, 'abspath', lambda _: source)
    yield aid, cfg
    db.close_local()


@pytest.mark.parametrize('legacy_params', [{}, {'model': 'old-unverifiable'}, {'ai_snapshot': {}}])
def test_persisted_legacy_tag_task_fails_before_any_source_or_ai_read(asset, monkeypatch, legacy_params):
    aid, _ = asset
    # Literal released row: bypass modern create_task, which adds a snapshot.
    db.write(lambda conn: conn.execute("INSERT INTO tasks(task_id,queue,kind,params_json,status) VALUES ('old','ai','fine_tag',?,'pending')",
                                      (json.dumps(legacy_params),)))
    old = dict(db.connect().execute("SELECT * FROM tasks WHERE task_id='old'").fetchone())
    monkeypatch.setattr(tagging, '_run_ai', lambda *_: pytest.fail('old task must not decode or call AI'))
    with pytest.raises(RuntimeError, match='旧打标任务缺少模型快照.*重新创建'):
        tagging._h_fine_tag(old, aid)
    assert assets.get(aid)['status'] == 'failed'
    assert json.loads(db.connect().execute("SELECT params_json FROM tasks WHERE task_id='old'").fetchone()[0]) == legacy_params


def test_new_tag_task_keeps_its_saved_route_after_settings_change(asset, monkeypatch):
    aid, cfg = asset
    tid = tasks.create_task('ai', 'fine_tag', '测试新任务', [aid])
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    connections.save_settings({'routes': {'tagging': {'connection_id': 'saved', 'model': 'changed-vision'}}})
    seen = []
    def run(_):
        fixed = tagging._TASK_CONFIG.get()
        seen.append((fixed.model, fixed.base_url, fixed.api_key))
        return {'description': 'test'}, {}
    monkeypatch.setattr(tagging, '_run_ai', run)
    monkeypatch.setattr(tagging, '_apply_ai_result', lambda *_: None)
    tagging._h_fine_tag(task, aid)
    assert seen == [('saved-vision', 'http://127.0.0.1:1234/v1', 'fixed-key')]
    assert assets.get(aid)['status'] == 'tagged'
    assert 'fixed-key' not in task['params_json']


def test_independent_tagging_uses_saved_route_instead_of_legacy_global_model(asset, monkeypatch):
    aid, cfg = asset
    cfg.save_model_settings({'local_model': 'unrelated-legacy-vision'})
    monkeypatch.setattr(tagging.metadata, 'read_metadata', lambda _: {})
    seen = []
    def model(images, hint, camera, fixed, **kwargs):
        seen.append((fixed.model, fixed.base_url))
        return {'ok': True, 'json': {'描述': '测试记录'}}
    monkeypatch.setattr(tagging.vision, 'tag_images', model)
    tagging._run_ai(assets.get(aid))
    assert seen == [('saved-vision', 'http://127.0.0.1:1234/v1')]


@pytest.mark.parametrize('kind', ['quick_tree', 'thumb_gen'])
def test_legacy_parent_cannot_create_ai_child_using_current_settings(asset, monkeypatch, kind):
    aid, _ = asset
    params = {'mode': 'full'} if kind == 'quick_tree' else {'next': 'fine'}
    scope = {'volume_id': 'legacy-vol', 'rel_path': ''}
    db.write(lambda conn: conn.execute("INSERT INTO tasks(task_id,queue,kind,params_json,scope_json,status) VALUES ('parent','index',?,?,?,'pending')",
        (kind, db.jdumps(params), db.jdumps(scope))))
    db.write(lambda conn: conn.execute("INSERT INTO task_items VALUES ('parent',?,'done','')", (aid,)))
    parent = dict(db.connect().execute("SELECT * FROM tasks WHERE task_id='parent'").fetchone())
    monkeypatch.setattr(scanner.tasks, 'create_task', lambda *_a, **_k: pytest.fail('must not freeze current settings'))
    handler = scanner._finalize_quick_index if kind == 'quick_tree' else scanner._finalize_thumb_gen
    with pytest.raises(RuntimeError, match='旧扫描任务缺少模型快照.*重新创建'):
        handler(parent)
    assert db.connect().execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1


@pytest.mark.parametrize('kind', ['quick_tree', 'thumb_gen'])
def test_new_parent_preserves_original_snapshot_when_queuing_ai_after_setting_change(asset, kind):
    aid, _ = asset
    scope = {'volume_id': 'legacy-vol', 'rel_path': ''}
    params = {'mode': 'full'} if kind == 'quick_tree' else {'next': 'fine'}
    tid = tasks.create_task('index' if kind == 'quick_tree' else 'thumb', kind, '父任务', [aid],
                            scope=scope, params=params)
    db.write(lambda conn: conn.execute("UPDATE task_items SET status='done' WHERE task_id=?", (tid,)))
    parent = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    expected = db.jloads(parent['params_json'])['ai_snapshot']
    connections.save_settings({'routes': {'tagging': {'connection_id': 'saved', 'model': 'changed-vision'}}})
    handler = scanner._finalize_quick_index if kind == 'quick_tree' else scanner._finalize_thumb_gen
    handler(parent)
    child = db.connect().execute("SELECT params_json FROM tasks WHERE kind='fine_tag'").fetchone()
    assert db.jloads(child[0])['ai_snapshot'] == expected
    assert connections.config_for('tagging', expected).model == 'saved-vision'

