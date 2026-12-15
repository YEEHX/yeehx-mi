"""Destructive operations are exercised only against isolated fixture files."""
import hashlib
import os
import sys
from pathlib import Path

import pytest

from app import db, tasks
from app.core import dji_cleanup as scan, osplat
from app.maintenance import dji_cleanup as jobs


def movie(path, payload=b'movie'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'\0\0\0\x18ftypisom' + payload)
    return path


@pytest.fixture(autouse=True)
def setup(isolated_job_modules, monkeypatch):
    private_db, private_tasks, private_jobs = isolated_job_modules(jobs)
    module = sys.modules[__name__]
    for name, value in (("db", private_db), ("tasks", private_tasks), ("jobs", private_jobs)):
        monkeypatch.setattr(module, name, value)


def run(info):
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (info['task_id'],)).fetchone())
    tasks.MANAGER._run_task(task)
    return jobs.result(info['job_id'])


def fake_trash(monkeypatch, tmp_path):
    dest = tmp_path / 'safe-trash'; dest.mkdir()
    def move(path, *, validate=None):
        if validate:
            validate()
        target = dest / path.name
        index = 1
        while target.exists():
            target = dest / f'{index}-{path.name}'; index += 1
        path.rename(target)
        return target
    monkeypatch.setattr(osplat, 'trash_with_receipt', move)
    def restore(a, b, *, validate=None):
        if validate:
            validate()
        if b.exists():
            raise ValueError('冲突')
        a.rename(b)
    monkeypatch.setattr(osplat, 'restore_from_trash', restore)
    return dest


def test_conservative_scan_same_folder_only_and_m4a_opt_in(tmp_path):
    folder = tmp_path / 'media'
    original = movie(folder / 'DJI_001.MP4')
    movie(folder / 'DJI_001.LRF')
    movie(folder / 'DJI_002.LRF')
    movie(folder / 'other' / 'DJI_002.MP4')
    movie(folder / '声音.m4a')
    movie(folder / 'ignore.fcpbundle' / 'DJI_001.LRF')
    (folder/'linked.LRF').symlink_to(original)
    doc = jobs.preflight(str(folder), True)
    rows = {r['name']:r for r in doc['rows']}
    assert rows['DJI_001.LRF']['selected']
    assert not rows['DJI_002.LRF']['eligible']
    assert rows['声音.m4a']['eligible'] and not rows['声音.m4a']['selected']
    assert not rows['linked.LRF']['eligible']
    assert len(doc['rows']) == 4


def test_confirm_required_ids_and_source_changes_rejected(tmp_path):
    folder = tmp_path / 'media'; movie(folder/'DJI_001.MP4'); side = movie(folder/'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); key=doc['rows'][0]['item_key']
    with pytest.raises(ValueError, match='确认'):
        jobs.start(doc['job_id'], [key])
    with pytest.raises(ValueError, match='清单'):
        jobs.start(doc['job_id'], ['arbitrary'], True)
    side.write_bytes(b'changed')
    with pytest.raises(ValueError, match='变化'):
        jobs.start(doc['job_id'], [key], True)


def test_move_receipts_restore_collision_and_original_hash(tmp_path, monkeypatch):
    trash = fake_trash(monkeypatch, tmp_path)
    folder = tmp_path / ('含“引号”目录' if os.name == 'nt' else '含"引号目录')
    originals=[]
    for sub in ('one','two'):
        originals.append(movie(folder/sub/'DJI_001.MP4', b'original-content'))
        movie(folder/sub/'DJI_001.LRF')
    before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in originals]
    doc=jobs.preflight(str(folder), True); keys=[r['item_key'] for r in doc['rows']]
    started=jobs.start(doc['job_id'], keys, True)
    assert jobs.start(doc['job_id'], keys, True)['task_id']==started['task_id']
    result=run(started)
    assert [r['status'] for r in result['rows']]==['trashed','trashed']
    assert len({r['trash_path'] for r in result['rows']})==2
    assert before==[hashlib.sha256(p.read_bytes()).hexdigest() for p in originals]
    row=result['rows'][0]; Path(row['path']).write_bytes(b'new-original')
    with pytest.raises(ValueError,match='同名'):
        jobs.restore(doc['job_id'],row['item_key'])
    assert Path(row['path']).read_bytes()==b'new-original'
    # Remove only the test-created conflict, then restore the exact receipt.
    Path(row['path']).unlink()
    restored=jobs.restore(doc['job_id'],row['item_key'])
    assert restored['rows'][0]['status']=='restored'
    assert hashlib.sha256(Path(row['path']).read_bytes()).hexdigest()==row['source_sha256']


