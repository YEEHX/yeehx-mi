"""Confirmed manifests, serialized trash moves and verifiable recovery."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from app import db, tasks
from app.config import get_cfg, _write_private_json
from app.core import dji_cleanup as scan, osplat

KIND = 'dji_aux_cleanup'
LOCK = threading.RLock()
ID = re.compile(r'^dj_[0-9a-f]{32}$')


def record_path(identifier):
    if not ID.fullmatch(str(identifier)):
        raise ValueError('无效清理清单')
    return get_cfg().out_dir / 'dji_cleanup' / f'{identifier}.json'


def read(identifier):
    return json.loads(record_path(identifier).read_text(encoding='utf8'))


def save(doc):
    path = record_path(doc['job_id'])
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_private_json(path, doc)


def sha(path, checkpoint=lambda: None):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(1024 * 1024):
            checkpoint()
            digest.update(block)
    return digest.hexdigest()


def preflight(folder, recursive=False):
    with tasks.active_operation():
        doc = {**scan.inspect_folder(folder, recursive), 'job_id': 'dj_' + uuid.uuid4().hex,
               'created_at': time.time(), 'task_id': None, 'selected_keys': []}
        with LOCK:
            save(doc)
        return doc


def start(job_id, selected_keys, confirmed=False):
    if not confirmed:
        raise ValueError('请先核对文件清单，再确认移到废纸篓')
    with tasks.active_operation(), LOCK, tasks.MANAGER._state_lock:
        doc = read(job_id)
        keys = list(dict.fromkeys(selected_keys))
        rows = {r['item_key']: r for r in doc['rows']}
        if not keys or any(key not in rows or not rows[key].get('eligible') for key in keys):
            raise ValueError('请选择清单中允许处理的文件')
        if doc.get('task_id'):
            if set(keys) != set(doc['selected_keys']):
                raise ValueError('本清单已开始处理，请新建扫描以改变选择')
            if tasks.detail(doc['task_id']) is not None:
                return result(job_id)
            # A durable confirmation can precede a failed DB transaction. Only
            # an explicit same-selection retry may finish that interrupted start.
            if not doc.get('confirmed_at') or any(rows[key]['status'] != 'pending' for key in keys):
                raise ValueError('清单与任务记录不一致，请人工核对')
        for key in keys:
            scan.validate_row(doc, rows[key])
            rows[key]['status'] = 'pending'
        doc['selected_keys'] = keys
        doc['confirmed_at'] = time.time()
        # Predictable ID lets a crash between DB and manifest writes recover safely.
        doc['task_id'] = 'task_' + hashlib.sha256(f'export:{KIND}:{job_id}'.encode()).hexdigest()[:32]
        save(doc)
        tasks.create_task('export', KIND, f'DJI辅助清理 · {len(keys)}项', keys,
                          params={'job_id': job_id}, idempotency_key=job_id)
        return result(job_id)


def _handler(task, key):
    job_id = db.jloads(task['params_json'], {})['job_id']
    checkpoint = lambda: tasks.checkpoint(task['task_id'])
    doc = read(job_id)
    if (task.get('kind') != KIND or doc.get('task_id') != task['task_id']
            or not doc.get('confirmed_at') or key not in doc.get('selected_keys', [])):
        raise ValueError('此项目没有相符的确认清单，不执行清理')
    row = next(r for r in doc['rows'] if r['item_key'] == key)
    if row['status'] in {'trashed', 'restored'}:
        return
    if row['status'] in {'moving', 'needs_review', 'restoring'}:
        row.update(status='needs_review', error='上次移动的回执不完整，请在原目录和废纸篓人工核对；不会自动重试')
        save(doc)
        raise ValueError(row['error'])
    try:
        checkpoint()
        path = scan.validate_row(doc, row)
        digest = sha(path, checkpoint)
        scan.validate_row(doc, row)
        checkpoint()
        row.update(status='moving', source_sha256=digest, error='')
        save(doc)
        trash = osplat.trash_with_receipt(path, validate=lambda: scan.validate_row(doc, row))
        # Preserve even a receipt whose new location cannot be stat'ed (offline
        # volume / permission change). Do not lose the only known destination.
        row['trash_path'] = str(trash)
        save(doc)
        row.update(trash_path=str(trash), trash_signature=scan.signature(trash), status='trashed')
        save(doc)
        if sha(trash) != digest:
            row.update(status='needs_review', error='废纸篓文件校验不一致，请人工核对')
            save(doc)
            raise ValueError(row['error'])
    except tasks.TaskInterrupted:
        raise
    except Exception as exc:
        if row['status'] == 'moving':
            row['status'] = 'needs_review'
        elif row['status'] not in {'trashed', 'needs_review'}:
            row['status'] = 'failed'
        row['error'] = str(exc)
        save(doc)
        raise

def result(job_id):
    with LOCK:
        doc = read(job_id)
    doc['task'] = tasks.detail(doc['task_id']) if doc.get('task_id') else None
    doc['moved_bytes'] = sum(r['size'] for r in doc['rows'] if r['status'] == 'trashed')
    return doc


def control(job_id, action):
    with LOCK:
        doc = read(job_id)
        tid = doc.get('task_id')
        if not tid:
            raise ValueError('清单尚未开始处理')
        fn = {'pause': tasks.pause_task, 'cancel': tasks.cancel_task, 'resume': tasks.resume_task}.get(action)
        if not fn:
            raise ValueError('无效操作')
        if action == 'resume':
            for row in doc['rows']:
                if row['item_key'] in doc['selected_keys'] and row['status'] not in {'trashed', 'restored'}:
                    if row['status'] in {'moving', 'restoring', 'needs_review'}:
                        raise ValueError('有状态待核对的项目，不会自动重试；请先人工核对')
                    scan.validate_row(doc, row)
        fn(tid)
    return result(job_id)


@contextmanager
def _reserve_restore(task_id):
    """Keep generic resume/worker claims out while a receipt is being restored."""
    with tasks.MANAGER._state_lock:
        task = tasks.detail(task_id)
        if not task or task.get('status') in {'pending', 'running', 'cancelling'} or task_id in tasks.MANAGER._active:
            raise ValueError('请等待任务结束或完全暂停后再恢复')
        tasks.MANAGER._active.add(task_id)
    try:
        yield
    finally:
        with tasks.MANAGER._state_lock:
            tasks.MANAGER._active.discard(task_id)


def restore(job_id, key):
    with tasks.active_operation(), LOCK:
        doc = read(job_id)
        row = next((r for r in doc['rows'] if r['item_key'] == key), None)
        if not row or row['status'] != 'trashed':
            raise ValueError('该项目没有可恢复的废纸篓回执')
        with _reserve_restore(doc['task_id']):
            destination = scan.validate_parent_chain(doc, row)
            trash = Path(row['trash_path'])
            if trash.is_symlink() or scan.signature(trash) != row['trash_signature'] or sha(trash) != row['source_sha256']:
                raise ValueError('废纸篓项目已变化，请人工核对')
            if destination.exists() or destination.is_symlink():
                raise ValueError('原位置已有同名文件，未覆盖')
            def recheck():
                scan.validate_parent_chain(doc, row)
                if trash.is_symlink() or scan.signature(trash) != row['trash_signature']:
                    raise ValueError('废纸篓项目已变化，请人工核对')
            row['status'] = 'restoring'
            save(doc)
            try:
                osplat.restore_from_trash(trash, destination, validate=recheck)
                scan.validate_parent_chain(doc, row)
                if destination.is_symlink() or sha(destination) != row['source_sha256']:
                    raise ValueError('恢复后的文件校验不一致，请人工核对')
            except Exception as exc:
                # Even an extant source is not proof that a native move failed
                # before doing work. An incomplete receipt is never retried.
                row.update(status='needs_review', error=str(exc))
                save(doc)
                raise
            row.update(status='restored', restored_at=time.time(), error='')
            save(doc)
    return result(job_id)


def selected_path(job_id, key, mode='source'):
    doc = result(job_id)
    row = next((r for r in doc['rows'] if r['item_key'] == key), None)
    if not row:
        raise ValueError('文件不在此清单中')
    if mode == 'audio':
        if row['kind'] != 'M4A':
            raise ValueError('仅音频可试听')
        return scan.validate_row(doc, row)
    if mode == 'trash':
        if row['status'] != 'trashed':
            raise ValueError('没有可显示的废纸篓回执')
        p = Path(row['trash_path'])
        if p.is_symlink() or scan.signature(p) != row['trash_signature']:
            raise ValueError('废纸篓项目已变化')
        return p
    return scan.checked_path(row['path']).parent


def register():
    tasks.register(KIND, _handler, manual_restart=True, workers=1)
