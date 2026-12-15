"""Original-only previews, task scratch ownership, and MCP image transport contracts."""
from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.ai.connections import snapshot_for
from PIL import Image
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, db
from app.core import assets, folders, tags, volumes
from app.media import cancellation, frames, previews, storage, thumbnails
from app.scan import tagging


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv('YEEHX_OUT', str(tmp_path / 'out'))
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'state.sqlite'))
    cfg = config.Config({}, tmp_path)
    cfg.auto_lut = False
    monkeypatch.setattr(config, '_CFG', cfg)
    db.init_db(); tags.invalidate_term_cache()
    previews._CACHE.clear()
    source = tmp_path / 'gold.jpg'
    Image.new('RGB', (1200, 800), '#e8bc1c').save(source)
    fid = folders.ensure('preview-vol', '')
    st = source.stat()
    aid = assets.upsert('preview-vol', fid, source.name, source.name, 'photo', st.st_size, st.st_mtime)
    monkeypatch.setattr(volumes, 'abspath', lambda _: source)
    yield cfg, source, aid
    previews._CACHE.clear(); db.close_local(); tags.invalidate_term_cache()


def test_preview_has_no_cover_requirement_and_leaves_no_file(isolated):
    cfg, src, aid = isolated
    result = previews.render(assets.get(aid), src, px=320, session_id='view')
    assert (result.width, result.height, result.ts) == (320, 213, None)
    assert not cfg.thumbs_dir.exists()
    assert not list(storage.scratch_root().iterdir())
    assert assets.get(aid)['facts'] == {}
    assert previews.cache_info()['entries'] == 1
    previews.release('view', [aid])
    assert previews.cache_info()['active_reads'] == 0
    repeat = previews.render(assets.get(aid), src, px=320, session_id='view')
    assert repeat.cached and repeat.data == result.data
    previews.release('view', purge=True)
    assert previews.cache_info()['bytes'] == 0


def test_same_frame_concurrent_requests_decode_once(isolated, monkeypatch):
    _, src, aid = isolated
    original = previews.render_to
    calls = []
    def decode(*args, **kwargs):
        calls.append(1); time.sleep(0.1)
        return original(*args, **kwargs)
    monkeypatch.setattr(previews, 'render_to', decode)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda i: previews.render(assets.get(aid), src, session_id=f'v{i}'), range(4)))
    assert len(calls) == 1
    assert len({r.data for r in results}) == 1
    for i in range(4):
        previews.release(f'v{i}', purge=True)
    assert previews.cache_info()['entries'] == 0


def test_release_cancels_owned_read_without_touching_other_session(isolated, monkeypatch):
    _, src, aid = isolated
    entered = threading.Event()
    def decode(*_args, **_kwargs):
        entered.set()
        while True:
            cancellation.checkpoint(); time.sleep(0.01)
    monkeypatch.setattr(previews, 'render_to', decode)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(previews.render, assets.get(aid), src, session_id='closing')
        assert entered.wait(2)
        previews.release('closing')
        with pytest.raises(cancellation.PreviewCancelled):
            future.result(timeout=2)
    assert not list(storage.scratch_root().iterdir())
    assert previews.cache_info()['active_reads'] == 0


def test_tagging_original_cleans_evidence_and_saves_color_without_jpg(isolated, monkeypatch):
    cfg, src, aid = isolated
    paths = []
    def vision(images, *_args, **_kwargs):
        paths.extend(images)
        assert all(p.is_file() for p in images)
        return {'ok': True, 'json': {'描述': '金黄色画面'}}
    monkeypatch.setattr(tagging.vision, 'tag_images', vision)
    monkeypatch.setattr(tagging.metadata, 'read_metadata', lambda _: {})
    tagging._h_fine_tag({'params_json': tagging.db.jdumps({'ai_snapshot': snapshot_for('tagging')})}, aid)
    result = assets.get(aid)
    assert result['status'] == 'tagged'
    assert '金黄' in result['facts']['color']
    assert not result['thumb_path']
    assert not cfg.thumbs_dir.exists()
    assert paths and not any(p.exists() for p in paths)


