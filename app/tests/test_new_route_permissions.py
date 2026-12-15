"""Exercise the real access middleware and route parameter parsing without side effects."""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

# Bodies have the real endpoint shapes; handlers below are replaced by inert sentinels.
CASES = [
    ('POST', '/api/media-tools/reference', None),
    ('POST', '/api/media-tools/reference/jobs?request_id=inert-request-identifier', None),
    ('POST', '/api/media-tools/reference/source', {'path':'/tmp/inert.png'}),
    ('GET', '/api/media-tools/reference/jobs/rs_inert', None),
    ('POST', '/api/dji-cleanup/scan', {'folder':'/tmp/inert'}),
    ('POST', '/api/dji-cleanup/job/dj_inert/start', {'selected_keys':[], 'confirmed':True}),
    ('POST', '/api/dji-cleanup/job/dj_inert/restore', {'item_key':'inert'}),
    ('GET', '/api/maintenance/storage', None),
    ('POST', '/api/reference-spec/estimate', {'preflight_id':'rp_inert','session_id':'inert-session','revision':1,'config':{}}),
    ('POST', '/api/media-tools/asset/a/ocr', {}),
    ('POST', '/api/media-tools/asset/a/transcribe', {'start':0, 'end':10, 'model':'test-model'}),
    ('POST', '/api/clips', {'asset_id':'a', 'title':'clip', 'in_seconds':0, 'out_seconds':3}),
    ('POST', '/api/clips/c/remove', {}),
    ('GET', '/api/clips/export', None),
    ('POST', '/api/export', {'type':'original', 'asset_ids':['a'], 'target':'/tmp/inert-export'}),
    ('POST', '/api/backup/bundle', {}),
    ('POST', '/api/backup/restore/preview', {'path':'/tmp/inert-bundle.zip'}),
    ('POST', '/api/backup/restore/stage', {'preview_id':'inert', 'confirm':'RESTORE'}),
    ('DELETE', '/api/backup/restore/stage', None),
]


@pytest.fixture
def permission_app(monkeypatch):
    from app import main
    cfg = SimpleNamespace(lan_access=True, lan_token='test-token', lan_write_access=False)
    monkeypatch.setattr(main, 'get_cfg', lambda: cfg)
    application = FastAPI()
    application.middleware('http')(main._access_guard)
    calls = []
    prefixes = ('/api/media-tools/', '/api/clips', '/api/backup', '/api/export', '/api/dji-cleanup/', '/api/maintenance/', '/api/reference-spec/')
    for original in main.app.routes:
        if isinstance(original, APIRoute) and original.path.startswith(prefixes):
            application.add_api_route(original.path, original.endpoint, methods=list(original.methods))
            copied = application.routes[-1]
            def sentinel(_path=original.path, **_kwargs):
                calls.append(_path)
                return {'reached_handler':True}
            async def async_sentinel(_path=original.path, **_kwargs):
                calls.append(_path)
                return {'reached_handler':True}
            copied.dependant.call = async_sentinel if inspect.iscoroutinefunction(original.endpoint) else sentinel
    yield application, cfg, calls


def _send(client, case, **kwargs):
    method, path, payload = case
    if path.endswith('/reference') or '/reference/jobs?' in path:
        kwargs['content'] = b'inert-image-not-read-by-handler'
        kwargs.setdefault('headers', {})['Content-Type'] = 'image/png'
    elif payload is not None:
        kwargs['json'] = payload
    return client.request(method, path, **kwargs)


@pytest.mark.parametrize('case', CASES)
@pytest.mark.parametrize('can_rate', [False, True])
def test_authenticated_lan_cannot_run_new_media_or_management_actions(permission_app, case, can_rate):
    application, cfg, calls = permission_app
    cfg.lan_write_access = can_rate
    client = TestClient(application, base_url='http://192.168.1.2:8788', client=('192.168.1.80', 12345))
    try:
        result = _send(client, case, params={'token':'test-token'}, headers={'Origin':'http://192.168.1.2:8788'})
        assert result.status_code == 403
        assert calls == []
    finally:
        client.close()


@pytest.mark.parametrize('case', CASES)
def test_lan_missing_token_is_unauthorized_before_handler(permission_app, case):
    application, _, calls = permission_app
    client = TestClient(application, base_url='http://192.168.1.2:8788', client=('192.168.1.80', 12345))
    try:
        assert _send(client, case).status_code == 401
        assert calls == []
    finally:
        client.close()


@pytest.mark.parametrize('case', CASES)
def test_valid_local_forms_reach_new_route_handlers(permission_app, case):
    application, _, calls = permission_app
    client = TestClient(application, base_url='http://127.0.0.1:8788', client=('127.0.0.1', 12345))
    try:
        result = _send(client, case, headers={'Origin':'http://127.0.0.1:8788'})
        assert result.status_code == 200, result.text
        assert result.json() == {'reached_handler':True}
        assert len(calls) == 1
    finally:
        client.close()


@pytest.mark.parametrize('headers', [{'Origin':'https://foreign.invalid'}, {'Host':'foreign.invalid'}])
@pytest.mark.parametrize('case', [case for case in CASES if case[0] != 'GET'])
def test_foreign_origin_or_host_cannot_submit_local_forms(permission_app, headers, case):
    application, _, calls = permission_app
    client = TestClient(application, base_url='http://127.0.0.1:8788', client=('127.0.0.1', 12345))
    try:
        assert _send(client, case, headers=dict(headers)).status_code == 403
        assert calls == []
    finally:
        client.close()


def test_authenticated_lan_can_still_read_annotation_results(permission_app):
    application, _, calls = permission_app
    client = TestClient(application, base_url='http://192.168.1.2:8788', client=('192.168.1.80', 12345))
    try:
        result = client.get('/api/media-tools/asset/a/annotations', params={'token':'test-token'})
        assert result.status_code == 200
        assert calls == ['/api/media-tools/asset/{aid}/annotations']
    finally:
        client.close()
