"""Opt-in OCR/transcription text, bound to the source asset revision."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from app import db
from app.core.ids import new_id

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS annotations (
  id TEXT PRIMARY KEY,
  asset_id TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE ON UPDATE CASCADE,
  kind TEXT NOT NULL,
  source_version TEXT NOT NULL,
  text TEXT NOT NULL,
  segments_json TEXT NOT NULL DEFAULT '[]',
  provenance_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_annotations_asset ON annotations(asset_id, created_at);
"""


def ensure_schema(conn):
    for statement in SCHEMA_SQL.split(';'):
        if statement.strip():
            conn.execute(statement)


def source_version(asset: dict) -> str:
    facts = asset.get('facts') or db.jloads(asset.get('facts_json'), {}) or {}
    # A first background digest fills content_id without changing the source.
    # Real replacements advance the source revision in assets.upsert; physical
    # state is also checked by in-flight workers through source_snapshot below.
    identity = {key: asset.get(key) for key in ('size', 'mtime')}
    identity['source_mtime_ns'] = facts.get('source_mtime_ns')
    identity['source_changed_at'] = facts.get('source_changed_at')
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class SourceChangedError(RuntimeError):
    pass


def source_snapshot(asset: dict) -> tuple:
    """Capture both registered content revision and current physical file state."""
    from app.core import volumes
    physical = None
    try:
        path = volumes.abspath(asset)
        if path is not None:
            state = path.stat()
            physical = (str(path), state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns)
    except (OSError, KeyError):
        pass
    return source_version(asset), physical


def save(asset: dict, kind: str, text: str, segments: list[dict], provenance: dict) -> dict:
    if kind not in {'ocr', 'transcription'}:
        raise ValueError('不支持的文字提取类型')
    text = str(text or '').strip()
    if not text or len(text) > 100_000:
        raise ValueError('没有可保存的文字，或文字超过 100000 字')
    version, aid, now = source_version(asset), asset['asset_id'], db.now()
    annotation_id = new_id('annotation')

    def write(conn):
        ensure_schema(conn)
        current = conn.execute('SELECT * FROM assets WHERE asset_id=?', (aid,)).fetchone()
        if current is None or source_version(dict(current)) != version:
            raise ValueError('素材已变化，本次旧版本结果未保存，请重试')
        conn.execute('INSERT INTO annotations(id,asset_id,kind,source_version,text,segments_json,provenance_json,created_at) '
                     'VALUES (?,?,?,?,?,?,?,?)',
                     (annotation_id, aid, kind, version, text, db.jdumps(segments), db.jdumps(provenance), now))
    db.write(write)
    # Reuse the existing metadata index refresh; it reads only current annotations.
    from app.core import inheritance, semantic
    inheritance.recompute(aid)
    semantic.mark_dirty([aid], reason='annotation_added')
    return {'id': annotation_id, 'asset_id': aid, 'kind': kind, 'source_version': version,
            'text': text, 'segments': segments, 'provenance': provenance, 'created_at': now, 'stale': False}


def for_asset(asset: dict) -> list[dict]:
    try:
        rows = db.connect().execute('SELECT * FROM annotations WHERE asset_id=? ORDER BY created_at DESC LIMIT 100',
                                    (asset['asset_id'],)).fetchall()
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc):
            return []
        raise
    version = source_version(asset)
    out = []
    for row in rows:
        item = dict(row)
        item['segments'] = db.jloads(item.pop('segments_json'), [])
        item['provenance'] = db.jloads(item.pop('provenance_json'), {})
        item['stale'] = item['source_version'] != version
        out.append(item)
    return out


def texts_for_assets(assets: list[dict]) -> dict[str, str]:
    if not assets:
        return {}
    versions = {a['asset_id']: source_version(a) for a in assets}
    texts: dict[str, list[str]] = {}
    try:
        for start in range(0, len(assets), 400):
            ids = [a['asset_id'] for a in assets[start:start + 400]]
            rows = db.connect().execute(
                f"SELECT asset_id,source_version,text FROM annotations WHERE asset_id IN ({','.join('?' for _ in ids)}) ORDER BY created_at",
                ids).fetchall()
            for row in rows:
                if row['source_version'] == versions[row['asset_id']]:
                    texts.setdefault(row['asset_id'], []).append(row['text'])
    except sqlite3.OperationalError as exc:
        if 'no such table' not in str(exc):
            raise
    return {aid: '\n'.join(dict.fromkeys(parts))[:100_000] for aid, parts in texts.items()}


def timed_segments(item: dict) -> list[dict]:
    """Only real model-provided, finite and increasing sentence timings qualify."""
    import math
    if item.get('kind') != 'transcription' or item.get('stale') or (item.get('provenance') or {}).get('verification') == 'mock':
        return []
    segments = item.get('segments') or []
    output, previous = [], -1.0
    for segment in segments:
        try:
            start, end = float(segment['start']), float(segment['end'])
        except (KeyError, TypeError, ValueError):
            return []
        if (segment.get('timing') != 'model_segment' or not all(math.isfinite(n) for n in (start, end))
                or start < 0 or end <= start or start < previous or not str(segment.get('text') or '').strip()):
            return []
        output.append({**segment, 'start': start, 'end': end})
        previous = start
    return output


def export_text(item: dict, fmt: str = 'txt') -> str:
    if fmt == 'txt':
        return str(item.get('text') or '') + '\n'
    if fmt not in {'srt', 'vtt'}:
        raise ValueError('仅支持文字、SRT 或 VTT')
    segments = timed_segments(item)
    if not segments:
        raise ValueError('此记录没有可靠的逐句时间码，不能导出字幕')
    def stamp(seconds):
        ms = round(seconds * 1000)
        hours, ms = divmod(ms, 3_600_000)
        minutes, ms = divmod(ms, 60_000)
        seconds, ms = divmod(ms, 1000)
        return f'{hours:02}:{minutes:02}:{seconds:02}' + (',' if fmt == 'srt' else '.') + f'{ms:03}'
    content = '\n\n'.join(f'{i}\n{stamp(s["start"])} --> {stamp(s["end"])}\n{s["text"]}' for i, s in enumerate(segments, 1)) + '\n'
    return ('WEBVTT\n\n' if fmt == 'vtt' else '') + content
