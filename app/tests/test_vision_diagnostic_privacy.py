"""Provider diagnostics never publish credentials; no service is contacted."""
from types import SimpleNamespace

import pytest

from app.ai import vision


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.delenv('YEEHX_MOCK', raising=False)
    return SimpleNamespace(model='saved-model', api_key='fixture-secret-long-token-123456789',
                           base_url='http://127.0.0.1:19001/v1', provider='local',
                           timeout=30, temperature=0)


def invoke(name, cfg):
    if name == 'tagging':
        return vision.tag_images([], None, None, cfg)
    if name == 'merges':
        return vision.suggest_tag_merges([{'name': '夜景'}, {'name': '夜色'}], cfg)
    return vision.parse_command('夜景', {'场景': ['夜景']}, cfg)


@pytest.mark.parametrize('name', ['tagging', 'merges', 'search'])
@pytest.mark.parametrize('failure', ['http', 'request', 'retry_request', 'shape', 'message'])
def test_diagnostics_hide_key_in_every_failure_branch(monkeypatch, cfg, name, failure):
    diagnostic = f'request rejected key={cfg.api_key}; Authorization: Bearer another-fixture-token; retry later'
    calls = []

    def respond(*args, **kwargs):
        calls.append(kwargs)
        if failure == 'request' or failure == 'retry_request' and len(calls) > 1:
            raise vision.requests.ConnectionError(diagnostic)
        if failure == 'retry_request':
            return SimpleNamespace(status_code=400, text='unsupported response_format')
        if failure == 'shape':
            def invalid():
                raise ValueError(diagnostic)
            return SimpleNamespace(status_code=200, text=diagnostic, json=invalid)
        body = {'choices': [{'message': {'content': diagnostic}}]}
        return SimpleNamespace(status_code=503 if failure == 'http' else 200,
                               text=diagnostic, json=lambda: body)

    monkeypatch.setattr(vision.requests, 'post', respond)
    result = invoke(name, cfg)
    assert result['ok'] is False
    visible = str(result.get('error') or '') + str(result.get('raw') or '')
    assert cfg.api_key not in visible and 'another-fixture-token' not in visible
    assert result['model'] == cfg.model
    assert len(calls) == (2 if failure == 'retry_request' else 1)
    if failure in {'http', 'request', 'retry_request', 'shape'}:
        assert '[已隐藏]' in visible and 'retry later' in visible
    assert all(call['headers']['Authorization'] == 'Bearer ' + cfg.api_key for call in calls)


@pytest.mark.parametrize('limit', [200, 300, 1000])
def test_redaction_precedes_diagnostic_length_limit(cfg, limit):
    prefix = 'x' * (limit - 10)
    result = vision._safe_diagnostic(prefix + cfg.api_key, cfg, limit)
    assert cfg.api_key[:10] not in result
    assert result == prefix + '[已隐藏]'


def test_model_listing_and_ping_redact_request_exception(monkeypatch, cfg):
    def fail(*args, **kwargs):
        raise vision.requests.ConnectionError('DNS failure; key=' + cfg.api_key)
    monkeypatch.setattr(vision.requests, 'get', fail)
    ok, names, error = vision.list_models(cfg)
    assert not ok and names == [] and error == 'DNS failure; key=[已隐藏]'
    assert vision.ping(cfg) == (False, error)
