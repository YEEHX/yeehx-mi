"""Small browse previews stay cheap; large RAW exports decode sufficient pixels."""
from pathlib import Path

import pytest
from PIL import Image

from app.media import frames, metadata, previews, redline, storage


@pytest.mark.parametrize('requested,source_size,expected,decode_count',[
    (640,(4032,3024),(640,480),0),
    (3840,(4032,3024),(3840,2880),1),
    (3840,(2000,1500),(2000,1500),1),
])
def test_raw_export_uses_embedded_only_when_it_has_enough_pixels(tmp_path, monkeypatch, requested, source_size, expected, decode_count):
    source=tmp_path/'original.dng';source.write_bytes(b'original raw fixture')
    before=source.read_bytes();calls=[]
    def embedded(_source,dest):
        Image.new('RGB',(960,720),'gold').save(dest,'JPEG');return True
    def decode(_source,dest):
        calls.append(_source);Image.new('RGB',source_size,'navy').save(dest,'JPEG');return True
    monkeypatch.setattr(metadata,'extract_embedded_preview',embedded)
    monkeypatch.setattr(frames,'raw_to_jpeg',decode)
    target=tmp_path/'export.jpg'
    assert frames.export_jpg_capped(source,'raw',None,target,max_px=requested)
    with Image.open(target) as result: assert result.size==expected
    assert len(calls)==decode_count
    assert source.read_bytes()==before
    assert storage.usage(storage.scratch_root()) == {'files':0,'bytes':0}


def test_raw_decoder_failure_does_not_export_tiny_embedded_image_as_large(tmp_path,monkeypatch):
    source=tmp_path/'unsupported.dng';source.write_bytes(b'not decodable')
    def embedded(_source,dest):
        Image.new('RGB',(960,720),'gold').save(dest,'JPEG');return True
    monkeypatch.setattr(metadata,'extract_embedded_preview',embedded)
    monkeypatch.setattr(frames,'raw_to_jpeg',lambda *_:False)
    monkeypatch.setattr(frames,'_grab',lambda *_:False)
    target=tmp_path/'export.jpg'
    assert not frames.export_jpg_capped(source,'raw',None,target,max_px=3840)
    assert not target.exists()
    assert storage.usage(storage.scratch_root()) == {'files':0,'bytes':0}


def test_red_architecture_failure_is_clear_in_preview_and_keeps_diagnostic(tmp_path,monkeypatch):
    source=tmp_path/'original.r3d';source.write_bytes(b'real source boundary fixture')
    monkeypatch.setattr(redline,'redline_exe',lambda:'/test/REDline')
    def bad_cpu(*_a,**_k):raise OSError(86,'Bad CPU type in executable','/test/REDline')
    monkeypatch.setattr(redline.cancellation,'run',bad_cpu)
    redline._probe_cached.cache_clear()
    diagnostic=redline.probe(str(source))
    assert '架构不兼容' in diagnostic['error']
    assert 'Bad CPU type' in diagnostic['diagnostic']
    with pytest.raises(RuntimeError,match='架构不兼容'):
        previews.render({'asset_id':'red-test','kind':'red'},source,px=640,session_id='red-test')
    assert storage.usage(storage.scratch_root()) == {'files':0,'bytes':0}
    assert previews.cache_info()['active_reads']==0
