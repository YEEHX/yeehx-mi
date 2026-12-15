"""Original-file preview routes; no persistent cover prerequisite."""
from __future__ import annotations
import asyncio
import threading
from urllib.parse import quote
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import Response
from app.core import assets, volumes
from app.media import previews, cancellation

router = APIRouter()


@router.get('/api/asset/{aid}/preview_candidates')
def preview_candidates(aid: str, n: int = 12, session_id: str = ''):
    """Return lazy original-frame URLs for a display-only cover picker."""
    import math
    import uuid
    from app.core import folders
    from app.media import frames
    asset = assets.get(aid)
    if not asset:
        raise HTTPException(404, '素材不存在')
    if asset.get('kind') not in {'video', 'film', 'red'}:
        raise HTTPException(400, '只有视频可以换一帧')
    if folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
        raise HTTPException(403, '该素材位于已隐藏文件夹')
    src = volumes.abspath(asset)
    if src is None or not src.is_file():
        raise HTTPException(409, '原文件离线或已移动')
    facts = asset.get('facts') or {}
    duration = float(facts.get('duration') or frames.video_duration(src) or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise HTTPException(409, '暂时读不到视频时长')
    count = max(3, min(n, 24))
    session = ('preview-picker-' + (session_id or uuid.uuid4().hex))[:120]
    candidates = []
    for index in range(count):
        ts = round(duration * (index + 1) / (count + 1), 3)
        candidates.append({'ts': ts, 'url': f'/api/asset/{quote(aid)}/preview?ts={ts}&px=480&session_id={quote(session)}'})
    return {'ok': True, 'asset_id': aid, 'name': asset.get('name') or '', 'duration': duration,
            'current_ts': facts.get('preview_ts'), 'session_id': session, 'candidates': candidates}


@router.post('/api/asset/{aid}/saved_preview')
def save_preview_frame(aid: str, payload: dict = Body(...)):
    from app.media import saved_previews
    try:
        return saved_previews.choose_frame(aid, payload.get('ts'))
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(400, str(exc))


@router.get('/api/asset/{aid}/preview')
async def preview(aid: str, request: Request, ts: float | None = None, px: int = 640, session_id: str = '', apply_lut: bool = True, ratio: float | None = None):
    event, expired = threading.Event(), threading.Event()
    session_id = session_id[:120]
    def deadline():
        expired.set()
        event.set()
    timer = threading.Timer(18.0, deadline)
    timer.daemon = True
    timer.start()
    def work():
        from app.core import folders
        from app.media import saved_previews, thumbnails
        with cancellation.scope(event), previews.tracked_read(event, session_id, aid):
            asset = assets.get(aid)
            if not asset: raise HTTPException(404, '素材不存在')
            if folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
                raise HTTPException(403, '该素材位于已隐藏文件夹')
            fixed = ts is None and ratio is None and apply_lut
            if fixed:
                saved = saved_previews.read(asset)
                if saved: return saved
                if saved_previews.enabled(asset):
                    made = thumbnails.regenerate_effective(aid)
                    if made.get('ok'):
                        saved = saved_previews.read(assets.get(aid))
                        if saved: return saved
            while not previews.SLOTS.acquire(timeout=.08):
                cancellation.checkpoint()
            try:
                cancellation.checkpoint()
                asset = assets.get(aid)
                if not asset:
                    raise HTTPException(404, '素材不存在')
                from app.core import folders
                if folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
                    raise HTTPException(403, '该素材位于已隐藏文件夹')
                src = volumes.abspath(asset)
                cancellation.checkpoint()
                if src is None:
                    raise HTTPException(409, '暂时无法确认原片所在硬盘，或硬盘未连接；请检查连接后重试')
                if not src.is_file():
                    raise HTTPException(409, '原文件目前无法访问；请检查真实位置或硬盘连接')
                cancellation.checkpoint()
            finally:
                previews.SLOTS.release()
            return previews.render(asset, src, ts=ts, px=max(160, min(px, 1920 if apply_lut else 1280)),
                                   session_id=session_id, event=event, apply_lut=apply_lut, ratio=ratio)
    worker = asyncio.create_task(asyncio.to_thread(work))
    try:
        while not worker.done():
            await asyncio.wait({worker}, timeout=0.08)
            if expired.is_set():
                raise HTTPException(408, '原文件读取较慢或正在等待预览；请稍后重试')
            if await request.is_disconnected():
                event.set()
                raise cancellation.PreviewCancelled()
        result = await worker
        from pathlib import Path
        from app.config import get_cfg
        saved = Path(result.source).parent == get_cfg().thumbs_dir
        return Response(result.data, media_type='image/jpeg', headers={
            'Cache-Control': 'no-store', 'X-Asset-Id': aid,
            'X-Preview-Saved': '1' if saved else '0',
            'X-Preview-Source-Checked': '0' if saved else '1',
            'X-Frame-Time': '' if result.ts is None else str(result.ts),
            'X-Preview-Width': str(result.width), 'X-Preview-Height': str(result.height),
            'X-Preview-Duration': str(result.duration or ''),
            'X-Preview-Cache': 'hit' if result.cached else 'miss',
            'X-Preview-Lut': quote(result.applied_lut),
        })
    except cancellation.PreviewCancelled:
        if expired.is_set():
            raise HTTPException(408, '原文件读取较慢或正在等待预览；请稍后重试')
        raise HTTPException(499, '预览已关闭')
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except (OSError, RuntimeError) as exc:
        raise HTTPException(422, str(exc))
    finally:
        timer.cancel()
        event.set()
        if not worker.done():
            worker.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)


