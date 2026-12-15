"""混合语义检索 API；建索引是后台任务，搜索失败自动退回关键词。"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException

from app.core import semantic_service


router = APIRouter(prefix="/api/semantic", tags=["semantic"])


@router.get("/status")
def semantic_status():
    return semantic_service.status()


@router.post("/enable")
def semantic_enable():
    result = semantic_service.enable_one_click()
    if not result.get("ok"):
        raise HTTPException(409, result.get("error") or "含义相似搜索准备失败")
    return result


@router.post("/index")
def semantic_index(payload: dict = Body(default={})):
    ids = payload.get("asset_ids")
    if ids is not None and not isinstance(ids, list):
        raise HTTPException(400, "asset_ids 需要是列表")
    try:
        return semantic_service.start_index(ids)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/search")
def semantic_search(payload: dict = Body(default={})):
    return semantic_service.hybrid_search(
        payload.get("q", ""), facets=payload.get("facets"), scope=payload.get("scope"),
        limit=payload.get("limit", 120), offset=payload.get("offset", 0),
        sort=payload.get("sort") or "default",
        with_facets=payload.get("with_facets", True),
    )
