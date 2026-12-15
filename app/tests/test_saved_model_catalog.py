"""Saved-only model choices: no real model network or user configuration writes."""
import copy
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config
from app.ai import connections, embeddings, vision
from app.routers.ai_connections import router


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path / 'out'))
    cfg = config.Config({}, tmp_path)
    cfg.save_model_settings({'connections': [], 'model_routes': {p: None for p in connections.PURPOSES}})
    monkeypatch.setattr(config, '_CFG', cfg)
    monkeypatch.setattr(connections, 'get_cfg', lambda: cfg)
    monkeypatch.setattr(vision, 'list_models', lambda *_: pytest.fail('unexpected network probe'))
    app = FastAPI(); app.include_router(router)
    return cfg, TestClient(app)


def create(catalog):
    cfg, client = catalog
    result = client.post('/api/settings/ai', json={'connections': [{
        'id': 'local1', 'name': '本地验收', 'provider': 'local',
        'base_url': 'http://127.0.0.1:19001/v1', 'api_key': 'fixture-private-token', 'model': ''}],
        'routes': {}})
    assert result.status_code == 200, result.text
    return result.json()


def fetch(catalog, monkeypatch, models=None):
    cfg, client = catalog
    monkeypatch.setattr(vision, 'list_models', lambda c: (True, models or ['vision-a', 'vision-b', 'speech'], ''))
    result = client.post('/api/settings/ai/models', json={'connection_id': 'local1'})
    assert result.status_code == 200 and result.json()['ok'], result.text
    return result.json()['settings']


def assign(catalog, state, model='vision-a'):
    state = copy.deepcopy(state)
    state['connections'][0]['model'] = model
    state['routes']['tagging'] = {'connection_id': 'local1', 'model': model}
    result = catalog[1].post('/api/settings/ai', json=state)
    assert result.status_code == 200, result.text
    return result.json()


def test_saved_models_survive_restart_and_free_form_calls_are_rejected(catalog, monkeypatch):
    cfg, client = catalog
    # A draft connection can neither probe nor select an arbitrary model.
    assert client.post('/api/settings/ai/models', json={'connection': {'id': 'local1'}}).status_code == 400
    assert client.post('/api/settings/ai/test', json={'connection_id': 'local1', 'model': 'invented'}).status_code == 400
    state = create(catalog)
    assert state['connections'][0]['models'] == []
    bad = copy.deepcopy(state); bad['routes']['tagging'] = {'connection_id': 'local1', 'model': 'invented'}
    assert client.post('/api/settings/ai', json=bad).status_code == 400
    bad = copy.deepcopy(state); bad['connections'][0]['models'] = ['invented']
    assert client.post('/api/settings/ai', json=bad).status_code == 400
    called = []
    def listing(c):
        called.append((c.base_url, c.api_key))
        return True, ['vision-a', 'vision-b', 'vision-a'], ''
    monkeypatch.setattr(vision, 'list_models', listing)
    result = client.post('/api/settings/ai/models', json={'connection_id': 'local1', 'revision': state['revision']})
    assert result.status_code == 200 and result.json()['ok']
    assert called == [('http://127.0.0.1:19001/v1', 'fixture-private-token')]
    assert 'fixture-private-token' not in result.text
    state = assign(catalog, result.json()['settings'])
    reopened = config.Config({}, cfg.base_dir)
    assert reopened.connections[0]['models'] == ['vision-a', 'vision-b']
    assert reopened.connections[0]['models_source'] == 'fetched'
    assert reopened.connections[0]['models_updated_at'] > 0
    fixed = connections.config_for('tagging', cfg=reopened)
    assert fixed.model == 'vision-a' and fixed.api_key == 'fixture-private-token'
    assert cfg.model_settings_path.is_file() and not cfg.model_settings_path.is_symlink()
    if os.name != 'nt':
        assert cfg.model_settings_path.stat().st_mode & 0o077 == 0


def test_failed_or_empty_refresh_keeps_saved_list_and_hides_key(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); fetch(catalog, monkeypatch)
    original = cfg.model_settings_path.read_bytes()
    monkeypatch.setattr(vision, 'list_models', lambda _: (False, [], 'failed fixture-private-token'))
    response = client.post('/api/settings/ai/models', json={'connection_id': 'local1'})
    assert response.status_code == 200 and response.json()['ok'] is False
    assert 'fixture-private-token' not in response.text
    assert response.json()['error'] == '连接失败，请检查服务是否启动或地址是否正确'
    assert response.json()['diagnostic'] == 'failed [已隐藏]'
    assert cfg.model_settings_path.read_bytes() == original
    monkeypatch.setattr(vision, 'list_models', lambda _: (True, [], ''))
    response = client.post('/api/settings/ai/models', json={'connection_id': 'local1'})
    assert response.json()['ok'] is False
    assert cfg.model_settings_path.read_bytes() == original


