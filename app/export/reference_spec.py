"""Durable local reference-spec jobs, backed by the existing export task queue."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

from app import db, tasks
from app.config import get_cfg
from app.core import assets, folders, osplat, volumes
from app.core.safe_output import publish_copy
from app.media import reference_spec as media

_LOCK = threading.RLock()
_ID = re.compile(r'^(?:rp|rj)_[0-9a-f]{32}$')
KIND = 'reference_spec_export'
MAX_FILES = 10000
_LAST_PREFLIGHT_CLEANUP = 0.


def _root():
    return get_cfg().out_dir / 'reference_spec'


def stale_preflights(remove=False):
    """Only abandoned, strict seven-day source snapshots are eligible."""
    base = _root()
    if not base.is_dir() or base.is_symlink():
        return []
    cutoff = time.time() - 7 * 86400
    candidates = []
    with _LOCK:
        for folder in base.iterdir():
            if not re.fullmatch(r'rp_[0-9a-f]{32}', folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            record = folder / 'record.json'
            try:
                if record.is_symlink() or not record.is_file() or list(folder.iterdir()) != [record]:
                    continue
                stat = record.stat()
                doc = json.loads(record.read_text(encoding='utf-8'))
                created = doc.get('created_at')
                if (doc.get('preflight_id') != folder.name or doc.get('job_id')
                        or not isinstance(created, (int, float)) or not math.isfinite(created)
                        or created >= cutoff or stat.st_mtime >= cutoff):
                    continue
                entry = {'preflight_id': folder.name, 'path': str(record), 'bytes': stat.st_size, 'removed': False}
                if remove:
                    record.unlink()
                    folder.rmdir()
                    entry['removed'] = True
                candidates.append(entry)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
    return candidates


def _file(identifier):
    if not _ID.fullmatch(str(identifier)):
        raise ValueError('无效任务标识')
    return _root() / identifier / 'record.json'


def _write(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.record-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _read(identifier):
    return json.loads(_file(identifier).read_text(encoding='utf-8'))


def _update(job_id, item_key, changes):
    with _LOCK:
        doc = _read(job_id)
        row = next(r for r in doc['rows'] if r['item_key'] == item_key)
        row.update(changes)
        _write(_file(job_id), doc)


def allowed(path: Path):
    path = path.expanduser().resolve()
    denied = [p.resolve() for p in osplat.denied_browse_roots()]
    if any(path == p or p in path.parents for p in denied):
        raise ValueError('路径不在允许的素材目录中')
    if not any(path == p.resolve() or p.resolve() in path.parents for p in osplat.allowed_browse_roots()):
        raise ValueError('路径不在允许的素材目录中')
    return path


def _input_paths(paths, asset_ids, folder, recursive, exclude_generated):
    selected = list(paths or [])
    extra_errors = []
    for aid in dict.fromkeys(asset_ids or []):
        asset = assets.get(aid)
        if not asset:
            extra_errors.append((aid, '素材不存在'))
            continue
        parent = str(Path(asset['rel_path']).parent)
        if folders.is_hidden_path(asset['volume_id'], '' if parent == '.' else parent):
            extra_errors.append((aid, '隐藏素材不可导出'))
            continue
        source = volumes.abspath(asset)
        if source is None:
            extra_errors.append((aid, '原素材所在硬盘离线'))
        else:
            selected.append(str(source))
    if folder:
        root = allowed(Path(folder))
        if not root.is_dir():
            raise ValueError('请选择存在的图片文件夹')
        def scan_error(error):
            extra_errors.append((str(error.filename), f'无法读取目录：{error.strerror}'))
        for current, dirs, files in os.walk(root, followlinks=False, onerror=scan_error):
            dirs[:] = sorted(d for d in dirs if not osplat.should_skip_name(d) and not (Path(current) / d).is_symlink()) if recursive else []
            for name in sorted(files):
                if name.startswith('.') or Path(name).suffix.lower() not in media.IMAGE_EXT:
                    continue
                if exclude_generated and media.GENERATED.search(name):
                    continue
                selected.append(str(Path(current) / name))
                if len(selected) > MAX_FILES:
                    raise ValueError('单批最多 10000 张，请分文件夹处理')
    result, seen = [], set()
    for value in selected:
        try:
            p = allowed(Path(value))
            key = str(p)
            if key not in seen:
                seen.add(key)
                result.append(p)
        except (OSError, ValueError, RuntimeError) as exc:
            extra_errors.append((str(value), str(exc)))
    if len(result) > MAX_FILES:
        raise ValueError('单批最多 10000 张，请分批处理')
    return result, extra_errors


def preflight(paths=None, asset_ids=None, folder='', recursive=False, exclude_generated=True, output_dir='', config=None):
    global _LAST_PREFLIGHT_CLEANUP
    if time.monotonic() - _LAST_PREFLIGHT_CLEANUP > 3600:
        stale_preflights(remove=True)
        _LAST_PREFLIGHT_CLEANUP = time.monotonic()
    cfg = media.SpecConfig.from_dict(config)
    target = allowed(Path(output_dir)) if output_dir else None
    if target and not target.is_dir():
        raise ValueError('输出位置必须是已经存在的文件夹')
    sources, errors = _input_paths(paths, asset_ids, folder, recursive, exclude_generated)
    rows = []
    for source in sources:
        row = {'item_key': hashlib.sha256(str(source).encode()).hexdigest()[:24], 'source_path': str(source),
               'name': source.name, 'status': 'ready', 'error': '',
               'output_dir': str(target or source.parent)}
        try:
            if not source.is_file():
                raise ValueError('原文件不存在或不是普通文件')
            row['source_signature'] = media.signature(source)
            row['source_info'] = media.probe_image(source)
            row.update(media.inspect_info(row['source_info'], cfg))
            if not os.access(target or source.parent, os.W_OK):
                raise ValueError('输出文件夹不可写，请另外指定输出位置')
            if media.signature(source) != row['source_signature']:
                raise ValueError('预检期间原文件变化，请重新预检')
        except Exception as exc:
            row.update(status='failed', error=media.readable_error(exc))
        rows.append(row)
    for value, error in errors:
        rows.append({'item_key': uuid.uuid4().hex[:24], 'source_path': value, 'name': Path(value).name,
                     'status': 'failed', 'error': error, 'output_dir': str(target or '')})
    pid = 'rp_' + uuid.uuid4().hex
    doc = {'preflight_id': pid, 'created_at': time.time(), 'config': cfg.to_dict(), 'rows': rows,
           'valid': sum(r['status'] == 'ready' for r in rows), 'total': len(rows), 'output_dir': str(target or '')}
    with _LOCK:
        _write(_file(pid), doc)
    return doc


def configure(preflight_id, config=None, output_dir=None):
    """Replan cached source facts without directory scans, RAW reads or writes."""
    doc = _read(preflight_id)
    cfg = media.SpecConfig.from_dict(config if config is not None else doc['config'])
    target = allowed(Path(output_dir)) if output_dir else None
    if target and not target.is_dir():
        raise ValueError('输出位置必须是已经存在的文件夹')
    for row in doc['rows']:
        if output_dir is not None and row.get('source_signature'):
            row['output_dir'] = str(target or Path(row['source_path']).parent)
        info = row.get('source_info')
        if not info and row.get('original_size'):
            # Old saved snapshots remain usable; exports still validate decoding.
            info = {'original_size': row['original_size'], 'warnings': row.get('warnings', [])}
        if info:
            try:
                if not os.access(Path(row['output_dir']), os.W_OK):
                    raise ValueError('输出文件夹不可写，请另外指定输出位置')
                row.update(media.inspect_info(info, cfg), status='ready', error='')
            except ValueError as exc:
                row.update(status='failed', error=str(exc))
    doc.update(config=cfg.to_dict(), valid=sum(r['status'] == 'ready' for r in doc['rows']))
    if output_dir is not None:
        doc['output_dir'] = str(target or '')
    return doc


def start(preflight_id, config=None, output_dir=None):
    with tasks.active_operation(), _LOCK:
        doc = _read(preflight_id)
        # Double-click / request retry never starts another export for this snapshot.
        if doc.get('job_id'):
            return {'job_id': doc['job_id'], 'task_id': _read(doc['job_id'])['task_id']}
        doc = configure(preflight_id, config, output_dir)
        if not doc['valid']:
            raise ValueError('没有通过预检的图片')
        jid = 'rj_' + uuid.uuid4().hex
        doc['job_id'] = jid
        job = {**doc, 'task_id': None}
        _write(_file(jid), job)
        # Hold worker admission until the durable record knows its task ID.
        with tasks.MANAGER._state_lock:
            tid = tasks.create_task('export', KIND, f'参考图导出 · {doc["total"]} 张',
                                    [r['item_key'] for r in doc['rows']], params={'job_id': jid},
                                    idempotency_key=jid)
            job['task_id'] = tid
            _write(_file(jid), job)
            _write(_file(preflight_id), doc)
    return {'job_id': jid, 'task_id': tid}


def _recover(row, source, checkpoint):
    prepared = row.get('prepared')
    if not prepared or media.signature(source) != row.get('source_signature'):
        return None
    dst = Path(prepared['output_path'])
    if dst.is_file() and not dst.is_symlink() and media.signature(dst) == prepared['output_signature']:
        if media.sha256(dst, checkpoint) == prepared['output_sha256'] and media.sha256(source, checkpoint) == prepared['source_sha256']:
            return prepared
    return None


def _handler(task, item_key):
    job_id = db.jloads(task['params_json'], {})['job_id']
    doc = _read(job_id)
    row = next(r for r in doc['rows'] if r['item_key'] == item_key)
    checkpoint = lambda: tasks.checkpoint(task['task_id'])
    claim = media.WORK_GATE.claim(export=True, checkpoint=checkpoint)
    claim.__enter__()
    try:
        checkpoint()
        if 'source_signature' not in row or ('original_size' not in row):
            raise ValueError(row.get('error') or '图片未通过预检')
        source = allowed(Path(row['source_path']))
        if media.signature(source) != row['source_signature']:
            raise ValueError('原图自预检后发生变化，请重新预检')
        recovered = _recover(row, source, checkpoint)
        if recovered:
            _update(job_id, item_key, {**recovered, 'status': 'done', 'error': '', 'recovered': True})
            return
        _update(job_id, item_key, {'status': 'running', 'phase': '读取并校验原图', 'error': ''})
        source_hash = media.sha256(source, checkpoint)
        cfg = media.SpecConfig.from_dict(doc['config'])
        target = allowed(Path(row['output_dir']))
        if not target.is_dir():
            raise ValueError('输出位置已不存在')
        destination = target / (source.stem + '_AI规格' + ('.png' if cfg.format == 'PNG' else '.jpg'))

        def producer(staging):
            _update(job_id, item_key, {'phase': '解码、缩放与主体像素自检'})
            result = media.convert(source, staging, cfg, checkpoint)
            # Full content integrity, not just a size/mtime approximation.
            if media.signature(source) != row['source_signature'] or media.sha256(source, checkpoint) != source_hash:
                raise ValueError('处理期间原图内容发生变化，未发布副本')
            return {**result, 'source_sha256': source_hash, 'source_unchanged': True}

        def prepared(dst, staging, result):
            record = {**result, 'output_path': str(dst), 'output_signature': media.signature(staging),
                      'output_sha256': media.sha256(staging, checkpoint)}
            _update(job_id, item_key, {'prepared': record, 'phase': '发布已校验的副本'})

        dst, result = publish_copy(source, destination, producer, prepared, checkpoint)
        _update(job_id, item_key, {**result, 'output_path': str(dst), 'status': 'done', 'phase': '完成', 'error': ''})
    except tasks.TaskInterrupted:
        _update(job_id, item_key, {'status': 'pending', 'phase': '等待继续'})
        raise
    except Exception as exc:
        _update(job_id, item_key, {'status': 'failed', 'error': media.readable_error(exc), 'phase': '失败'})
        raise
    finally:
        claim.__exit__(None, None, None)


def result(job_id):
    with _LOCK:
        doc = _read(job_id)
    task = tasks.detail(doc['task_id']) if doc.get('task_id') else None
    doc['task'] = task
    if task and task['status'] == 'cancelled':
        for row in doc['rows']:
            if row['status'] in {'ready', 'running', 'pending'}:
                row['status'] = 'cancelled'
                row['phase'] = '已停止，尚未导出'
    csv_path = _file(job_id).parent / 'AI参考图规格化_报告.csv'
    doc['csv_path'] = str(csv_path) if csv_path.is_file() else None
    return doc


def write_csv(job_id):
    """Create a checklist only on explicit request; reuse one path per job.

    Task execution, cancellation, recovery and polling never call this function.
    An unchanged checklist is reused byte-for-byte; a newer snapshot replaces
    the same optional file instead of accumulating numbered copies.
    """
    with _LOCK:
        doc = result(job_id)
        dest = _file(job_id).parent / 'AI参考图规格化_报告.csv'
        buffer = io.StringIO(newline='')
        writer = csv.writer(buffer)
        writer.writerow(['原路径', '输出路径', '原尺寸', '新尺寸', '主体尺寸', '左补边', '上补边', '右补边', '下补边',
                         '补边颜色', '文件字节数', '结果', '错误', '主体像素自检', 'PNG回读自检', '原图SHA256', '原图未变'])
        for row in doc['rows']:
            pad = row.get('padding') or {}
            dim = lambda key: '×'.join(map(str, row.get(key) or []))
            writer.writerow([row.get('source_path'), row.get('output_path', ''), dim('original_size'), dim('new_size'), dim('subject_size'),
                             *[pad.get(k, '') for k in ('left', 'top', 'right', 'bottom')], row.get('padding_color', ''), row.get('file_size', ''),
                             row['status'], row.get('error', ''), row.get('pixel_check', ''), row.get('png_readback_check', ''),
                             row.get('source_sha256', ''), row.get('source_unchanged', '')])
        payload = buffer.getvalue().encode('utf-8-sig')
        if dest.is_file() and dest.read_bytes() == payload:
            return dest
        fd, name = tempfile.mkstemp(prefix='.csv-', dir=dest.parent)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, dest)
        finally:
            Path(name).unlink(missing_ok=True)
    return dest


def cancel(job_id):
    task = result(job_id)['task']
    if task:
        tasks.cancel_task(task['task_id'])
    return result(job_id)


def resume(job_id):
    task = result(job_id)['task']
    if task:
        tasks.resume_task(task['task_id'])
    return result(job_id)


def register():
    tasks.register(KIND, _handler)


def character_reference_adapter():
    """Reserved future interface; no generator, network request or credit use."""
    raise NotImplementedError('人物参考套装仅预留接口，当前版本不调用生成服务')
