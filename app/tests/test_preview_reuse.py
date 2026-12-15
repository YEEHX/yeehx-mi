"""Real small-image cache/LUT and unregistered-folder lifecycle regressions."""
import io
import os
import threading
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from app import db
from app.core import assets, folders, volumes
from app.media import previews, folder_previews, thumbnails
from app.routers.previews import router
from app.tests.test_ephemeral_previews import isolated


def test_navigation_retains_jpeg_but_window_close_respects_other_owner(isolated):
    _, src, aid = isolated
    a = assets.get(aid)
    first = previews.render(a, src, session_id='one')
    previews.release('one')
    assert previews.render(a, src, session_id='one').cached
    assert previews.render(a, src, session_id='two').data == first.data
    previews.release('one', purge=True)
    assert previews.cache_info()['entries'] == 1
    assert previews.render(a, src, session_id='two').cached
    previews.release('two', purge=True)
    assert previews.cache_info()['bytes'] == 0


def test_recent_cache_enforces_ttl_count_and_byte_limits(isolated, monkeypatch):
    _, src, aid = isolated
    a = assets.get(aid)
    monkeypatch.setattr(previews, 'MAX_ENTRIES', 2)
    for px in (160, 200, 240):
        previews.render(a, src, px=px, session_id='test')
    assert previews.cache_info()['entries'] == 2
    assert not previews.render(a, src, px=160).cached  # evicted oldest size
    monkeypatch.setattr(previews, 'MAX_BYTES', 1)
    assert previews.cache_info()['bytes'] == 0
    monkeypatch.setattr(previews, 'MAX_BYTES', 24 * 1024 * 1024)
    previews.render(a, src)
    for entry in previews._CACHE.values():
        entry['time'] -= previews.TTL + 1
    assert previews.cache_info()['entries'] == 0


