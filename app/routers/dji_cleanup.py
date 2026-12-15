"""Local-only, explicit DJI maintenance actions."""
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.core import osplat
from app.maintenance import dji_cleanup as jobs

router = APIRouter(prefix='/api/dji-cleanup', tags=['dji-cleanup'])


class Scan(BaseModel):
    folder: str
    recursive: bool = False


class Start(BaseModel):
    selected_keys: list[str] = Field(max_length=10000)
    confirmed: bool = False


class Item(BaseModel):
    item_key: str
    mode: str = 'source'


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except FileNotFoundError as exc:
        raise HTTPException(404, '文件或记录已不存在，请重新扫描') from exc
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get('/dialog/folder')
def choose_folder():
    try:
        return {'path': osplat.choose_folder('选择需要检查DJI辅助文件的文件夹')}
    except osplat.DialogCancelled:
        return {'path': None}
    except osplat.DialogUnsupported as exc:
        raise HTTPException(501, str(exc)) from exc


@router.post('/scan')
def scan(payload: Scan):
    return call(jobs.preflight, payload.folder, payload.recursive)


@router.get('/job/{job_id}')
def result(job_id: str):
    return call(jobs.result, job_id)


@router.post('/job/{job_id}/start')
def start(job_id: str, payload: Start):
    return call(jobs.start, job_id, payload.selected_keys, payload.confirmed)


@router.post('/job/{job_id}/control/{action}')
def control(job_id: str, action: str):
    return call(jobs.control, job_id, action)


@router.post('/job/{job_id}/restore')
def restore(job_id: str, payload: Item):
    return call(jobs.restore, job_id, payload.item_key)


@router.post('/job/{job_id}/reveal')
def reveal(job_id: str, payload: Item):
    path = call(jobs.selected_path, job_id, payload.item_key, payload.mode)
    call(osplat.reveal, path)
    return {'ok': True}


@router.get('/job/{job_id}/audio/{item_key}')
def audio(job_id: str, item_key: str):
    return FileResponse(call(jobs.selected_path, job_id, item_key, 'audio'), media_type='audio/mp4')
