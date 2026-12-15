"""创作项目篮 API：虚拟引用、持久选片、复用现有安全导出队列。"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field

from app import export
from app.core import osplat, projects, search


router = APIRouter(prefix="/api/projects", tags=["projects"])


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=10_000)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=10_000)


class ProjectItems(BaseModel):
    asset_ids: list[str] = Field(default_factory=list, max_length=5_000)


class ProjectItemUpdate(BaseModel):
    note: str = Field(default="", max_length=10_000)


class ProjectReorder(BaseModel):
    asset_ids: list[str] = Field(default_factory=list, max_length=20_000)


class ProjectExport(BaseModel):
    type: str
    target: str
    options: dict = Field(default_factory=dict)


def _export_options(etype: str, raw: dict) -> dict:
    """项目篮导出只接受 UI 用到的白名单，杜绝 API 注入 overwrite/burn_lut。"""
    raw = raw or {}
    if etype == "manifest":
        fmt = str(raw.get("format") or "json").lower()
        if fmt not in {"json", "csv", "txt", "premiere", "fcpxml"}:
            raise HTTPException(400, "不支持的清单格式")
        out = {"format": fmt, "conflict": "rename"}
        if fmt == "fcpxml":
            out["favorite_5star"] = bool(raw.get("favorite_5star"))
        return out
    if etype == "image":
        return {"image_preset": "jpg4k", "max_px": 3840, "conflict": "rename"}
    return {"burn_lut": False, "conflict": "rename"}


def _error(exc: Exception):
    if isinstance(exc, projects.ProjectNotFound):
        raise HTTPException(404, str(exc)) from exc
    if isinstance(exc, projects.ProjectItemNotFound):
        raise HTTPException(404, str(exc)) from exc
    if isinstance(exc, projects.InvalidProject):
        raise HTTPException(400, str(exc)) from exc
    if isinstance(exc, (RuntimeError, OSError)):
        raise HTTPException(409, str(exc)) from exc
    raise exc


def _target_allowed(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    for denied in osplat.denied_browse_roots():
        try:
            base = denied.resolve()
        except OSError:
            continue
        if resolved == base or base in resolved.parents:
            return False
    for root in osplat.allowed_browse_roots():
        try:
            base = root.resolve()
        except OSError:
            continue
        if resolved == base or base in resolved.parents:
            return True
    return False


@router.get("")
def list_projects():
    return {"projects": projects.list_projects()}


@router.post("")
def create_project(payload: ProjectCreate):
    try:
        return {"project": projects.create_project(payload.name, payload.note)}
    except Exception as exc:
        _error(exc)


@router.get("/{project_id}")
def get_project(project_id: str, limit: int = Query(120), offset: int = Query(0)):
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    try:
        project = projects.require(project_id)
        page = projects.list_items(project_id, limit=limit, offset=offset)
    except Exception as exc:
        _error(exc)
    existing_ids = [x["asset_id"] for x in page if x["exists"]]
    cards = {x["asset_id"]: x for x in search._hydrate(existing_ids)}
    items = []
    for raw in page:
        card = cards.get(raw["asset_id"], {})
        items.append({**card,
                      "asset_id": raw["asset_id"], "exists": raw["exists"],
                      "ord": raw["ord"], "project_note": raw["project_note"],
                      "added_at": raw["added_at"],
                      "name": card.get("name") or raw.get("name") or raw["asset_id"]})
    return {"project": project, "items": items, "total": int(project.get("item_count") or 0),
            "limit": limit, "offset": offset}


@router.patch("/{project_id}")
def update_project(project_id: str, payload: ProjectUpdate):
    try:
        return {"project": projects.update_project(
            project_id, name=payload.name, note=payload.note,
        )}
    except Exception as exc:
        _error(exc)


@router.delete("/{project_id}")
def delete_project(project_id: str):
    if not projects.delete_project(project_id):
        raise HTTPException(404, "项目不存在")
    return {"ok": True}


@router.post("/{project_id}/items")
def add_project_items(project_id: str, payload: ProjectItems):
    try:
        return projects.add_items(project_id, payload.asset_ids)
    except Exception as exc:
        _error(exc)


@router.post("/{project_id}/items/remove")
def remove_project_items(project_id: str, payload: ProjectItems):
    try:
        return {"ok": True, "removed": projects.remove_items(project_id, payload.asset_ids)}
    except Exception as exc:
        _error(exc)


@router.patch("/{project_id}/items/{asset_id}")
def update_project_item(project_id: str, asset_id: str, payload: ProjectItemUpdate):
    try:
        return {"item": projects.update_item(project_id, asset_id, note=payload.note)}
    except Exception as exc:
        _error(exc)


@router.post("/{project_id}/reorder")
def reorder_project(project_id: str, payload: ProjectReorder):
    try:
        return projects.reorder_items(project_id, payload.asset_ids)
    except Exception as exc:
        _error(exc)


@router.post("/{project_id}/export")
def export_project(project_id: str, payload: ProjectExport = Body(...)):
    if payload.type not in {"original", "image", "manifest"}:
        raise HTTPException(400, "不支持的导出方式")
    target = Path(os.path.expanduser(payload.target.strip()))
    if not target.is_absolute():
        raise HTTPException(400, "导出目标需要绝对路径")
    if not _target_allowed(target):
        raise HTTPException(403, "导出目标只能在硬盘/盘符或用户目录里")
    try:
        return export.start_project_export(
            payload.type, project_id, str(target), _export_options(payload.type, payload.options),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        _error(exc)


class ProjectPaths(BaseModel):
    paths: list[str] = Field(default_factory=list, max_length=1000)
    source_type: str = 'unknown'


class SelectionIds(BaseModel):
    selection_ids: list[str] = Field(default_factory=list, max_length=20_000)


class SelectionExport(SelectionIds):
    target: str
    format: str = 'fcpxml'
    favorite_5star: bool = False
    open_application: bool = False


@router.get('/{project_id}/selections')
def project_selections(project_id: str, limit: int = Query(500, ge=1, le=1000), offset: int = Query(0, ge=0)):
    try:
        all_rows = projects.selection_rows(project_id)
        raw = all_rows[offset:offset + limit]
        cards = {r['asset_id']: r for r in search._hydrate(list(dict.fromkeys(r['asset_id'] for r in raw if r['exists'])))}
        return {'project': projects.require(project_id), 'items': [{**cards.get(r['asset_id'], {}), **r} for r in raw],
                'total': len(all_rows), 'limit': limit, 'offset': offset, 'sources': projects.list_sources(project_id)}
    except Exception as exc:
        _error(exc)


@router.post('/{project_id}/paths')
def project_add_paths(project_id: str, payload: ProjectPaths):
    try:
        return projects.add_paths(project_id, payload.paths, payload.source_type)
    except Exception as exc:
        _error(exc)


@router.get('/{project_id}/sources/{source_id}/browse')
def project_browse_source(project_id: str, source_id: str, path: str = ''):
    try:
        return projects.browse_source(project_id, source_id, path)
    except OSError as exc:
        raise HTTPException(409, '目录离线或无法读取：' + str(exc)) from exc
    except Exception as exc:
        _error(exc)


@router.patch('/{project_id}/sources/{source_id}')
def project_source_type(project_id: str, source_id: str, payload: dict = Body(...)):
    from app import db
    try:
        projects.require(project_id)
        source_type = payload.get('source_type')
        if source_type not in {'ai', 'real', 'unknown'}:
            raise projects.InvalidProject('无效来源')
        changed = db.write(lambda c: c.execute('UPDATE project_sources SET source_type=? WHERE source_id=? AND project_id=?',
                                             (source_type, source_id, project_id)).rowcount)
        if not changed:
            raise projects.ProjectItemNotFound('项目来源不存在')
        return {'ok': True}
    except Exception as exc:
        _error(exc)


@router.post('/{project_id}/selections/reorder')
def project_selection_order(project_id: str, payload: SelectionIds):
    try:
        return projects.reorder_selection(project_id, payload.selection_ids)
    except Exception as exc:
        _error(exc)


@router.post('/{project_id}/selections/export')
def project_selection_export(project_id: str, payload: SelectionExport):
    from app.export.exporter import export_project_selection
    try:
        target = Path(payload.target).expanduser()
        if not target.is_absolute() or not _target_allowed(target):
            raise HTTPException(403, '请选择用户目录或硬盘内的目标文件夹')
        result = export_project_selection(project_id, payload.selection_ids, str(target), payload.format,
                                          favorite_5star=payload.favorite_5star)
        if payload.format == 'fcpxml' and payload.open_application:
            import subprocess
            if not osplat.IS_MAC:
                result['open_error'] = '此系统无法打开 Final Cut；生成的导入文件已保留。'
            else:
                launched = subprocess.run(['open', '-a', 'Final Cut Pro', result['paths'][0]], capture_output=True, text=True, timeout=15)
                result['opened'] = launched.returncode == 0
                result['message'] = '已生成文件并请求 Final Cut 打开；请在 Final Cut 中确认素材、片段范围和导入结果。' if result['opened'] else '导入文件已生成，但 Final Cut 未能打开。'
                if not result['opened']:
                    result['open_error'] = launched.stderr.strip()[:500]
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        _error(exc)
