"""Actual semantic entrypoints use saved routes and immutable task connections."""
import json
import os
import hashlib
import stat

import numpy as np
import pytest

from app import config, db
from app.ai import connections, embeddings
from app.core import assets, semantic, semantic_service as service


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'library.sqlite'))
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path / 'out'))
    result = config.Config({'vision': {'embedding_model': 'legacy-embed',
        'embedding_base_url': 'http://127.0.0.1:11434/v1', 'embedding_provider': 'local',
        'embedding_api_key': 'legacy-private-key', 'embedding_timeout': 17}}, tmp_path)
    monkeypatch.setattr(config, '_CFG', result)
    monkeypatch.setattr(service, 'get_cfg', lambda: result)
    db.init_db()
    yield result
    db.close_local()


def saved_rows(cfg):
    connections.public_settings(cfg)
    return json.loads(json.dumps(cfg.connections))


def fake_response(calls):
    class Reply:
        status_code = 200
        def __init__(self, values): self.values = values
        def json(self): return {'data': [{'index': i, 'embedding': [1, 0]}
                                       for i, _ in enumerate(self.values)]}
    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Reply(kwargs['json']['input'])
    return post


def test_existing_embedding_identity_and_vectors_survive_catalog_upgrade(cfg, monkeypatch):
    legacy = embeddings.embedding_profile(cfg)
    identity = embeddings.embedding_profile_id(legacy)
    aid = assets.upsert('vol', 'folder', 'clip.mov', 'clip.mov', 'video', 1, 1)
    semantic.upsert_embeddings([{'asset_id': aid, 'vector': np.array([1, 0], dtype=np.float32)}],
                               model=legacy['model'], profile_hash=identity)
    assert service._profile() == legacy
    assert service.status()['indexed'] == 1
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    result = service.start_index()
    assert result['count'] == 0
    assert result['profile_id'] == identity and calls == []


def test_queued_embedding_keeps_url_key_model_timeout_after_edit_and_restart(cfg, monkeypatch):
    aid = assets.upsert('vol', 'folder', 'clip.mov', 'clip.mov', 'video', 1, 1)
    original = service.start_index([aid])
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (original['task_id'],)).fetchone())
    params = json.loads(task['params_json'])
    assert params['ai_snapshot']['purpose'] == 'embedding'
    assert 'legacy-private-key' not in task['params_json']
    snapshot = cfg.out_dir / 'model_snapshots' / (params['ai_snapshot']['id'] + '.json')
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == snapshot.stem
    if os.name != "nt":
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    rows = saved_rows(cfg)
    row = next(c for c in rows if c['id'] == cfg.model_routes['embedding']['connection_id'])
    row.update(base_url='https://replacement.invalid/v1', provider='api', api_key='new-private-key',
               model='new-embed', models=['new-embed'])
    cfg.save_model_settings({'connections': rows, 'model_routes': {**cfg.model_routes,
        'embedding': {'connection_id': row['id'], 'model': 'new-embed'}}, 'embedding_timeout': 91})
    restarted = config.Config({}, cfg.base_dir)
    monkeypatch.setattr(service, 'get_cfg', lambda: restarted)
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    service._handle_index_batch(task, json.dumps([aid]))
    assert len(calls) == 1
    url, args = calls[0]
    assert url == 'http://127.0.0.1:11434/v1/embeddings'
    assert args['headers']['Authorization'] == 'Bearer legacy-private-key'
    assert args['json']['model'] == 'legacy-embed' and args['timeout'] == 17
    record = db.connect().execute('SELECT model,profile_hash,dimension FROM asset_embeddings WHERE asset_id=?', (aid,)).fetchone()
    assert tuple(record) == ('legacy-embed', original['profile_id'], 2)


