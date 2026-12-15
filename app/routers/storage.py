"""Separate storage inventory and explicit derived-file cleanup."""
from fastapi import APIRouter, Body, HTTPException
from app.media import storage
router = APIRouter(prefix='/api/storage', tags=['storage'])


@router.get('')
def inventory():
    return storage.inventory()


@router.post('/cleanup')
def cleanup(payload: dict = Body(...)):
    category = payload.get('category')
    if payload.get('confirmed') is not True:
        raise HTTPException(400, '请先检查可清理范围并明确确认')
    if category == 'temporary':
        result = storage.recover_stale(max_age=0)
    elif category == 'legacy_covers':
        try:
            result = storage.cleanup_legacy_covers()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
    else:
        raise HTTPException(400, '请选择 temporary 或 legacy_covers；用户导出文件不在清理范围')
    return {'ok': True, **result, 'storage': storage.inventory()}
