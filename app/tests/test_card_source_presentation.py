"""Card hydration never probes historical disks or treats stale flags as proof."""
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app import db
from app.core import assets, projects, search, volumes
from app.main import _cards, api_duplicates
from app.routers import projects as project_routes
from app.routers.previews import router as preview_router
from app.tests.test_ephemeral_previews import isolated


REAL_ABSPATH = volumes.abspath


def forbid_probe(*args, **kwargs):
    pytest.fail('Card presentation must not probe or rediscover mounted volumes')


def add_source(pid, sid, volume_id, rel_path=''):
    db.write(lambda c: c.execute('INSERT INTO project_sources VALUES (?,?,?,?,?,?,?)',
                                 (sid, pid, volume_id, rel_path, sid, 'unknown', db.now())))


@pytest.mark.parametrize('historical_online', [0, 1])
def test_cards_search_projects_and_duplicates_use_only_saved_relevant_volumes(isolated, monkeypatch, historical_online):
    _, src, aid = isolated
    volumes.register('preview-vol', name='原片卷', mount=str(src.parent), uuid='saved-uuid')
    volumes.register('unrelated-old-volume', name='不相关的历史卷', mount='/Volumes/not-mounted')
    db.write(lambda c: c.execute('UPDATE volumes SET online=?', (historical_online,)))
    pid = projects.create('项目')['project_id']
    projects.add_items(pid, [aid])
    add_source(pid, 'src-one', 'preview-vol')
    asset = assets.get(aid)
    second = assets.upsert('preview-vol', asset['folder_id'], 'other.jpg', 'other.jpg', 'photo', 1, 1)
    db.write(lambda c: c.execute('UPDATE assets SET content_id=? WHERE asset_id IN (?,?)', ('same-content', aid, second)))
    reads = []
    original = volumes.registered_many
    def saved(ids):
        ids = list(ids)
        reads.extend(ids)
        return original(ids)
    monkeypatch.setattr(volumes, 'registered_many', saved)
    for name in ('list_volumes', 'resolve_mount', '_rediscover', '_volume_uuid'):
        monkeypatch.setattr(volumes, name, forbid_probe)

    cards = _cards([asset]) + search._hydrate([aid])
    assert all(c['source_state'] == 'unknown' and c['volume_label'] == '原片卷' for c in cards)
    app = FastAPI(); app.include_router(project_routes.router)
    with TestClient(app) as client:
        for endpoint in (f'/api/projects/{pid}', f'/api/projects/{pid}/selections'):
            response = client.get(endpoint)
            assert response.status_code == 200, response.text
            assert response.json()['items'][0]['source_state'] == 'unknown'
        sources = client.get(f'/api/projects/{pid}/selections').json()['sources']
        assert sources[0]['source_state'] == 'unknown' and sources[0]['online'] is None
    groups = api_duplicates(limit=80, include_ignored=0)['groups']
    assert groups and all(c['source_state'] == 'unknown' and c['online'] is None for c in groups[0]['items'])
    assert reads and set(reads) == {'preview-vol'}
    assert set(original(['preview-vol', 'absent'])) == {'preview-vol'}


def test_transient_identity_failure_keeps_card_unknown_and_preview_refuses_unverified_path(isolated, monkeypatch):
    cfg, src, aid = isolated
    volumes.register('preview-vol', name='在线但系统查询暂时失败', mount=str(src.parent), uuid='saved-uuid')
    cfg.thumbs_dir.mkdir(parents=True, exist_ok=True)
    offline = cfg.thumbs_dir / 'offline.jpg'
    Image.new('RGB', (32, 24), 'blue').save(offline)
    db.write(lambda c: c.execute('UPDATE assets SET thumb_path=? WHERE asset_id=?', (str(offline), aid)))
    probes = []
    monkeypatch.setattr(volumes, 'abspath', REAL_ABSPATH)
    monkeypatch.setattr(volumes, '_volume_uuid', lambda mount: probes.append(str(mount)) or None)
    monkeypatch.setattr(volumes, '_rediscover', lambda volume_id: None)
    card = search._hydrate([aid])[0]
    assert card['source_state'] == 'unknown' and card['thumb'] == str(offline)
    assert not probes  # A stored offline thumbnail does not stop a fresh source check.
    assert src.is_file()
    app = FastAPI(); app.include_router(preview_router)
    with TestClient(app) as client:
        response = client.get(f'/api/asset/{aid}/preview')
        assert response.status_code == 409  # Existing path is not proof of matching disk.
        assert probes
        # Once source identity can be confirmed, the same card can preview normally.
        monkeypatch.setattr(volumes, 'peek', lambda p: {'volume_id': 'preview-vol'})
        response = client.get(f'/api/asset/{aid}/preview')
        assert response.status_code == 200 and response.headers['content-type'] == 'image/jpeg'
    assert src.is_file() and offline.is_file()


def test_project_browse_verifies_only_selected_volume_and_rejects_wrong_identity(isolated, monkeypatch):
    _, src, aid = isolated
    chosen = src.parent / 'chosen'; chosen.mkdir()
    Image.new('RGB', (30, 20), 'green').save(chosen / 'new.jpg')
    volumes.register('preview-vol', name='chosen', mount=str(src.parent), uuid='saved-uuid')
    volumes.register('unrelated-old-volume', name='other', mount='/Volumes/other')
    pid = projects.create('多个真实来源')['project_id']
    add_source(pid, 'chosen-source', 'preview-vol', 'chosen')
    add_source(pid, 'other-source', 'unrelated-old-volume')
    verified = []
    def verify(vid):
        verified.append(vid)
        assert vid == 'preview-vol'
        return src.parent
    monkeypatch.setattr(volumes, 'resolve_mount', verify)
    monkeypatch.setattr(volumes, 'list_volumes', forbid_probe)
    monkeypatch.setattr(volumes, 'identify', lambda p: {'volume_id': 'preview-vol', 'mount': str(src.parent),
                                                     'rel_path': Path(p).relative_to(src.parent).as_posix()})
    result = projects.browse_source(pid, 'chosen-source')
    assert verified == ['preview-vol']
    assert result['source']['source_state'] == 'online' and len(result['items']) == 1
    assert result['items'][0]['source_state'] == 'unknown'  # Actual file checks stay on demand.
    monkeypatch.setattr(volumes, 'identify', lambda p: {'volume_id': 'different-mounted-disk'})
    with pytest.raises(projects.InvalidProject, match='身份已变化'):
        projects.browse_source(pid, 'chosen-source')
