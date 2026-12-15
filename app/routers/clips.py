"""Saved timecode ranges; all source files remain read-only."""
from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import Response
from app import db
from app.core import clips

router = APIRouter(prefix="/api/clips", tags=["clips"])


@router.get("")
def list_clips(asset_id: str = "", project_id: str = "", q: str = ""):
    return {"clips": clips.listing(asset_id=asset_id, project_id=project_id, query=q[:200])}


@router.post("")
def save_clip(payload: dict = Body(...)):
    try:
        row = clips.save(payload.get("asset_id"), title=payload.get("title"),
                         start=payload.get("in_seconds"), end=payload.get("out_seconds"),
                         note=payload.get("note", ""), project_id=payload.get("project_id"),
                         clip_id=payload.get("clip_id"))
        return {"ok": True, "clip": row}
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{cid}/remove")
def remove_clip(cid: str, payload: dict = Body(default={})):
    try:
        clips.remove(cid, undo=bool(payload.get("undo")))
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/export")
def export_clips(project_id: str = "", asset_id: str = "", format: str = "json", clip_ids: str = ""):
    rows = clips.listing(project_id=project_id, asset_id=asset_id)
    if clip_ids:
        wanted = set(clip_ids.split(','))
        rows = [r for r in rows if r['clip_id'] in wanted]
        if len(rows) != len(wanted):
            raise HTTPException(409, '所选片段已变化，请重新选择')
    if not rows:
        raise HTTPException(400, "没有可导出的片段")
    if format not in {"json", "fcpxml"}:
        raise HTTPException(400, "仅支持 JSON 或 FCPXML")
    try:
        content = clips.fcpxml(rows) if format == "fcpxml" else db.jdumps({"clips": rows})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(content, media_type="application/xml" if format == "fcpxml" else "application/json",
                    headers={"Content-Disposition": f'attachment; filename="miying-clips.{format}"'})