@pytest.mark.parametrize(('error', 'readable'), [
    ('401 Unauthorized Bearer fixture-private-token', '密钥和访问权限'),
    ('HTTPConnectionPool Read timed out', '获取列表超时'),
    ('404 Not Found', '模型列表接口'),
])
def test_failed_model_list_has_readable_status_and_private_diagnostic(catalog, monkeypatch, error, readable):
    cfg, client = catalog
    create(catalog); fetch(catalog, monkeypatch)
    before = cfg.model_settings_path.read_bytes()
    monkeypatch.setattr(vision, 'list_models', lambda _: (False, [], error))
    response = client.post('/api/settings/ai/models', json={'connection_id': 'local1'})
    assert response.status_code == 200
    result = response.json()
    assert readable in result['error']
    assert 'fixture-private-token' not in response.text
    assert result['diagnostic'] and cfg.model_settings_path.read_bytes() == before


def test_partial_route_updates_preserve_other_assignments_and_need_explicit_clear(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); assign(catalog, fetch(catalog, monkeypatch))
    updated = client.post('/api/settings/ai', json={'routes': {'ocr': {'connection_id': 'local1', 'model': 'vision-b'}}})
    assert updated.status_code == 200
    assert updated.json()['routes']['tagging']['model'] == 'vision-a'
    assert updated.json()['routes']['ocr']['model'] == 'vision-b'
    assert client.post('/api/settings/ai', json={'connections': []}).status_code == 400
    assert client.post('/api/settings/ai', json={'connections': [], 'routes': {'tagging': None, 'ocr': None}}).status_code == 200


def test_refresh_retains_referenced_missing_model_until_explicit_removal(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); assign(catalog, fetch(catalog, monkeypatch))
    state = fetch(catalog, monkeypatch, ['vision-b'])
    assert state['connections'][0]['models'] == ['vision-b', 'vision-a']
    assert state['connections'][0]['unlisted_models'] == ['vision-a']
    assert connections.config_for('tagging').model == 'vision-a'
    snapshot = connections.snapshot_for('tagging')
    state['connections'][0]['models'].remove('vision-a')
    state['connections'][0]['model'] = ''
    response = client.post('/api/settings/ai', json=state)
    assert response.status_code == 400 and '未配置' in response.json()['detail']
    state['routes']['tagging'] = None
    assert client.post('/api/settings/ai', json=state).status_code == 200
    with pytest.raises(ValueError, match='尚未配置'):
        connections.snapshot_for('tagging')
    assert connections.config_for('tagging', snapshot).model == 'vision-a'


def test_delete_connection_requires_explicit_unassign_and_never_restores_legacy(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); state = assign(catalog, fetch(catalog, monkeypatch))
    snapshot = connections.snapshot_for('tagging')
    state['connections'] = []
    assert client.post('/api/settings/ai', json=state).status_code == 400
    state['routes']['tagging'] = None
    assert client.post('/api/settings/ai', json=state).status_code == 200
    reopened = config.Config({}, cfg.base_dir)
    assert connections.public_settings(reopened)['connections'] == []
    assert all(r is None for r in reopened.model_routes.values())
    fixed = connections.config_for('tagging', snapshot, cfg=reopened)
    assert fixed.model == 'vision-a' and fixed.api_key == 'fixture-private-token'
    with pytest.raises(ValueError, match='尚未配置'):
        connections.config_for('tagging', cfg=reopened)


def test_old_list_response_cannot_resurrect_deleted_connection(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); state = fetch(catalog, monkeypatch)
    def raced(_):
        connections.save_settings({'connections': [], 'routes': {p: None for p in connections.PURPOSES}})
        return True, ['stale-model'], ''
    monkeypatch.setattr(vision, 'list_models', raced)
    result = client.post('/api/settings/ai/models', json={'connection_id': 'local1'})
    assert result.status_code == 409
    assert cfg.connections == []
    assert client.post('/api/settings/ai', json=state).status_code == 409


def test_endpoint_change_invalidates_catalog_and_requires_unassign(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); state = assign(catalog, fetch(catalog, monkeypatch))
    old = cfg.model_settings_path.read_bytes()
    state['connections'][0]['base_url'] = 'http://127.0.0.1:19002/v1'
    assert client.post('/api/settings/ai', json=state).status_code == 400
    assert cfg.model_settings_path.read_bytes() == old
    state['routes']['tagging'] = None
    response = client.post('/api/settings/ai', json=state)
    assert response.status_code == 200
    assert response.json()['connections'][0]['models'] == []
    assert response.json()['connections'][0]['model'] == ''


