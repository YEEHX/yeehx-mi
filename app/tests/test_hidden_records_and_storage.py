"""Hidden-path checks and cache cleanup never delete or reinterpret user media."""
import os
import time
from pathlib import Path
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import db
from app.core import assets, folders, volumes, hidden_records, semantic_service, osplat, tags
from app.media import storage
from app.routers.hidden import router as hidden_router
from app.routers.storage import router as storage_router
from app.tests.test_ephemeral_previews import isolated


def home_records(tmp_path, monkeypatch):
    home = tmp_path / 'user'; desktop = home / 'Desktop'; desktop.mkdir(parents=True)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    monkeypatch.setattr(osplat, 'IS_MAC', True)
    rel = desktop.as_posix().strip('/')
    for vid in ('old-root', 'new-root'):
        volumes.register(vid, name='本机系统盘', uuid=vid, mount='/')
    old = folders.ensure('old-root', rel); new = folders.ensure('new-root', rel)
    folders.set_meta(old, hidden=1); folders.set_meta(new, hidden=1)
    monkeypatch.setattr(volumes, 'peek', lambda path: {'volume_id': 'new-root', 'mount': '/', 'rel_path': str(path).strip('/'), 'name': '本机系统盘'})
    return desktop, rel, old, new


def test_snapshot_alias_hides_same_home_path_and_restore_clears_duplicates(isolated, tmp_path, monkeypatch):
    desktop, rel, old, new = home_records(tmp_path, monkeypatch)
    folders.set_meta(new, hidden=0)
    assert folders.is_hidden_path('new-root', rel + '/clip.mp4')
    assert rel in folders.hidden_paths_for_volume('new-root')
    volumes.register('external', name='外置盘', uuid='external', mount=str(tmp_path / 'external'))
    assert not folders.is_hidden_path('external', rel + '/clip.mp4')
    checked = hidden_records.check(folders.get(old))
    assert checked['path_state'] == 'available' and checked['system_path_compatible']
    aid = assets.upsert('new-root', new, rel + '/clip.mp4', 'clip.mp4', 'video', 1, 1)
    # The real shared SQL predicate covers search, semantic, projects and export filters.
    clause = folders.hidden_volume_sql('hf', 'a')
    assert not db.connect().execute(
        f"SELECT a.asset_id FROM assets a WHERE a.asset_id=? AND NOT EXISTS ("
        f"SELECT 1 FROM folders hf WHERE hf.hidden=1 AND {clause} AND a.rel_path LIKE hf.rel_path||'/%')", (aid,)).fetchone()
    folders.set_meta(new, hidden=1)
    semantic_service.set_folder_hidden(old, False)
    assert not folders.get(old)['hidden'] and not folders.get(new)['hidden']
    assert not folders.is_hidden_path('new-root', rel + '/clip.mp4')
    assert assets.get(aid) and desktop.is_dir()


def test_forget_missing_path_only_removes_hidden_flags_and_preserves_renamed_media(isolated, tmp_path, monkeypatch):
    desktop, rel, old, new = home_records(tmp_path, monkeypatch)
    source = desktop / 'original.mp4'; source.write_bytes(b'original')
    aid = assets.upsert('old-root', old, rel + '/original.mp4', 'original.mp4', 'video', 8, 1)
    assets.set_fields(aid, note='keep note', score=4)
    renamed = desktop.with_name('Renamed Desktop'); desktop.rename(renamed)
    assert hidden_records.check(folders.get(old))['can_forget']
    app = FastAPI(); app.include_router(hidden_router)
    with TestClient(app) as client:
        assert client.post(f'/api/hidden/{old}/forget', json={}).status_code == 400
        response = client.post(f'/api/hidden/{old}/forget', json={'confirmed': True})
        assert response.status_code == 200, response.text
        assert response.json()['removed_hidden_records'] == 2 and response.json()['files_deleted'] == 0
    assert folders.get(old) and folders.get(new)
    assert not folders.get(old)['hidden'] and not folders.get(new)['hidden']
    assert assets.get(aid)['note'] == 'keep note' and assets.get(aid)['score'] == 4
    assert (renamed / 'original.mp4').read_bytes() == b'original'


