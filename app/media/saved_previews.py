"""Durable browsing pictures, independent from AI evidence and original exports."""
from __future__ import annotations
import os
import math
import threading
import tempfile
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote
from PIL import Image, ImageOps
from app import db
from app.config import get_cfg
from app.core import assets, folders

MAX_PX = 768
JPEG_QUALITY = 80
_VALID: OrderedDict[tuple, bool] = OrderedDict()
_VALID_LOCK = threading.Lock()


def path_for(name: str | None) -> Path | None:
    if not name or Path(name).name != name:
        return None
    p = get_cfg().thumbs_dir / name
    return p if not p.is_symlink() else None


def valid(name: str | None) -> bool:
    p = path_for(name)
    if p is None:
        return False
    try:
        st = p.stat()
        key = (str(p), st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        with _VALID_LOCK:
            if key in _VALID:
                return _VALID[key]
        with Image.open(p) as img:
            img.verify()
        with Image.open(p) as img:
            img.load()
            good = img.width > 0 and img.height > 0
    except (OSError, ValueError, SyntaxError):
        return False
    with _VALID_LOCK:
        _VALID[key] = good
        while len(_VALID) > 4096:
            _VALID.popitem(last=False)
    return good


def encode(src: Path, dest: Path) -> dict:
    """Resize rendered pixels only: never apply a LUT to an existing picture."""
    from app.media import cancellation
    cancellation.checkpoint()
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im).convert('RGB')
        im.thumbnail((MAX_PX, MAX_PX), Image.Resampling.LANCZOS)
        im.save(dest, 'JPEG', quality=JPEG_QUALITY, optimize=True)
    with Image.open(dest) as im:
        im.verify()
    with Image.open(dest) as im:
        im.load()
        dimensions = {'width': im.width, 'height': im.height}
    cancellation.checkpoint()
    return {**dimensions, 'bytes': dest.stat().st_size}


def read(asset: dict):
    """Read saved pixels without probing the source volume or changing color."""
    from app.media.previews import Preview
    name = asset.get('thumb_path')
    if not valid(name):
        return None
    p = path_for(name)
    try:
        with Image.open(p) as im:
            w, h = im.size
        return Preview(p.read_bytes(), asset['asset_id'], str(p),
                       (asset.get('facts') or {}).get('preview_ts'), w, h, True,
                       asset.get('thumb_lut') or '', (asset.get('facts') or {}).get('duration'))
    except OSError:
        return None


def states(rows: list[dict]) -> dict[str, str]:
    out = {a['asset_id']: 'saved' if valid(a.get('thumb_path')) else 'missing' for a in rows}
    hidden_at = {a['asset_id']: float((a.get('facts') or {}).get('preview_hidden_at') or 0) for a in rows}
    for chunk in db.chunks(list(out), 400):
        keys = chunk + ['asset:' + aid for aid in chunk]
        qs = ','.join('?' * len(keys))
        jobs = db.connect().execute(
            f"SELECT i.item_key,i.status item_status,t.status task_status,t.created_at FROM task_items i JOIN tasks t ON t.task_id=i.task_id WHERE t.kind IN ('thumb_gen','preview_compress','preview_tree') AND i.item_key IN ({qs}) ORDER BY t.created_at", keys).fetchall()
        for job in jobs:
            aid = job['item_key'].removeprefix('asset:')
            if float(job['created_at'] or 0) <= hidden_at.get(aid, 0): continue
            if job['task_status'] in ('pending','running') and job['item_status'] in ('pending','running'):
                out[aid] = 'generating'
            elif job['item_status'] == 'failed' and out[aid] != 'saved':
                out[aid] = 'failed'
    return out


def enabled(asset: dict) -> bool:
    rel = asset.get('rel_path', '').rsplit('/', 1)[0] if '/' in asset.get('rel_path', '') else ''
    for folder in folders.ancestors(asset['volume_id'], rel):
        setting = folder.get('save_previews') or 0
        if setting: return setting > 0
    return False


