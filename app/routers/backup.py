"""元数据库备份 API。

这里只备份觅影自己的 SQLite 元数据；图片、视频等原素材始终不在备份范围内。
运行中数据库必须走 SQLite backup API，不能直接复制 WAL 主文件。
"""
from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException

from app import db
from app.config import get_cfg
from app.core import backup, backup_bundle


router = APIRouter(prefix="/api/backup", tags=["backup"])


def _backup_dir() -> Path:
    return get_cfg().out_dir / "backups" / "database"


def _entry(path: Path, *, checked: str | None = None) -> dict:
    stat = path.stat()
    return {
        "name": path.name,
        "path": str(path),
        "size": stat.st_size,
        "created_at": stat.st_mtime,
        "quick_check": checked,
    }


def _named_backup(name: str) -> Path:
    # API 只接受当前备份目录中的纯文件名，不能借 ../ 检查任意本机 SQLite。
    if not name or Path(name).name != name or not name.endswith(".sqlite"):
        raise HTTPException(400, "备份文件名不合法")
    path = _backup_dir() / name
    if not path.is_file():
        raise HTTPException(404, "备份不存在")
    return path


@router.get("")
def list_backups():
    directory = _backup_dir()
    rows = sorted(directory.glob("*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if directory.is_dir() else []
    source = Path(db._db_path())
    return {
        "backups": [_entry(path) for path in rows],
        "source_size": source.stat().st_size if source.is_file() else 0,
        "original_files_included": False,
        "pending_restore": backup_bundle.pending_restore(get_cfg()),
    }


@router.post("")
def create_backup():
    try:
        result = backup.timestamped_backup(
            db._db_path(), _backup_dir(), prefix="miying-metadata",
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(500, f"数据库备份失败：{exc}") from exc
    return {
        "ok": True,
        "backup": _entry(result.path, checked=result.quick_check),
        "original_files_included": False,
    }


@router.post("/{name}/verify")
def verify_backup(name: str):
    path = _named_backup(name)
    try:
        checked = backup.verify_backup(path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(400, f"备份校验失败：{exc}") from exc
    return {"ok": True, "backup": _entry(path, checked=checked)}


def _bundle_error(exc: Exception):
    if isinstance(exc, PermissionError):
        raise HTTPException(403, str(exc)) from exc
    if isinstance(exc, FileExistsError):
        raise HTTPException(409, str(exc)) from exc
    raise HTTPException(400, str(exc)) from exc


_BUNDLE_ERRORS = (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, KeyError, TypeError)


@router.post("/bundle")
def create_bundle(payload: dict):
    try:
        made = backup_bundle.create_bundle(
            get_cfg(), source=Path(db._db_path()), destination=payload.get("destination") or None,
            include_thumbnails=bool(payload.get("include_thumbnails", False)),
            retain=payload.get("retain", 3),
        )
    except _BUNDLE_ERRORS as exc:
        _bundle_error(exc)
    return {"ok": True, "bundle": made, "original_files_included": False}


@router.post("/restore/preview")
def preview_restore(payload: dict):
    try:
        return {"ok": True, **backup_bundle.preview_restore(get_cfg(), str(payload.get("path") or ""))}
    except _BUNDLE_ERRORS as exc:
        _bundle_error(exc)


@router.post("/restore/stage")
def stage_restore(payload: dict):
    try:
        return backup_bundle.stage_restore(
            get_cfg(), str(payload.get("preview_id") or ""), confirm=str(payload.get("confirm") or ""),
        )
    except _BUNDLE_ERRORS as exc:
        _bundle_error(exc)


@router.delete("/restore/stage")
def cancel_staged_restore():
    try:
        return backup_bundle.cancel_staged_restore(get_cfg())
    except _BUNDLE_ERRORS as exc:
        _bundle_error(exc)