def test_restart_does_not_autorun_destructive_or_paid_tasks(tmp_path, monkeypatch):
    tid=tasks.create_task('export',jobs.KIND,'fixture',['one'])
    db.write(lambda c:c.execute("UPDATE tasks SET status='running' WHERE task_id=?",(tid,)))
    manager=tasks.TaskManager(); manager.register(jobs.KIND,lambda *a:None,manual_restart=True,workers=1)
    monkeypatch.setattr(manager,'_pump',lambda queue:None)
    manager.start()
    for thread in manager._threads: thread.join()
    assert tasks.detail(tid)['status']=='paused'


def test_crash_gap_never_retries_unknown_trash_move(tmp_path, monkeypatch):
    fake_trash(monkeypatch,tmp_path); folder=tmp_path/'media';movie(folder/'DJI_001.MP4');movie(folder/'DJI_001.LRF')
    doc=jobs.preflight(str(folder));key=doc['rows'][0]['item_key'];started=jobs.start(doc['job_id'],[key],True)
    interrupted=jobs.read(doc['job_id']);interrupted['rows'][0]['status']='moving';jobs.save(interrupted)
    monkeypatch.setattr(osplat,'trash_with_receipt',lambda *args,**kwargs:pytest.fail('must not retry'))
    result=run(started)
    assert result['rows'][0]['status']=='needs_review'
    with pytest.raises(ValueError,match='核对'):
        jobs.control(doc['job_id'],'resume')


def test_one_error_does_not_stop_other_files(tmp_path, monkeypatch):
    fake_trash(monkeypatch,tmp_path);folder=tmp_path/'media'
    for name in ('DJI_001','DJI_002'):
        movie(folder/(name+'.MP4'));movie(folder/(name+'.LRF'))
    doc=jobs.preflight(str(folder));started=jobs.start(doc['job_id'],[r['item_key'] for r in doc['rows']],True)
    Path(doc['rows'][0]['path']).write_bytes(b'changed after confirmation')
    result=run(started)
    assert result['task']['status']=='partial'
    assert [r['status'] for r in result['rows']]==['failed','trashed']


def test_native_receipt_survives_destination_stat_failure(tmp_path, monkeypatch):
    trash = fake_trash(monkeypatch, tmp_path)
    folder = tmp_path / 'media'
    movie(folder / 'DJI_001.MP4'); movie(folder / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); key = doc['rows'][0]['item_key']
    started = jobs.start(doc['job_id'], [key], True)
    signature = scan.signature
    def unavailable(path):
        if Path(path).parent == trash:
            raise PermissionError('isolated destination went offline')
        return signature(path)
    monkeypatch.setattr(scan, 'signature', unavailable)
    row = run(started)['rows'][0]
    assert row['status'] == 'needs_review'
    assert row['trash_path'] == str(trash / 'DJI_001.LRF')
    assert Path(row['trash_path']).exists()


def test_replaced_parent_link_is_never_followed(tmp_path):
    folder=tmp_path/'media';movie(folder/'sub'/'DJI_001.MP4');movie(folder/'sub'/'DJI_001.LRF')
    doc=jobs.preflight(str(folder),True);(folder/'sub').rename(folder/'moved');(folder/'sub').symlink_to(folder/'moved',target_is_directory=True)
    with pytest.raises(ValueError,match='链接'):
        jobs.start(doc['job_id'],[r['item_key'] for r in doc['rows']],True)