def scope_assets(volume_id: str, rel_path: str) -> list[dict]:
    rel = rel_path.strip('/')
    clause, args = (" AND rel_path>=? AND rel_path<?", [rel + '/', rel + '0']) if rel else ('', [])
    return [assets._row(r) for r in db.connect().execute(
        'SELECT * FROM assets WHERE volume_id=?' + clause + ' ORDER BY rel_path', [volume_id, *args]).fetchall()]


def select(folder: dict) -> tuple[str, str]:
    """Saved folder reference first, then stable visible descendants. No source I/O."""
    if folders.is_hidden_path(folder['volume_id'], folder['rel_path']):
        return '', ''
    name = folder.get('cover_thumb') or ''
    selected = folder.get('preview_asset_id') or ''
    if selected:
        manual = assets.get(selected)
        rel = folder['rel_path'].strip('/')
        if (manual and manual['volume_id'] == folder['volume_id']
                and (not rel or manual['rel_path'].startswith(rel + '/'))
                and not folders.is_hidden_path(manual['volume_id'], manual['rel_path'])
                and valid(manual.get('thumb_path'))):
            return manual['thumb_path'], selected
    if name and valid(name):
        owners = db.connect().execute('SELECT asset_id,volume_id,rel_path FROM assets WHERE thumb_path=?', (name,)).fetchall()
        visible = [r for r in owners if not folders.is_hidden_path(r['volume_id'], r['rel_path'])]
        if not owners or visible:
            visible_ids = {r['asset_id'] for r in visible}
            return name, selected if selected in visible_ids else (visible[0]['asset_id'] if visible else '')
    # Direct children use the folder index; descendants use the existing
    # UNIQUE(volume_id,rel_path) range, without whole-volume sorting.
    def remember(candidate):
        # Save only the chosen reference; no image copy or original-volume probe.
        # A concurrent manual choice wins over this automatic first selection.
        if not selected:
            db.write(lambda conn: conn.execute(
                "UPDATE folders SET cover_thumb=?,updated_at=? WHERE folder_id=? "
                "AND COALESCE(preview_asset_id,'')='' AND COALESCE(cover_thumb,'')=?",
                (candidate['thumb_path'], db.now(), folder['folder_id'], name)))
        return candidate['thumb_path'], candidate['asset_id']
    direct = db.connect().execute("SELECT asset_id,thumb_path FROM assets WHERE folder_id=? AND thumb_path!='' ORDER BY rel_path LIMIT 512", (folder['folder_id'],))
    for a in direct:
        if valid(a['thumb_path']): return remember(a)
    rel = folder['rel_path'].strip('/')
    clause, args = (" AND a.rel_path>=? AND a.rel_path<?", [rel + '/', rel + '0']) if rel else ('', [])
    candidates = db.connect().execute(
        "SELECT a.asset_id,a.thumb_path FROM assets a WHERE a.volume_id=?" + clause +
        " AND a.thumb_path!='' AND NOT EXISTS "
        f"(SELECT 1 FROM folders h WHERE {folders.hidden_volume_sql('h', 'a')} AND h.hidden=1 AND "
        "(h.rel_path='' OR substr(a.rel_path,1,length(h.rel_path)+1)=h.rel_path||'/')) "
        "ORDER BY a.rel_path LIMIT 512", [folder['volume_id'], *args])
    for a in candidates:
        if valid(a['thumb_path']): return remember(a)
    return '', ''


def folder_fields(folder: dict | None, *, registered_now: bool = False) -> dict:
    if not folder:
        return {'saved_preview_url': '', 'preview_mode': 'auto', 'preview_asset_id': '',
                'preview_progress': {'saved': 0, 'total': 0, 'scope': '本层已登记素材', 'registration_complete': False}}
    rows = [dict(r) for r in db.connect().execute('SELECT asset_id,thumb_path FROM assets WHERE folder_id=?', (folder['folder_id'],)).fetchall()]
    name, _ = select(folder)
    return {'cover': name, 'saved_preview_url': '/thumbs/' + quote(name) if name else '',
            'preview_mode': 'manual' if folder.get('preview_asset_id') else 'auto',
            'preview_asset_id': folder.get('preview_asset_id') or '', 'save_previews': bool((folder.get('save_previews') or 0) > 0),
            'preview_progress': {'saved': sum(valid(a.get('thumb_path')) for a in rows), 'total': len(rows),
                                 'scope': '本层素材（不含子文件夹）' if registered_now else '本层已登记素材', 'registration_complete': registered_now}}


