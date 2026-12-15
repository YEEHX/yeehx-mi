"""Real database/files, fake media probes: selected scope, retention and source refs."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image

from app import db
from app.core import annotations, assets, clips, folders, projects, volumes
from app.export import exporter
from app.media import frames


@pytest.fixture
def project_media(tmp_path, monkeypatch):
    db.close_local()
    monkeypatch.setenv('YEEHX_DB', str(tmp_path / 'projects.sqlite'))
    db.init_db()
    source = tmp_path / '原片'; source.mkdir()
    volumes.register('test-vol', name='Test', mount=str(tmp_path))
    fid = folders.ensure('test-vol', '原片')
    ids = []
    for i in range(3):
        path = source / f'画面 {i}.mov'; path.write_bytes(f'original media {i}'.encode())
        stat = path.stat()
        ids.append(assets.upsert('test-vol', fid, '原片/' + path.name, path.name, 'video', stat.st_size, stat.st_mtime,
                                facts={'duration': 20, 'fps': 25, 'source_mtime_ns': stat.st_mtime_ns}))
    monkeypatch.setattr(frames, 'video_info', lambda p: {'duration':20, 'fps':25, 'width':1920, 'height':1080, 'timecode':'00:00:00:00'})
    monkeypatch.setattr(volumes, 'abspath', lambda a: tmp_path / a['rel_path'])
    monkeypatch.setattr(volumes, 'resolve_mount', lambda vid, **k: tmp_path)
    pid = projects.create('真实文件项目', '项目备注')['project_id']
    yield pid, ids, source, tmp_path
    db.close_local()


def test_mixed_selection_order_notes_reopen_and_exact_export(project_media):
    pid, ids, source, root = project_media
    hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    projects.add_items(pid, ids[:2], notes={ids[0]:'整素材备注'})
    clip = clips.save(ids[2], title='选中片段', start=1.2, end=4.8, note='片段备注', project_id=pid)
    wanted = ['clip:' + clip['clip_id'], 'asset:' + ids[0], 'asset:' + ids[1]]
    projects.reorder_selection(pid, wanted)
    db.close_local(); db.init_db()
    rows = projects.selection_rows(pid)
    assert [r['selection_id'] for r in rows] == wanted
    assert rows[0]['project_note'] == '片段备注'
    assert rows[1]['project_note'] == '整素材备注'
    result = exporter.export_project_selection(pid, wanted[:2], str(root / 'exports'), 'json')
    saved = json.loads(Path(result['paths'][0]).read_text())['selections']
    assert [r['selection_id'] for r in saved] == wanted[:2]
    assert ids[1] not in [r['asset_id'] for r in saved]
    result = exporter.export_project_selection(pid, wanted[:2], str(root / 'exports'), 'fcpxml')
    dtd = Path('/Applications/Final Cut Pro.app/Contents/Frameworks/Interchange.framework/Versions/A/Resources/FCPXMLv1_10.dtd')
    if dtd.is_file() and shutil.which('xmllint'):
        check = subprocess.run(['xmllint', '--noout', '--dtdvalid', dtd.as_uri(), result['paths'][0]], capture_output=True, text=True)
        assert check.returncode == 0, check.stderr
    xml = ET.parse(result['paths'][0])
    nodes = list(xml.find('./library/event'))
    assert len(nodes) == 2
    assert nodes[0].get('name') == '选中片段'
    assert Fraction(nodes[0].get('start')[:-1]) == Fraction(6,5)
    assert Fraction(nodes[0].get('duration')[:-1]) == Fraction(18,5)
    assert '片段备注' in nodes[0].find('note').text
    assert '整素材备注' in nodes[1].find('note').text
    assert result['generated'] and not result['opened'] and result['imported'] is None
    assert xml.find('.//sequence') is None
    references = [node.get('src') for node in xml.findall('./resources/asset/media-rep')]
    assert references == [(source / '画面 2.mov').as_uri(), (source / '画面 0.mov').as_uri()]
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == digest for p,digest in hashes.items())


def test_selection_export_requires_explicit_current_ids(project_media):
    pid, ids, source, root = project_media
    projects.add_items(pid, ids)
    with pytest.raises(projects.InvalidProject, match='明确勾选'):
        exporter.export_project_selection(pid, [], str(root / 'export'))
    with pytest.raises(projects.InvalidProject, match='已经变化'):
        exporter.export_project_selection(pid, ['asset:missing'], str(root / 'export'))
    clip = clips.save(ids[0], title='范围', start=1, end=3, project_id=pid)
    with pytest.raises(ValueError, match='包含片段'):
        exporter.export_project_selection(pid, ['clip:'+clip['clip_id']], str(root / 'export'), 'original')
    clips.remove(clip['clip_id'])
    assert not any(r['selection_type']=='clip' for r in projects.selection_rows(pid))
    clips.remove(clip['clip_id'], undo=True)
    assert any(r['selection_type']=='clip' for r in projects.selection_rows(pid))


def test_clip_4k_uses_selected_time_not_tagging_frame(project_media, monkeypatch):
    pid, ids, source, root = project_media
    assets.merge_facts(ids[0], {'rep_ts':19})
    clip = clips.save(ids[0], title='指定画面', start=2.4, end=3, project_id=pid)
    seen = []
    def render(src, kind, lut, destination, **kw):
        seen.append(kw)
        Image.new('RGB',(3840,2160),'gold').save(destination,'JPEG'); return True
    monkeypatch.setattr(frames,'export_jpg_capped',render)
    result = exporter.export_project_selection(pid, ['clip:'+clip['clip_id']], str(root/'export'), 'image')
    assert seen[0]['ts'] == 2.4
    assert seen[0]['max_px'] == 3840
    assert Image.open(result['paths'][0]).size == (3840,2160)
    assert assets.get(ids[0])['facts']['rep_ts'] == 19


def test_rehome_preserves_mixed_selection_and_source_override(project_media):
    pid, ids, source, root = project_media
    projects.add_items(pid, ids[:1]); projects.set_asset_source(pid,ids[0],'ai')
    clip = clips.save(ids[0], title='移动后片段', start=1,end=2,project_id=pid)
    projects.reorder_selection(pid,['clip:'+clip['clip_id'],'asset:'+ids[0]])
    fid=folders.ensure('test-vol','新目录')
    moved=assets.rehome(ids[0], volume_id='test-vol', folder_id=fid, rel_path='新目录/new.mov',name='new.mov')
    rows=projects.selection_rows(pid)
    assert [r['selection_id'] for r in rows] == ['clip:'+clip['clip_id'],'asset:'+moved]
    assert [r['source_type'] for r in rows] == ['ai','ai']
    projects.delete(pid)
    assert clips.listing(asset_id=moved)[0]['clip_id'] == clip['clip_id']


def test_real_folder_reference_browse_is_shallow_and_has_unknown_origin(tmp_path,monkeypatch):
    db.close_local();monkeypatch.setenv('YEEHX_DB',str(tmp_path/'library.sqlite'));db.init_db()
    base=tmp_path/'AI 实拍 混合';base.mkdir();child=base/'子目录';child.mkdir()
    Image.new('RGB',(16,12)).save(base/'一张.jpg');Image.new('RGB',(16,12)).save(child/'子图.jpg')
    pid=projects.create('真实目录')['project_id']
    result=projects.add_paths(pid,[str(base)])
    assert result['reference_only'] and not result['errors']
    source=projects.list_sources(pid)[0]
    page=projects.browse_source(pid,source['source_id'])
    assert len(page['items'])==1 and len(page['directories'])==1
    assert page['items'][0]['source_type']=='unknown'
    assert projects.selection_rows(pid)==[]
    assert not db.connect().execute("SELECT 1 FROM assets WHERE name='子图.jpg'").fetchone()
    assert not list(tmp_path.rglob('*.proxy.*'))
    with pytest.raises(projects.InvalidProject,match='不在本项目'):
        projects.browse_source(pid,source['source_id'],str(tmp_path))
    db.close_local()


def test_timing_export_never_invents_subtitles():
    base={'kind':'transcription','text':'甲\n乙','provenance':{'verification':'model_response'},'segments':[
        {'start':1.2,'end':2.3,'text':'甲','timing':'model_segment'},
        {'start':2.4,'end':3.5,'text':'乙','timing':'model_segment'}]}
    assert '00:00:01,200 --> 00:00:02,300' in annotations.export_text(base,'srt')
    assert annotations.export_text(base,'vtt').startswith('WEBVTT')
    for patch in ({'stale':True},{'kind':'ocr'},{'segments':[{'start':0,'end':60,'text':'甲','timing':'selected_clip'}]},
                  {'provenance':{'verification':'mock'}}, {'segments':[{'start':float('nan'),'end':2,'text':'甲','timing':'model_segment'}]}):
        with pytest.raises(ValueError,match='没有可靠'):
            annotations.export_text({**base,**patch},'srt')
        assert annotations.export_text({**base,**patch},'txt')=='甲\n乙\n'


def test_source_multiselect_is_union_and_media_filter_is_independent():
    node=shutil.which('node')
    if not node: pytest.skip('Node required')
    source=(Path(__file__).parents[1]/'web/projects.js').read_text()
    start=source.index('function projectVisibleItems()');end=source.index('function projectFilter',start)
    script="const assert=require('assert/strict');const PROJECT_BROWSE=null,PROJECT_SOURCE_FILTER=new Set(['ai','real']),PROJECT_KIND_FILTER=new Set(['video']);const PROJECT_ITEMS=[{asset_id:'A',source_type:'ai',kind:'video'},{asset_id:'B',source_type:'real',kind:'video'},{asset_id:'C',source_type:'unknown',kind:'video'},{asset_id:'D',source_type:'ai',kind:'photo'}];"+source[start:end]+"assert.deepEqual(projectVisibleItems().map(x=>x.asset_id),['A','B']);PROJECT_SOURCE_FILTER.clear();assert.deepEqual(projectVisibleItems().map(x=>x.asset_id),['A','B','C']);"
    r=subprocess.run([node,'-e',script],capture_output=True,text=True)
    assert r.returncode==0,r.stderr


def test_clip_changed_after_selection_requires_reconfirmation(project_media):
    pid, ids, source, root = project_media
    clip = clips.save(ids[0],title='先前选择',start=1,end=3,project_id=pid)
    selected = projects.selection_rows(pid)
    clips.save(ids[0],title='新选择',start=5,end=8,project_id=pid,clip_id=clip['clip_id'])
    with pytest.raises(ValueError,match='范围或备注已变化'):
        clips.fcpxml(selected)


def test_native_file_selection_rejects_offline_and_keeps_real_paths(project_media):
    from app.desktop_bridge import _asset_file_paths
    pid, ids, source, root = project_media
    assert _asset_file_paths([ids[0],ids[0]]) == [str(source/'画面 0.mov')]
    (source/'画面 0.mov').unlink()
    with pytest.raises(ValueError,match='离线'):
        _asset_file_paths([ids[0]])
    with pytest.raises(ValueError,match='请选择'):
        _asset_file_paths([])


def test_whole_and_range_export_use_same_source_clock_and_audio(project_media, monkeypatch):
    pid, ids, source, root = project_media
    monkeypatch.setattr(frames, 'video_info', lambda p: {'duration':20, 'fps':25, 'width':1920, 'height':1080,
                        'timecode':'01:00:00:10', 'has_audio':True, 'audio_sources':1,
                        'audio_channels':2, 'audio_rate':48000})
    projects.add_items(pid, ids[:1])
    clip = clips.save(ids[0], title='1到3秒', start=1, end=3, project_id=pid)
    result = exporter.export_project_selection(pid, ['asset:'+ids[0], 'clip:'+clip['clip_id']], str(root/'export'), 'fcpxml')
    tree = ET.parse(result['paths'][0])
    resources = tree.findall('./resources/asset')
    assert len({asset.get('start') for asset in resources}) == 1
    assert all(Fraction(asset.get('start')[:-1]) == Fraction(90010,25) for asset in resources)
    assert all(asset.get('hasAudio') == '1' for asset in resources)
    assert resources[0].get('audioChannels') == '2'
    assert resources[0].get('audioRate') == '48000'
    whole = tree.find('./library/event/asset-clip')
    assert Fraction(whole.get('start')[:-1]) == Fraction(90010,25)


def test_camera_metadata_timecode_does_not_shift_finalcut_media(project_media, monkeypatch):
    pid, ids, source, root = project_media
    monkeypatch.setattr(frames, 'video_info', lambda p: {'duration':20, 'fps':100, 'width':3840, 'height':2160,
                        'timecode':'05:20:28:56', 'fcpxml_timecode':''})
    projects.add_items(pid, ids[:1])
    clip = clips.save(ids[0], title='1到3秒', start=1, end=3, project_id=pid)
    result = exporter.export_project_selection(pid, ['asset:'+ids[0], 'clip:'+clip['clip_id']], str(root/'export'), 'fcpxml')
    tree = ET.parse(result['paths'][0])
    assert all(asset.get('start') == '0s' for asset in tree.findall('./resources/asset'))
    selected = list(tree.find('./library/event'))[-1]
    assert selected.get('start') == '1s'
    assert selected.get('duration') == '2s'
