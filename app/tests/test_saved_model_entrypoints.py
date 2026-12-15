"""Legacy endpoints must obey the saved-catalog boundary without blocking saved text."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app import main
from app.ai import connections, vision
from app.routers import media_tools


@pytest.mark.parametrize('payload', [
    {'connections': [{'id': 'bypass', 'models': ['invented']}]},
    {'model_routes': {'tagging': {'connection_id': 'bypass', 'model': 'invented'}}},
    {'api_model': 'invented', 'api_base_url': 'https://unsaved.invalid/v1'},
    {'embedding_model': 'unlisted'},
])
def test_legacy_model_save_cannot_bypass_catalog_validation(monkeypatch, payload):
    def forbidden(*args, **kwargs):
        raise AssertionError('旧入口不可直接写入连接和用途')
    monkeypatch.setattr(main, 'get_cfg', forbidden)
    response = TestClient(app).post('/api/settings/model', json=payload)
    assert response.status_code == 400
    assert 'AI 连接管理' in response.json()['detail']


@pytest.mark.parametrize('path', [
    '/api/ping', '/api/models/list', '/api/models/test_capabilities', '/api/settings/models',
])
def test_unsaved_legacy_probe_is_rejected_before_network_or_migration(monkeypatch, path):
    def forbidden(*args, **kwargs):
        raise AssertionError('未保存的连接不能调用网络或改写设置')
    monkeypatch.setattr(vision, 'list_models', forbidden)
    monkeypatch.setattr(connections, '_ensure_catalog', forbidden)
    response = TestClient(app).post(path, json={'provider': 'api',
        'api_base_url': 'https://not-saved.invalid/v1', 'api_key': 'unsaved-key', 'api_model': 'free-text'})
    assert response.status_code == 400
    assert '保存' in response.json()['detail']


def test_old_reference_and_tag_merge_use_assigned_models(monkeypatch):
    calls = []
    def configured(purpose, *args, **kwargs):
        calls.append(purpose)
        return SimpleNamespace(model='saved-text-model', semantic_search_enabled=False)
    monkeypatch.setattr(connections, 'config_for', configured)
    monkeypatch.setattr(main.TG, 'list_', lambda **kwargs: [])
    response = TestClient(app).post('/api/tag_merge_suggestions/generate', json={'model': 'unlisted'})
    assert response.status_code == 400
    assert calls == ['search']
    monkeypatch.setattr(media_tools.media_tools, 'describe_reference',
        lambda data, cfg: {'query': {'q': cfg.model}})
    monkeypatch.setattr(media_tools.search, 'search', lambda **kwargs: {'assets': [], 'total': 0})
    response = TestClient(app).post('/api/media-tools/reference', content=b'fixture',
                                   headers={'Content-Type': 'image/jpeg'})
    assert response.status_code == 200
    assert response.json()['query']['q'] == 'saved-text-model'
    assert calls == ['search', 'reference']


def test_saved_text_remains_readable_without_any_configured_model(monkeypatch):
    def unconfigured(purpose, *args, **kwargs):
        raise ValueError('尚未配置' + purpose)
    monkeypatch.setattr(connections, 'config_for', unconfigured)
    monkeypatch.setattr(media_tools, '_visible_asset', lambda aid: {
        'asset_id': aid, 'name': '保留记录.MP4', 'kind': 'video', 'facts': {'duration': 10}})
    saved = {'kind': 'ocr', 'text': '原先保存的文字', 'segments': []}
    monkeypatch.setattr(media_tools.annotations, 'for_asset', lambda asset: [dict(saved)])
    result = TestClient(app).get('/api/media-tools/asset/known/annotations')
    assert result.status_code == 200
    body = result.json()
    assert body['annotations'][0]['text'] == saved['text']
    assert body['capabilities']['ocr'] is False
    assert body['capabilities']['transcription'] is False
    assert set(body['capabilities']['configuration_errors']) == {'ocr', 'transcription'}


def test_startup_guide_probes_only_saved_tagging_assignment(monkeypatch):
    fixed = SimpleNamespace(base_url='http://127.0.0.1:1/v1', api_key='', model='assigned')
    purposes = []
    monkeypatch.setattr(connections, 'config_for', lambda purpose: (purposes.append(purpose) or fixed))
    monkeypatch.setattr(vision, 'ping', lambda cfg: (cfg is fixed, 'saved assignment'))
    response = TestClient(app).get('/api/ping')
    assert response.status_code == 200 and response.json()['ok']
    assert purposes == ['tagging']
