"""Explicit media tools; no bulk jobs, uploads persisted only in temporary files."""
from __future__ import annotations

import math
import wave
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response

from app import tasks
from app.config import get_cfg
from app.ai import media_tools, provenance
from app.ai import reference_jobs
from app.core import annotations, assets, folders, osplat, search, semantic_service, volumes
from app.media import frames, storage

router = APIRouter(prefix='/api/media-tools', tags=['media-tools'])


class OCRRequest(BaseModel):
    ts: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class TranscribeRequest(BaseModel):
    start: float = Field(default=0, ge=0, allow_inf_nan=False)
    end: float = Field(default=60, gt=0, allow_inf_nan=False)
    model: str = Field(default='', max_length=200)


def _visible_asset(aid: str) -> dict:
    asset = assets.get(aid)
    if asset is None:
        raise HTTPException(404, '素材不存在')
    parent = str(Path(asset['rel_path']).parent).replace('\\', '/')
    if folders.is_hidden_path(asset['volume_id'], '' if parent == '.' else parent):
        raise HTTPException(403, '隐藏文件夹中的素材不可用于文字提取')
    return asset


def _allowed_source(path: Path) -> bool:
    try:
        resolved = path.resolve()
        for denied in osplat.denied_browse_roots():
            base = denied.resolve()
            if resolved == base or base in resolved.parents:
                return False
        for allowed in osplat.allowed_browse_roots():
            base = allowed.resolve()
            if resolved == base or base in resolved.parents:
                return True
    except (OSError, RuntimeError):
        return False
    return False


def _source(asset: dict) -> tuple[Path, tuple]:
    path = volumes.abspath(asset)
    if path is None or not path.is_file():
        raise HTTPException(409, '请先挂载硬盘并确认原素材存在')
    if not _allowed_source(path):
        raise HTTPException(403, '原素材路径不在允许读取的素材目录中')
    state = path.stat()
    if ((asset.get('size') is not None and state.st_size != asset['size'])
            or (asset.get('mtime') is not None and abs(state.st_mtime - float(asset['mtime'])) > .00001)):
        raise HTTPException(409, '原素材已变化，请先同步素材后再提取文字')
    return path, (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns)


def _unchanged(path: Path, signature: tuple):
    state = path.stat()
    if (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns) != signature:
        raise HTTPException(409, '处理期间原素材已变化，旧结果未保存')


def _trace(result: dict, kind: str, times: list[float]) -> dict:
    trace = provenance.build_provenance(prompt_version=f'media-tools:{kind}:v1', provider=result['provider'],
        model=result['model'], frame_ts=times, token=result.get('usage')).to_dict()
    return {**trace, 'privacy': result.get('privacy'), 'kind': kind,
            'verification': 'mock' if result['provider'] == 'mock' else 'model_response'}


def _error(exc):
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, FileNotFoundError):
        raise HTTPException(404, '文件或查找记录已不存在') from exc
    if isinstance(exc, ValueError):
        raise HTTPException(400, str(exc)) from exc
    if isinstance(exc, (RuntimeError, OSError, wave.Error)):
        raise HTTPException(502, str(exc)) from exc
    raise exc


def _reference(data: bytes, limit: int):
    with tasks.active_operation():
        try:
            from app.ai.connections import config_for
            cfg = config_for('reference')
            interpreted = media_tools.describe_reference(data, cfg)
            search_fn = semantic_service.hybrid_search if getattr(cfg, 'semantic_search_enabled', False) else search.search
            out = search_fn(query=interpreted['query'], limit=limit, with_facets=False)
            out.update({'query': interpreted['query'], 'interpretation': interpreted,
                        'method': 'reference_to_text_search', 'image_embedding_used': False})
            return out
        except Exception as exc:
            _error(exc)


