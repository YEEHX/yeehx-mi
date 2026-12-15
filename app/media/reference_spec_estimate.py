"""Ephemeral, cancellable size estimates. No database, images or JSON on disk."""
from __future__ import annotations

import io
import threading
import time
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
from pathlib import Path

from app.media import reference_spec as media


class EstimateCancelled(RuntimeError):
    pass


class CountingBuffer(io.RawIOBase):
    """Consume the real encoded stream without retaining a second image copy."""
    def __init__(self, checkpoint):
        self.position = self.size = 0
        self.checkpoint = checkpoint

    def write(self, data):
        self.checkpoint()
        self.position += len(data)
        self.size = max(self.size, self.position)
        return len(data)

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        self.position = offset + (self.position if whence == 1 else self.size if whence == 2 else 0)
        return self.position

    def writable(self):
        return True


class EstimateCoordinator:
    def __init__(self, cache_bytes=256 * 1024 * 1024, cache_ttl=120, client_ttl=30):
        self.cache_limit, self.cache_ttl, self.client_ttl = cache_bytes, cache_ttl, client_ttl
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.pinned = set()
        self.results = OrderedDict()
        self.sessions = {}
        self.queue = deque()
        self.condition = threading.Condition()
        self.stopped = False
        self.worker = None
        self.metrics = {'decode_count': 0, 'canvas_count': 0, 'encode_count': 0, 'peak_cache_bytes': 0}

    def _close(self, key):
        value, size, _ = self.cache.pop(key)
        value[0].close()
        self.cache_bytes -= size

    def _expire(self, force=False):
        now = time.monotonic()
        for key, (_, _, touched) in list(self.cache.items()):
            ttl = min(15,self.cache_ttl) if key[0]=='source' else self.cache_ttl
            if key not in self.pinned and (force or now - touched > ttl):
                self._close(key)
        for key, (_, touched) in list(self.results.items()):
            if force or now - touched > self.cache_ttl:
                self.results.pop(key, None)

    @contextmanager
    def _cached(self, key, factory):
        self._expire()
        cached = self.cache.pop(key, None)
        if cached:
            value, size, _ = cached
            self.cache[key] = (value, size, time.monotonic())
        else:
            value = factory()
            image = value[0]
            size = image.width * image.height * 4
            for data in value[1:]:
                if isinstance(data,dict):
                    size += sum(len(v) for v in data.values() if isinstance(v,bytes))
                    if 'exif_object' in data:
                        size += len(data['exif_object'].tobytes())
            # Full sources are the first eviction candidates. Prepared canvases
            # still support all quality settings after a large RAW is released.
            for old in sorted(self.cache,key=lambda key:key[0]!='source'):
                if self.cache_bytes + size <= self.cache_limit:
                    break
                if old not in self.pinned:
                    self._close(old)
            if size + self.cache_bytes <= self.cache_limit:
                self.cache[key] = (value, size, time.monotonic())
                self.cache_bytes += size
                self.metrics['peak_cache_bytes'] = max(self.metrics['peak_cache_bytes'], self.cache_bytes)
        self.pinned.add(key)
        try:
            yield value
        finally:
            self.pinned.discard(key)
            if key not in self.cache:
                value[0].close()

    def _checkpoint(self, entry):
        if (self.stopped or entry['cancel'].is_set()
                or time.monotonic() - entry['touched'] > self.client_ttl):
            raise EstimateCancelled('体积估算已停止')

    def _estimate_one(self, row, cfg, checkpoint):
        source = Path(row['source_path'])
        if media.signature(source) != row['source_signature']:
            raise ValueError('原图已变化，请重新添加图片后预检')
        signature = source.stat()
        version = (str(source), signature.st_dev, signature.st_ino, signature.st_size,
                   signature.st_mtime_ns, signature.st_ctime_ns)
        config_key = tuple(sorted(cfg.to_dict().items()))
        result_key = (version, config_key)
        cached = self.results.pop(result_key, None)
        if cached and time.monotonic() - cached[1] < self.cache_ttl:
            self.results[result_key] = (cached[0], time.monotonic())
            return {**cached[0], 'cache_hit': True}

        def decode():
            checkpoint()
            self.metrics['decode_count'] += 1
            # Capture original metadata once; encoding applies the privacy switch.
            value = media.decode(source, media.SpecConfig(format='PNG', strip_private_metadata=False))
            return value

        started = time.perf_counter()
        with ExitStack() as opened:
            decoded = None
            checkpoint()
            limit = cfg.max_long_edge
            for attempt in range(24):
                checkpoint()
                shape_key = (version, limit, cfg.min_short_edge, cfg.min_ratio, cfg.max_ratio,
                             cfg.pad_min_ratio, cfg.pad_max_ratio, cfg.padding)
                def prepare():
                    nonlocal decoded
                    if decoded is None:
                        decoded = opened.enter_context(self._cached(('source', version), decode))
                    image, metadata = decoded
                    self.metrics['canvas_count'] += 1
                    canvas, subject, record = media.prepare_canvas(image, cfg, limit)
                    subject.close()
                    return canvas, record, metadata
                with self._cached(('canvas', shape_key), prepare) as (canvas, record, metadata):
                    stream = CountingBuffer(checkpoint)
                    self.metrics['encode_count'] += 1
                    canvas.save(stream, format=cfg.format, **media.encoding_options(metadata, cfg, canvas.size))
                    size = stream.size
                    checkpoint()
                    if size < cfg.max_bytes:
                        if media.signature(source) != row['source_signature'] or source.stat().st_ctime_ns != version[-1]:
                            raise ValueError('估算期间原图发生变化，请重新预检')
                        result = {**record, 'estimated_bytes': size, 'format': cfg.format,
                                  'jpeg_quality': cfg.jpeg_quality if cfg.format == 'JPEG' else None,
                                  'size_reduction_passes': attempt, 'elapsed_ms': round((time.perf_counter()-started)*1000, 2),
                                  'cache_hit': False}
                        self.results[result_key] = (result, time.monotonic())
                        while len(self.results) > 1000:
                            self.results.popitem(last=False)
                        return result
                    limit = media.next_size_limit(canvas.size, size, cfg, limit)
        raise ValueError('无法在当前限制内估算，请调整规格')

    def submit(self, session_id, revision, doc, scope='auto'):
        now = time.monotonic()
        with self.condition:
            prior = self.sessions.get(session_id)
            if prior and revision <= prior['revision']:
                if revision == prior['revision']:
                    return self._view(prior, 0, include_plan=True)
                raise ValueError('这次估算设置已过期')
            if prior:
                prior['cancel'].set()
            for sid, old in list(self.sessions.items()):
                if now - old['touched'] > self.client_ttl:
                    old['cancel'].set()
                    self.sessions.pop(sid, None)
            if len(self.sessions) >= 8 and session_id not in self.sessions:
                raise ValueError('已有较多估算窗口，请先关闭不需要的工具窗口')
            eligible = [row for row in doc['rows'] if row['status'] == 'ready']
            selected = eligible if scope == 'all' or len(eligible) <= 8 else eligible[:3]
            entry = {'session_id': session_id, 'revision': revision, 'doc': doc, 'selected': selected,
                     'cancel': threading.Event(), 'touched': now, 'updates': [], 'status': 'pending',
                     'estimated_count': 0, 'failed_count': 0, 'estimated_bytes': 0}
            self.sessions[session_id] = entry
            self.queue = deque(old for old in self.queue if not old['cancel'].is_set())
            self.queue.append(entry)
            if not self.worker or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, name='reference-size-estimate', daemon=True)
                self.worker.start()
            self.condition.notify_all()
            return self._view(entry, 0, include_plan=True)

    def _view(self, entry, cursor, include_plan=False):
        cursor = max(0, min(cursor, len(entry['updates'])))
        end = min(cursor + 200, len(entry['updates']))
        doc = entry['doc']
        value = {key: entry[key] for key in ('session_id', 'revision', 'status', 'estimated_count', 'failed_count', 'estimated_bytes')}
        value.update(total=doc['total'], valid=doc['valid'], selected_count=len(entry['selected']),
                     updates=entry['updates'][cursor:end], cursor=end, has_more=end < len(entry['updates']))
        if include_plan:
            fields = ('item_key', 'status', 'error', 'new_size', 'subject_size', 'padding', 'warnings')
            value['plan'] = [{key: row.get(key) for key in fields} for row in doc['rows']]
        return value

    def result(self, session_id, revision, cursor=0):
        with self.condition:
            entry = self.sessions.get(session_id)
            if not entry or entry['revision'] != revision:
                raise ValueError('这次估算已过期，请调整设置后重新估算')
            entry['touched'] = time.monotonic()
            return self._view(entry, cursor)

    def cancel(self, session_id, revision=None):
        with self.condition:
            entry = self.sessions.get(session_id)
            if entry and (revision is None or entry['revision'] <= revision):
                entry['cancel'].set()
                entry['status'] = 'cancelled'
            self.condition.notify_all()
        return {'ok': True}

    def _run(self):
        while True:
            with self.condition:
                if self.stopped:
                    break
                if not self.queue:
                    self.condition.wait(1)
                    self._expire()
                    for sid, old in list(self.sessions.items()):
                        if time.monotonic()-old['touched']>self.client_ttl:
                            old['cancel'].set()
                            self.sessions.pop(sid,None)
                    continue
                entry = self.queue.popleft()
            checkpoint = lambda: self._checkpoint(entry)
            try:
                checkpoint()
                entry['status'] = 'running'
                cfg = media.SpecConfig.from_dict(entry['doc']['config'])
                for row in entry['selected']:
                    checkpoint()
                    try:
                        with media.WORK_GATE.claim(checkpoint=checkpoint):
                            estimate = self._estimate_one(row, cfg, checkpoint)
                        update = {'item_key': row['item_key'], 'status': 'ready', **estimate}
                    except EstimateCancelled:
                        raise
                    except Exception as exc:
                        update = {'item_key': row['item_key'], 'status': 'failed', 'error': media.readable_error(exc)}
                    with self.condition:
                        checkpoint()
                        entry['updates'].append(update)
                        if update['status'] == 'ready':
                            entry['estimated_count'] += 1
                            entry['estimated_bytes'] += update['estimated_bytes']
                        else:
                            entry['failed_count'] += 1
                with self.condition:
                    checkpoint()
                    entry['status'] = 'done'
            except EstimateCancelled:
                entry['status'] = 'cancelled'
        self._expire(force=True)

    def shutdown(self):
        with self.condition:
            self.stopped = True
            for entry in self.sessions.values():
                entry['cancel'].set()
            self.condition.notify_all()
        if self.worker:
            self.worker.join(timeout=10)
        if not self.worker or not self.worker.is_alive():
            self._expire(force=True)


COORDINATOR = EstimateCoordinator()