def test_confirmed_start_recovers_manifest_before_failed_task_transaction(tmp_path, monkeypatch):
    fake_trash(monkeypatch, tmp_path)
    folder = tmp_path / 'media'
    movie(folder / 'DJI_001.MP4'); movie(folder / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); keys = [doc['rows'][0]['item_key']]
    create = tasks.create_task
    def fail(*args, **kwargs):
        raise RuntimeError('isolated failed DB transaction')
    monkeypatch.setattr(tasks, 'create_task', fail)
    with pytest.raises(RuntimeError, match='transaction'):
        jobs.start(doc['job_id'], keys, True)
    saved = jobs.read(doc['job_id'])
    assert saved['confirmed_at'] and tasks.detail(saved['task_id']) is None
    monkeypatch.setattr(tasks, 'create_task', create)
    started = jobs.start(doc['job_id'], keys, True)
    assert started['task_id'] == saved['task_id']
    assert started['task']['status'] == 'pending'
    assert run(started)['rows'][0]['status'] == 'trashed'


def test_unconfirmed_or_unselected_manifest_cannot_execute_handler(tmp_path, monkeypatch):
    folder = tmp_path / 'media'
    movie(folder / 'DJI_001.MP4'); source = movie(folder / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); key = doc['rows'][0]['item_key']
    tid = tasks.create_task('export', jobs.KIND, 'isolated unconfirmed', [key], params={'job_id':doc['job_id']})
    task = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    monkeypatch.setattr(osplat, 'trash_with_receipt', lambda *a, **kw:pytest.fail('unconfirmed move'))
    with pytest.raises(ValueError, match='确认清单'):
        jobs._handler(task, key)
    assert source.exists()
    tasks.cancel_task(tid)


def test_replaced_intermediate_folder_rejected_even_when_leaf_inode_survives(tmp_path):
    folder = tmp_path / 'media'
    movie(folder / 'middle' / 'leaf' / 'DJI_001.MP4')
    source = movie(folder / 'middle' / 'leaf' / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder), True)
    (folder / 'middle').rename(folder / 'former')
    (folder / 'middle').mkdir()
    (folder / 'former' / 'leaf').rename(folder / 'middle' / 'leaf')
    with pytest.raises(ValueError, match='上级文件夹'):
        jobs.start(doc['job_id'], [doc['rows'][0]['item_key']], True)
    assert source.exists()


def test_restore_reserves_task_against_generic_resume_and_worker_claim(tmp_path, monkeypatch):
    fake_trash(monkeypatch, tmp_path)
    folder = tmp_path / 'media'
    movie(folder / 'DJI_001.MP4'); movie(folder / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); key = doc['rows'][0]['item_key']
    started = jobs.start(doc['job_id'], [key], True)
    done = run(started)
    tid = done['task_id']
    tasks.MANAGER._set_status(tid, 'paused')
    stale = dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?', (tid,)).fetchone())
    restore = osplat.restore_from_trash
    def during(a, b, **kwargs):
        assert tasks.detail(tid)['worker_active']
        assert not tasks.resume_task(tid)
        tasks.MANAGER._run_task(stale)
        assert tasks.detail(tid)['status'] == 'paused'
        restore(a, b, **kwargs)
    monkeypatch.setattr(osplat, 'restore_from_trash', during)
    result = jobs.restore(doc['job_id'], key)
    assert result['rows'][0]['status'] == 'restored'
    assert not tasks.detail(tid)['worker_active']


def test_unknown_restore_failure_does_not_assume_source_presence_means_no_move(tmp_path, monkeypatch):
    fake_trash(monkeypatch, tmp_path)
    folder = tmp_path / 'media'
    movie(folder / 'DJI_001.MP4'); movie(folder / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); key = doc['rows'][0]['item_key']
    done = run(jobs.start(doc['job_id'], [key], True))
    def incomplete(*args, **kwargs):
        raise RuntimeError('unknown native result')
    monkeypatch.setattr(osplat, 'restore_from_trash', incomplete)
    with pytest.raises(RuntimeError, match='unknown'):
        jobs.restore(doc['job_id'], key)
    assert jobs.result(doc['job_id'])['rows'][0]['status'] == 'needs_review'
    assert not tasks.detail(done['task_id'])['worker_active']
    with pytest.raises(ValueError, match='回执'):
        jobs.restore(doc['job_id'], key)


