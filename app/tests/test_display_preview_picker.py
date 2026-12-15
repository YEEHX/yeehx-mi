"""Display choices must not mutate AI evidence or destroy a usable fixed picture."""
import threading
from PIL import Image
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import db
from app.core import assets, folders
from app.media import saved_previews, thumbnails, frames, folder_previews
from app.routers.previews import router
from app.tests.test_ephemeral_previews import isolated
from app.tests.test_saved_previews import saved


def test_display_choice_updates_pixels_but_preserves_tagging_and_export(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid); before = path.read_bytes()
    assets.set_fields(aid, kind='video', status='tagged', desc_ai='keep description')
    assets.set_facts(aid, {'duration': 10, 'rep_ts': 2, 'export_ts': 3, 'preview_ts': 5, 'tagging_stale': False})
    def decode(source, ts, target, *args):
        assert source == src and ts == 7.25
        Image.new('RGB', (960, 540), 'blue').save(target)
        return True, ''
    monkeypatch.setattr(frames, '_grab_detailed', decode)
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        candidates = client.get(f'/api/asset/{aid}/preview_candidates').json()
        assert candidates['current_ts'] == 5 and len(candidates['candidates']) == 12
        assert all('/preview?ts=' in c['url'] for c in candidates['candidates'])
        response = client.post(f'/api/asset/{aid}/saved_preview', json={'ts': 7.25})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['preview_ts'] == 7.25 and result['ai_called'] is False
        assert '?v=' in result['saved_preview_url']
    updated = assets.get(aid)
    assert updated['facts']['rep_ts'] == 2 and updated['facts']['export_ts'] == 3
    assert updated['facts']['preview_ts'] == 7.25 and updated['facts']['tagging_stale'] is False
    assert updated['status'] == 'tagged' and updated['desc_ai'] == 'keep description'
    assert path.read_bytes() != before
    assert not db.connect().execute("SELECT 1 FROM tasks WHERE queue='ai'").fetchone()
    with Image.open(path) as image:
        assert image.size == (768, 432)
    # Changing the separate AI frame does not dirty or replace the display image.
    after = path.read_bytes()
    assert thumbnails.set_rep_frame(aid, 4)['ok']
    assert assets.get(aid)['facts']['preview_stale'] is False and path.read_bytes() == after


def test_failed_display_choice_preserves_existing_pixels_and_timestamp(isolated, monkeypatch):
    cfg, src, aid = isolated
    path = saved(cfg, aid); before = path.read_bytes()
    assets.set_fields(aid, kind='video')
    assets.set_facts(aid, {'duration': 10, 'preview_ts': 5, 'rep_ts': 2})
    monkeypatch.setattr(frames, '_grab_detailed', lambda *args: (False, 'cannot decode'))
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        for value in (-1, 10, 99, None, 'nan', 7):
            assert client.post(f'/api/asset/{aid}/saved_preview', json={'ts': value}).status_code == 400
    assert path.read_bytes() == before and assets.get(aid)['facts']['preview_ts'] == 5


def test_new_display_generation_ignores_existing_tagging_frame(isolated, monkeypatch):
    cfg, src, aid = isolated
    assets.set_fields(aid, kind='video')
    assets.set_facts(aid, {'duration': 10, 'rep_ts': 1})
    def automatic(source, directory, asset_id, *args):
        target = directory / (asset_id + '.jpg')
        Image.new('RGB', (100, 80), 'green').save(target)
        return [target], {'duration': 10, 'frame_position': '50%'}
    monkeypatch.setattr(frames, 'video_derivative', automatic)
    monkeypatch.setattr(frames, '_grab_detailed', lambda *args: (_ for _ in ()).throw(AssertionError('must not use rep_ts')))
    assert thumbnails.generate(aid)['ok']
    assert assets.get(aid)['facts']['preview_ts'] == 5 and assets.get(aid)['facts']['rep_ts'] == 1


def test_folder_auto_choice_stays_fixed_and_manual_choice_wins(isolated):
    cfg, src, aid = isolated
    first = saved(cfg, aid)
    asset = assets.get(aid); fid = asset['folder_id']
    assert saved_previews.select(folders.get(fid)) == (first.name, aid)
    assert folders.get(fid)['cover_thumb'] == first.name
    second_id = assets.upsert('preview-vol', fid, 'aaa.jpg', 'aaa.jpg', 'photo', 1, 1)
    second = saved(cfg, second_id, color='blue')
    assert saved_previews.select(folders.get(fid)) == (first.name, aid)
    assert saved_previews.choose(fid, second_id)['preview_mode'] == 'manual'
    assert saved_previews.select(folders.get(fid)) == (second.name, second_id)