def choose(folder_id: str, asset_id: str | None = None) -> dict:
    with db._WRITE_LOCK:
        folder = folders.get(folder_id)
        if not folder:
            raise ValueError('文件夹不存在')
        if asset_id:
            a = assets.get(asset_id)
            rel = folder['rel_path'].strip('/')
            if (not a or a['volume_id'] != folder['volume_id'] or (rel and not a['rel_path'].startswith(rel + '/'))
                    or folders.is_hidden_path(a['volume_id'], a['rel_path'])):
                raise ValueError('请选择此文件夹范围内可见的素材')
            if not valid(a.get('thumb_path')):
                raise ValueError('该素材尚无已保存预览图，请先生成预览图')
            name = a['thumb_path']
        else:
            db.write(lambda conn: conn.execute('DELETE FROM app_state WHERE key=?', ('folder_preview_source:' + folder_id,)))
            folders.set_meta(folder_id, cover_thumb='', preview_asset_id='')
            folder['cover_thumb'] = ''; folder['preview_asset_id'] = ''
            name, _ = select(folder)
        folders.set_meta(folder_id, cover_thumb=name, preview_asset_id=asset_id or '')
    return {'ok': True, **folder_fields(folders.get(folder_id)), 'ai_called': False}


def choose_frame(asset_id: str, ts: float) -> dict:
    """Publish a small display picture without changing tagging or export choices."""
    from app.core import volumes
    from app.media import frames, thumbnails
    asset = assets.get(asset_id)
    if not asset:
        raise ValueError('素材不存在')
    if asset.get('kind') not in {'video', 'film', 'red'}:
        raise ValueError('只有视频可以换一帧')
    if folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
        raise ValueError('该素材位于已隐藏文件夹')
    try:
        value = float(ts)
        if not math.isfinite(value) or value < 0:
            raise ValueError()
    except (TypeError, ValueError):
        raise ValueError('时间点必须是有效的秒数')
    src = volumes.abspath(asset)
    if src is None or not src.is_file():
        raise ValueError('原文件离线或已移动，已有预览图已保留')
    duration = (asset.get('facts') or {}).get('duration') or frames.video_duration(src)
    if not duration or value >= float(duration):
        raise ValueError('时间点无效或超过视频范围')
    value = round(min(value, max(0, float(duration) - .001)), 3)
    result = thumbnails.generate(asset_id, thumbnails.effective_lut(asset), preview_ts=value)
    if not result.get('ok'):
        raise ValueError(result.get('error') or '预览图更新失败，已有图片已保留')
    current = assets.get(asset_id)
    name = current['thumb_path']
    version = int(float(current.get('updated_at') or 0) * 1000)
    return {'ok': True, 'asset_id': asset_id, 'preview_ts': value, 'thumb': name,
            'thumb_v': version, 'saved_preview_url': '/thumbs/' + quote(name) + '?v=' + str(version),
            'preview_state': 'saved', 'ai_called': False}


def needs_generation(a: dict) -> bool:
    if not valid(a.get('thumb_path')) or (a.get('facts') or {}).get('preview_stale'):
        return True
    from app.core import inheritance
    from app.media import metadata
    choice = inheritance.effective(a).get('lut')
    if not choice and getattr(get_cfg(), 'auto_lut', True):
        facts = a.get('facts') or {}
        choice = metadata.capture_lut_profile(facts.get('capture_metadata'))
        if choice is None: choice = facts.get('auto_lut')
    if choice is None: return False  # Legacy image without reliable profile: keep it.
    desired = '' if choice in ('', '__none__', '原片', '无LUT') else choice
    return desired != (a.get('thumb_lut') or '')