def test_restore_verifies_published_content_before_marking_success(tmp_path, monkeypatch):
    fake_trash(monkeypatch, tmp_path)
    folder = tmp_path / 'media'
    movie(folder / 'DJI_001.MP4'); movie(folder / 'DJI_001.LRF')
    doc = jobs.preflight(str(folder)); key = doc['rows'][0]['item_key']
    run(jobs.start(doc['job_id'], [key], True))
    original = osplat.restore_from_trash
    def changed_after_move(source, destination, **kwargs):
        original(source, destination, **kwargs)
        destination.write_bytes(b'external change after restore')
    monkeypatch.setattr(osplat, 'restore_from_trash', changed_after_move)
    with pytest.raises(ValueError, match='校验不一致'):
        jobs.restore(doc['job_id'], key)
    row = jobs.result(doc['job_id'])['rows'][0]
    assert row['status'] == 'needs_review'
    assert '校验不一致' in row['error']


@pytest.mark.skipif(os.environ.get('YEEHX_TEST_NATIVE_TRASH')!='1',reason='explicit isolated macOS native acceptance only')
def test_real_macos_trash_and_restore_only_fixture(tmp_path):
    source=tmp_path/'DJI_验收"辅助.LRF';movie(source)
    before=hashlib.sha256(source.read_bytes()).hexdigest()
    dest=osplat.trash_with_receipt(source)
    try:
        assert not source.exists() and dest.is_file()
        assert hashlib.sha256(dest.read_bytes()).hexdigest()==before
    finally:
        if dest.exists() and not source.exists(): osplat.restore_from_trash(dest,source)
    assert hashlib.sha256(source.read_bytes()).hexdigest()==before


@pytest.mark.skipif(os.environ.get('YEEHX_TEST_NATIVE_TRASH')!='1',reason='explicit isolated macOS native acceptance only')
def test_native_trash_pins_confirmed_file_when_path_changes_at_system_call(tmp_path, monkeypatch):
    import Foundation
    from types import SimpleNamespace
    source = movie(tmp_path / 'DJI_原确认对象.LRF', b'confirmed')
    renamed = tmp_path / 'renamed-original.LRF'
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    manager = Foundation.NSFileManager.defaultManager()
    def swap_then_move(url, resulting, error):
        assert url.isFileReferenceURL()
        source.rename(renamed)
        source.write_bytes(b'new unselected file must stay')
        return manager.trashItemAtURL_resultingItemURL_error_(url, resulting, error)
    with monkeypatch.context() as patch:
        patch.setattr(Foundation, 'NSFileManager', SimpleNamespace(defaultManager=lambda:SimpleNamespace(
            trashItemAtURL_resultingItemURL_error_=swap_then_move)))
        receipt = osplat.trash_with_receipt(source)
    try:
        assert source.read_bytes() == b'new unselected file must stay'
        assert hashlib.sha256(receipt.read_bytes()).hexdigest() == before
        assert not renamed.exists()
    finally:
        if receipt.exists() and not renamed.exists():
            osplat.restore_from_trash(receipt, renamed)
    assert hashlib.sha256(renamed.read_bytes()).hexdigest() == before


@pytest.mark.skipif(os.environ.get('YEEHX_TEST_NATIVE_TRASH')!='1',reason='explicit isolated macOS native acceptance only')
def test_legacy_move_to_trash_keeps_native_directory_support(tmp_path, monkeypatch):
    folder = tmp_path / 'old-install-目录'
    folder.mkdir(); (folder / 'fixture.txt').write_text('legacy directory fixture')
    original = osplat.trash_with_receipt
    receipts = []
    def capture(path):
        receipt = original(path); receipts.append(receipt); return receipt
    monkeypatch.setattr(osplat, 'trash_with_receipt', capture)
    try:
        osplat.move_to_trash(folder)
        assert not folder.exists()
        assert (receipts[0] / 'fixture.txt').read_text() == 'legacy directory fixture'
    finally:
        if receipts and receipts[0].exists() and not folder.exists():
            osplat.restore_from_trash(receipts[0], folder)
    assert (folder / 'fixture.txt').read_text() == 'legacy directory fixture'
