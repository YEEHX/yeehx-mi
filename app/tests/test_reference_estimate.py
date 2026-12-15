from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import db, tasks
from app.export import reference_spec as jobs
from app.media import reference_spec as media
from app.media.reference_spec_estimate import EstimateCoordinator


@pytest.fixture
def coordinator():
    db.init_db(); jobs.register()
    engine=EstimateCoordinator()
    yield engine
    engine.shutdown()


def source(tmp_path, name='source.png', size=(900,300), mode='RGB'):
    path=tmp_path/name
    channels=4 if mode=='RGBA' else 3
    image=Image.fromarray(np.random.default_rng(8).integers(0,256,(*size[::-1],channels),dtype=np.uint8))
    exif=Image.Exif();exif[34853]={1:'N',2:(30.,0.,0.)}
    image.save(path,exif=exif)
    image.close()
    return path


def wait(engine, session='test-session', revision=1):
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        result=engine.result(session,revision)
        if result['status'] in ('done','cancelled'):
            return result
        time.sleep(.005)
    pytest.fail('size estimation did not complete')


@pytest.mark.parametrize('format,privacy,cap',[('JPEG',True,30_000_000),('JPEG',False,30_000_000),('PNG',True,30_000_000),('PNG',False,30_000_000),('JPEG',True,65_000),('PNG',False,550_000)])
def test_real_trial_encoding_matches_final_bytes_and_dimensions(tmp_path,coordinator,format,privacy,cap):
    path=source(tmp_path)
    cfg=media.SpecConfig(format=format,strip_private_metadata=privacy,max_bytes=cap)
    pre=jobs.preflight(paths=[str(path)],config=cfg.to_dict())
    before=media.sha256(path)
    record=jobs._file(pre['preflight_id']);record_before=record.read_bytes()
    coordinator.submit('test-session',1,pre)
    row=wait(coordinator)['updates'][0]
    assert row['status']=='ready',row
    assert set(tmp_path.iterdir())=={path}
    assert record.read_bytes()==record_before
    out=tmp_path/('actual.'+('jpg' if format=='JPEG' else 'png'))
    actual=media.convert(path,out,cfg)
    assert row['estimated_bytes']==out.stat().st_size==actual['file_size']
    assert row['new_size']==actual['new_size']
    assert row['size_reduction_passes']==actual['size_reduction_passes']
    assert media.sha256(path)==before


def test_quality_changes_reuse_decode_and_canvas_without_probe_or_snapshot_writes(tmp_path,coordinator,monkeypatch):
    path=source(tmp_path)
    pre=jobs.preflight(paths=[str(path)])
    record=jobs._file(pre['preflight_id']); before=record.stat().st_mtime_ns
    records_before=set(record.parent.parent.glob('rp_*'))
    monkeypatch.setattr(media,'probe_image',lambda *_:pytest.fail('quality change probed source again'))
    monkeypatch.setattr(jobs.os,'walk',lambda *_args,**_kwargs:pytest.fail('quality change scanned folder'))
    for revision,quality in enumerate((92,95,100,92),1):
        doc=jobs.configure(pre['preflight_id'],media.SpecConfig(jpeg_quality=quality).to_dict())
        coordinator.submit('test-session',revision,doc)
        result=wait(coordinator,revision=revision)
        assert result['updates'][0]['jpeg_quality']==quality
    assert coordinator.metrics['decode_count']==coordinator.metrics['canvas_count']==1
    assert coordinator.metrics['encode_count']==3
    assert record.stat().st_mtime_ns==before
    assert set(record.parent.parent.glob('rp_*'))==records_before
    info=jobs.start(pre['preflight_id'],media.SpecConfig(jpeg_quality=100).to_dict())
    task=dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?',(info['task_id'],)).fetchone())
    tasks.MANAGER._run_task(task)
    assert jobs.result(info['job_id'])['rows'][0]['jpeg_quality']==100


def test_switch_from_jpeg_alpha_error_to_png_uses_cached_source_facts(tmp_path,coordinator,monkeypatch):
    path=source(tmp_path,mode='RGBA')
    pre=jobs.preflight(paths=[str(path)])
    assert pre['valid']==0
    monkeypatch.setattr(media,'probe_image',lambda *_:pytest.fail('format change reread source'))
    doc=jobs.configure(pre['preflight_id'],media.SpecConfig(format='PNG').to_dict())
    assert doc['valid']==1
    coordinator.submit('test-session',1,doc)
    assert wait(coordinator)['estimated_count']==1


def test_quality_change_uses_canvas_after_full_source_eviction(tmp_path,coordinator):
    path=source(tmp_path)
    pre=jobs.preflight(paths=[str(path)])
    row=pre['rows'][0]
    coordinator._estimate_one(row,media.SpecConfig(),lambda:None)
    for key in list(coordinator.cache):
        if key[0]=='source':coordinator._close(key)
    estimate=coordinator._estimate_one(row,media.SpecConfig(jpeg_quality=100),lambda:None)
    assert estimate['jpeg_quality']==100
    assert coordinator.metrics['decode_count']==1


