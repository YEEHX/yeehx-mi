import io
import sys
import uuid
from PIL import Image
import pytest

from app import db, tasks
from app.ai import reference_jobs as jobs


def image():
    out=io.BytesIO();Image.new('RGB',(400,300),'red').save(out,'PNG');return out.getvalue()


@pytest.fixture(autouse=True)
def setup(isolated_job_modules, monkeypatch):
    private_db, private_tasks, private_jobs = isolated_job_modules(jobs)
    module = sys.modules[__name__]
    for name, value in (("db", private_db), ("tasks", private_tasks), ("jobs", private_jobs)):
        monkeypatch.setattr(module, name, value)


def run(info):
    task=dict(db.connect().execute('SELECT * FROM tasks WHERE task_id=?',(info['task_id'],)).fetchone())
    tasks.MANAGER._run_task(task)
    return jobs.result(info['job_id'])


def test_one_model_call_across_retry_reopen_and_keyword_edit(monkeypatch):
    calls=[]
    monkeypatch.setattr(jobs.media_tools,'describe_reference',lambda data,cfg:(calls.append(True) or {'query':'桥梁','model':'mock','provider':'mock'}))
    monkeypatch.setattr(jobs,'find',lambda query,limit,interpretation:{'items':[],'query':query,'interpretation':interpretation})
    key=uuid.uuid4().hex;data=image();info=jobs.start(data,key)
    assert jobs.start(data,key)==info
    assert run(info)['status']=='done'
    assert jobs.result(info['job_id'])['result']['query']=='桥梁'
    assert jobs.query(info['job_id'],'夜景')['query']=='夜景'
    assert calls==[True] and info['job_id'] not in jobs.IMAGES
    assert all(p.suffix=='.json' for p in jobs.path(info['job_id']).parent.iterdir())


def test_restart_without_image_never_repeats_model_call(monkeypatch):
    info=jobs.start(image(),uuid.uuid4().hex);jobs.IMAGES.pop(info['job_id'])
    monkeypatch.setattr(jobs.media_tools,'describe_reference',lambda *a:pytest.fail('no paid retry'))
    result=run(info)
    assert result['status']=='failed' and '不会自动' in result['error']


def test_unconfirmed_request_identity_rejects_changed_image():
    key=uuid.uuid4().hex;jobs.start(image(),key)
    with pytest.raises(ValueError,match='不同图片'):
        jobs.start(b'other bytes',key)


def test_explicit_same_request_repairs_failed_enqueue_without_duplicate_call(monkeypatch):
    key=uuid.uuid4().hex;data=image();create=tasks.create_task
    monkeypatch.setattr(tasks,'create_task',lambda *a,**kw: (_ for _ in ()).throw(OSError('disk busy')))
    with pytest.raises(OSError,match='disk busy'):
        jobs.start(data,key)
    monkeypatch.setattr(tasks,'create_task',create)
    calls=[]
    monkeypatch.setattr(jobs.media_tools,'describe_reference',lambda *a:(calls.append(True) or {'query':'桥梁'}))
    monkeypatch.setattr(jobs,'find',lambda query,limit,interpretation:{'items':[],'query':query})
    info=jobs.start(data,key)
    assert jobs.start(data,key)==info
    assert run(info)['status']=='done'
    assert calls==[True]


def test_persisted_legacy_reference_task_with_live_image_does_not_use_current_route(monkeypatch):
    info = jobs.start(image(), uuid.uuid4().hex)
    task = tasks.detail(info['task_id'])
    # Preserve the old job/image but reproduce released params without a snapshot.
    db.write(lambda conn: conn.execute('UPDATE tasks SET params_json=? WHERE task_id=?',
        (db.jdumps({'job_id': info['job_id']}), info['task_id'])))
    monkeypatch.setattr(jobs.media_tools, 'describe_reference',
                        lambda *_: pytest.fail('legacy task must not call current reference model'))
    result = run(info)
    assert result['status'] == 'failed'
    assert '旧图片查找任务缺少模型快照' in result['error'] and '重新创建' in result['error']
    assert info['job_id'] not in jobs.IMAGES