@router.get('/api/previews/folder')
async def folder_preview(path: str, request: Request, px: int = 320, session_id: str = '', preview_id: str = ''):
    from pathlib import Path
    import time
    from app.core import osplat, folders
    from app.media import folder_previews
    event, expired = threading.Event(), threading.Event()
    started = time.monotonic()
    def deadline():
        expired.set()
        event.set()
    timer = threading.Timer(8.0, deadline)
    timer.daemon = True
    timer.start()
    def work():
        # Network filesystem resolution/stat/scandir must never block the ASGI
        # event loop. At most two folder workers enter filesystem sampling.
        with cancellation.scope(event), previews.tracked_read(event, session_id[:120], preview_id or 'path:' + path):
            while not folder_previews.SAMPLERS.acquire(timeout=.08):
                cancellation.checkpoint()
            try:
                cancellation.checkpoint()
                folder = Path(path).expanduser().resolve()
                if (not any(folder.is_relative_to(p.resolve()) for p in osplat.allowed_browse_roots())
                        or any(folder.is_relative_to(p.resolve()) for p in osplat.denied_browse_roots())):
                    raise HTTPException(403, '该位置不在允许浏览的范围')
                info = volumes.peek(folder)
                cancellation.checkpoint()
                if folders.is_hidden_path(info['volume_id'], info['rel_path']):
                    raise HTTPException(403, '该文件夹已隐藏')
                if not folder.is_dir():
                    registered = folders.get_by_path(info['volume_id'], info['rel_path'])
                    if not registered:
                        raise HTTPException(409, '文件夹离线或已移动')
                return folder_previews.render(folder, info, px=max(160, min(px, 640)),
                        session_id=session_id[:120], event=event)
            finally:
                folder_previews.SAMPLERS.release()
    worker = asyncio.create_task(asyncio.to_thread(work))
    try:
        while not worker.done():
            await asyncio.wait({worker}, timeout=.08)
            if expired.is_set():
                raise HTTPException(408, '文件夹读取较慢或正在等待预览；可打开文件夹继续浏览')
            if await request.is_disconnected():
                event.set()
                raise cancellation.PreviewCancelled()
        result = await worker
        return Response(result.data, media_type='image/jpeg', headers={
            'Cache-Control': 'no-store', 'X-Asset-Id': result.asset_id,
            'X-Preview-State': 'ready',
            'X-Preview-Cache': 'hit' if result.cached else 'miss',
            'X-Preview-Lut': quote(result.applied_lut),
            'X-Preview-Elapsed-ms': str(round((time.monotonic() - started) * 1000)),
            'X-Preview-Width': str(result.width), 'X-Preview-Height': str(result.height),
        })
    except cancellation.PreviewCancelled:
        if expired.is_set():
            raise HTTPException(408, '文件夹读取较慢或正在等待预览；可打开文件夹继续浏览')
        raise HTTPException(499, '预览已关闭')
    except folder_previews.FolderPreviewUnavailable as exc:
        return Response(status_code=204, headers={
            'Cache-Control': 'no-store', 'X-Preview-State': exc.state,
            'X-Preview-Message': quote(str(exc)),
        })
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(422, str(exc))
    finally:
        timer.cancel()
        event.set()
        if not worker.done():
            worker.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)


