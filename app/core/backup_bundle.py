"""Portable metadata bundles and restart-only restore with an undo journal.

The running service only previews and stages. Applying a restore is exclusively a
startup operation, before database connections, maintenance, or task workers start.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
from contextlib import closing
import stat
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, urlunsplit

from app.core import backup, osplat

FORMAT = "miying-bundle-v1"
PREFIX = "miying-bundle-"
MAX_UNPACKED = 32 * 1024**3
MAX_FILES = 300_000
_LOCK = threading.RLock()
APP_KEYS = frozenset({
    "auto_lut", "card_scrub_enabled", "lightbox_sound_enabled", "startup_welcome_enabled",
    "semantic_search_enabled", "ui_layout", "ui_theme", "setup_done", "update_check", "window_mode",
})
MODEL_KEYS = frozenset({
    "provider", "local_base_url", "local_model", "api_base_url", "api_model",
    "embedding_base_url", "embedding_provider", "embedding_model", "embedding_follow_vision",
    "embedding_timeout", "timeout", "temperature", "transcription_model",
})


def _json_write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _json_read(path: Path) -> dict:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("配置或清单必须是对象")
    return value


def allowed_path(path: Path) -> bool:
    """Same filesystem policy as browser/export, without importing the HTTP app."""
    try:
        resolved = path.expanduser().resolve()
        if any(resolved == p.resolve() or p.resolve() in resolved.parents
               for p in osplat.denied_browse_roots()):
            return False
        return any(resolved == p.resolve() or p.resolve() in resolved.parents
                   for p in osplat.allowed_browse_roots())
    except (OSError, RuntimeError):
        return False


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def _model_settings(cfg) -> dict:
    raw = cfg.model_settings(redact_secrets=True)
    result = {k: raw[k] for k in MODEL_KEYS if k in raw}
    for key in [k for k in result if k.endswith("base_url")]:
        parts = urlsplit(str(result[key] or ""))
        hostname = parts.hostname or ""
        if ":" in hostname:
            hostname = f"[{hostname}]"
        host = hostname + (f":{parts.port}" if parts.port else "")
        result[key] = urlunsplit((parts.scheme, host, parts.path, "", ""))
    return result


def _summary(database: Path, *, include_thumbnails: bool) -> dict:
    from app import db
    backup.verify_backup(database)
    with closing(sqlite3.connect(backup._readonly_uri(database), uri=True)) as conn, conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > db.SCHEMA_VERSION:
            raise ValueError("备份由更新版本创建，请先升级觅影")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"assets", "folders", "tags", "volumes", "tasks", "task_items"} <= tables:
            raise ValueError("不是完整的觅影元数据库")
        for table, required in {
            "assets": {"asset_id", "thumb_path", "thumb_lut"},
            "folders": {"folder_id", "cover_thumb"},
            "tasks": {"task_id", "status"}, "task_items": {"task_id", "status"},
        }.items():
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not required <= columns:
                raise ValueError("备份结构过旧或不完整，请先用兼容版本升级备份")
        counts = {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                  for name in ("assets", "folders", "tags", "projects") if name in tables}
    return {**counts, "schema_version": version, "include_thumbnails": include_thumbnails,
            "credentials_included": False, "original_files_included": False}


def create_bundle(cfg, *, source: Path | None = None, destination: str | Path | None = None,
                  include_thumbnails: bool = False, retain: int = 3) -> dict:
    retain = int(retain)
    if not 1 <= retain <= 20:
        raise ValueError("保留份数必须在 1–20 之间")
    directory = Path(destination).expanduser().resolve() if destination else cfg.out_dir / "backups" / "bundles"
    if not allowed_path(directory):
        raise PermissionError("备份目录不在允许访问的用户目录或外置盘中")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = f"{PREFIX}{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}.zip"
    target = directory / name
    temp_target = directory / ("." + name + ".tmp")
    with _LOCK, tempfile.TemporaryDirectory(prefix="miying_bundle_") as temporary:
        work = Path(temporary)
        backup.online_backup(source or cfg.db_path, work / "metadata.sqlite")
        summary = _summary(work / "metadata.sqlite", include_thumbnails=include_thumbnails)
        app_settings = _json_read(cfg.app_settings_path)
        _json_write(work / "settings/app.json", {k: app_settings[k] for k in APP_KEYS if k in app_settings})
        _json_write(work / "settings/model.json", _model_settings(cfg))
        resources = {"metadata.sqlite": work / "metadata.sqlite",
                     "settings/app.json": work / "settings/app.json",
                     "settings/model.json": work / "settings/model.json"}
        for namespace, root in [("refimg", cfg.refimg_dir)] + ([("thumbs", cfg.thumbs_dir)] if include_thumbnails else []):
            if root.is_dir():
                for path in sorted(root.iterdir()):
                    if path.is_file() and not path.is_symlink():
                        resources[f"{namespace}/{path.name}"] = path
        user_luts = {}
        for index, (label, path) in enumerate(sorted(cfg._user_luts().items())):
            path = Path(path)
            path = path if path.is_absolute() else cfg.base_dir / path
            if not path.is_file() or path.is_symlink() or path.suffix.lower() != ".cube":
                raise ValueError(f"用户 LUT 缺失或无效：{label}")
            member = f"luts/{index:04d}.cube"
            resources[member] = path
            user_luts[label] = member
        _json_write(work / "settings/luts.json", user_luts)
        resources["settings/luts.json"] = work / "settings/luts.json"
        manifest = {"format": FORMAT, "created_at": time.time(), "summary": summary, "files": []}
        try:
            fd = os.open(temp_target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            with zipfile.ZipFile(temp_target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                for member, path in resources.items():
                    if not _member_allowed(member):
                        raise ValueError("备份资源文件名无效")
                    # Hash exactly the bytes entering the archive, including resources
                    # potentially refreshed while the online database snapshot was taken.
                    h, size = hashlib.sha256(), 0
                    with path.open("rb") as source_file, archive.open(member, "w") as dest:
                        while block := source_file.read(1024 * 1024):
                            dest.write(block); h.update(block); size += len(block)
                    manifest["files"].append({"name": member, "size": size, "sha256": h.hexdigest()})
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
            os.replace(temp_target, target)
        finally:
            temp_target.unlink(missing_ok=True)
        history = sorted(directory.glob(PREFIX + "*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in history[retain:]:
            if old.is_file() and not old.is_symlink():
                old.unlink()
    return {"name": target.name, "path": str(target), "size": target.stat().st_size,
            "created_at": target.stat().st_mtime, "include_thumbnails": include_thumbnails,
            "counts": summary}


def _member_allowed(name: str) -> bool:
    path = PurePosixPath(name)
    if "\\" in name or ":" in name or path.is_absolute() or ".." in path.parts:
        return False
    if name in {"metadata.sqlite", "settings/app.json", "settings/model.json", "settings/luts.json"}:
        return True
    return len(path.parts) == 2 and path.parts[0] in {"refimg", "thumbs", "luts"} and path.name not in {"", "."}


def _validate_settings(work: Path) -> None:
    app, model = _json_read(work / "settings/app.json"), _json_read(work / "settings/model.json")
    if set(app) - APP_KEYS or set(model) - MODEL_KEYS:
        raise ValueError("备份设置包含不支持或敏感的字段")
    for key, value in app.items():
        if key in {"ui_layout", "ui_theme"}:
            if not isinstance(value, str) or len(value) > 100:
                raise ValueError("备份外观设置无效")
        elif not isinstance(value, bool):
            raise ValueError("备份开关设置必须是布尔值")
    for key, value in model.items():
        if key == "embedding_follow_vision":
            if not isinstance(value, bool):
                raise ValueError("备份模型开关无效")
        elif key in {"timeout", "embedding_timeout", "temperature"}:
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError("备份模型数值设置无效")
        elif not isinstance(value, str) or len(value) > 4096:
            raise ValueError("备份模型设置无效")
        elif key.endswith("base_url") and value:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError("备份服务地址无效或包含凭据，请重新配置")
    luts = _json_read(work / "settings/luts.json")
    for label, member in luts.items():
        if not isinstance(label, str) or not isinstance(member, str) or not member.startswith("luts/") or not _member_allowed(member) or not (work / member).is_file():
            raise ValueError("备份中 LUT 引用无效")


def _extract_verified(path: Path, destination: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise ValueError("备份包超出支持的文件数或解压大小")
        if len({i.filename for i in infos}) != len(infos):
            raise ValueError("备份包包含重复路径")
        if "manifest.json" not in archive.namelist() or archive.getinfo("manifest.json").file_size > 64 * 1024**2:
            raise ValueError("备份包缺少有效清单")
        manifest = json.loads(archive.read("manifest.json"))
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise ValueError("不支持的备份格式")
        files = manifest.get("files")
        if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
            raise ValueError("备份清单格式错误")
        by_name = {f.get("name"): f for f in files}
        if len(by_name) != len(files) or set(by_name) != set(archive.namelist()) - {"manifest.json"}:
            raise ValueError("备份清单与文件不一致")
        required = {"metadata.sqlite", "settings/app.json", "settings/model.json", "settings/luts.json"}
        if not required <= set(by_name):
            raise ValueError("备份包缺少数据库或设置")
        for info in infos:
            if info.filename == "manifest.json":
                continue
            entry = by_name[info.filename]
            if not _member_allowed(info.filename) or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("备份包包含越界路径或符号链接")
            if info.file_size != entry.get("size"):
                raise ValueError("备份文件大小与清单不符")
            target = destination / info.filename
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            h = hashlib.sha256()
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with archive.open(info) as stream, os.fdopen(fd, "wb") as output:
                while block := stream.read(1024 * 1024):
                    output.write(block); h.update(block)
            if h.hexdigest() != entry.get("sha256"):
                raise ValueError("备份文件校验失败")
    _validate_settings(destination)
    summary = _summary(destination / "metadata.sqlite", include_thumbnails=bool(manifest.get("summary", {}).get("include_thumbnails")))
    summary.update(files=len(files), bytes=sum(f["size"] for f in files))
    return summary


def _staging(cfg) -> Path:
    path = cfg.out_dir / "restore-staging"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _target_database(cfg) -> Path:
    # Mirror db._db_path without opening a connection or creating its parent.
    return Path(os.environ.get("YEEHX_DB") or cfg.db_path).expanduser().resolve()


def preview_restore(cfg, path: str | Path) -> dict:
    source = Path(path).expanduser().resolve()
    if not allowed_path(source) or not source.is_file():
        raise PermissionError("请选择允许访问目录中的备份包")
    with _LOCK, tempfile.TemporaryDirectory(prefix="miying_preview_") as temp:
        digest = _digest(source)
        summary = _extract_verified(source, Path(temp))
        if _digest(source) != digest:
            raise ValueError("预览时备份包发生变化，请重试")
        token = uuid.uuid4().hex
        _json_write(_staging(cfg) / f"preview-{token}.json", {
            "path": str(source), "sha256": digest, "expires_at": time.time() + 1800, "summary": summary,
            "target_database": str(_target_database(cfg)),
        })
    return {"preview_id": token, "summary": summary, "requires_confirmation": True,
            "target_database": str(_target_database(cfg))}


def pending_restore(cfg) -> dict | None:
    path = cfg.out_dir / "restore-staging/pending.json"
    if not path.is_file():
        return None
    value = _json_read(path)
    return {"requires_restart": value.get("status") != "failed", "status": value.get("status", "staged"),
            "error": value.get("error"), "summary": value.get("summary", {}), "staged_at": value.get("staged_at"),
            "target_database": value.get("target_database")}


def stage_restore(cfg, preview_id: str, *, confirm: str) -> dict:
    if confirm != "YEEHX":
        raise ValueError("请输入 YEEHX 确认在下次启动恢复")
    if len(preview_id) != 32 or any(c not in "0123456789abcdef" for c in preview_id):
        raise ValueError("恢复预览编号无效")
    with _LOCK:
        staging = _staging(cfg)
        if (staging / "pending.json").exists():
            raise FileExistsError("已有待恢复备份，请先重启或取消")
        preview = _json_read(staging / f"preview-{preview_id}.json")
        if not preview or preview.get("expires_at", 0) < time.time():
            raise ValueError("恢复预览已过期，请重新预览")
        if preview.get("target_database") != str(_target_database(cfg)):
            raise ValueError("当前数据库目标已变化，请重新预览并确认")
        source = Path(preview["path"])
        if not allowed_path(source) or _digest(source) != preview["sha256"]:
            raise ValueError("备份包已变化，请重新预览")
        staged = staging / f"{preview_id}.zip"
        try:
            with source.open("rb") as src, staged.open("xb") as dst:
                os.chmod(staged, 0o600)
                shutil.copyfileobj(src, dst, 1024 * 1024)
            if _digest(staged) != preview["sha256"]:
                raise ValueError("暂存复制校验失败，请重新预览")
            _json_write(staging / "pending.json", {
                "token": preview_id, "sha256": preview["sha256"], "summary": preview["summary"],
                "staged_at": time.time(), "status": "staged",
                "target_database": preview["target_database"],
            })
        except Exception:
            staged.unlink(missing_ok=True)
            raise
    return {"ok": True, "requires_restart": True, "summary": preview["summary"]}


def cancel_staged_restore(cfg) -> dict:
    with _LOCK:
        staging = _staging(cfg)
        pending = _json_read(staging / "pending.json")
        if pending.get("status") == "applying":
            raise ValueError("恢复正在应用，无法取消")
        token = pending.get("token", "")
        if len(token) == 32 and all(c in "0123456789abcdef" for c in token):
            (staging / f"{token}.zip").unlink(missing_ok=True)
        (staging / "pending.json").unlink(missing_ok=True)
    return {"ok": True}


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _rollback(journal: dict) -> None:
    for item in reversed(journal.get("moves", [])):
        target, saved = Path(item["target"]), Path(item["saved"])
        if saved.exists() or saved.is_symlink():
            _remove(target)
            os.replace(saved, target)
        elif not item["existed"]:
            _remove(target)


def _preflight_failed(path: Path, pending: dict, exc: Exception) -> dict:
    """Only for failures before the first replacement of an active resource."""
    pending.update(status="failed", error=str(exc), failed_at=time.time())
    _json_write(path, pending)
    return {"ok": False, "status": "failed", "error": str(exc), "original_unchanged": True}


def apply_pending_restore(cfg) -> dict | None:
    """Call before db.init_db/task startup. A partial prior attempt is rolled back."""
    with _LOCK:
        staging = cfg.out_dir / "restore-staging"
        pending_path = staging / "pending.json"
        pending = _json_read(pending_path)
        if not pending:
            return None
        if pending.get("status") == "failed":
            return {"ok": False, "status": "failed", "error": pending.get("error"), "original_unchanged": True}
        target_database = _target_database(cfg)
        token = str(pending.get("token", ""))
        try:
            if pending.get("target_database") != str(target_database):
                raise ValueError("待恢复目标与当前数据库不一致，请取消待恢复后重新预览并确认")
            if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
                raise ValueError("待恢复记录无效")
        except ValueError as exc:
            # An interrupted replacement may already have touched the old target.
            # Never declare it safe or start workers without completing rollback.
            if pending.get("status") in {"applying", "complete"}:
                raise
            return _preflight_failed(pending_path, pending, exc)
        rollback_dir = cfg.out_dir / "backups" / "restore-rollback" / token
        journal_path = rollback_dir / "undo.json"
        if pending.get("status") == "applying":
            journal = _json_read(journal_path)
            if not isinstance(journal.get("moves"), list):
                raise ValueError("恢复中断且回滚记录缺失，已停止启动以保护原库")
            _rollback(journal)
            pending_path.unlink()
            if hasattr(cfg, "apply_app_settings"):
                cfg.apply_app_settings()
                cfg.apply_model_settings()
            return {"ok": False, "rolled_back": True, "reason": "上次恢复被中断，已还原原库"}
        if pending.get("status") == "complete":
            pending_path.unlink()
            return {"ok": True, "restored": True}
        archive = staging / f"{token}.zip"
        try:
            if _digest(archive) != pending.get("sha256"):
                raise ValueError("待恢复备份校验失败，原库未改变")
        except (ValueError, OSError) as exc:
            return _preflight_failed(pending_path, pending, exc)
        with tempfile.TemporaryDirectory(prefix="apply-", dir=staging) as temp:
            work = Path(temp)
            try:
                summary = _extract_verified(archive, work)
            except (ValueError, OSError, sqlite3.Error, zipfile.BadZipFile, RuntimeError) as exc:
                return _preflight_failed(pending_path, pending, exc)
            database = work / "metadata.sqlite"
            with closing(sqlite3.connect(database)) as conn, conn:
                # Restored jobs refer to previous external/model operations and must
                # never be silently replayed by the normal startup recovery path.
                conn.execute("UPDATE tasks SET status='cancelled' WHERE status IN ('pending','running','paused','cancelling')")
                conn.execute("UPDATE task_items SET status='cancelled' WHERE status IN ('pending','running')")
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='exports'").fetchone():
                    conn.execute("UPDATE exports SET status='cancelled' WHERE status IN ('pending','running','paused')")
                if not summary["include_thumbnails"]:
                    conn.execute("UPDATE assets SET thumb_path='',thumb_lut=''")
                    conn.execute("UPDATE folders SET cover_thumb=''")
                conn.commit()
            backup.verify_backup(database)
            app_settings = {k: v for k, v in _json_read(work / "settings/app.json").items() if k in APP_KEYS}
            app_settings.update(lan_access=False, lan_write_access=False, lan_token="")
            model_settings = {k: v for k, v in _json_read(work / "settings/model.json").items() if k in MODEL_KEYS}
            model_settings.update(api_key="", local_api_key="", embedding_api_key="")
            luts = _json_read(work / "settings/luts.json")
            for member in luts.values():
                if not isinstance(member, str) or not member.startswith("luts/") or not _member_allowed(member) or not (work / member).is_file():
                    raise ValueError("备份中 LUT 引用无效")
            restored_luts = cfg.out_dir / "restored-luts"
            _json_write(work / "settings/app.json", app_settings)
            _json_write(work / "settings/model.json", model_settings)
            _json_write(work / "settings/luts.json", {name: str(restored_luts / PurePosixPath(member).name) for name, member in luts.items()})
            for directory in ("refimg", "thumbs", "luts"):
                (work / directory).mkdir(exist_ok=True)
            rollback_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            from app import db
            db.close_local()
            if target_database.is_file():
                backup.online_backup(target_database, rollback_dir / "database.sqlite", overwrite=True)
            replacements = [
                (target_database, database), (Path(str(target_database) + "-wal"), None),
                (Path(str(target_database) + "-shm"), None), (cfg.refimg_dir, work / "refimg"),
                (cfg.thumbs_dir, work / "thumbs"), (restored_luts, work / "luts"),
                (cfg.app_settings_path, work / "settings/app.json"),
                (cfg.model_settings_path, work / "settings/model.json"),
                (cfg.luts_user_path, work / "settings/luts.json"),
            ]
            journal = {"moves": []}
            _json_write(journal_path, journal)
            pending["status"] = "applying"
            _json_write(pending_path, pending)
            try:
                for index, (target, source) in enumerate(replacements):
                    saved = rollback_dir / f"previous-{index}"
                    existed = target.exists() or target.is_symlink()
                    journal["moves"].append({"target": str(target), "saved": str(saved), "existed": existed})
                    _json_write(journal_path, journal)
                    if existed:
                        os.replace(target, saved)
                    if source is not None:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(source, target)
                pending["status"] = "complete"
                _json_write(pending_path, pending)
            except Exception:
                _rollback(journal)
                pending_path.unlink(missing_ok=True)
                raise
            pending_path.unlink()
            archive.unlink(missing_ok=True)
            if hasattr(cfg, "apply_app_settings"):
                cfg.apply_app_settings()
                cfg.apply_model_settings()
            return {"ok": True, "restored": True, "summary": summary,
                    "rollback_database": str(rollback_dir / "database.sqlite")}