def test_reframe_marks_stale_without_ai_decode_or_persistent_image(isolated, monkeypatch):
    cfg, _, aid = isolated
    assets.set_fields(aid, kind='video', status='tagged')
    assets.set_facts(aid, {'duration': 10, 'rep_ts': 3})
    monkeypatch.setattr(thumbnails, 'generate', lambda *_: pytest.fail('must not decode a thumbnail'))
    result = thumbnails.set_rep_frame(aid, 6)
    assert result['ai_called'] is False
    asset = assets.get(aid)
    assert asset['status'] == 'pending'
    assert asset['facts']['tagging_stale'] is True
    assert previews.timestamp(asset, None) == 5  # Display defaults to the midpoint, independent of rep_ts.
    assert not cfg.thumbs_dir.exists()
    assert not thumbnails.set_rep_frame(aid, float('nan'))['ok']


def test_storage_reclaims_dead_owner_but_retains_exports_and_active_jobs(isolated):
    cfg, _, aid = isolated
    export = cfg.out_dir / 'downloads/user-selected.jpg'
    export.parent.mkdir(parents=True); export.write_bytes(b'keep')
    dead = storage.scratch_root() / 'miying-preview-dead'
    dead.mkdir(parents=True)
    (dead / '.owner.json').write_text(json.dumps({'pid': 99999999}))
    (dead / 'frame.jpg').write_bytes(b'remove')
    with storage.workspace('live') as active:
        (active / 'frame.jpg').write_bytes(b'active')
        report = storage.recover_stale(max_age=0)
        assert active.exists()
        assert not dead.exists()
        assert report['removed_files'] == 2
    assert export.read_bytes() == b'keep'
    cfg.thumbs_dir.mkdir()
    thumb = cfg.thumbs_dir / f'{aid}.jpg'; thumb.write_bytes(b'legacy')
    assets.set_fields(aid, thumb_path=thumb.name, note='preserved', score=4, status='tagged')
    storage.cleanup_legacy_covers()
    asset = assets.get(aid)
    assert (asset['note'], asset['score'], asset['status']) == ('preserved', 4, 'tagged')
    assert asset['thumb_path'] == thumb.name and thumb.read_bytes() == b'legacy'


def test_api_bounded_preview_and_exact_four_k_export_without_covers(isolated, monkeypatch, tmp_path):
    cfg, _, aid = isolated
    from app.routers.previews import router
    video = tmp_path / 'real.mp4'
    subprocess.run([frames.ffmpeg_exe(), '-y', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=3840x2160:rate=2:duration=2', '-c:v', 'libx264',
                    '-threads', '2', '-preset', 'ultrafast', str(video)], check=True, timeout=60)
    assets.set_fields(aid, kind='video')
    assets.set_facts(aid, {'duration': 2, 'rep_ts': 1.5})
    monkeypatch.setattr(volumes, 'abspath', lambda _: video)
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        small = client.get(f'/api/asset/{aid}/preview', params={'ts': 0.5, 'px': 480, 'session_id': 'api'})
        assert small.status_code == 200
        assert small.headers['x-frame-time'] == '0.5'
        assert Image.open(io.BytesIO(small.content)).width == 480
        out = client.post(f'/api/asset/{aid}/export_frame', json={'ts': 0.5, 'target_dir': str(tmp_path / 'delivery')})
        assert out.status_code == 200, out.text
        result = out.json()
        assert result['ts'] == 0.5
        assert (result['width'], result['height']) == (3840, 2160)
        assert Path(result['path']).is_file()
        assert client.post(f'/api/asset/{aid}/export_frame', json={'target_dir': str(tmp_path)}).status_code == 400
    assert not cfg.thumbs_dir.exists()
    assert assets.get(aid)['facts']['rep_ts'] == 1.5


