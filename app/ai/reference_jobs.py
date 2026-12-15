"""One explicit model call per reference job; images only live in bounded memory."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path

from app import db, tasks
from app.config import get_cfg, _write_private_json
from app.ai import media_tools
from app.core import search, semantic_service

KIND = 'reference_image_search'
LOCK = threading.RLock()
IMAGES: dict[str, bytes] = {}
MAX_PENDING_BYTES = 40 * 1024 * 1024
ID = re.compile(r'^rs_[0-9a-f]{32}$')


def path(identifier):
    if not ID.fullmatch(str(identifier)):
        raise ValueError('无效图片查找任务')
    return get_cfg().out_dir / 'reference_search' / f'{identifier}.json'


def read(identifier):
    return json.loads(path(identifier).read_text(encoding='utf8'))


def save(doc):
    dest = path(doc['job_id']); dest.parent.mkdir(parents=True, exist_ok=True)
    _write_private_json(dest, doc)


def start(data, request_id, limit=24):
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', request_id or ''):
        raise ValueError('缺少有效请求标识，请重新打开查找工具')
    jid = 'rs_' + hashlib.sha256(request_id.encode()).hexdigest()[:32]
    digest = hashlib.sha256(data).hexdigest()
    with tasks.active_operation(), LOCK, tasks.MANAGER._state_lock:
        for old_id in list(IMAGES):
            old = read(old_id)
            old_task = tasks.detail(old['task_id']) or {}
            if old['status'] == 'pending' and old_task.get('status') in {'cancelled', 'dismissed', 'failed'}:
                IMAGES.pop(old_id, None)
        if path(jid).exists():
            doc = read(jid)
            if doc['input_hash'] != digest:
                raise ValueError('同一请求标识不能用于不同图片')
            # A record can outlive a failed SQLite enqueue. Only an explicit,
            # identical request may finish that enqueue; never replay a call.
            if doc['status'] == 'pending' and tasks.detail(doc['task_id']) is None:
                media_tools.image_jpeg(data)
                retained = sum(len(value) for key, value in IMAGES.items() if key != jid)
                if retained + len(data) > MAX_PENDING_BYTES:
                    raise ValueError('正在处理的参考图较多，请等当前查找结束后再添加')
                IMAGES[jid] = data
                tasks.create_task('ai', KIND, '图片找素材', ['interpret'],
                                  params={'job_id': jid}, idempotency_key=jid)
            return {'job_id': jid, 'task_id': doc['task_id']}
        # Validate locally before queueing; this doesn't contact a model.
        media_tools.image_jpeg(data)
        if sum(map(len, IMAGES.values())) + len(data) > MAX_PENDING_BYTES:
            raise ValueError('正在处理的参考图较多，请等当前查找结束后再添加')
        tid = 'task_' + hashlib.sha256(f'ai:{KIND}:{jid}'.encode()).hexdigest()[:32]
        doc = {'job_id': jid, 'task_id': tid, 'input_hash': digest, 'created_at': time.time(),
               'status': 'pending', 'limit': limit, 'result': None, 'error': ''}
        IMAGES[jid] = data
        save(doc)
        tasks.create_task('ai', KIND, '图片找素材', ['interpret'], params={'job_id': jid}, idempotency_key=jid)
    return {'job_id': jid, 'task_id': tid}


def find(query, limit, interpretation):
    cfg = get_cfg()
    fn = semantic_service.hybrid_search if getattr(cfg, 'semantic_search_enabled', False) else search.search
    result = fn(query=query, limit=limit, with_facets=False)
    return {**result, 'query': query, 'interpretation': interpretation,
            'method': 'reference_to_text_search', 'image_embedding_used': False}


def _handler(task, key):
    jid = db.jloads(task['params_json'], {})['job_id']
    with LOCK:
        doc = read(jid)
        if doc['status'] == 'done':
            return
        data = IMAGES.get(jid)
        if not data or doc['status'] in {'calling', 'failed'}:
            doc.update(status='failed', error='上次查找已中断或失败，无法确认远端是否完成；不会自动重调模型，请主动新建查找')
            IMAGES.pop(jid, None)
            save(doc)
            raise ValueError(doc['error'])
        tasks.checkpoint(task['task_id'])
        doc['status'] = 'calling'; save(doc)
    try:
        from app.ai.connections import config_for
        params = db.jloads(task['params_json'], {})
        snapshot = params.get('ai_snapshot')
        if not isinstance(snapshot, dict) or not snapshot:
            raise ValueError('旧图片查找任务缺少模型快照，已停止；请按设置中选定的连接重新创建查找')
        interpreted = media_tools.describe_reference(data, config_for('reference', snapshot))
        # Preserve a completed response even if its window closed while the provider ran.
        doc['interpretation'] = interpreted
        with LOCK:
            save(doc)
        result = find(interpreted['query'], doc['limit'], interpreted)
        with LOCK:
            doc.update(result=result, status='done', error=''); save(doc)
    except Exception as exc:
        with LOCK:
            doc.update(status='failed', error=str(exc)[:400]); save(doc)
        raise
    finally:
        with LOCK:
            IMAGES.pop(jid, None)


def result(jid):
    with LOCK:
        doc = read(jid)
    doc['task'] = tasks.detail(doc['task_id']) or {}
    if doc['status'] == 'pending' and doc['task'].get('status') == 'cancelled':
        with LOCK:
            IMAGES.pop(jid, None)
        doc.update(status='cancelled', error='已停止，尚未调用模型')
    if doc['status'] in {'pending', 'calling'} and jid not in IMAGES:
        doc.update(status='failed', error='查找进程已中断；未保留原图，不会自动重调模型，请新建查找')
    return doc


def query(jid, query, limit=24):
    query = str(query).strip()[:200]
    if not query:
        raise ValueError('请输入检索词')
    with LOCK:
        doc = read(jid)
        interpreted = doc.get('interpretation') or (doc.get('result') or {}).get('interpretation')
        if not interpreted:
            raise ValueError('图片尚未理解完成')
    result = find(query, limit, interpreted)
    with LOCK:
        doc = read(jid); doc.update(result=result, status='done', error=''); save(doc)
    return result


def register():
    tasks.register(KIND, _handler, manual_restart=True, workers=1)