@router.post('/api/previews/release')
def release(payload: dict = Body(...)):
    session_id = str(payload.get('session_id') or '')[:120]
    if not session_id:
        raise HTTPException(400, '缺少预览会话')
    ids = payload.get('asset_ids') or []
    if not isinstance(ids, list) or len(ids) > 1000:
        raise HTTPException(400, '素材清单无效')
    return previews.release(session_id, [str(x) for x in ids], purge=payload.get('purge') is True)


@router.post('/api/asset/{aid}/export_frame')
def export_frame(aid: str, payload: dict = Body(...)):
    """Publish an explicitly selected frame; user output is never a cache target."""
    from pathlib import Path
    from app.core import osplat
    from app.core.safe_output import publish_copy
    from app.media import frames, metadata, thumbnails
    asset = assets.get(aid)
    if not asset:
        raise HTTPException(404, '素材不存在')
    from app.core import folders
    if folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
        raise HTTPException(403, '该素材位于已隐藏文件夹')
    src = volumes.abspath(asset)
    if src is None or not src.is_file():
        raise HTTPException(409, '原文件离线或已移动')
    if asset.get('kind') in {'video', 'film', 'red'} and payload.get('ts') is None:
        raise HTTPException(400, '请明确选择导出时间点')
    try:
        ts = previews.timestamp(asset, payload.get('ts'))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    target = Path(str(payload.get('target_dir') or osplat.desktop_dir())).expanduser()
    if not target.is_absolute():
        raise HTTPException(400, '保存位置必须是绝对路径')
    target = target.resolve()
    if not any(target.is_relative_to(root.resolve()) for root in osplat.allowed_browse_roots()):
        raise HTTPException(403, '保存位置不在允许访问的目录内')
    target.mkdir(parents=True, exist_ok=True)
    stem = Path(asset['name']).stem
    name = f'{stem}_{ts:.3f}s.jpg' if ts is not None else f'{stem}.jpg'
    revision = metadata.source_revision(src)
    lf = thumbnails.lut_filter_for(previews.effective_lut(asset, src)) if payload.get('apply_lut', True) else None
    def produce(dest):
        if not frames.export_jpg_capped(src, asset['kind'], lf, dest, ts=ts, max_px=3840):
            raise RuntimeError('所选画面无法导出；未生成可交付图片')
        if metadata.source_revision(src) != revision:
            raise RuntimeError('原片已变化，请重新选择画面')
        from PIL import Image
        with Image.open(dest) as img:
            img.verify()
        with Image.open(dest) as img:
            return {'width': img.width, 'height': img.height}
    try:
        dest, result = publish_copy(src, target / name, produce, lambda *_: None)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(422, str(exc))
    return {'ok': True, 'asset_id': aid, 'source_path': str(src), 'ts': ts, 'path': str(dest),
            'preset': 'jpg4k', 'applied_lut': bool(lf), 'bytes': dest.stat().st_size, **result}


@router.post('/api/folder/{fid}/preview')
def choose_folder_preview(fid: str, payload: dict = Body(...)):
    from app.core import folders
    from app.media import saved_previews
    folder = folders.get(fid)
    if not folder:
        raise HTTPException(404, '文件夹不存在')
    try:
        if 'save_on_browse' in payload:
            folders.set_meta(fid, save_previews=1 if payload['save_on_browse'] else -1)
            return {'ok': True, **saved_previews.folder_fields(folders.get(fid))}
        return saved_previews.choose(fid, None if payload.get('auto') else payload.get('asset_id'))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get('/api/folder/{fid}/preview_cleanup')
def folder_cleanup_estimate(fid: str):
    from app.media.saved_previews import cleanup_plan
    try:
        return cleanup_plan(fid)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


