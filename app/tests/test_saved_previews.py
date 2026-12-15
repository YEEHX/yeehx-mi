"""Saved preview acceptance: source-independent reuse and atomic lifecycle."""
import threading
from pathlib import Path
from PIL import Image
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import db, tasks
from app.core import assets, folders, volumes
from app.media import saved_previews, thumbnails, previews, frames, cancellation
from app.routers.previews import router
from app.scan import scanner
from app.tests.test_ephemeral_previews import isolated


def saved(cfg, aid, size=(1536, 1024), color='red'):
    cfg.thumbs_dir.mkdir(exist_ok=True, parents=True)
    path = cfg.thumbs_dir / (aid + '.jpg')
    Image.new('RGB', size, color).save(path, quality=95)
    assets.set_fields(aid, thumb_path=path.name, thumb_lut='S-Log3')
    return path


def test_saved_red_route_never_probes_original_or_applies_lut(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid)
    assets.set_fields(aid, kind='red')
    monkeypatch.setattr(volumes, 'abspath', lambda _: (_ for _ in ()).throw(AssertionError('must not probe original')))
    monkeypatch.setattr(thumbnails, 'lut_filter_for', lambda _: (_ for _ in ()).throw(AssertionError('must not transform saved pixels')))
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        result = client.get('/api/asset/' + aid + '/preview')
    assert result.status_code == 200 and result.content == path.read_bytes()
    assert result.headers['x-preview-lut'] == 'S-Log3'


def test_folder_saved_reference_works_without_decoder_and_manual_selection_is_reference(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid)
    a = assets.get(aid); fid = a['folder_id']
    before = a['facts'].copy()
    selected = saved_previews.choose(fid, aid)
    assert selected['preview_mode'] == 'manual'
    assert folders.get(fid)['cover_thumb'] == path.name
    monkeypatch.setattr(volumes, 'resolve_mount', lambda _: (_ for _ in ()).throw(AssertionError('no disk probe')))
    scanner.repair_folder_covers([fid])
    assert folders.get(fid)['preview_asset_id'] == aid
    assert len(list(cfg.thumbs_dir.iterdir())) == 1 and assets.get(aid)['facts'] == before
    assert saved_previews.choose(fid)['preview_mode'] == 'auto'


def test_compression_offline_preserves_lut_metadata_and_is_idempotent(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid); original = path.stat().st_size
    monkeypatch.setattr(volumes, 'abspath', lambda _: None)
    monkeypatch.setattr(thumbnails, 'lut_filter_for', lambda _: (_ for _ in ()).throw(AssertionError('LUT must not run')))
    result = saved_previews.compress(aid)
    assert result['ok'] and result['bytes'] < original and result['lut_reapplied'] is False
    with Image.open(path) as img: assert img.size == (768, 512)
    assert assets.get(aid)['thumb_lut'] == 'S-Log3'
    before = path.read_bytes(); saved_previews.compress(aid)
    assert path.read_bytes() == before


def test_failed_encoding_or_offline_regeneration_keeps_existing_picture(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid); before = path.read_bytes()
    monkeypatch.setattr(volumes, 'abspath', lambda _: None)
    assert not thumbnails.regenerate_effective(aid)['ok']
    assert path.read_bytes() == before and assets.get(aid)['thumb_path'] == path.name


def test_fill_skips_valid_but_includes_invalid_stale_and_excludes_hidden(isolated):
    cfg, src, aid = isolated
    path = saved(cfg, aid)
    assert saved_previews.queue([aid])['count'] == 0
    assets.set_facts(aid, {'preview_stale': True})
    assert saved_previews.queue([aid])['count'] == 1
    assets.set_facts(aid, {'preview_stale': False}); path.write_bytes(b'broken jpeg')
    assert saved_previews.queue([aid])['count'] == 1
    folders.set_meta(assets.get(aid)['folder_id'], hidden=1)
    assert saved_previews.queue([aid])['count'] == 0


def test_new_generation_is_small_and_does_not_require_tagging(isolated):
    cfg, src, aid = isolated
    assert thumbnails.regenerate_effective(aid)['ok']
    a = assets.get(aid)
    with Image.open(cfg.thumbs_dir / a['thumb_path']) as im: assert max(im.size) == 768
    assert a['status'] == 'pending' and a['facts']['preview_encoding']['quality'] == 80