def test_batch_reports_only_measured_coverage_and_can_estimate_all(tmp_path,coordinator):
    files=[source(tmp_path,f'{i}.png',size=(100,100)) for i in range(10)]
    pre=jobs.preflight(paths=list(map(str,files)))
    coordinator.submit('test-session',1,pre)
    partial=wait(coordinator)
    assert partial['estimated_count']==partial['selected_count']==3 and partial['total']==10
    assert partial['estimated_bytes']==sum(row['estimated_bytes'] for row in partial['updates'])
    coordinator.submit('test-session',2,pre,'all')
    complete=wait(coordinator,revision=2)
    assert complete['estimated_count']==10 and len(complete['updates'])==10


def test_new_revision_cancels_older_server_work_and_never_publishes_it(tmp_path,coordinator,monkeypatch):
    path=source(tmp_path)
    pre=jobs.preflight(paths=[str(path)])
    started=threading.Event();release=threading.Event()
    actual=media.decode
    def blocked(*args,**kwargs):
        started.set();assert release.wait(2)
        return actual(*args,**kwargs)
    monkeypatch.setattr(media,'decode',blocked)
    coordinator.submit('test-session',1,pre)
    assert started.wait(2)
    doc=jobs.configure(pre['preflight_id'],media.SpecConfig(jpeg_quality=100).to_dict())
    coordinator.submit('test-session',2,doc)
    release.set()
    result=wait(coordinator,revision=2)
    assert result['updates'][0]['jpeg_quality']==100
    assert coordinator.metrics['decode_count']==1
    with pytest.raises(ValueError,match='过期'):
        coordinator.result('test-session',1)
    coordinator.cancel('test-session',1)
    assert coordinator.result('test-session',2)['status']=='done'


def test_source_modification_invalidates_estimate_and_cache_is_bounded(tmp_path,coordinator):
    path=source(tmp_path)
    pre=jobs.preflight(paths=[str(path)])
    coordinator.submit('test-session',1,pre);wait(coordinator)
    Image.new('RGB',(901,300),'red').save(path)
    coordinator.submit('test-session',2,pre)
    assert wait(coordinator,revision=2)['failed_count']==1
    coordinator.cache_ttl=0
    coordinator._expire()
    assert coordinator.cache_bytes==0 and not coordinator.cache


def test_export_claim_precedes_waiting_estimates():
    gate=media.ImageWorkGate();order=[]
    def worker(name,export):
        with gate.claim(export=export):
            order.append(name)
    with gate.claim():
        estimate_thread=threading.Thread(target=worker,args=('estimate',False))
        export_thread=threading.Thread(target=worker,args=('export',True))
        estimate_thread.start();export_thread.start()
        deadline=time.monotonic()+2
        while not gate.export_waiting and time.monotonic()<deadline:time.sleep(.001)
        assert gate.export_waiting
    estimate_thread.join(2);export_thread.join(2)
    assert order==['export','estimate']


def test_estimate_routes_are_ephemeral_and_explicitly_cancellable(tmp_path,coordinator,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import reference_spec as routes
    monkeypatch.setattr(routes,'COORDINATOR',coordinator)
    app=FastAPI();app.include_router(routes.router);client=TestClient(app)
    pre=jobs.preflight(paths=[str(source(tmp_path))]);record=jobs._file(pre['preflight_id']);before=record.read_bytes()
    response=client.post('/api/reference-spec/estimate',json={'preflight_id':pre['preflight_id'],'config':media.SpecConfig().to_dict(),'session_id':'route-test','revision':1})
    assert response.status_code==200 and response.json()['valid']==1
    wait(coordinator,'route-test')
    snapshot=client.get('/api/reference-spec/estimate/route-test?revision=1').json()
    assert snapshot['estimated_count']==1
    assert client.post('/api/reference-spec/estimate/route-test/cancel',json={'revision':1}).json()['ok']
    assert client.get('/api/reference-spec/estimate/route-test?revision=1').json()['status']=='cancelled'
    assert record.read_bytes()==before
    assert not list(record.parent.glob('*.csv'))


def test_stale_preflight_cleanup_only_removes_old_unsubmitted_exact_records(tmp_path,monkeypatch):
    monkeypatch.setattr(jobs,'_root',lambda:tmp_path)
    old=time.time()-8*86400
    def make(n,job=False,extra=False):
        pid='rp_'+format(n,'032x'); folder=tmp_path/pid;folder.mkdir();record=folder/'record.json'
        record.write_text(json.dumps({'preflight_id':pid,'created_at':old,'job_id':'rj_'+('a'*32) if job else None}))
        os.utime(record,(old,old))
        if extra:(folder/'keep.csv').write_text('keep')
        return folder,record
    eligible,record=make(1)
    associated,_=make(2,job=True);extra,_=make(3,extra=True)
    symlink=tmp_path/('rp_'+('4'*32));symlink.symlink_to(eligible,target_is_directory=True)
    new,latest=make(5);os.utime(latest,None)
    assert [x['preflight_id'] for x in jobs.stale_preflights()]==[eligible.name]
    assert record.exists()
    result=jobs.stale_preflights(remove=True)
    assert result[0]['removed'] and not eligible.exists()
    assert associated.exists() and extra.exists() and new.exists() and symlink.is_symlink()