@router.post('/reference')
async def reference(request: Request, limit: int = Query(default=24, ge=1, le=60)):
    content_type = request.headers.get('content-type', '').split(';')[0].strip()
    if content_type not in {'image/jpeg', 'image/png', 'image/webp', 'application/octet-stream'}:
        raise HTTPException(415, '请上传 JPEG / PNG / WebP 图片')
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > media_tools.MAX_IMAGE_BYTES:
            raise HTTPException(413, '参考图片最多 10 MB')
        data.extend(chunk)
    return await run_in_threadpool(_reference, bytes(data), limit)


class ReferenceSource(BaseModel):
    path: str = ''
    asset_id: str = ''


class ReferenceQuery(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=24, ge=1, le=60)


@router.post('/reference/source')
def reference_source(payload: ReferenceSource):
    try:
        if payload.asset_id:
            source, _ = _source(_visible_asset(payload.asset_id))
        else:
            source = Path(payload.path).expanduser().resolve()
            if not _allowed_source(source):
                raise ValueError('路径不在允许读取的目录内')
        if source.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp'} or not source.is_file():
            raise ValueError('请选择JPEG、PNG或WebP图片')
        if source.stat().st_size > media_tools.MAX_IMAGE_BYTES:
            raise ValueError('参考图片最多10MB')
        return FileResponse(source, media_type={'.png': 'image/png', '.webp': 'image/webp'}.get(source.suffix.lower(), 'image/jpeg'))
    except Exception as exc:
        _error(exc)


@router.post('/reference/jobs')
async def reference_start(request: Request, request_id: str = Query(min_length=16, max_length=80),
                          limit: int = Query(default=24, ge=1, le=60)):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > media_tools.MAX_IMAGE_BYTES:
            raise HTTPException(413, '参考图片最多10MB')
        data.extend(chunk)
    try:
        return await run_in_threadpool(reference_jobs.start, bytes(data), request_id, limit)
    except Exception as exc:
        _error(exc)


@router.get('/reference/jobs/{job_id}')
def reference_result(job_id: str):
    try:
        return reference_jobs.result(job_id)
    except Exception as exc:
        _error(exc)


@router.post('/reference/jobs/{job_id}/query')
def reference_query(job_id: str, payload: ReferenceQuery):
    try:
        return reference_jobs.query(job_id, payload.query, payload.limit)
    except Exception as exc:
        _error(exc)


@router.get('/asset/{aid}/annotations')
def get_annotations(aid: str):
    asset = _visible_asset(aid)
    from app.ai.connections import config_for
    # Saved text stays readable after a model is removed or left unconfigured.
    configs, errors = {}, {}
    for purpose in ('ocr', 'transcription'):
        try:
            configs[purpose] = config_for(purpose)
        except ValueError as exc:
            configs[purpose] = None
            errors[purpose] = str(exc)
    cfg, audio_cfg = configs['ocr'], configs['transcription']
    privacy = {purpose: provenance.privacy_disclosure(provider=value.provider, base_url=value.base_url,
               sends=['selected_image' if purpose == 'ocr' else 'selected_audio_clip'])
               for purpose, value in configs.items() if value is not None}
    records = annotations.for_asset(asset)
    for item in records:
        item['has_sentence_timing'] = bool(annotations.timed_segments(item))
    return {'asset_id': aid, 'name': asset.get('name'), 'kind': asset.get('kind'),
            'duration': (asset.get('facts') or {}).get('duration'), 'annotations': records, 'saved_in': '觅影本机资料库 · 此素材的文字记录',
            'capabilities': {'ocr': bool(getattr(cfg, 'model', '')), 'transcription': bool(getattr(audio_cfg, 'transcription_model', '')),
                             'transcription_model': str(getattr(audio_cfg, 'transcription_model', '') or ''),
                             'max_audio_seconds': media_tools.MAX_AUDIO_SECONDS,
                             'max_audio_mb': media_tools.MAX_AUDIO_BYTES // (1024 * 1024),
                             'vision_model': str(getattr(cfg, 'model', '') or ''),
                             'configuration_errors': errors, 'privacy_by_purpose': privacy,
                             'privacy': {'leaves_device': any(item['leaves_device'] for item in privacy.values())}}}