def test_hidden_cleanup_preserves_annotations_and_fixes_parent_borrowed_reference(isolated):
    from app.core.semantic_service import set_folder_hidden
    cfg, src, aid = isolated
    fid = folders.ensure('preview-vol', 'hidden')
    assets.set_fields(aid, note='keep note', score=4)
    db.write(lambda c: c.execute('UPDATE assets SET folder_id=?,rel_path=? WHERE asset_id=?', (fid, 'hidden/gold.jpg', aid)))
    path = saved(cfg, aid); root = folders.ensure('preview-vol', '')
    folders.set_meta(root, cover_thumb=path.name, preview_asset_id=aid)
    previews.render(assets.get(aid), src)
    plan = saved_previews.cleanup_plan(fid)
    assert plan['count'] == 1 and plan['bytes'] == path.stat().st_size
    outcome = set_folder_hidden(fid, True)
    assert outcome['preview_cleanup']['count'] == 1 and not path.exists()
    a = assets.get(aid)
    assert a['note'] == 'keep note' and a['score'] == 4 and src.exists() and not a['thumb_path']
    assert not folders.get(root)['cover_thumb'] and not previews.cache_info()['entries']
    set_folder_hidden(fid, False)
    assert not path.exists()  # restoration does not trigger whole-disk generation


def test_hidden_during_decode_cannot_republish(isolated, monkeypatch):
    from app.core.semantic_service import set_folder_hidden
    cfg, src, aid = isolated
    path = saved(cfg, aid)
    started, release = threading.Event(), threading.Event()
    original = frames.photo_derivative
    def slow(*args):
        started.set(); assert release.wait(3)
        return original(*args)
    monkeypatch.setattr(frames, 'photo_derivative', slow)
    result = []
    def worker():
        try: result.append(thumbnails.regenerate_effective(aid))
        finally: db.close_local()
    t = threading.Thread(target=worker); t.start()
    assert started.wait(2)
    set_folder_hidden(assets.get(aid)['folder_id'], True)
    release.set(); t.join(3)
    assert not t.is_alive() and not result[0]['ok'] and not path.exists()
    assert not assets.get(aid)['thumb_path']


def test_scope_task_discovers_without_ai_and_resumes_per_asset(isolated, monkeypatch, tmp_path):
    cfg, src, aid = isolated
    root = tmp_path / 'tree'; root.mkdir()
    for n in range(3): Image.new('RGB', (64,32), 'green').save(root / f'{n}.jpg')
    hidden = root / 'hidden'; hidden.mkdir(); Image.new('RGB', (30,20)).save(hidden / 'private.jpg')
    folders.set_meta(folders.ensure('preview-vol', 'tree/hidden'), hidden=1)
    monkeypatch.setattr(volumes, 'resolve_mount', lambda _: tmp_path)
    monkeypatch.setattr(volumes, 'abspath', lambda a: tmp_path / a['rel_path'])
    tasks.register("preview_tree", scanner._h_preview_scope, workers=1)
    result = scanner.fill_thumbs('preview-vol', 'tree')
    tid = result['task_id']
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    tasks.MANAGER._run_task(task)  # discovery only, no original decode
    assert db.connect().execute('SELECT COUNT(*) FROM task_items WHERE task_id=?', (tid,)).fetchone()[0] == 4
    tasks.pause_task(tid); assert tasks.resume_task(tid)
    tasks.MANAGER._run_task(task)
    row = db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone()
    assert row['status'] == 'done' and row['done'] == 4
    assert len(list(cfg.thumbs_dir.glob('*.jpg'))) == 3
    assert not db.connect().execute("SELECT 1 FROM tasks WHERE queue='ai'").fetchone()
    assert not assets.get_by_path('preview-vol','tree/hidden/private.jpg')
    assert saved_previews.states(saved_previews.scope_assets('preview-vol', 'tree'))


def test_first_fixed_browse_saves_only_opted_in_folder_and_reports_saved_header(isolated):
    cfg, src, aid = isolated
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        response = client.get(f'/api/asset/{aid}/preview')
        assert response.headers['x-preview-saved'] == '0' and not assets.get(aid)['thumb_path']
        fid = assets.get(aid)['folder_id']
        assert client.post(f'/api/folder/{fid}/preview', json={'save_on_browse': True}).status_code == 200
        response = client.get(f'/api/asset/{aid}/preview')
        assert response.headers['x-preview-saved'] == '1'
        assert response.headers['x-preview-source-checked'] == '0'
        result = client.post('/api/previews/states', json={'asset_ids': [aid]}).json()['assets'][0]
        assert result['preview_state'] == 'saved' and result['thumb']


def test_cancelled_compression_keeps_old_bytes_and_can_resume(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid); before = path.read_bytes()
    result = saved_previews.queue([aid], mode='compress')
    tid = result['task_id']; task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    original = saved_previews.encode
    def stop_after_encode(*args):
        result = original(*args); tasks.cancel_task(tid); return result
    monkeypatch.setattr(saved_previews, 'encode', stop_after_encode)
    tasks.register('preview_compress', scanner._h_thumb_gen)
    tasks.MANAGER._run_task(task)
    assert path.read_bytes() == before
    assert db.connect().execute('SELECT status FROM tasks WHERE task_id=?', (tid,)).fetchone()[0] == 'cancelled'
    assert tasks.resume_task(tid)
    monkeypatch.setattr(saved_previews, 'encode', original)
    tasks.MANAGER._run_task(task)
    assert path.stat().st_size < len(before)
    assert db.connect().execute('SELECT status FROM tasks WHERE task_id=?', (tid,)).fetchone()[0] == 'done'