def test_legacy_embedding_migration_preserves_profile_and_empty_key_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path / 'out'))
    cfg = config.Config({'vision': {'provider': 'api', 'api_base_url': 'https://example.invalid/v1',
        'api_model': 'existing-vision', 'remote_api_key': 'private-old', 'embedding_base_url': 'http://127.0.0.1:19001/v1',
        'embedding_provider': 'local', 'embedding_model': 'existing-vector', 'embedding_timeout': 41}}, tmp_path)
    monkeypatch.setattr(connections, 'get_cfg', lambda: cfg)
    original = embeddings.embedding_profile(cfg)
    state = connections.public_settings()
    assert all(c['models_source'] == 'imported' for c in state['connections'])
    fixed = connections.config_for('embedding')
    assert embeddings.embedding_profile(fixed) == original
    assert embeddings.embedding_profile_id(embeddings.embedding_profile(fixed)) == embeddings.embedding_profile_id(original)
    # A saved connection whose key is deliberately empty must not borrow a legacy key.
    row = next(c for c in cfg.connections if c['id'] == cfg.model_routes['embedding']['connection_id'])
    row['api_key'] = ''
    fixed = connections.config_for('embedding')
    assert embeddings.resolve_embedding_api_key(fixed) == ''
    snapshot = connections.snapshot_for('embedding')
    cfg.embedding_timeout = 199
    assert connections.config_for('embedding', snapshot).embedding_timeout == 41
    assert 'private-old' not in json.dumps(state)


def test_config_for_rejects_tampered_route_outside_saved_list(catalog, monkeypatch):
    cfg, _ = catalog
    create(catalog); assign(catalog, fetch(catalog, monkeypatch))
    cfg.model_routes['tagging']['model'] = 'not-listed'
    with pytest.raises(ValueError, match='不在保存列表'):
        connections.snapshot_for('tagging')


def test_friendly_labels_survive_refresh_restart_without_changing_call_id(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog)
    state = fetch(catalog, monkeypatch)
    state['connections'][0]['model_labels'] = {'vision-a': '看图主力', 'invented': '不保存'}
    state['routes']['ocr'] = {'connection_id': 'local1', 'model': 'vision-a'}
    response = client.post('/api/settings/ai', json=state)
    assert response.status_code == 200, response.text
    assert response.json()['connections'][0]['model_labels'] == {'vision-a': '看图主力'}
    refreshed = fetch(catalog, monkeypatch, ['vision-a', 'new-model'])
    assert refreshed['connections'][0]['model_labels'] == {'vision-a': '看图主力'}
    reopened = config.Config({}, cfg.base_dir)
    assert reopened.connections[0]['model_labels']['vision-a'] == '看图主力'
    assert connections.config_for('ocr', cfg=reopened).model == 'vision-a'
    assert reopened.connections[0]['api_key'] == 'fixture-private-token'


def test_imported_placeholder_names_are_renamed_without_losing_assignments(catalog):
    cfg, client = catalog
    rows = [{'id':'imported_local','name':'原有本地连接','provider':'local',
        'base_url':'http://127.0.0.1:11434/v1','api_key':'private','model':'model-a','models':['model-a']}]
    routes = {p: {'connection_id':'imported_local','model':'model-a'} for p in connections.PURPOSES}
    cfg.save_model_settings({'connections':rows,'model_routes':routes})
    public = connections.public_settings(cfg)
    assert public['connections'][0]['name'] == '本机 Ollama'
    assert public['routes'] == routes
    assert cfg.connections[0]['api_key'] == 'private'
    assert connections.public_settings(cfg)['revision'] == public['revision']


def test_refused_lm_studio_list_names_the_service_without_changing_routes(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); assign(catalog, fetch(catalog, monkeypatch))
    rows = copy.deepcopy(cfg.connections)
    rows[0]['base_url'] = 'http://localhost:1234/v1'
    cfg.save_model_settings({'connections': rows})
    before = cfg.model_settings_path.read_bytes()
    routes = copy.deepcopy(cfg.model_routes)
    monkeypatch.setattr(vision, 'list_models', lambda _: (False, [],
        'HTTPConnectionPool localhost:1234 Failed to establish a new connection: [Errno 61] Connection refused fixture-private-token'))
    response = client.post('/api/settings/ai/models', json={'connection_id': 'local1'})
    result = response.json()
    assert response.status_code == 200 and result['ok'] is False
    assert 'LM Studio' in result['error'] and '1234' in result['error']
    assert '本地服务已启动' in result['error']
    assert 'fixture-private-token' not in response.text
    assert cfg.model_routes == routes
    assert cfg.model_settings_path.read_bytes() == before


def test_successful_refresh_counts_returned_models_separately_from_retained_models(catalog, monkeypatch):
    cfg, client = catalog
    create(catalog); assign(catalog, fetch(catalog, monkeypatch))
    routes = copy.deepcopy(cfg.model_routes)
    monkeypatch.setattr(vision, 'list_models', lambda _: (True, ['new', 'new', 'vision-b'], ''))
    result = client.post('/api/settings/ai/models', json={'connection_id': 'local1'}).json()
    assert result['ok'] and result['fetched_count'] == 2 and result['unlisted_count'] == 1
    assert result['models'] == ['new', 'vision-b', 'vision-a']
    assert cfg.model_routes == routes