def test_legacy_task_without_private_snapshot_stops_without_using_current_key(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    task = {'params_json': json.dumps({'embedding': embeddings.embedding_profile(cfg)})}
    with pytest.raises(RuntimeError, match='缺少完整模型快照'):
        service._handle_index_batch(task, '[]')
    assert calls == []


def test_explicit_old_profile_cannot_borrow_current_connection_credentials(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    wrong = {**service._profile(), 'base_url': 'https://old.invalid/v1', 'provider': 'api'}
    result = service.index_asset_ids([], profile=wrong)
    assert result['ok'] is False and '不一致' in result['error'] and calls == []


def test_unassigned_semantic_search_never_guesses_vision_model(cfg, monkeypatch):
    connections.public_settings(cfg)
    cfg.save_model_settings({'model_routes': {**cfg.model_routes, 'embedding': None},
        'provider': 'api', 'api_base_url': 'https://vision.invalid/v1', 'api_model': 'vision-only'})
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    assert service.hybrid_search('unmatched query')['semantic_degraded'] is True
    with pytest.raises(ValueError, match='尚未配置'):
        service.start_index([])
    monkeypatch.setattr(service, '_installed_ollama_embedding_model', lambda: '')
    monkeypatch.setattr(service, '_ensure_ollama_running', lambda: False)
    assert service.enable_one_click()['state'] == 'needs_ollama'
    assert calls == []


def test_failed_selected_connection_never_replaces_it_with_another_model(cfg, monkeypatch):
    before = service._profile()
    calls = []
    def fail(url, **kwargs):
        calls.append(url)
        raise OSError('local unavailable')
    monkeypatch.setattr(embeddings.requests, 'post', fail)
    monkeypatch.setattr(service, '_installed_ollama_embedding_model',
                        lambda: pytest.fail('must not choose a replacement'))
    result = service.enable_one_click()
    assert result['ok'] is False and result['state'] == 'connection_failed'
    assert service._profile() == before
    assert calls == ['http://127.0.0.1:11434/v1/embeddings']


def test_empty_key_saved_embedding_never_inherits_old_vision_key(cfg, monkeypatch):
    rows = saved_rows(cfg)
    row = next(c for c in rows if c['id'] == cfg.model_routes['embedding']['connection_id'])
    row['api_key'] = ''
    cfg.save_model_settings({'connections': rows, 'local_api_key': 'unrelated-vision-key'})
    fixed = connections.config_for('embedding', cfg=cfg)
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    assert service._embedder(fixed, service._profile(), interactive=True)(['sample'])['ok']
    assert 'Authorization' not in calls[0][1]['headers']


def test_local_preparation_does_not_overwrite_a_new_setting(cfg, monkeypatch):
    cfg.semantic_search_enabled = True
    before = service._profile()
    monkeypatch.setattr(service, '_pull_local_model', lambda _: pytest.fail('must not download'))
    with pytest.raises(RuntimeError, match='保留新选择'):
        service._handle_setup({}, 'qwen3-embedding:0.6b')
    assert service._profile() == before


def test_missing_task_snapshot_cannot_use_current_model(cfg, monkeypatch):
    task_id = service.start_index([])['task_id']
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone())
    snapshot = json.loads(task['params_json'])['ai_snapshot']
    (cfg.out_dir / 'model_snapshots' / (snapshot['id'] + '.json')).unlink()
    calls = []
    monkeypatch.setattr(embeddings.requests, 'post', fake_response(calls))
    with pytest.raises(ValueError, match='快照缺失'):
        service._handle_index_batch(task, '[]')
    assert calls == []


def test_invalid_saved_route_requires_settings_instead_of_local_replacement(cfg, monkeypatch):
    saved_rows(cfg)
    route = {**cfg.model_routes['embedding'], 'model': 'not-saved'}
    cfg.save_model_settings({'model_routes': {**cfg.model_routes, 'embedding': route}})
    monkeypatch.setattr(service, '_installed_ollama_embedding_model',
                        lambda: pytest.fail('invalid choice must not trigger setup'))
    result = service.enable_one_click()
    assert result['ok'] is False and result['state'] == 'needs_settings'
    assert cfg.model_routes['embedding'] == route