def test_hiding_then_restoring_does_not_resume_preexisting_scope_jobs(isolated):
    from app.core.semantic_service import set_folder_hidden
    cfg, src, aid = isolated
    fid = assets.get(aid)['folder_id']
    queued = saved_previews.queue([aid], mode='regenerate'); tid = queued['task_id']
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    set_folder_hidden(fid, True); set_folder_hidden(fid, False)
    scanner._h_thumb_gen(task, aid)
    assert not assets.get(aid)['thumb_path']
    assert saved_previews.excluded(tid, assets.get(aid)) is True
    new = saved_previews.queue([aid])
    assert not saved_previews.excluded(new['task_id'], assets.get(aid))


def test_fixed_preview_pixels_apply_lut_but_original_preview_does_not(isolated, monkeypatch, tmp_path):
    import io
    cfg, src, aid = isolated
    cube = tmp_path / 'invert.cube'
    cube.write_text('LUT_3D_SIZE 2\n' + '\n'.join(f'{1-r} {1-g} {1-b}' for b in (0,1) for g in (0,1) for r in (0,1)))
    cfg.auto_lut = True; cfg.luts = {'S-Log3': str(cube)}
    monkeypatch.setattr(thumbnails, 'detect_auto_lut', lambda *_: 'S-Log3')
    assert thumbnails.regenerate_effective(aid)['ok']
    fixed = saved_previews.read(assets.get(aid))
    direct = previews.render(assets.get(aid), src, apply_lut=False)
    with Image.open(io.BytesIO(fixed.data)) as im: corrected = im.getpixel((10,10))
    with Image.open(io.BytesIO(direct.data)) as im: original = im.getpixel((10,10))
    assert corrected[2] > 180 and corrected[0] < 60
    assert original[0] > 180 and original[2] < 60
    assert assets.get(aid)['thumb_lut'] == 'S-Log3' and direct.applied_lut == ''


def test_hidden_cleanup_includes_unregistered_memory_and_exact_temporary_files(isolated):
    from app.core.semantic_service import set_folder_hidden
    cfg, src, aid = isolated
    fid = folders.ensure('preview-vol', 'hidden')
    fake = {'asset_id': 'unregistered', 'volume_id': 'preview-vol', 'rel_path': 'hidden/new.jpg', 'kind': 'photo', 'facts': {}}
    previews.render(fake, src)
    assert previews.cache_info()['entries'] == 1
    db.write(lambda c: c.execute('UPDATE assets SET folder_id=?,rel_path=? WHERE asset_id=?', (fid, 'hidden/gold.jpg', aid)))
    temporary = cfg.out_dir / 'cand'; temporary.mkdir(parents=True)
    remove = temporary / f'{aid}_0.jpg'; Image.new('RGB',(10,10)).save(remove)
    keep = temporary / 'user-picture.jpg'; Image.new('RGB',(10,10)).save(keep)
    assert saved_previews.cleanup_plan(fid)['count'] == 1
    result = set_folder_hidden(fid, True)
    assert result['preview_cleanup']['count'] == 1 and not remove.exists() and keep.exists()
    assert previews.cache_info()['entries'] == 0


def test_hiding_clears_old_failure_state_without_claiming_new_preview(isolated):
    from app.core.semantic_service import set_folder_hidden
    cfg, src, aid = isolated
    saved(cfg, aid)
    tid = saved_previews.queue([aid], mode='regenerate')['task_id']
    db.write(lambda c: c.execute("UPDATE tasks SET status='failed',failed=1 WHERE task_id=?", (tid,)))
    db.write(lambda c: c.execute("UPDATE task_items SET status='failed',error='prior failure' WHERE task_id=?", (tid,)))
    fid = assets.get(aid)['folder_id']
    set_folder_hidden(fid, True); set_folder_hidden(fid, False)
    assert saved_previews.states([assets.get(aid)])[aid] == 'missing'


def test_minimal_internal_preview_without_library_identity_still_works(isolated):
    _, src, aid = isolated
    result = previews.render({'asset_id': 'standalone-frame', 'kind': 'photo', 'facts': {}}, src)
    assert result.data and result.width > 0
    previews.invalidate_scope('preview-vol', '')
    # A standalone internal preview cannot be associated with an unrelated scope.
    assert previews.render({'asset_id': 'standalone-frame', 'kind': 'photo', 'facts': {}}, src).cached