def queue(asset_ids: list[str], *, mode: str = 'fill', scope: dict | None = None) -> dict:
    from app import tasks
    from app.core.files import THUMBABLE_KINDS
    if mode not in {'fill','regenerate','compress'}:
        raise ValueError('模式只支持 fill / regenerate / compress')
    selected, skipped = [], 0
    for aid in dict.fromkeys(asset_ids):
        a = assets.get(aid)
        if not a or a['kind'] not in THUMBABLE_KINDS or folders.is_hidden_path(a['volume_id'], a['rel_path']):
            skipped += 1; continue
        saved = valid(a.get('thumb_path'))
        stale = bool((a.get('facts') or {}).get('preview_stale'))
        if (mode == 'fill' and not needs_generation(a)) or (mode == 'compress' and not saved):
            skipped += 1; continue
        selected.append(aid)
    title = {'fill': '生成预览图 · 补齐', 'regenerate': '生成预览图 · 重新生成', 'compress': '压缩已有预览图'}[mode]
    tid = tasks.create_task('thumb', 'preview_compress' if mode == 'compress' else 'thumb_gen', title,
                            selected, scope=scope, params={'preview_mode': mode}) if selected else None
    return {'ok': True, 'task_id': tid, 'count': len(selected), 'skipped': skipped, 'mode': mode}


def compress(asset_id: str) -> dict:
    from app.media import cancellation, storage
    a = assets.get(asset_id)
    if not a or not valid(a.get('thumb_path')):
        return {'ok': False, 'error': '没有有效的已保存预览图'}
    src = path_for(a['thumb_path']); started = src.stat()
    with storage.workspace('compress') as work:
        dest = work / 'small.jpg'
        info = encode(src, dest)
        with db._WRITE_LOCK:
            cancellation.checkpoint()
            if folders.is_hidden_path(a['volume_id'], a['rel_path']):
                return {'ok': False, 'error': 'hidden'}
            current = src.stat()
            if (started.st_mtime_ns, started.st_size, started.st_ctime_ns) != (current.st_mtime_ns, current.st_size, current.st_ctime_ns):
                return {'ok': False, 'error': '预览图已变化，请重试'}
            # Already-small JPEGs can be kept byte-for-byte when re-encoding grows them.
            with Image.open(src) as old:
                keep = max(old.size) <= MAX_PX and info['bytes'] >= started.st_size
            if not keep:
                # Same filesystem publication is required for atomic replacement.
                with tempfile.TemporaryDirectory(prefix='.miying-thumb-', dir=src.parent) as directory:
                    staging = Path(directory) / 'verified.jpg'
                    staging.write_bytes(dest.read_bytes())
                    with staging.open('r+b') as f: os.fsync(f.fileno())
                    cancellation.checkpoint()
                    os.replace(staging, src)
            assets.set_facts(asset_id, {'preview_encoding': {'max_px': MAX_PX, 'quality': JPEG_QUALITY}})
    return {'ok': True, 'before_bytes': started.st_size, 'bytes': src.stat().st_size, 'lut_reapplied': False}


def _scope_names(folder, rows):
    names = {a.get('thumb_path') for a in rows if a.get('thumb_path')}
    rel = folder['rel_path'].strip('/')
    names.update(r[0] for r in db.connect().execute(
        "SELECT cover_thumb FROM folders WHERE volume_id=? AND (?='' OR rel_path=? OR substr(rel_path,1,length(?)+1)=?||'/') AND cover_thumb!=''",
        (folder['volume_id'], rel, rel, rel, rel)))
    # A folder can inherit a legacy display reference without owning its file.
    # Keep any picture still owned by a visible asset outside the hidden scope.
    owned = {a['asset_id'] for a in rows}
    for chunk in db.chunks(list(names)):
        for row in db.connect().execute(f"SELECT asset_id,thumb_path FROM assets WHERE thumb_path IN ({','.join('?' * len(chunk))})", chunk):
            if row['asset_id'] not in owned: names.discard(row['thumb_path'])
    return names


def excluded(task_id: str | None, asset: dict) -> bool:
    if folders.is_hidden_path(asset['volume_id'], asset['rel_path']): return True
    if not task_id: return False
    row = db.connect().execute('SELECT params_json FROM tasks WHERE task_id=?', (task_id,)).fetchone()
    for scope in db.jloads(row[0], {}).get('excluded_preview_scopes', []) if row else []:
        rel = scope['rel_path']
        if asset['volume_id'] == scope['volume_id'] and (not rel or asset['rel_path'] == rel or asset['rel_path'].startswith(rel + '/')):
            return True
    return False