def _target_scope(target: dict, *, register: bool = False):
    from pathlib import Path
    from app.core import folders, osplat
    fid = target.get('folder_id') or (target.get('id') if target.get('type') == 'folder' else None)
    if fid:
        folder = folders.get(str(fid))
        if not folder: raise ValueError('文件夹不存在')
        return folder
    if target.get('path'):
        path = Path(str(target['path'])).expanduser().resolve()
        if (not any(path.is_relative_to(p.resolve()) for p in osplat.allowed_browse_roots())
                or any(path.is_relative_to(p.resolve()) for p in osplat.denied_browse_roots())):
            raise ValueError('该位置不在允许浏览的范围')
        info = volumes.identify(path) if register else volumes.peek(path)
        folder = folders.get_by_path(info['volume_id'], info['rel_path'])
        if register and not folder:
            folder = folders.get(folders.ensure(info['volume_id'], info['rel_path']))
        return folder or info
    if target.get('volume_id'):
        return {'volume_id': str(target['volume_id']), 'rel_path': str(target.get('rel_path') or '').strip('/')}
    raise ValueError('缺少素材或文件夹范围')


@router.post('/api/previews/cleanup_estimate')
def cleanup_estimate(payload: dict = Body(...)):
    from app.media import saved_previews
    selected, scopes = {}, []
    try:
        for target in payload.get('targets') or []:
            scope = _target_scope(target)
            scopes.append(scope)
            for a in saved_previews.scope_assets(scope['volume_id'], scope['rel_path']):
                selected[a['asset_id']] = a
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))
    names = set()
    for scope in scopes:
        names.update(saved_previews._scope_names(scope, list(selected.values())))
    files = [p for p in (saved_previews.path_for(n) for n in names) if p and p.is_file()]
    files += saved_previews.temporary_paths(selected)
    return {'count': sum(p.suffix.lower() != '.json' for p in files), 'bytes': sum(p.stat().st_size for p in files),
            'asset_count': len(selected), 'scope': '含子文件夹',
            'retains': '原片、标签、备注、星级、文字记录、项目引用和用户导出'}


@router.post('/api/previews/generate')
def generate_previews(payload: dict = Body(...)):
    from app.media import saved_previews
    from app.scan import scanner
    from app.core import folders
    mode = str(payload.get('mode') or 'fill')
    if mode not in {'fill','regenerate','compress'}:
        raise HTTPException(400, '模式只支持 fill / regenerate / compress')
    targets = payload.get('targets') or []
    if not isinstance(targets, list) or len(targets) > 10000:
        raise HTTPException(400, '范围清单无效')
    asset_ids = list(payload.get('asset_ids') or [])
    if any(payload.get(k) for k in ('folder_id','path','volume_id')):
        targets.append(payload)
    results, scopes = [], {}
    try:
        for target in targets:
            if target.get('type') == 'asset':
                asset_ids.append(str(target.get('id') or target.get('asset_id') or ''))
                continue
            scope = _target_scope(target, register=mode != 'compress')
            scopes[(scope['volume_id'], scope['rel_path'])] = scope
        # Nested targets under the same requested root are one scope.
        unique = [s for (vid, rel), s in scopes.items() if not any(vid == ov and rel != other and
                  (not other or rel.startswith(other + '/')) for ov, other in scopes)]
        for scope in unique:
            results.append(scanner.fill_thumbs(scope['volume_id'], scope['rel_path'], mode=mode))
        if asset_ids:
            results.append(saved_previews.queue(asset_ids, mode=mode))
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc))
    tids = [r['task_id'] for r in results if r.get('task_id')]
    return {'ok': True, 'mode': mode, 'task_id': tids[0] if tids else None, 'task_ids': tids,
            'count': sum(r.get('count', 0) for r in results), 'skipped': sum(r.get('skipped', 0) for r in results),
            'discovering': any(r.get('discovering') for r in results)}


@router.post('/api/previews/states')
def preview_states(payload: dict = Body(...)):
    from app.media import saved_previews
    ids = payload.get('asset_ids') or []
    if not isinstance(ids, list) or len(ids) > 500:
        raise HTTPException(400, '一次最多检查 500 条素材')
    rows = assets.get_many([str(aid) for aid in ids])
    states = saved_previews.states(rows)
    return {'assets': [{'asset_id': a['asset_id'], 'preview_state': states[a['asset_id']], 'score': a.get('score') or 0,
                        'thumb': a.get('thumb_path') if saved_previews.valid(a.get('thumb_path')) else '',
                        'thumb_v': int(float(a.get('updated_at') or 0) * 1000)} for a in rows]}