def test_photo_and_video_original_tagging_colors_survive_reopen_without_covers(isolated, monkeypatch, tmp_path):
    """Real PIL/FFmpeg evidence and color extraction; AI response alone is mocked."""
    from app.core import search
    cfg, photo, photo_id = isolated
    video = tmp_path / 'gold-then-blue.mp4'
    subprocess.run([frames.ffmpeg_exe(), '-y', '-v', 'error',
                    '-f', 'lavfi', '-i', 'color=c=0xe8bc1c:s=640x360:r=4:d=1',
                    '-f', 'lavfi', '-i', 'color=c=0x235bdf:s=640x360:r=4:d=1',
                    '-filter_complex', '[0:v][1:v]concat=n=2:v=1:a=0',
                    '-c:v', 'libx264', '-threads', '2', '-preset', 'ultrafast', str(video)],
                   check=True, timeout=30)
    row = assets.get(photo_id); st = video.stat()
    video_id = assets.upsert(row['volume_id'], row['folder_id'], video.name, video.name,
                             'video', st.st_size, st.st_mtime)
    assets.set_facts(video_id, {'duration': 2, 'rep_ts': 1.25})
    paths = {photo_id: photo, video_id: video}
    originals = {aid: p.read_bytes() for aid, p in paths.items()}
    monkeypatch.setattr(volumes, 'abspath', lambda a: paths[a['asset_id']])
    monkeypatch.setattr(tagging, '_FRAME_EXTRACTOR', None)
    monkeypatch.setattr(tagging.metadata, 'read_metadata', lambda _: {})
    evidence = []
    def simulated_model(images, *_args, **_kwargs):
        evidence.extend(images)
        for p in images:
            assert p.is_file() and storage.scratch_root() in p.parents
            with Image.open(p) as im:
                assert max(im.size) <= 1024
        return {'ok': True, 'json': {'描述': '模拟 AI 结果，仅用于验证保存链路'}}
    monkeypatch.setattr(tagging.vision, 'tag_images', simulated_model)
    for aid in paths:
        tagging._h_fine_tag({'params_json': tagging.db.jdumps({'ai_snapshot': snapshot_for('tagging')})}, aid)
    assert all(not p.exists() for p in evidence)
    assert not list(storage.scratch_root().iterdir())
    assert not cfg.thumbs_dir.exists()
    db.close_local()
    for aid, expected in ((photo_id, '金黄'), (video_id, '青蓝')):
        reopened = assets.get(aid)
        assert reopened['status'] == 'tagged' and not reopened['thumb_path']
        assert expected in reopened['facts']['color']
        assert reopened['facts']['tagging_stale'] is False
        matches = search.search(facets={'color': [expected]}, with_facets=False)
        assert [a['asset_id'] for a in matches['assets']] == [aid]
        assert paths[aid].read_bytes() == originals[aid]
    assert assets.get(video_id)['facts']['tagged_rep_ts'] == 1.25
    # Ordinary browsing is still the beginning, independent of the tagging frame.
    before = assets.get(video_id)['facts'].copy()
    previews.render(assets.get(video_id), video, session_id='reopened')
    previews.release('reopened')
    assert assets.get(video_id)['facts'] == before


def test_legacy_skim_inventory_expiry_and_symlink_protection(isolated, tmp_path):
    cfg, _, _ = isolated
    root = cfg.out_dir / 'skim'; root.mkdir(parents=True)
    old = root / 'sprite.jpg'; old.write_bytes(b'old-image')
    index = root / 'sprite.json'; index.write_text('{"frames": []}')
    fresh = root / 'fresh.jpg'; fresh.write_bytes(b'fresh-image')
    unrelated = root / 'notes.txt'; unrelated.write_text('preserve')
    outside = tmp_path / 'original.jpg'; outside.write_bytes(b'original')
    (root / 'linked.jpg').symlink_to(outside)
    past = time.time() - 90000
    for p in (old, index, unrelated):
        os.utime(p, (past, past))
    group = next(x for x in storage.inventory()['categories'] if x['id'] == 'legacy_skim')
    assert group['files'] == 4
    storage.recover_stale()
    assert not old.exists() and not index.exists()
    assert fresh.exists() and unrelated.exists() and outside.read_bytes() == b'original'
    assert (root / 'linked.jpg').is_symlink()


