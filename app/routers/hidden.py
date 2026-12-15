"""Hidden-folder checks are separate from the fast saved-record listing."""
from fastapi import APIRouter, Body, HTTPException
from app.core import hidden_records

router = APIRouter(prefix='/api/hidden', tags=['hidden'])


@router.post('/check')
def check(payload: dict = Body(...)):
    ids = payload.get('folder_ids')
    if not isinstance(ids, list) or not ids or len(ids) > 100 or any(not isinstance(fid, str) for fid in ids):
        raise HTTPException(400, '请选择 1 至 100 条隐藏记录')
    return {'folders': hidden_records.check_many(ids)}


@router.post('/{fid}/forget')
def forget(fid: str, payload: dict = Body(...)):
    if payload.get('confirmed') is not True:
        raise HTTPException(400, '请先确认只移除隐藏记录，保留原文件和素材资料')
    try:
        return hidden_records.forget(fid)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