def test_folder_source_reference_survives_sampling_cache_clear(isolated, tmp_path):
    cfg, src, aid = isolated
    parent = tmp_path / 'unregistered'; child = parent / 'child'; child.mkdir(parents=True)
    Image.new('RGB', (120, 80), 'red').save(child / 'z.jpg')
    info = {'volume_id': 'preview-vol', 'mount': str(tmp_path)}
    first = folder_previews.render(parent, info, px=160, session_id='folder-1', event=threading.Event())
    folder_previews._SAMPLES.clear()
    Image.new('RGB', (120, 80), 'blue').save(child / 'a.jpg')
    second = folder_previews.render(parent, info, px=160, session_id='folder-2', event=threading.Event())
    assert first.asset_id == second.asset_id and first.data == second.data
    assert folders.get_by_path('preview-vol', 'unregistered') is None
    assert assets.get_by_path('preview-vol', 'unregistered/child/z.jpg') is None
    assert not cfg.thumbs_dir.exists()


def test_on_demand_video_preview_returns_and_records_duration(isolated, monkeypatch):
    cfg, src, aid = isolated
    assets.set_fields(aid, kind='video')
    probes = []
    decoded = []
    def info(source):
        probes.append(source)
        return {'duration': 23.5, 'fps': 25, 'width': 1920, 'height': 1080}
    def decode(source, ts, target, *args):
        decoded.append(ts)
        Image.new('RGB', (160, 90), 'green').save(target)
        return True, ''
    monkeypatch.setattr(frames, 'video_info', info)
    monkeypatch.setattr(frames, '_grab_detailed', decode)
    app = FastAPI(); app.include_router(router)
    with TestClient(app) as client:
        first = client.get(f'/api/asset/{aid}/preview')
        assert first.status_code == 200 and first.headers['x-preview-duration'] == '23.5'
        assert first.headers['x-frame-time'] == '11.75'
        assert client.get(f'/api/asset/{aid}/preview').status_code == 200
        assert client.get(f'/api/asset/{aid}/preview?ts=0').headers['x-frame-time'] == '0.0'
        assets.set_facts(aid, {'preview_ts': 3, 'rep_ts': 19})
        assert client.get(f'/api/asset/{aid}/preview').headers['x-frame-time'] == '3.0'
        assert client.get(f'/api/asset/{aid}/preview?ratio=0.8').headers['x-frame-time'] == '18.8'
    assert len(probes) == 1
    assert assets.get(aid)['facts']['duration'] == 23.5
    assert assets.get(aid)['status'] == 'pending' and not cfg.thumbs_dir.exists()
    assert decoded == [11.75, 0.0, 3.0, 18.8]


def test_picker_save_patches_cover_without_resetting_players():
    from pathlib import Path
    from app.tests.test_ui_workspace_behavior import run_js
    script = (Path(__file__).resolve().parents[1] / 'web' / 'preview-picker.js').read_text()
    run_js("""
      const player={currentTime:17.25,paused:false},detailPlayer={currentTime:8.5,paused:true};
      const LB={vid:player,ts:17.25,open:true},DP={vid:detailPlayer,ts:8.5,aid:'A'};
      let repaints=0,reloads=0,added=[],events=[],notifications=[];
      const toast=(message,kind)=>notifications.push({message,kind});
      const card={dataset:{previewId:'A',previewOffline:'/thumbs/old.jpg'},querySelectorAll:()=>[],appendChild:image=>added.push(image)};
      const borrowed={dataset:{previewId:'folder',previewOffline:'/thumbs/A.jpg?v=1'},querySelectorAll:()=>[],appendChild:image=>added.push(image)};
      const document={querySelectorAll:()=>[card,borrowed],createElement:()=>({})};
      const window={LB,DP,can:()=>true,toast:{id:'toast'},MiyingPreviews:{retry(){repaints++}},dispatchEvent:event=>events.push(event)};
      const CustomEvent=function(type,options){this.type=type;this.detail=options.detail};
      const refresh=()=>{reloads++};
      const fetch=async(url,options)=>{assert.equal(url,'/api/asset/A/saved_preview');assert.deepEqual(JSON.parse(options.body),{ts:17.25});return {ok:true,json:async()=>({asset_id:'A',preview_ts:17.25,saved_preview_url:'/thumbs/A.jpg?v=2'})}};
    """ + script + """
      await window.MiyingPreviewPicker.setAt('A',17.25);
      assert.equal(LB.vid,player);assert.equal(player.currentTime,17.25);assert.equal(player.paused,false);
      assert.equal(DP.vid,detailPlayer);assert.equal(detailPlayer.currentTime,8.5);assert.equal(detailPlayer.paused,true);
      assert.equal(LB.ts,17.25);assert.equal(DP.ts,8.5);assert.equal(reloads,0);
      assert.equal(repaints,2);assert.equal(added.length,2);assert.equal(added[0].src,'/thumbs/A.jpg?v=2');
      assert.ok(events.some(event=>event.type==='miying-preview-changed'));
      assert.deepEqual(notifications,[{message:'预览图已更新',kind:'ok'}]);
    """)