def test_tagging_progress_and_filters_match_visible_states(isolated):
    from app.core import inheritance, search, tagging_state
    _, _, pending = isolated
    row = assets.get(pending); fid = row['folder_id']
    folder = folders.get(fid)
    inherited = tags.resolve('继承不代表打标', '内容')
    folders.add_tags(fid, [inherited])
    assets.set_fields(pending, locked=1, thumb_path='old.jpg')
    ids = {'pending': pending}
    for state in ('tagged', 'failed', 'stale', 'queued', 'processing'):
        aid = assets.upsert(row['volume_id'], fid, state+'.jpg', state+'.jpg', 'photo', 10, 0)
        assets.set_fields(aid, status='failed' if state in {'failed', 'processing'} else 'tagged')
        if state in {'stale', 'queued'}:
            assets.set_facts(aid, {'tagging_stale': True})
        ids[state] = aid
    for state, task_status, item_status in (('queued', 'paused', 'pending'), ('processing', 'running', 'running')):
        db.write(lambda conn, s=state, ts=task_status, its=item_status: (
            conn.execute("INSERT INTO tasks(task_id,queue,kind,status) VALUES (?,?,?,?)", (s, 'state-check', 'fine_tag', ts)),
            conn.execute("INSERT INTO task_items(task_id,item_key,status) VALUES (?,?,?)", (s, ids[s], its))))
    inheritance.recompute_many(list(ids.values()))
    progress = tagging_state.progress(folder)
    assert (progress['tagged'], progress['total'], progress['registration_complete']) == (1, 6, False)
    assert '已登记' in progress['scope']
    all_results = search.search()
    assert {a['tagging_state']: a['asset_id'] for a in all_results['assets']} == ids
    assert {x['value']: x['count'] for x in all_results['facets']['status']} == {s: 1 for s in ids}
    for state, aid in ids.items():
        matched = search.search(facets={'status': [state]}, with_facets=False)
        assert [a['asset_id'] for a in matched['assets']] == [aid]
    incomplete = search.search(facets={'status': ['incomplete']}, with_facets=False)
    assert {a['asset_id'] for a in incomplete['assets']} == set(ids.values()) - {ids['tagged']}
    assert next(a for a in all_results['assets'] if a['asset_id'] == pending)['tags']
    # Children do not inflate a count labelled "this folder".
    child = folders.ensure(row['volume_id'], 'child')
    aid = assets.upsert(row['volume_id'], child, 'child/done.jpg', 'done.jpg', 'photo', 10, 0)
    assets.set_fields(aid, status='tagged')
    assert tagging_state.progress(folder)['total'] == 6
    assert tagging_state.progress(folders.get(child))['tagged'] == 1


def test_folder_progress_does_not_claim_full_registration_before_open(isolated, monkeypatch, tmp_path):
    from app import main
    _, source, aid = isolated
    assets.set_fields(aid, status='tagged')
    for name in ('new-red.jpg', 'new-blue.jpg'):
        Image.new('RGB', (30, 20), 'red').save(tmp_path / name)
    info = {'volume_id': 'preview-vol', 'rel_path': '', 'mount': str(tmp_path), 'name': 'test'}
    monkeypatch.setattr(volumes, 'peek', lambda _: info)
    monkeypatch.setattr(volumes, 'resolve_mount', lambda _: tmp_path)
    monkeypatch.setattr(main, '_fs_crumbs', lambda _: [])
    before = main._fs_card(str(tmp_path), scan_counts=False, volume_info=info)['tagging_progress']
    assert (before['tagged'], before['total']) == (1, 1)
    assert before['registration_complete'] is False
    result = main.api_fs(str(tmp_path), limit=240, offset=0, media='all')
    after = result['folder']['tagging_progress']
    assert (after['tagged'], after['total'], after['registration_complete']) == (1, 3, True)
    assert '不含子文件夹' in after['scope']
    assert result['asset_total'] == 3
