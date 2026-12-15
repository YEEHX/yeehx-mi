"""Opt-in AI media tools use mocked model/FFmpeg calls and isolated source files."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sqlite3
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app import db as schema_db
from app.core import inheritance, semantic

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def image_bytes():
    out = io.BytesIO()
    Image.new('RGB', (30, 20), 'white').save(out, 'PNG')
    return out.getvalue()


@pytest.fixture
def cfg():
    return SimpleNamespace(model='vision-test', transcription_model='speech-test', provider='api',
                           base_url='https://models.invalid/v1', api_key='fake-test-key', timeout=30,
                           semantic_search_enabled=False)


@pytest.fixture
def ai(monkeypatch):
    module = load('isolated_media_ai', ROOT / 'ai' / 'media_tools.py')
    module.vision = SimpleNamespace(_is_mock=lambda _: False)
    module.requests = SimpleNamespace(RequestException=RuntimeError,
        post=lambda *_args, **_kwargs: pytest.fail('Unexpected model request'))
    return module


def test_reference_picture_is_reencoded_and_explicitly_uses_vision(ai, cfg):
    requests = []

    def post(url, **kwargs):
        requests.append((url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {'choices':[{'message':{'content':'桥梁 夜景'}}]})

    ai.requests.post = post
    result = ai.describe_reference(image_bytes(), cfg)
    assert result['query'] == '桥梁 夜景'
    assert requests[0][0].endswith('/chat/completions')
    message = requests[0][1]['json']['messages'][1]['content'][0]
    assert message['image_url']['url'].startswith('data:image/jpeg;base64,')
    assert 'filename' not in json.dumps(requests[0][1])


def test_invalid_image_is_rejected_before_any_model_request(ai, cfg):
    with pytest.raises(ValueError, match='图片'):
        ai.describe_reference(b'not an image', cfg)


def test_asr_missing_model_never_calls_provider(ai, cfg, tmp_path):
    cfg.transcription_model = ''
    audio = tmp_path / 'clip.wav'
    audio.write_bytes(b'audio')
    with pytest.raises(ValueError, match='尚未配置'):
        ai.transcribe_audio(audio, cfg)


def test_asr_uploads_only_bounded_audio_and_does_not_invent_word_timing(ai, cfg, tmp_path):
    audio = tmp_path / 'clip.wav'
    audio.write_bytes(b'bounded-audio')
    captured = {}

    def post(url, **kwargs):
        captured.update(url=url, data=kwargs['data'], filename=kwargs['files']['file'][0],
                        contents=kwargs['files']['file'][1].read())
        return SimpleNamespace(status_code=200, json=lambda: {'text':'说话内容'})

    ai.requests.post = post
    result = ai.transcribe_audio(audio, cfg, start=12, end=22)
    assert captured['url'].endswith('/audio/transcriptions')
    assert captured['data'] == {'model':'speech-test', 'response_format':'json'}
    assert captured['contents'] == b'bounded-audio'
    assert result['segments'] == [{'start':12., 'end':22., 'text':'说话内容', 'timing':'selected_clip'}]


def test_provider_segment_times_are_offset_to_original_clip(ai, cfg, tmp_path):
    audio = tmp_path / 'clip.wav'; audio.write_bytes(b'audio')
    ai.requests.post = lambda *_args, **_kwargs: SimpleNamespace(status_code=200, json=lambda: {
        'text':'一句话', 'segments':[{'start':1,'end':3,'text':'一句话'}, {'start':99,'end':100,'text':'outside'}]})
    result = ai.transcribe_audio(audio, cfg, start=20, end=30)
    assert result['segments'] == [{'start':21.,'end':23.,'text':'一句话','timing':'model_segment'}]


@pytest.mark.parametrize('start,end', [(0,301),(-1,2),(2,1),(float('nan'),5),(0,float('inf'))])
def test_audio_range_is_bounded_before_processing(ai, start, end):
    with pytest.raises(ValueError):
        ai.audio_range(start, end)


def test_audio_extraction_command_excludes_video_and_caps_output(ai, tmp_path):
    source, destination = tmp_path / 'original.mov', tmp_path / 'clip.wav'
    source.write_bytes(b'original')
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        destination.write_bytes(b'0' * 100)
        return SimpleNamespace(returncode=0)

    ai.frames = SimpleNamespace(ffmpeg_exe=lambda: 'fake-ffmpeg')
    ai.subprocess = SimpleNamespace(run=run, SubprocessError=RuntimeError)
    ai.extract_audio(source, destination, 5, 15)
    assert commands[0][commands[0].index('-t') + 1] == '10.0'
    assert '-vn' in commands[0]
    assert commands[0][commands[0].index('-fs') + 1] == str(ai.MAX_AUDIO_BYTES)
    assert source.read_bytes() == b'original'


@pytest.fixture
def annotation_module(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / 'annotations.sqlite')
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executescript(schema_db.SCHEMA)

    def write(fn):
        try:
            result = fn(conn); conn.commit(); return result
        except Exception:
            conn.rollback(); raise

    module = load('isolated_annotations', ROOT / 'core' / 'annotations.py')
    module.db = SimpleNamespace(connect=lambda: conn, write=write, now=time.time, jdumps=json.dumps,
                               jloads=lambda text, default=None: json.loads(text) if text else default)
    module.ensure_schema(conn)
    monkeypatch.setattr(inheritance, 'recompute', lambda *_: None)
    monkeypatch.setattr(semantic, 'mark_dirty', lambda *_args, **_kwargs: None)
    conn.execute("INSERT INTO assets(asset_id,name,kind,size,mtime,content_id,facts_json) VALUES('a','test.mov','video',10,20,'v1','{}')")
    conn.commit()
    yield module, conn
    conn.close()


def test_annotations_leave_original_description_and_expire_on_source_change(annotation_module):
    module, conn = annotation_module
    asset = dict(conn.execute("SELECT * FROM assets WHERE asset_id='a'").fetchone())
    module.save(asset, 'ocr', '可检索文字', [], {'model':'mock:vision'})
    assert module.texts_for_assets([asset]) == {'a':'可检索文字'}
    # assets.upsert advances the physical/source revision on a real replacement.
    conn.execute("UPDATE assets SET content_id='v2',mtime=21,facts_json=? WHERE asset_id='a'",
                 (json.dumps({'source_changed_at': 1}),)); conn.commit()
    changed = dict(conn.execute("SELECT * FROM assets WHERE asset_id='a'").fetchone())
    assert module.texts_for_assets([changed]) == {}
    assert module.for_asset(changed)[0]['stale'] is True
    with pytest.raises(ValueError, match='素材已变化'):
        module.save(asset, 'ocr', '旧结果', [], {})


@pytest.mark.parametrize('kind', ['ocr', 'transcription'])
def test_annotation_first_fingerprint_backfill_preserves_current_text(annotation_module, kind):
    module, conn = annotation_module
    conn.execute("UPDATE assets SET content_id='' WHERE asset_id='a'"); conn.commit()
    asset = dict(conn.execute("SELECT * FROM assets WHERE asset_id='a'").fetchone())
    module.save(asset, kind, '仍属于当前原片', [], {})
    conn.execute("UPDATE assets SET content_id='first-digest' WHERE asset_id='a'"); conn.commit()
    current = dict(conn.execute("SELECT * FROM assets WHERE asset_id='a'").fetchone())
    assert module.texts_for_assets([current]) == {'a': '仍属于当前原片'}
    assert module.for_asset(current)[0]['stale'] is False
    module.save(asset, kind, '回填时正在处理的结果', [], {})
    assert '回填时正在处理的结果' in module.texts_for_assets([current])['a']


def test_annotation_foreign_key_follows_rehome_without_false_expiry(annotation_module):
    module, conn = annotation_module
    asset = dict(conn.execute("SELECT * FROM assets WHERE asset_id='a'").fetchone())
    module.save(asset, 'ocr', '保留文字', [], {})
    conn.execute("UPDATE assets SET asset_id='moved' WHERE asset_id='a'"); conn.commit()
    moved = dict(conn.execute("SELECT * FROM assets WHERE asset_id='moved'").fetchone())
    assert module.texts_for_assets([moved]) == {'moved':'保留文字'}


@pytest.fixture
def api(ai, cfg, tmp_path):
    module = load('isolated_media_router', ROOT / 'routers' / 'media_tools.py')
    source = tmp_path / 'source.mov'; source.write_bytes(b'original')
    asset = {'asset_id':'a', 'name':'source.mov', 'kind':'video','volume_id':'v','rel_path':'source.mov',
             'size':source.stat().st_size,'mtime':source.stat().st_mtime,'content_id':'v1','facts':{'duration':30}}
    module.assets = SimpleNamespace(get=lambda _: asset)
    module.folders = SimpleNamespace(is_hidden_path=lambda *_: False)
    module.volumes = SimpleNamespace(abspath=lambda _: source)
    module._allowed_source = lambda _: True
    module.tasks = SimpleNamespace(active_operation=contextlib.nullcontext)
    module.get_cfg = lambda: cfg
    module.media_tools = ai
    module.annotations = SimpleNamespace(for_asset=lambda _: [], save=lambda *_args: pytest.fail('Unexpected annotation save'))
    app = FastAPI(); app.include_router(module.router)
    with TestClient(app) as client:
        yield client, module, source, asset


def test_hidden_asset_is_rejected_before_reading_or_calling_model(api):
    client, module, _, _ = api
    module.folders.is_hidden_path = lambda *_: True
    response = client.post('/api/media-tools/asset/a/ocr', json={})
    assert response.status_code == 403


def test_unconfigured_asr_rejected_before_extracting_audio(api, cfg):
    client, module, _, _ = api
    cfg.transcription_model = ''
    module.media_tools.extract_audio = lambda *_: pytest.fail('must not extract audio')
    response = client.post('/api/media-tools/asset/a/transcribe', json={'start':0,'end':10})
    assert response.status_code == 400
    assert '尚未配置语音转写' in response.json()['detail']
    assert '已保存的连接与模型' in response.json()['detail']


def test_raw_image_upload_requires_no_multipart_dependency(api):
    client, module, _, _ = api
    module.media_tools.describe_reference = lambda *_: {'query':'桥梁', 'provider':'mock'}
    module.search = SimpleNamespace(search=lambda **_: {'assets':[], 'total':0})
    response = client.post('/api/media-tools/reference', content=image_bytes(), headers={'Content-Type':'image/png'})
    assert response.status_code == 200
    assert response.json()['image_embedding_used'] is False


def test_upload_size_is_checked_while_streaming(api):
    client, module, _, _ = api
    module.media_tools.MAX_IMAGE_BYTES = 4
    response = client.post('/api/media-tools/reference', content=b'12345', headers={'Content-Type':'image/png'})
    assert response.status_code == 413


def test_ocr_source_change_discards_model_result(api):
    client, module, source, _ = api
    def frame(_src, _kind, _lut, image, **_):
        image.write_bytes(image_bytes()); return True
    module.frames = SimpleNamespace(export_jpg_capped=frame)
    def read(*_):
        source.write_bytes(b'changed-content')
        return {'text':'旧文字','provider':'mock','model':'mock:vision'}
    module.media_tools.read_image_text = read
    response = client.post('/api/media-tools/asset/a/ocr', json={})
    assert response.status_code == 409
    assert '旧结果未保存' in response.json()['detail']


def test_ocr_and_transcription_are_searchable_then_expire_on_source_revision(tmp_path, monkeypatch):
    from app import db
    from app.core import annotations, assets, folders, search, tags
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'search-integration.sqlite'))
    tags.invalidate_term_cache()
    db.init_db()
    try:
        folder_id = folders.ensure('annotation-volume', '')
        aid = assets.upsert('annotation-volume', folder_id, 'clip.mov', 'clip.mov', 'video', 10, 20,
                            content_id='revision-one')
        asset = assets.get(aid)
        annotations.save(asset, 'ocr', '斑马青柠代码', [], {'model':'mock:ocr'})
        annotations.save(asset, 'transcription', '海鸥口述故事',
                         [{'start':0, 'end':4, 'text':'海鸥口述故事', 'timing':'selected_clip'}],
                         {'model':'mock:speech'})
        assert aid in [row['asset_id'] for row in search.search('斑马青柠代码')['assets']]
        assert aid in [row['asset_id'] for row in search.search('海鸥口述故事')['assets']]
        before = semantic.metadata_text(search._hydrate([aid])[0])
        assert '斑马青柠代码' in before and '海鸥口述故事' in before
        assets.upsert('annotation-volume', folder_id, 'clip.mov', 'clip.mov', 'video', 11, 21,
                      content_id='revision-two')
        assert search.search('斑马青柠代码')['total'] == 0
        assert search.search('海鸥口述故事')['total'] == 0
        after = semantic.metadata_text(search._hydrate([aid])[0])
        assert '斑马青柠代码' not in after and '海鸥口述故事' not in after
        assert after != before
        assert all(item['stale'] for item in annotations.for_asset(assets.get(aid)))
    finally:
        db.close_local()
        tags.invalidate_term_cache()


def test_hidden_directory_name_with_trailing_dot_is_preserved(api):
    client, module, _, asset = api
    asset['rel_path'] = 'private./clip.mov'
    observed = []
    def hidden(_volume, parent):
        observed.append(parent)
        return parent == 'private.'
    module.folders.is_hidden_path = hidden
    response = client.get('/api/media-tools/asset/a/annotations')
    assert response.status_code == 403
    assert observed == ['private.']