def temporary_paths(asset_ids):
    wanted, found = set(asset_ids), []
    if not wanted: return found
    for relative in ('cand', 'skim', 'mcp/preview'):
        root = get_cfg().out_dir / relative
        if not root.is_dir() or root.is_symlink(): continue
        for path in root.rglob('*'):
            if (path.is_file() and not path.is_symlink() and path.suffix.lower() in {'.jpg','.jpeg','.png','.webp','.json'}
                    and (path.stem in wanted or path.name.split('_', 1)[0] in wanted or path.parent.name in wanted)):
                found.append(path)
    return found


def cleanup_plan(folder_id: str) -> dict:
    folder = folders.get(folder_id)
    if not folder:
        raise ValueError('文件夹不存在')
    rows = scope_assets(folder['volume_id'], folder['rel_path'])
    names = _scope_names(folder, rows)
    paths = [p for p in (path_for(n) for n in names) if p and p.is_file()]
    paths += temporary_paths([a['asset_id'] for a in rows])
    return {'count': sum(p.suffix.lower() != '.json' for p in paths), 'bytes': sum(p.stat().st_size for p in paths), 'asset_count': len(rows),
            'scope': '含子文件夹', 'retains': '原片、标签、备注、星级、文字记录、项目引用和用户导出'}


def cleanup_hidden(folder_id: str) -> dict:
    """The hidden bit is committed before this lock; publishers re-check under it."""
    from app.media import previews
    with db._WRITE_LOCK:
        folder = folders.get(folder_id)
        rows = scope_assets(folder['volume_id'], folder['rel_path'])
        ids = [a['asset_id'] for a in rows]
        previews.invalidate_assets(ids)
        previews.invalidate_scope(folder["volume_id"], folder["rel_path"])
        names = _scope_names(folder, rows)
        count = size = 0
        failed = []
        for name in names:
            p = path_for(name)
            if p and p.is_file():
                try:
                    amount = p.stat().st_size; p.unlink(); count += 1; size += amount
                except OSError:
                    failed.append(name)
        def change(conn):
            stamp = db.now()
            # Persist exclusion in every unfinished image task. Restoring the
            # folder later cannot resurrect work admitted before it was hidden.
            for task in conn.execute("SELECT task_id,params_json FROM tasks WHERE kind IN ('thumb_gen','preview_tree','preview_compress') AND status IN ('pending','running','paused','cancelling')").fetchall():
                params = db.jloads(task['params_json'], {})
                scopes = params.setdefault('excluded_preview_scopes', [])
                entry = {'volume_id': folder['volume_id'], 'rel_path': folder['rel_path']}
                if entry not in scopes: scopes.append(entry)
                conn.execute('UPDATE tasks SET params_json=? WHERE task_id=?', (db.jdumps(params), task['task_id']))
            for a in rows:
                facts = a.get('facts') or {}
                facts['preview_hidden_at'] = stamp
                conn.execute('UPDATE assets SET facts_json=? WHERE asset_id=?', (db.jdumps(facts), a['asset_id']))
            for chunk in db.chunks(ids):
                qs = ','.join('?' * len(chunk))
                conn.execute(f"UPDATE assets SET thumb_path='',thumb_lut='' WHERE asset_id IN ({qs})", chunk)
            for name in names:
                conn.execute("UPDATE folders SET cover_thumb='',preview_asset_id='' WHERE cover_thumb=?", (name,))
            # Hidden folder references include standalone legacy images, and no
            # selection is retained that could later resurrect removed pixels.
            fids = folders.descendants_ids(folder['volume_id'], folder['rel_path'])
            for chunk in db.chunks(fids):
                conn.execute(f"UPDATE folders SET cover_thumb='',preview_asset_id='' WHERE folder_id IN ({','.join('?' * len(chunk))})", chunk)
        db.write(change)
        for p in temporary_paths(ids):
            try:
                amount = p.stat().st_size
                p.unlink(); size += amount; count += int(p.suffix.lower() != '.json')
            except OSError: failed.append(p.name)
    return {'count': count, 'bytes': size, 'failed': failed, 'scope': '含子文件夹'}
