"""Queued model identity survives edits/restart; credentials stay out of task APIs."""
import importlib.util
import json
import os
import hashlib
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import requests
from PIL import Image

from app import config
from app.ai import connections, vision


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path / 'out'))
    result = config.Config({}, tmp_path)
    monkeypatch.setattr(config, '_CFG', result)
    # Saved catalog fixture, equivalent to a successful prior model-list fetch.
    data = named()
    data['connections'][0].update(models=['vision-a', 'vision-b', 'speech-model'], models_source='fetched')
    result.save_model_settings({'connections':data['connections'], 'model_routes':data['routes']})
    return result


def named(model='vision-a', key='private-test-secret', base='http://127.0.0.1:11434/v1'):
    return {'connections': [{'id': 'local1', 'name': '工作站', 'provider': 'local', 'base_url': base, 'api_key': key, 'model': model}],
            'routes': {**{p: None for p in connections.PURPOSES}, 'tagging': {'connection_id': 'local1', 'model': model},
                       'transcription': {'connection_id': 'local1', 'model': 'speech-model'}}}


def test_queued_quick_scan_snapshot_survives_edit_restart_and_hides_key(cfg, tmp_path):
    connections.save_settings(named())
    root = Path(__file__).resolve().parents[1]
    def load(name, file):
        spec = importlib.util.spec_from_file_location(name, file)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module
    database = load('snapshot_database', root / 'db.py')
    database._db_path = lambda: tmp_path / 'queue.sqlite'
    database.init_db()
    manager = load('snapshot_manager', root / 'tasks/manager.py'); manager.db = database
    try:
        tid = manager.create_task('index', 'quick_tree', '快扫', ['folder'], params={'mode': 'quick'}, idempotency_key='scan')
        old = json.loads(database.connect().execute('SELECT params_json FROM tasks WHERE task_id=?', (tid,)).fetchone()[0])
        snap = old['ai_snapshot']
        assert 'private-test-secret' not in json.dumps(old)
        saved = cfg.out_dir / 'model_snapshots' / (snap['id'] + '.json')
        assert hashlib.sha256(saved.read_bytes()).hexdigest() == saved.stem
        if os.name != "nt":
            assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        connections.save_settings(named('vision-b', 'changed-private-key'))
        cfg.save_model_settings({'provider': 'api', 'api_model': 'legacy-online', 'api_base_url': 'https://example.invalid/v1', 'api_key': 'legacy-secret'})
        # A legacy settings edit leaves dedicated feature routes unchanged.
        assert connections.config_for('tagging').model == 'vision-b'
        restarted = config.Config({}, tmp_path)
        fixed = connections.config_for('tagging', snap, cfg=restarted)
        assert (fixed.provider, fixed.model, fixed.api_key) == ('local', 'vision-a', 'private-test-secret')
        again = manager.create_task('index', 'quick_tree', 'retry', ['folder2'], params={'mode': 'quick'}, idempotency_key='scan')
        assert again == tid
        after = json.loads(database.connect().execute('SELECT params_json FROM tasks WHERE task_id=?', (tid,)).fetchone()[0])
        assert after == old
        saved.unlink()
        with pytest.raises(ValueError, match='缺失'):
            connections.config_for('tagging', snap, cfg=restarted)
    finally:
        database.close_local()


def test_omitted_routes_and_redacted_key_preserve_named_settings(cfg):
    public = connections.save_settings(named())
    assert 'private-test-secret' not in json.dumps(public)
    public['connections'][0]['name'] = '重命名'
    connections.save_settings({'connections': public['connections']})
    assert connections.config_for('tagging').api_key == 'private-test-secret'
    assert connections.config_for('tagging').connection_name == '重命名'
    assert connections.config_for('transcription').model == 'speech-model'
    cfg.save_model_settings({'timeout': 61, 'temperature': 0.25, 'transcription_model': 'legacy-speech'})
    cfg.save_model_settings({'local_model': 'legacy-change'})
    reopened = config.Config({}, cfg.base_dir)
    assert (reopened.timeout, reopened.temperature, reopened.transcription_model) == (61, 0.25, 'legacy-speech')
    assert connections.config_for('transcription', cfg=reopened).model == 'speech-model'
    before = cfg.model_settings_path.read_bytes()
    with pytest.raises(ValueError):
        cfg.save_model_settings({'timeout': 'not-a-number'})
    assert cfg.model_settings_path.read_bytes() == before


def test_concurrent_settings_snapshots_never_mix_model_and_endpoint(cfg):
    connections.save_settings(named())
    state = {'connections':json.loads(json.dumps(cfg.connections))}
    for value in ['a', 'b']:
        state['connections'].append({'id':'local-'+value, 'name':value, 'provider':'local',
            'base_url':f'http://127.0.0.1:{11000 if value == "a" else 12000}/v1',
            'api_key':'key-'+value, 'model':'vision-'+value, 'models':['vision-'+value], 'models_source':'fetched'})
    cfg.save_model_settings({'connections':state['connections']})
    def work(i):
        if i % 2:
            value = 'a' if i % 4 == 1 else 'b'
            connections.save_settings({'routes':{'tagging':{'connection_id':'local-'+value, 'model':'vision-'+value}}})
            return None
        snap = connections.snapshot_for('tagging')
        fixed = connections.config_for('tagging', snap)
        return fixed.model, fixed.base_url, fixed.api_key
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(work, range(40)))
    for item in filter(None, results):
        assert item in [('vision-a', 'http://127.0.0.1:11434/v1', 'private-test-secret'),
                        ('vision-a', 'http://127.0.0.1:11000/v1', 'key-a'),
                        ('vision-b', 'http://127.0.0.1:12000/v1', 'key-b')]


def test_failed_local_call_never_uses_online_configuration(cfg, monkeypatch, tmp_path):
    connections.save_settings(named())
    cfg.save_model_settings({'provider': 'api', 'api_base_url': 'https://example.invalid/v1', 'api_key': 'online-test-secret'})
    selected = connections.config_for('tagging')
    monkeypatch.delenv('YEEHX_MOCK', raising=False)
    calls = []
    def fail(url, **kwargs):
        calls.append(url)
        raise requests.ConnectionError('local unavailable')
    monkeypatch.setattr(vision.requests, 'post', fail)
    image = tmp_path / 'probe.jpg'; Image.new('RGB', (16,16), 'yellow').save(image)
    result = vision.tag_images([image], None, None, selected)
    assert result['ok'] is False
    assert calls == ['http://127.0.0.1:11434/v1/chat/completions']