@router.post('/asset/{aid}/ocr')
def ocr(aid: str, payload: OCRRequest = Body(default=OCRRequest())):
    with tasks.active_operation():
        try:
            from app.ai.connections import config_for
            cfg = config_for('ocr')
            asset = _visible_asset(aid)
            source, signature = _source(asset)
            kind = asset.get('kind')
            if kind not in {'photo', 'raw', 'timelapse', 'video', 'film', 'red'}:
                raise HTTPException(400, '这类素材没有可识别的画面')
            ts = payload.ts if payload.ts is not None else float((asset.get('facts') or {}).get('rep_ts') or 0)
            if not math.isfinite(ts) or ts < 0:
                raise HTTPException(400, '画面时间无效')
            duration = (asset.get('facts') or {}).get('duration')
            if kind in {'video', 'film', 'red'} and duration and ts >= float(duration):
                raise HTTPException(400, '画面时间超出素材时长')
            with storage.workspace('ocr') as directory:
                image = Path(directory) / 'selected-frame.jpg'
                if not frames.export_jpg_capped(source, kind, None, image, ts=ts, max_px=1600):
                    raise RuntimeError('选定画面无法读取，未调用视觉模型')
                result = media_tools.read_image_text(image.read_bytes(), cfg)
            _unchanged(source, signature)
            _visible_asset(aid)
            is_video = kind in {'video', 'film', 'red'}
            segments = [{'start': ts, 'end': ts, 'text': result['text'], 'timing': 'selected_frame'}] if is_video else []
            item = annotations.save(asset, 'ocr', result['text'], segments,
                                    _trace(result, 'ocr', [ts] if is_video else []))
            return {'ok': True, 'annotation': item}
        except Exception as exc:
            _error(exc)


@router.post('/asset/{aid}/transcribe')
def transcribe(aid: str, payload: TranscribeRequest = Body(...)):
    with tasks.active_operation():
        try:
            from app.ai.connections import config_for
            cfg = config_for('transcription')
            model = str(getattr(cfg, 'transcription_model', '') or '').strip()
            if payload.model.strip() and payload.model.strip() != model:
                raise ValueError('请在设置中选择语音转写模型；本次未使用临时覆盖模型')
            if not model:
                raise ValueError('尚未配置语音转写模型；本次未提取音频、未调用模型服务')
            start, end = media_tools.audio_range(payload.start, payload.end)
            asset = _visible_asset(aid)
            if asset.get('kind') not in {'audio', 'video', 'film'}:
                raise HTTPException(400, '这类素材暂不支持语音转写')
            source, signature = _source(asset)
            with storage.workspace('transcribe') as directory:
                audio = Path(directory) / 'clip.wav'
                media_tools.extract_audio(source, audio, start, end)
                with wave.open(str(audio), 'rb') as handle:
                    duration = handle.getnframes() / handle.getframerate()
                actual_end = min(end, start + duration)
                result = media_tools.transcribe_audio(audio, cfg, model=model, start=start, end=actual_end)
            _unchanged(source, signature)
            _visible_asset(aid)
            item = annotations.save(asset, 'transcription', result['text'], result['segments'],
                                    _trace(result, 'transcription', [start, actual_end]))
            return {'ok': True, 'annotation': item}
        except Exception as exc:
            _error(exc)


@router.get('/asset/{aid}/annotations/{annotation_id}/export')
def export_annotation(aid: str, annotation_id: str, format: str = 'txt'):
    records = annotations.for_asset(_visible_asset(aid))
    item = next((r for r in records if r['id'] == annotation_id), None)
    if not item:
        raise HTTPException(404, '文字记录不存在')
    try:
        content = annotations.export_text(item, format)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return Response(content, media_type='text/vtt' if format == 'vtt' else 'text/plain',
                    headers={'Content-Disposition': f'attachment; filename="miying-text-{annotation_id}.{format}"'})
