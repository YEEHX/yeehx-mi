"""Real thread interleavings with mocked decoding/models and temporary sources."""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.ai.connections import snapshot_for

from app import db
from app.core import annotations, assets, folders, tags, volumes
from app.media import color, frames, thumbnails
from app.scan import tagging


@pytest.fixture
def race_asset(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'race.sqlite'))
    tags.invalidate_term_cache()
    db.init_db()
    source = tmp_path / 'source.jpg'
    source.write_bytes(b'original-source')
    folder = folders.ensure('race-volume', '')
    stat = source.stat()
    aid = assets.upsert('race-volume', folder, source.name, source.name, 'photo', stat.st_size, stat.st_mtime,
                        content_id='version-one', facts={'source_mtime_ns': stat.st_mtime_ns})
    monkeypatch.setattr(volumes, 'abspath', lambda _: source)
    def replace_source():
        source.write_bytes(b'replacement-source-with-different-size')
        updated = source.stat()
        assets.upsert('race-volume', folder, source.name, source.name, 'photo', updated.st_size, updated.st_mtime,
                      content_id='version-two', facts={'source_mtime_ns': updated.st_mtime_ns})
    yield aid, source, replace_source
    db.close_local()
    tags.invalidate_term_cache()


def test_ai_in_flight_cannot_write_into_replaced_source_revision(race_asset, monkeypatch):
    aid, _, replace_source = race_asset
    started, release = threading.Event(), threading.Event()
    errors = []
    def run_ai(_):
        started.set()
        assert release.wait(3)
        return {'description':'OLD RESULT'}, {}
    monkeypatch.setattr(tagging, '_run_ai', run_ai)
    monkeypatch.setattr(tagging, '_apply_ai_result', lambda *_: pytest.fail('stale AI result must never be applied'))
    def worker():
        try:
            tagging._h_fine_tag({'params_json': tagging.db.jdumps({'ai_snapshot': snapshot_for('tagging')})}, aid)
        except Exception as exc:
            errors.append(exc)
        finally:
            db.close_local()
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(2)
        replace_source()
    finally:
        release.set(); thread.join(3)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], annotations.SourceChangedError)
    current = assets.get(aid)
    assert current['content_id'] == 'version-two'
    assert current['status'] == 'pending'
    assert current.get('desc_ai') != 'OLD RESULT'


def test_thumbnail_in_flight_never_publishes_stale_pixels_or_facts(race_asset, tmp_path, monkeypatch):
    aid, _, replace_source = race_asset
    thumb_dir = tmp_path / 'thumbs'; thumb_dir.mkdir()
    from PIL import Image
    existing = thumb_dir / f'{aid}.jpg'; Image.new('RGB', (64, 32), 'green').save(existing)
    previous = existing.read_bytes()
    assets.set_fields(aid, thumb_path=existing.name)
    monkeypatch.setattr(thumbnails, 'get_cfg', lambda: SimpleNamespace(thumbs_dir=thumb_dir, thumb_max_px=512))
    monkeypatch.setattr(thumbnails, 'lut_filter_for', lambda _: None)
    monkeypatch.setattr(color, 'extract_color_tags', lambda _: ['red'])
    started, release = threading.Event(), threading.Event()
    def render(_source, directory, asset_id, _cfg):
        started.set()
        assert release.wait(3)
        image = directory / f'{asset_id}.jpg'
        image.write_bytes(b'STALE PIXELS')
        return [image], {}
    monkeypatch.setattr(frames, 'photo_derivative', render)
    results = []
    def worker():
        try:
            results.append(thumbnails.generate(aid))
        finally:
            db.close_local()
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(2)
        replace_source()
    finally:
        release.set(); thread.join(3)
    assert not thread.is_alive()
    assert results[0]['ok'] is False
    assert '原素材已变化' in results[0]['error']
    assert existing.read_bytes() == previous
    current = assets.get(aid)
    assert current['thumb_path'] == existing.name
    assert current['facts']['preview_stale'] is True
    assert 'color' not in current['facts']
    assert not list(thumb_dir.glob('.miying-thumb-*'))


def test_thumbnail_in_flight_accepts_background_fingerprint_backfill(race_asset, tmp_path, monkeypatch):
    from app.scan import scanner
    aid, _, _ = race_asset
    assets.set_fields(aid, content_id='')
    thumb_dir = tmp_path / 'thumbs'; thumb_dir.mkdir()
    monkeypatch.setattr(thumbnails, 'get_cfg', lambda: SimpleNamespace(thumbs_dir=thumb_dir, thumb_max_px=512))
    monkeypatch.setattr(thumbnails, 'lut_filter_for', lambda _: None)
    monkeypatch.setattr(color, 'extract_color_tags', lambda _: ['blue'])
    started, release = threading.Event(), threading.Event()
    def render(_source, directory, asset_id, _cfg):
        started.set()
        assert release.wait(3)
        image = directory / f'{asset_id}.jpg'
        from PIL import Image
        Image.new('RGB', (64, 32), 'blue').save(image)
        return [image], {}
    monkeypatch.setattr(frames, 'photo_derivative', render)
    results = []
    def worker():
        try:
            results.append(thumbnails.generate(aid))
        finally:
            db.close_local()
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(2)
        scanner._h_content_id({}, aid)
        assert assets.get(aid)['content_id']
    finally:
        release.set(); thread.join(3)
    assert not thread.is_alive()
    assert results and results[0]['ok'], results
    from PIL import Image
    with Image.open(thumb_dir / f'{aid}.jpg') as image:
        image.verify()
    assert assets.get(aid)['facts']['color'] == ['blue']


@pytest.mark.parametrize('label,expected', [('timecode : 01:02:03:12', '01:02:03:12'),
                                           ('TIMECODE : 01:02:03;12', '01:02:03;12'), ('', '')])
def test_video_probe_retains_source_timecode_without_second_probe(tmp_path, monkeypatch, label, expected):
    source = tmp_path / 'clip.mov'; source.write_bytes(b'placeholder')
    calls = []
    def run(command, **_):
        calls.append(command)
        return SimpleNamespace(stderr=f'Duration: 00:00:20.00\nStream #0:0: Video: h264, 1920x1080, 25 fps,\n {label}', returncode=1)
    monkeypatch.setattr(frames.subprocess, 'run', run)
    frames._video_info_cached.cache_clear()
    result = frames.video_info(source)
    assert result['timecode'] == expected
    assert len(calls) == 1
