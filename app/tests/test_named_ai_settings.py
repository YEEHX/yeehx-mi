from pathlib import Path
import json
import os
import pytest
from app.config import Config
from app.ai import connections


def config(tmp_path, monkeypatch):
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path))
    cfg = Config({'vision': {'local_model':'original', 'transcription_model':'voice'}}, tmp_path)
    monkeypatch.setattr(connections, 'get_cfg', lambda: cfg)
    return cfg


def test_named_routes_secret_preservation_and_restart(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    body = {'connections':[{'id':'local1','name':'本机','provider':'local','base_url':'http://127.0.0.1:1234/v1','api_key':'secret123','model':'vision'}],
            'routes':{'ocr':{'connection_id':'local1','model':'read-text'}}}
    # Existing installations import their stored named choices without a probe.
    cfg.save_model_settings({'connections':body['connections'], 'model_routes':body['routes']})
    public = connections.public_settings()
    assert 'secret123' not in json.dumps(public)
    assert connections.config_for('ocr').model == 'read-text'
    assert connections.config_for('tagging').model == 'original'
    connections.save_settings(public)
    assert cfg.connections[0]['api_key'] == 'secret123'
    cfg.save_model_settings({'timeout':17, 'temperature':.3})
    restarted = Config({}, tmp_path)
    assert restarted.transcription_model == 'voice'
    assert restarted.timeout == 17 and restarted.temperature == .3
    assert restarted.model_routes['ocr']['model'] == 'read-text'


def test_snapshot_does_not_follow_later_config_or_leak_key(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    snapshot = connections.snapshot_for('tagging')
    cfg.save_model_settings({'provider':'api', 'api_base_url':'https://example.invalid/v1','api_model':'online','api_key':'cloudsecret'})
    fixed = connections.config_for('tagging', snapshot)
    assert fixed.model == 'original' and fixed.provider == 'local'
    assert 'api_key' not in snapshot and 'cloudsecret' not in json.dumps(snapshot)
    path = tmp_path/'model_snapshots'/f"{snapshot['id']}.json"
    assert path.is_file() and not path.is_symlink()
    if os.name != 'nt':
        assert path.stat().st_mode & 0o077 == 0
    path.unlink()
    with pytest.raises(ValueError, match='缺失'):
        connections.config_for('tagging',snapshot)


def test_theme_compare_and_save_keeps_unrelated_fields(tmp_path, monkeypatch):
    cfg = config(tmp_path, monkeypatch)
    cfg.save_app_settings({'ui_theme':'cloud'}, expected_revision=0)
    with pytest.raises(ValueError):
        cfg.save_app_settings({'ui_theme':'noir'}, expected_revision=0)
    cfg.save_app_settings({'card_scrub_enabled':False}, expected_revision=1)
    assert cfg.ui_theme == 'cloud' and cfg.settings_revision == 2
    assert Config({},tmp_path).ui_theme == 'cloud'


def test_local_connection_rejects_online_url(tmp_path, monkeypatch):
    config(tmp_path,monkeypatch)
    with pytest.raises(ValueError, match='公网'):
        connections.validate_connection({'id':'x','name':'本地','base_url':'https://api.example.com/v1','provider':'local'})