@pytest.mark.parametrize('state', ['offline', 'identity_changed', 'unknown', 'available'])
def test_explicit_forget_works_in_any_state_without_probing_or_deleting(isolated, tmp_path, monkeypatch, state):
    mount = tmp_path / 'external'
    volumes.register('external', name='外置盘', uuid='original-uuid', mount=str(mount))
    fid = folders.ensure('external', 'folder'); folders.set_meta(fid, hidden=1)
    aid = assets.upsert('external', fid, 'folder/original.mp4', 'original.mp4', 'video', 8, 1)
    assets.set_fields(aid, note='keep offline note', score=4)
    monkeypatch.setattr(osplat, 'candidate_mounts', lambda: [])
    if state == 'available':
        source = mount / 'folder/original.mp4'; source.parent.mkdir(parents=True); source.write_bytes(b'original')
        monkeypatch.setattr(volumes, 'peek', lambda _: {'volume_id': 'external', 'mount': str(mount)})
    elif state == 'identity_changed':
        mount.mkdir()
        monkeypatch.setattr(volumes, 'peek', lambda _: {'volume_id': 'another-disk', 'mount': str(mount)})
    elif state == 'unknown':
        monkeypatch.setattr(hidden_records, 'inspect_volume', lambda _: {'volume_state': 'unknown', 'mount': None, 'identity_verified': False})
    assert hidden_records.check(folders.get(fid))['path_state'] == state
    monkeypatch.setattr(hidden_records, 'check', lambda *a, **k: pytest.fail('removing a preference must not probe a disk'))
    monkeypatch.setattr(hidden_records, 'inspect_volume', lambda *a, **k: pytest.fail('must not inspect a disk'))
    app = FastAPI(); app.include_router(hidden_router)
    with TestClient(app) as client:
        assert client.post(f'/api/hidden/{fid}/forget', json={}).status_code == 400
        assert folders.get(fid)['hidden']
        response = client.post(f'/api/hidden/{fid}/forget', json={'confirmed': True})
        assert response.status_code == 200
        result = response.json()
    assert result['files_deleted'] == result['records_deleted'] == 0
    assert '接回' in result['note'] and '不存在' not in result['note']
    assert not folders.get(fid)['hidden']
    assert assets.get(aid)['note'] == 'keep offline note' and assets.get(aid)['score'] == 4
    if state == 'available':
        assert source.read_bytes() == b'original'


def test_eject_between_identity_check_and_missing_stat_is_not_missing(isolated, tmp_path, monkeypatch):
    mount = tmp_path / 'external'; mount.mkdir()
    volumes.register('external', name='外置盘', uuid='uuid', mount=str(mount))
    fid = folders.ensure('external', 'missing'); folders.set_meta(fid, hidden=1)
    monkeypatch.setattr(hidden_records, 'inspect_volume', lambda v: {'volume_state': 'online', 'mount': str(mount), 'identity_verified': True})
    monkeypatch.setattr(volumes, 'peek', lambda path: {'volume_id': 'system-disk', 'mount': '/'})
    result = hidden_records.check(folders.get(fid))
    assert result['path_state'] == 'unknown' and result['can_forget'] is True


def test_cache_inventory_and_cleanup_protect_saved_manual_folder_and_reference_images(isolated):
    cfg, source, aid = isolated
    root = cfg.thumbs_dir; root.mkdir(parents=True)
    def old(name):
        path = root / name; path.write_bytes(name.encode()); os.utime(path, (time.time()-172800,)*2); return path
    manual = old(aid + '.jpg')
    assets.set_fields(aid, thumb_path=manual.name, note='preserved', score=4)
    assets.set_facts(aid, {'preview_ts': 4})
    folder = old('a1111111111111111.jpg')
    folders.set_meta(assets.get(aid)['folder_id'], cover_thumb=folder.name)
    reference = old('a2222222222222222.jpg')
    tag = tags.add('参考', ref_images=[{'type': 'file', 'path': reference.name}])
    orphan = old('a3333333333333333.jpg')
    unknown = old('user-export.jpg')
    fresh = root / 'a4444444444444444.jpg'; fresh.write_bytes(b'new')
    exported = cfg.out_dir / 'downloads/user.jpg'; exported.parent.mkdir(); exported.write_bytes(b'export')
    outside_reference = cfg.out_dir / 'refs/user.jpg'; outside_reference.parent.mkdir(); outside_reference.write_bytes(b'reference')
    report = storage.inventory()
    assert report['cleanup']['legacy_covers']['files'] == 1
    assert report['cleanup']['legacy_covers']['bytes'] == orphan.stat().st_size
    app = FastAPI(); app.include_router(storage_router)
    with TestClient(app) as client:
        assert client.post('/api/storage/cleanup', json={'category': 'legacy_covers'}).status_code == 400
        response = client.post('/api/storage/cleanup', json={'category': 'legacy_covers', 'confirmed': True})
        assert response.status_code == 200, response.text
        assert response.json()['removed_files'] == 1
        assert response.json()['storage']['cleanup']['legacy_covers']['files'] == 0
    assert not orphan.exists()
    assert all(path.exists() for path in (manual, folder, reference, unknown, fresh, source, exported, outside_reference))
    assert assets.get(aid)['thumb_path'] == manual.name and tags.get(tag['id'])
    assert assets.get(aid)['facts']['preview_ts'] == 4


def test_manual_preview_without_thumb_pointer_still_cannot_be_old_cache(isolated):
    cfg, source, aid = isolated
    cfg.thumbs_dir.mkdir(parents=True); saved = cfg.thumbs_dir / (aid + '.jpg'); saved.write_bytes(b'manual')
    os.utime(saved, (time.time()-172800,)*2)
    assets.set_facts(aid, {'preview_ts': 3})
    assert storage.inventory()['cleanup']['legacy_covers']['files'] == 0
    assert storage.cleanup_legacy_covers()['removed_files'] == 0 and saved.exists()