def test_auto_log_restores_and_manual_original_ancestor_and_source_updates_invalidate(isolated, monkeypatch, tmp_path):
    cfg, src, aid = isolated
    cube = tmp_path / 'invert.cube'
    cube.write_text('LUT_3D_SIZE 2\n' + '\n'.join(f'{1-r} {1-g} {1-b}' for b in (0, 1) for g in (0, 1) for r in (0, 1)))
    cfg.luts = {'S-Log3': str(cube)}; cfg.auto_lut = True
    detections = []
    monkeypatch.setattr(thumbnails, 'detect_auto_lut', lambda p, k: detections.append(str(p)) or 'S-Log3')
    a = assets.get(aid)
    original = previews.render(a, src, apply_lut=False)
    restored = previews.render(a, src, apply_lut=True, session_id='one')
    assert restored.applied_lut == 'S-Log3' and restored.data != original.data
    previews.release('one')
    assert previews.render(a, src, apply_lut=True).cached
    assert len(detections) == 1
    assert assets.get(aid)['facts'] == {}  # browsing doesn't change tagging/color evidence
    folders.set_lut(a['folder_id'], '__none__')
    manual = previews.render(assets.get(aid), src, apply_lut=True)
    assert manual.applied_lut == '' and manual.data == original.data and not manual.cached
    assets.set_lut(aid, 'S-Log3')
    assert previews.render(assets.get(aid), src, apply_lut=True).data == restored.data
    before = cube.stat(); cube.write_text(cube.read_text().replace('1 1 1', '0.9 0.9 0.9'))
    os.utime(cube, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not previews.render(assets.get(aid), src, apply_lut=True).cached
    assets.set_lut(aid, None); folders.set_lut(a['folder_id'], None)
    before = src.stat(); Image.new('RGB', (1200, 800), 'blue').save(src)
    os.utime(src, ns=(before.st_atime_ns, before.st_mtime_ns))
    changed = previews.render(assets.get(aid), src, apply_lut=True)
    assert not changed.cached and changed.data != restored.data and len(detections) == 2


def test_unregistered_folder_shows_image_without_creating_assets_or_covers(isolated, monkeypatch, tmp_path):
    cfg, _, _ = isolated
    new = tmp_path / 'not-opened'; new.mkdir()
    Image.new('RGB', (900, 600), 'green').save(new / 'test.jpg')
    before = db.connect().execute('SELECT COUNT(*) FROM assets').fetchone()[0]
    monkeypatch.setattr(volumes, 'peek', lambda path: {'volume_id': 'preview-vol', 'mount': str(tmp_path), 'rel_path': Path(path).relative_to(tmp_path).as_posix()})
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        response = client.get('/api/previews/folder', params={'path': str(new), 'session_id': 'window'})
        assert response.status_code == 200, response.text
        assert Image.open(io.BytesIO(response.content)).size == (320, 213)
        client.post('/api/previews/release', json={'session_id': 'window'})
        again = client.get('/api/previews/folder', params={'path': str(new), 'session_id': 'window'})
        assert again.headers['x-preview-cache'] == 'hit' and again.content == response.content
        fid = folders.ensure('preview-vol', 'not-opened')
        folders.set_meta(fid, hidden=1)
        assert client.get('/api/previews/folder', params={'path': str(new)}).status_code == 403
        client.post('/api/previews/release', json={'session_id': 'window', 'purge': True})
    assert db.connect().execute('SELECT COUNT(*) FROM assets').fetchone()[0] == before
    assert not cfg.thumbs_dir.exists()
    assert previews.cache_info()['entries'] == 0


def test_folder_sampling_ignores_hidden_and_symlinks_and_bounds_enumeration(isolated, monkeypatch, tmp_path):
    root = tmp_path / 'tree'; root.mkdir()
    hidden = root / 'hidden'; hidden.mkdir()
    Image.new('RGB', (20, 20), 'red').save(hidden / 'private.jpg')
    visible = root / 'visible'; visible.mkdir()
    Image.new('RGB', (20, 20), 'blue').save(visible / 'photo.jpg')
    (root / 'link.jpg').symlink_to(hidden / 'private.jpg')
    fid = folders.ensure('preview-vol', 'tree/hidden'); folders.set_meta(fid, hidden=1)
    info = {'volume_id': 'preview-vol', 'mount': str(tmp_path)}
    assert folder_previews.samples(root, info) == [visible / 'photo.jpg']
    many = tmp_path / 'many'; many.mkdir()
    for n in range(700):
        (many / f'file{n}.txt').touch()
    entries = []
    real_scan = folder_previews.os.scandir
    class Scan:
        def __init__(self, p): self.rows = real_scan(p)
        def __enter__(self): return self
        def __exit__(self, *args): self.rows.close()
        def __iter__(self): return self
        def __next__(self):
            item = next(self.rows); entries.append(item.name); return item
    monkeypatch.setattr(folder_previews.os, 'scandir', Scan)
    assert folder_previews.samples(many, info) == []
    assert len(entries) <= folder_previews.MAX_ENTRIES


def test_registered_deep_descendant_can_represent_parent_without_walking_tree(isolated, monkeypatch, tmp_path):
    _, _, _ = isolated
    deep = tmp_path / 'root' / 'a' / 'b' / 'c' / 'd'; deep.mkdir(parents=True)
    source = deep / 'real.jpg'; Image.new('RGB', (30, 20), 'green').save(source)
    rel = source.relative_to(tmp_path).as_posix(); fid = folders.ensure('preview-vol', str(source.parent.relative_to(tmp_path)))
    st = source.stat(); assets.upsert('preview-vol', fid, rel, source.name, 'photo', st.st_size, st.st_mtime)
    monkeypatch.setattr(folder_previews.os, 'scandir', lambda *_: (_ for _ in ()).throw(AssertionError('known reference must not walk directories')))
    assert folder_previews.samples(tmp_path / 'root', {'volume_id': 'preview-vol', 'mount': str(tmp_path)}) == [source]


def test_unregistered_deep_image_is_used_for_every_ancestor_and_choice_stays_stable(isolated, tmp_path):
    cfg, _, _ = isolated
    root = tmp_path / 'nested'
    deep = root.joinpath(*(f'level-{n}' for n in range(9)))
    deep.mkdir(parents=True)
    image = deep / 'z.jpg'
    Image.new('RGB', (120, 80), 'blue').save(image)
    info = {'volume_id': 'preview-vol', 'mount': str(tmp_path)}
    before = db.connect().execute('SELECT COUNT(*) FROM assets').fetchone()[0]
    first = folder_previews.render(root, info, px=160, session_id='nested', event=threading.Event())
    assert first.source == str(image)
    for ancestor in image.parents:
        if ancestor == tmp_path:
            break
        result = folder_previews.render(ancestor, info, px=160, session_id='nested', event=threading.Event())
        assert result.data == first.data
    folder_previews._SAMPLES.clear()
    Image.new('RGB', (120, 80), 'red').save(root / 'a.jpg')
    again = folder_previews.render(root, info, px=160, session_id='nested', event=threading.Event())
    assert again.source == first.source and again.data == first.data
    assert db.connect().execute('SELECT COUNT(*) FROM assets').fetchone()[0] == before
    assert not cfg.thumbs_dir.exists()


def test_broken_registered_image_does_not_prevent_deep_unregistered_fallback(isolated, tmp_path):
    root = tmp_path / 'mixed'; root.mkdir()
    bad = root / 'broken.jpg'; bad.write_bytes(b'not an image')
    fid = folders.ensure('preview-vol', 'mixed')
    assets.upsert('preview-vol', fid, 'mixed/broken.jpg', bad.name, 'photo', bad.stat().st_size, bad.stat().st_mtime)
    deep = root / 'a' / 'b' / 'c' / 'd' / 'e'; deep.mkdir(parents=True)
    source = deep / 'good.png'; Image.new('RGB', (60, 40), 'green').save(source)
    result = folder_previews.render(root, {'volume_id': 'preview-vol', 'mount': str(tmp_path)},
                                    px=160, session_id='mixed', event=threading.Event())
    assert result.source == str(source)


def test_folder_no_picture_returns_terminal_empty_or_limited_without_image_decode(isolated, tmp_path, monkeypatch):
    from urllib.parse import unquote
    empty = tmp_path / 'empty'; (empty / 'child' / 'leaf').mkdir(parents=True)
    limited = tmp_path / 'too-deep'; (limited / 'child' / 'leaf').mkdir(parents=True)
    monkeypatch.setattr(volumes, 'peek', lambda path: {'volume_id': 'preview-vol', 'mount': str(tmp_path), 'rel_path': Path(path).relative_to(tmp_path).as_posix()})
    monkeypatch.setattr(previews, 'render', lambda *a, **k: (_ for _ in ()).throw(AssertionError('empty folder must not decode')))
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        response = client.get('/api/previews/folder', params={'path': str(empty)})
        assert response.status_code == 204 and not response.content
        assert response.headers['x-preview-state'] == 'empty'
        assert '暂无可用画面' in unquote(response.headers['x-preview-message'])
        monkeypatch.setattr(folder_previews, 'MAX_DIRECTORIES', 2)
        response = client.get('/api/previews/folder', params={'path': str(limited)})
        assert response.status_code == 204 and response.headers['x-preview-state'] == 'limited'
        assert '子文件夹' in unquote(response.headers['x-preview-message'])


def test_disk_entry_can_use_nearby_descendant_with_a_small_global_scan_budget(isolated, tmp_path):
    root = tmp_path / 'drive-small'; child = root / 'project' / 'stills'; child.mkdir(parents=True)
    source = child / 'photo.jpg'; Image.new('RGB', (40, 30), 'red').save(source)
    result = folder_previews.samples(root, {'volume_id': 'new-small-volume', 'mount': str(root)})
    assert result == [source]


def test_sony_auto_lut_streams_header_and_handles_marker_across_chunk_boundary(tmp_path, monkeypatch):
    path = tmp_path / 'camera.mp4'
    marker = b'CaptureGammaEquation" value="S-Log3"'
    path.write_bytes(b'0' * (256 * 1024 - 12) + marker + b'0' * (2 * 1024 * 1024))
    sizes = []; original = Path.open
    class Reader:
        def __init__(self, file): self.file = file
        def __enter__(self): return self
        def __exit__(self, *args): self.file.close()
        def seek(self, *args): return self.file.seek(*args)
        def read(self, size=-1): sizes.append(size); return self.file.read(size)
    def open_file(p, *args, **kwargs):
        file = original(p, *args, **kwargs)
        return Reader(file) if p == path and args and args[0] == 'rb' else file
    monkeypatch.setattr(Path, 'open', open_file)
    assert thumbnails.detect_auto_lut(path, 'video') == 'S-Log3'
    assert max(sizes) == 256 * 1024 and sum(sizes) == 512 * 1024


def test_live_srt_revision_updates_browse_and_formal_export_lut_together(isolated, tmp_path):
    from app.tests.test_capture_sidecars import _dji_srt
    cfg, source, aid = isolated
    cfg.auto_lut = True
    assets.set_facts(aid, {'auto_lut': ''})
    sidecar = source.with_suffix('.SRT')
    sidecar.write_text(_dji_srt(color_mode='d_log'))
    assert previews.effective_lut(assets.get(aid), source) == 'D-Log'
    assert thumbnails.effective_lut(assets.get(aid)) == 'D-Log'
    sidecar.write_text(_dji_srt(color_mode='d_log_m'))
    assert previews.effective_lut(assets.get(aid), source) == 'D-Log M'
    assert thumbnails.effective_lut(assets.get(aid)) == 'D-Log M'
    assets.set_lut(aid, '__none__')
    assert previews.effective_lut(assets.get(aid), source) == '__none__'
    assert thumbnails.effective_lut(assets.get(aid)) == '__none__'


def test_expiry_timer_uses_next_entry_deadline_instead_of_another_full_ttl(isolated, monkeypatch):
    import time
    _, src, aid = isolated
    previews.render(assets.get(aid), src)
    entry = next(iter(previews._CACHE.values()))
    entry['time'] = time.monotonic() - previews.TTL + .05
    if previews._SWEEP_TIMER:
        previews._SWEEP_TIMER.cancel()
        previews._SWEEP_TIMER = None
    delays = []
    class Timer:
        def __init__(self, delay, callback): delays.append(delay)
        def start(self): pass
        def cancel(self): pass
    monkeypatch.setattr(previews.threading, 'Timer', Timer)
    previews._schedule_sweep()
    assert 0 < delays[0] <= .1, 'recent cache hits must not postpone expiry by an extra TTL'
    previews.clear()


def test_volume_entry_stops_after_64_entries_before_descending_further(isolated, tmp_path, monkeypatch):
    root = tmp_path / 'drive'; root.mkdir()
    child = root / 'do-not-walk'; child.mkdir()
    Image.new('RGB', (20, 20), 'red').save(child / 'media.jpg')
    for i in range(100): (root / f'note-{i}.txt').touch()
    scanned = []; real = folder_previews.os.scandir
    def scan(path): scanned.append(path); return real(path)
    monkeypatch.setattr(folder_previews.os, 'scandir', scan)
    assert folder_previews.samples(root, {'volume_id': 'new-empty-volume', 'mount': str(root)}) == []
    assert scanned == [root], 'a drive access card must stop at its small total entry budget'


def test_slow_folder_resolution_does_not_block_event_loop_and_disconnect_returns_promptly(isolated, monkeypatch, tmp_path):
    import asyncio
    import time
    from fastapi import HTTPException
    from app.routers import previews as routes
    entered = threading.Event()
    def slow_peek(path):
        entered.set(); time.sleep(.25)
        return {'volume_id': 'preview-vol', 'mount': str(tmp_path), 'rel_path': ''}
    monkeypatch.setattr(volumes, 'peek', slow_peek)
    class Request:
        async def is_disconnected(self): return entered.is_set()
    async def check():
        started = time.monotonic()
        task = asyncio.create_task(routes.folder_preview(str(tmp_path), Request()))
        await asyncio.sleep(.03)
        assert time.monotonic() - started < .15
        try: await task
        except HTTPException as exc: assert exc.status_code == 499
        else: raise AssertionError('disconnect must stop the response')
        assert time.monotonic() - started < .2
    asyncio.run(check())


def test_folder_deadline_cancels_decode_with_folder_specific_message(isolated, monkeypatch, tmp_path):
    import asyncio
    import time
    from fastapi import HTTPException
    from app.routers import previews as routes
    original_timer = threading.Timer
    monkeypatch.setattr(routes.threading, 'Timer', lambda delay, fn: original_timer(.03 if delay == 8.0 else delay, fn))
    monkeypatch.setattr(volumes, 'peek', lambda path: {'volume_id': 'preview-vol', 'mount': str(tmp_path), 'rel_path': ''})
    cancelled = threading.Event()
    def decode(*args, **kwargs):
        try:
            while True:
                from app.media import cancellation
                cancellation.checkpoint(); time.sleep(.005)
        finally: cancelled.set()
    monkeypatch.setattr(folder_previews, 'render', decode)
    class Request:
        async def is_disconnected(self): return False
    async def check():
        try: await routes.folder_preview(str(tmp_path), Request())
        except HTTPException as exc:
            assert exc.status_code == 408 and '文件夹' in exc.detail and '格式' not in exc.detail
        else: raise AssertionError('deadline must return an actionable timeout')
    asyncio.run(check())
    assert cancelled.wait(.3)


def test_folder_owned_release_cancels_path_resolution_before_sampling(isolated, monkeypatch, tmp_path):
    import asyncio
    import time
    from fastapi import HTTPException
    from app.routers import previews as routes
    entered = threading.Event()
    def slow_peek(path):
        entered.set(); time.sleep(.12)
        return {'volume_id': 'preview-vol', 'mount': str(tmp_path), 'rel_path': ''}
    monkeypatch.setattr(volumes, 'peek', slow_peek)
    monkeypatch.setattr(folder_previews, 'render', lambda *a, **k: (_ for _ in ()).throw(AssertionError('released folder must not sample')))
    class Request:
        async def is_disconnected(self): return False
    async def check():
        task = asyncio.create_task(routes.folder_preview(str(tmp_path), Request(), session_id='gone-folder', preview_id='folder-card'))
        while not entered.is_set(): await asyncio.sleep(.005)
        previews.release('gone-folder', ['folder-card'])
        try: await task
        except HTTPException as exc: assert exc.status_code == 499
        else: raise AssertionError('owned release must cancel before sampling')
    asyncio.run(check())
    assert previews.cache_info()['active_reads'] == 0


def test_asset_path_resolution_is_off_event_loop_and_owned_release_cancels_it(isolated, monkeypatch):
    import asyncio
    import time
    from fastapi import HTTPException
    from app.routers import previews as routes
    _, source, aid = isolated
    entered = threading.Event()
    def slow_path(asset): entered.set(); time.sleep(.25); return source
    monkeypatch.setattr(volumes, 'abspath', slow_path)
    monkeypatch.setattr(previews, 'render_to', lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('cancelled path must never decode')))
    class Request:
        async def is_disconnected(self): return False
    async def check():
        started = time.monotonic()
        task = asyncio.create_task(routes.preview(aid, Request(), session_id='gone'))
        while not entered.is_set(): await asyncio.sleep(.005)
        assert time.monotonic() - started < .1
        previews.release('gone', purge=True)
        try: await task
        except HTTPException as exc: assert exc.status_code == 499
        else: raise AssertionError('owned release must cancel before decode')
    asyncio.run(check())
    assert previews.cache_info()['active_reads'] == 0
