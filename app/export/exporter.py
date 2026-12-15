"""导出三类：图片 / 视频·原素材 / 清单。都走导出队列、后台进行、可暂停继续。

原素材全程只读：复制，不剪切、不改名原文件。
- 图片：挂 LUT → 烧录 LUT 的原图（从原素材重渲染）；没挂 → 直出原图；视频图片=代表帧静帧。
- 视频/原素材：复制原文件，可按命名规则重命名；默认不烧 LUT。
- 清单：路径(txt/csv) / FCPXML(Final Cut) / Premiere 路径清单(txt) / JSON —— 给 AI/剪辑调用。
  注：Premiere 不支持 fcpxml（它只认 FCP7 XML），所以 premiere 格式输出 txt 路径清单，
  在 Premiere 里直接把清单里的路径拖进项目即可。
"""
from __future__ import annotations
import csv
import io
import os
import re
import shutil
import threading
import tempfile
import hashlib
import errno
import sys
import xml.sax.saxutils as sax
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from app import db
from app.core import assets as assets_mod, inheritance, volumes
from app.core.ids import new_id
from app.core.files import filename_date
from app.media import frames, thumbnails
from app import tasks

VALID_TYPES = {"image", "original", "manifest"}
_MANIFEST_WRITE_LOCK = threading.Lock()
_OUTPUT_RESERVATION_LOCK = threading.Lock()
_RESERVED_OUTPUTS: set[str] = set()


# ════════════════ 入口 ════════════════
def start_export(etype: str, asset_ids: list[str], target: str,
                 options: dict | None = None) -> dict:
    # Keep export admission visible to maintenance before its task row exists.
    with tasks.active_operation():
        return _start_export(etype, asset_ids, target, options)


def _start_export(etype: str, asset_ids: list[str], target: str,
                  options: dict | None = None) -> dict:
    if etype not in VALID_TYPES:
        return {"ok": False, "error": f"未知导出类型: {etype}"}
    target_path = Path(target)
    # 在建任务前拒绝“把普通文件当文件夹”。否则接口会先显示排队成功，几秒后才在
    # 后台逐项失败；更重要的是，所有写入安全检查都应在创建任务记录前完成。
    if os.path.lexists(target_path) and not target_path.is_dir():
        raise ValueError("导出目标必须是文件夹，不能是普通文件")
    options = dict(options) if isinstance(options, dict) else {}
    # 觅影的硬约束是原素材只读。overwrite 既可能覆盖目标旧文件，也可能在用户把
    # 目标选成源目录时令 jpg4k 的 dst==src，直接重编码原片；所有公开入口统一降为
    # rename。下面的路径预留层仍会做一次同源兜底，防止内部调用绕过这里。
    options["conflict"] = "rename"
    asset_ids = list(dict.fromkeys(asset_ids or []))
    if not asset_ids:
        return {"ok": False, "error": "没有要导出的素材"}
    ex = new_id("ex")
    t = db.now()
    db.write(lambda conn: conn.execute(
        "INSERT INTO exports(id,type,scope_json,target,options_json,total,done,failed,status,log_json,created_at,updated_at)"
        " VALUES (?,?,?,?,?,?,0,0,'pending','[]',?,?)",
        (ex, etype, db.jdumps({"asset_ids": asset_ids}), target, db.jdumps(options), len(asset_ids), t, t),
    ))
    params = {"export_id": ex, "type": etype, "target": target, "options": options}
    if etype == "manifest":
        params["asset_ids"] = asset_ids
        items = ["__manifest__"]
    else:
        items = asset_ids
    fmt = options.get("format", "")
    title = {"image": "导出图片", "original": "复制素材主文件", "manifest": f"导出清单·{fmt or 'json'}"}[etype]
    tid = tasks.create_task("export", "export_run", title, items, params=params)
    return {"ok": True, "export_id": ex, "task_id": tid, "count": len(asset_ids)}


def start_project_export(etype: str, project_id: str, target: str,
                         options: dict | None = None) -> dict:
    """导出创作项目篮。

    项目篮只是素材 ID 的虚拟集合：image/original 继续复用现有的“生成副本”流程；
    manifest/FCPXML 只写原文件 URL，不复制或改写原素材。
    """
    from app.core import projects

    options = dict(options or {})
    # 项目篮对外承诺“原素材永远只读”。无论调用方是否绕过 UI，都不允许 overwrite；
    # 原素材模式也禁止借 burn_lut 把“复制原片”悄悄变为转码。
    options["conflict"] = "rename"
    if etype == "original":
        options["burn_lut"] = False
    ctx = projects.export_context(
        project_id,
        favorite_5star=bool(options.get("favorite_5star") or options.get("map_five_star_favorite")),
    )
    by_id = {a["asset_id"]: a for a in assets_mod.get_many(ctx["asset_ids"])}
    valid_ids: list[str] = []
    offline_ids: list[str] = []
    missing_ids: list[str] = []
    for aid in ctx["asset_ids"]:
        asset = by_id.get(aid)
        src = volumes.abspath(asset) if asset else None
        if src is None:
            offline_ids.append(aid)
        elif not src.exists():
            missing_ids.append(aid)
        else:
            valid_ids.append(aid)
    if not valid_ids:
        raise ValueError("项目篮里没有当前可读取的素材：请挂载对应硬盘或移出失效引用")
    options.update({
        "project_id": ctx["project_id"],
        "project_name": ctx["project_name"],
        "project_note": ctx["project_note"],
        "project_item_notes": ctx["project_item_notes"],
        "favorite_5star": ctx["favorite_5star"],
    })
    result = start_export(etype, valid_ids, target, options)
    result["stale_asset_ids"] = ctx["stale_asset_ids"]
    result["offline_asset_ids"] = offline_ids
    result["missing_asset_ids"] = missing_ids
    result["skipped"] = len(ctx["stale_asset_ids"]) + len(offline_ids) + len(missing_ids)
    return result


def export_record(export_id: str) -> dict | None:
    r = db.connect().execute("SELECT * FROM exports WHERE id=?", (export_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["options"] = db.jloads(d.pop("options_json", "{}"), {})
    records = db.jloads(d.pop("log_json", "[]"), [])
    # Internal crash-recovery intents are not user-facing failed exports.
    seen, d["log"] = set(), []
    for entry in records:
        if entry.get("phase") == "prepared":
            continue
        key = (entry.get("item_key"), entry.get("dst"), entry.get("manifest"))
        if key not in seen:
            d["log"].append(entry)
            seen.add(key)
    d["scope"] = db.jloads(d.pop("scope_json", "{}"), {})
    # Queue lifecycle is authoritative, including paused/cancelling/cancelled.
    task = db.connect().execute(
        "SELECT task_id FROM tasks WHERE kind='export_run' AND "
        "json_extract(params_json,'$.export_id')=? ORDER BY created_at DESC LIMIT 1", (export_id,),
    ).fetchone()
    if task:
        current = tasks.detail(task[0])
        d["task_id"] = task[0]
        d["status"] = current["status"]
        d["done"], d["failed"] = current["done"], current["failed"]
        if d["type"] == "manifest":
            d["done"] = d["total"] if current["done"] else 0
            d["failed"] = d["total"] if current["failed"] else 0
    return d


# ════════════════ 处理器 ════════════════
def _h_export(task: dict, item: str):
    params = db.jloads(task["params_json"], {})
    etype = params["type"]
    target = Path(params["target"])
    options = dict(params.get("options", {}))
    ex = params["export_id"]
    options.update({"_export_id": ex, "_item_key": item, "_task_id": task["task_id"]})

    if etype == "manifest":
        _validate_manifest_sources(params.get("asset_ids", []))
        _write_manifest(ex, params.get("asset_ids", []), target, options)
        return

    a = assets_mod.get(item)
    if not a:
        raise RuntimeError("素材不存在")
    src = volumes.abspath(a)
    if src is None or not src.exists():
        raise RuntimeError("卷离线或原文件缺失")
    target.mkdir(parents=True, exist_ok=True)
    if etype == "image":
        dst, lut = _export_image(a, src, target, options)
    else:
        dst, lut = _export_original(a, src, target, options)
    _log(ex, {"item_key": item, "src": str(src), "dst": str(dst), "lut": lut, "ok": True})


def _finalize_export(task: dict):
    ex = db.jloads(task["params_json"], {}).get("export_id")
    if not ex:
        return
    conn = db.connect()
    failed = conn.execute("SELECT COUNT(*) FROM task_items WHERE task_id=? AND status='failed'", (task["task_id"],)).fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM task_items WHERE task_id=? AND status='done'", (task["task_id"],)).fetchone()[0]
    params = db.jloads(task.get("params_json"), {})
    if params.get("type") == "manifest":
        count = len(params.get("asset_ids") or [])
        done, failed = (count, 0) if not failed else (0, count)
    status = "partial" if done and failed else "failed" if failed else "done"
    db.write(lambda c: c.execute(
        "UPDATE exports SET status=?, done=?, failed=?, updated_at=? WHERE id=?",
        (status, done, failed, db.now(), ex),
    ))


# ════════════════ 具体导出 ════════════════
def _eff(a: dict):
    return inheritance.effective_named(a)


def _places(cats: dict) -> list[str]:
    """v2 统一标签模型：地点是一个类目（不再分城市/地标）。按类目取地点词。"""
    from app.core import tags as tags_mod
    out: list[str] = []
    for cat in tags_mod.PLACE_CATS:
        out += cats.get(cat) or []
    return out


_WIN_BAD = set('<>:"/\\|?*')                     # Windows 非法文件名字符（mac 也别写出 "/"）
_WIN_RESERVED = {"con", "prn", "aux", "nul",
                 *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _sanitize_stem(stem: str) -> str:
    """导出文件名清洗：标签/原名里可能带 : ? * 等字符，Windows（NTFS/exFAT）写不进去。"""
    s = "".join("_" if (c in _WIN_BAD or ord(c) < 32) else c for c in stem)
    s = s.rstrip(". ")                            # Windows 不允许结尾点/空格
    if s.lower() in _WIN_RESERVED:
        s = "_" + s
    return s or "未命名"


def _build_name(a: dict, ext: str, options: dict) -> str:
    if options.get("naming") != "pattern":
        stem = Path(a["name"]).stem
        return _sanitize_stem(stem) + ext
    eff = _eff(a)
    places = _places(_cats(eff))
    date = filename_date(Path(a["name"]).stem) or datetime.fromtimestamp(a.get("mtime") or 0).strftime("%Y%m%d")
    parts = places[:2] + [date]
    base = "_".join(p for p in parts if p) or Path(a["name"]).stem
    return _sanitize_stem(base) + ext


def _path_key(path: Path) -> str:
    """同一进程内的输出预留键；normcase 同时覆盖 Windows 大小写不敏感路径。"""
    try:
        absolute = path.resolve(strict=False)
    except (OSError, RuntimeError):
        absolute = path.absolute()
    return os.path.normcase(str(absolute))


def _same_source(src: Path | None, dst: Path) -> bool:
    if src is None:
        return False
    if _path_key(src) == _path_key(dst):
        return True
    try:
        return os.path.samefile(src, dst)
    except OSError:
        return False


def _taken(path: Path, src: Path | None = None) -> bool:
    # lexists 把断开的符号链接也视作占用，避免写入沿链接逃到目标目录之外。
    return (os.path.lexists(path) or _path_key(path) in _RESERVED_OUTPUTS
            or _same_source(src, path))


def _pick_output_locked(dst: Path, options: dict, src: Path | None = None) -> Path | None:
    # overwrite 在任何层级都退化成 rename；即使调用方绕过 start_export 也不覆写。
    mode = str(options.get("conflict") or "rename").lower()
    if not _taken(dst, src):
        return dst
    if mode == "skip":
        return None
    stem, suf = dst.stem, dst.suffix
    i = 1
    while True:
        cand = dst.with_name(f"{stem}_{i}{suf}")
        if not _taken(cand, src):
            return cand
        i += 1


def _resolve_conflict(dst: Path, options: dict) -> Path | None:
    """清单等串行写入使用的安全选名；永不返回一个应被覆盖的现有路径。"""
    with _OUTPUT_RESERVATION_LOCK:
        return _pick_output_locked(dst, options)


@contextmanager
def _reserve_output(dst: Path, options: dict, *, src: Path | None = None):
    """短锁原子预留输出名，复制/转码本身不持锁，因此大文件仍可并行。

    两个 worker 若同时导出同名素材，第一个预留 ``name.ext`` 后立即释放锁并开始
    I/O；第二个能看到内存预留并拿到 ``name_1.ext``，不会在 exists/copy2 之间竞态。
    """
    chosen: Path | None
    key = ""
    with _OUTPUT_RESERVATION_LOCK:
        chosen = _pick_output_locked(dst, options, src)
        if chosen is not None:
            key = _path_key(chosen)
            _RESERVED_OUTPUTS.add(key)
    try:
        yield chosen
    finally:
        if key:
            with _OUTPUT_RESERVATION_LOCK:
                _RESERVED_OUTPUTS.discard(key)


def _clear_partial(path: Path | None) -> None:
    """只清理本任务刚预留的文件型输出，不递归、不碰目录。"""
    if path is None:
        return
    try:
        if path.is_file() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def _file_signature(path: Path) -> dict:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "ino": st.st_ino, "dev": st.st_dev}


def _recover_output(options: dict, src: Path | None, recipe: str) -> Path | None:
    ex, item = options.get("_export_id"), options.get("_item_key")
    if not ex or item is None:
        return None
    row = db.connect().execute("SELECT log_json FROM exports WHERE id=?", (ex,)).fetchone()
    expected_source = {"path": str(src), **_file_signature(src)} if src else None
    for entry in reversed(db.jloads(row[0], []) if row else []):
        if (entry.get("item_key") != item or entry.get("phase") != "prepared"
                or entry.get("source") != expected_source or entry.get("recipe") != recipe):
            continue
        out = Path(entry["dst"])
        try:
            if out.is_file() and not out.is_symlink() and _file_signature(out) == entry.get("signature"):
                return out
        except OSError:
            pass
    return None


def _write_output(destination: Path, options: dict, src: Path | None, recipe: str, producer) -> Path:
    """Finish a hidden temporary file, journal it, then publish without replacing anything.

    A prepared journal identifies the inode published by link(). If the process
    exits after publication but before task completion, replay reuses that exact
    verified artifact instead of creating another renamed copy.
    """
    recovered = _recover_output(options, src, recipe)
    if recovered is not None:
        return recovered
    with _reserve_output(destination, options, src=src) as dst:
        if dst is None:
            raise RuntimeError("导出目标已存在，本项未生成文件")
        fd, temporary = tempfile.mkstemp(prefix=".miying-export-", suffix=".part" + dst.suffix, dir=dst.parent)
        os.close(fd)
        staging = Path(temporary)
        try:
            source = {"path": str(src), **_file_signature(src)} if src else None
            if options.get("_task_id"):
                tasks.checkpoint(options["_task_id"])
            producer(staging)
            if not staging.is_file() or staging.stat().st_size == 0:
                raise RuntimeError("导出未生成完整文件")
            if src and {"path": str(src), **_file_signature(src)} != source:
                raise RuntimeError("导出期间原素材已变化，请重试")
            with staging.open('r+b') as handle:
                os.fsync(handle.fileno())
            if options.get("_task_id"):
                tasks.checkpoint(options["_task_id"])
            entry = {"item_key": options.get("_item_key"), "phase": "prepared", "ok": False,
                     "dst": str(dst), "source": source, "recipe": recipe,
                     "signature": _file_signature(staging)}
            if options.get("_export_id"):
                _log(options["_export_id"], entry)
            # Both files are in the same directory/filesystem. Unlike replace(),
            # link() atomically fails if an external process claimed the name.
            try:
                _publish_file(staging, dst)
            except FileExistsError as exc:
                raise RuntimeError("导出目标刚被其他程序占用，请重试以生成新文件名") from exc
            return dst
        finally:
            _clear_partial(staging)


def _publish_file(staging: Path, destination: Path) -> None:
    """Atomic no-replace publication, including exFAT volumes without hardlinks."""
    try:
        os.link(staging, destination)
        return
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EACCES):
            raise
    if os.name == "nt":
        os.rename(staging, destination)  # Windows rename refuses existing targets.
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(staging), os.fsencode(destination), 0x00000004)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = rename(-100, os.fsencode(staging), -100, os.fsencode(destination), 1)  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "目标文件系统不支持安全原子导出")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _require_output(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def _copy_complete(src: Path, dst: Path) -> None:
    shutil.copy2(src, dst)
    if dst.stat().st_size != src.stat().st_size:
        raise RuntimeError("复制校验失败：文件大小不一致")


def _export_original(a: dict, src: Path, target: Path, options: dict):
    """复制原文件（不烧 LUT）。可选烧录 LUT 视频为高级项。"""
    eff_lut = thumbnails.effective_lut(a)
    if options.get("burn_lut") and a["kind"] in ("video", "film") and eff_lut:
        lf = thumbnails.lut_filter_for(eff_lut)
        if not lf:
            raise RuntimeError("LUT 文件不可用，未生成烧录视频")
        dst = _write_output(target / _build_name(a, ".mp4", options), options, src,
                            f"burn:{lf}", lambda path: _require_output(
                                _ffmpeg_burn(src, path, lf), "LUT 视频烧录失败，未降级复制原片"))
        return dst, eff_lut
    name = _build_name(a, src.suffix, options)
    return _write_output(target / name, options, src, "copy", lambda path: _copy_complete(src, path)), None


def _export_image(a: dict, src: Path, target: Path, options: dict):
    """图片：默认原分辨率。挂 LUT→烧录重渲染；否则直出原图；视频→代表帧静帧。
    options.image_preset == "jpg4k"：统一转 JPG、长边>3840 缩到 3840、RAW/HEIC 解码——喂 AI 直接用。"""
    eff_lut = thumbnails.effective_lut(a)
    lf = thumbnails.lut_filter_for(eff_lut)
    kind = a["kind"]
    if (options or {}).get("image_preset") == "jpg4k":
        facts = a.get("facts") or {}
        ts = options.get("ts", facts.get("export_ts")) if kind in ("video", "film", "red") else None
        try:
            max_px = int(options.get("max_px") or 3840)
        except (TypeError, ValueError):
            max_px = 3840
        hint = "（RAW 解码建议装 exiftool 或 rawpy）" if kind == "raw" else ""
        dst = _write_output(target / _build_name(a, ".jpg", options), options, src,
                            f"jpg:{kind}:{lf}:{ts}:{max_px}", lambda path: _require_output(
                                frames.export_jpg_capped(src, kind, lf, path, ts=ts, max_px=max_px),
                                f"4K JPG 生成失败{hint}"))
        return dst, eff_lut if lf else None
    if kind in ("video", "film", "red"):
        ts = options.get("ts", (a.get("facts") or {}).get("export_ts"))
        dst = _write_output(target / _build_name(a, ".jpg", options), options, src,
                            f"frame:{kind}:{lf}:{ts}", lambda path: _require_output(
                                frames.extract_fullres(src, kind, lf, path, ts=ts), "视频代表帧生成失败"))
        return dst, eff_lut if lf else None
    # 照片/延时/RAW
    if lf:
        dst = _write_output(target / _build_name(a, ".jpg", options), options, src,
                            f"photo:{lf}", lambda path: _require_output(
                                frames.extract_fullres(src, "photo", lf, path), "LUT 图片生成失败"))
        return dst, eff_lut
    # 没挂 LUT → 直出原图（复制原文件，保原分辨率/格式）
    return _write_output(target / _build_name(a, src.suffix, options), options, src,
                         "copy", lambda path: _copy_complete(src, path)), None


def _ffmpeg_burn(src: Path, dst: Path, lut_filter: str) -> bool:
    import subprocess
    try:
        r = subprocess.run([frames.ffmpeg_exe(), "-y", "-v", "error", "-i", str(src),
                            "-vf", lut_filter, "-c:a", "copy", str(dst)],
                           capture_output=True, timeout=3600)
        return r.returncode == 0 and dst.exists()
    except (subprocess.SubprocessError, OSError):
        return False


# ════════════════ 清单 ════════════════
def _validate_manifest_sources(asset_ids: list[str]) -> None:
    """任务真正执行时再验一次，避免排队后拔盘/删文件仍生成失效 FCPXML。"""
    assets = {a["asset_id"]: a for a in assets_mod.get_many(asset_ids)}
    invalid: list[str] = []
    for aid in asset_ids:
        asset = assets.get(aid)
        src = volumes.abspath(asset) if asset else None
        if src is None or not src.exists():
            invalid.append(aid)
    if invalid:
        preview = "、".join(invalid[:3])
        suffix = "…" if len(invalid) > 3 else ""
        raise RuntimeError(
            f"生成清单时有 {len(invalid)} 条素材已离线、缺失或失效（{preview}{suffix}），请挂载硬盘后重试"
        )


def _cats(eff: dict) -> dict:
    by = {}
    for x in eff["tags"]:
        by.setdefault(x["category"], []).append(x["name"])
    return by


def _row_for(a: dict) -> dict:
    eff = _eff(a)
    src = volumes.abspath(a)
    vol = volumes.get(a["volume_id"]) or {}
    cats = _cats(eff)
    places = _places(cats)
    facts = a.get("facts") or {}
    duration = facts.get("duration")
    if not duration and src and a.get("kind") in ("video", "film", "red"):
        duration = frames.video_info(src).get("duration")
    if not duration and a.get("kind") in ("photo", "raw", "timelapse"):
        duration = 4.0  # Final Cut 浏览器中静态素材的明确默认范围；不创建时间线。
    return {
        "asset_id": a["asset_id"], "name": a["name"], "kind": a["kind"],
        "path": str(src) if src else "", "volume": vol.get("display_name") or vol.get("name") or "",
        "rel_path": a["rel_path"],
        # v2 地点类目：city=第一个地点词，landmarks=其余；places=完整列表
        "city": places[0] if places else None, "landmarks": places[1:], "places": places,
        "tags": [x["name"] for x in eff["tags"]], "by_category": cats,
        "color": eff["color"], "lut": eff["lut"],
        "duration": duration,
        "score": int(a.get("score") or 0),
        "desc": a.get("desc_ai") or "", "note": a.get("note") or "",
    }


def _write_manifest(ex: str, asset_ids: list[str], target: Path, options: dict):
    fmt = (options.get("format") or "json").lower()
    rows = [_row_for(a) for a in assets_mod.get_many(asset_ids)]
    item_notes = options.get("project_item_notes") or {}
    project_note = str(options.get("project_note") or "")
    for row in rows:
        row["project_note"] = str(item_notes.get(row["asset_id"]) or "")
        row["project_note_global"] = project_note
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if fmt in ("txt", "premiere"):
        # Premiere 不认 fcpxml（只认 FCP7 XML），给它的就是纯路径清单：整列复制/拖进项目即可
        filename = f"清单_{ts}.txt"
        content = "\n".join(r["path"] for r in rows if r["path"])
        encoding = "utf-8"
    elif fmt == "csv":
        filename = f"清单_{ts}.csv"
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["asset_id", "name", "kind", "path", "volume", "rel_path", "city",
                    "landmarks", "tags", "color", "lut", "score", "desc", "note",
                    "project_note", "project_note_global"])
        for r in rows:
            w.writerow([r["asset_id"], r["name"], r["kind"], r["path"], r["volume"], r["rel_path"],
                        r["city"] or "", "|".join(r["landmarks"]), "|".join(r["tags"]),
                        "|".join(r["color"]), r["lut"] or "", r["score"], r["desc"], r["note"],
                        r["project_note"], r["project_note_global"]])
        content = buf.getvalue()
        encoding = "utf-8-sig"
    elif fmt == "fcpxml":
        filename = f"清单_{ts}.fcpxml"
        content = _fcpxml(
            rows,
            event_name=options.get("project_name") or options.get("event_name") or "觅影导出",
            favorite_5star=bool(options.get("favorite_5star") or options.get("map_five_star_favorite")),
        )
        encoding = "utf-8"
    else:  # json（给 AI agent 的接口）
        from app import __version__ as _v
        filename = f"清单_{ts}.json"
        content = db.jdumps({"generated": ts, "count": len(rows),
                             "generator": f"觅影 v{_v} · 玩椰 YEEHX · yeehx.com",
                             "assets": rows})
        encoding = "utf-8"
    # export 队列允许并发 worker；路径选择与写入必须在同一把锁内，否则同一秒启动的
    # 两个清单任务都可能选中同名文件。项目篮强制 conflict=rename，因此永不覆盖。
    with _MANIFEST_WRITE_LOCK:
        target.mkdir(parents=True, exist_ok=True)
        recipe = "manifest:" + fmt + ":" + hashlib.sha256(db.jdumps(rows).encode()).hexdigest()
        out = _write_output(target / filename, options, None, recipe,
                            lambda path: path.write_text(content, encoding=encoding))
    _log(ex, {"manifest": str(out), "format": fmt, "count": len(rows), "ok": True})


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_clean(value) -> str:
    return _XML_BAD.sub("�", str(value or ""))


def _xattr(value) -> str:
    """XML 属性值转义（含双引号）。"""
    return sax.escape(_xml_clean(value), {'"': "&quot;"})


def _xtext(value) -> str:
    return sax.escape(_xml_clean(value))


def _fcpxml_duration(value) -> str | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return f"{int(round(seconds * 2500))}/2500s"


def _fcpxml_note(row: dict) -> str:
    parts: list[str] = []
    if row.get("desc"):
        parts.append(f"AI 描述：{row['desc']}")
    if row.get("note"):
        parts.append(f"素材备注：{row['note']}")
    if row.get("project_note"):
        parts.append(f"项目内素材备注：{row['project_note']}")
    if row.get("project_note_global"):
        parts.append(f"项目说明：{row['project_note_global']}")
    try:
        score = max(0, min(5, int(row.get("score") or 0)))
    except (TypeError, ValueError):
        score = 0
    if score:
        parts.append(f"觅影星级：{'★' * score}{'☆' * (5 - score)}（{score}/5）")
    return "\n".join(parts)


def _fcpxml_keywords(row: dict) -> list[str]:
    """标签带类目前缀，避免 Final Cut 内同名关键词失去语境。"""
    values: list[str] = []
    for category, names in (row.get("by_category") or {}).items():
        for name in names or []:
            value = f"{category}·{name}" if category else str(name)
            if value and value not in values:
                values.append(value)
    # 兼容外部调用方只传扁平 tags 的旧 row。
    if not values:
        values.extend(str(x) for x in (row.get("tags") or []) if str(x))
    return values


def _fcpxml(rows: list[dict], *, event_name: str = "觅影导出",
             favorite_5star: bool = False, _source_timing: bool = True) -> str:
    """生成 Final Cut 素材 Event，不创建时间线，也不复制媒体。

    每条 asset 仅用 ``media-rep`` 指向原文件 URL；有效标签成为覆盖完整素材范围的
    keyword，AI 描述/备注/星级进入 clip note。可选把 5 星映射为 Favorite。
    路径做 URL 百分号编码（中文/空格），时长来自 facts.duration。
    Premiere 不支持 fcpxml，请用 premiere（txt 路径清单）格式。"""
    res: list[str] = []
    clips = []
    for i, r in enumerate(rows):
        if not r["path"]:
            continue
        rid = f"r{i + 1}"
        try:
            url = Path(r["path"]).as_uri()        # 跨平台 file:// URL（Windows 盘符也正确）
        except ValueError:
            url = "file://" + quote(str(r["path"]), safe="/")
        name = _xattr(r["name"])
        duration = _fcpxml_duration(r.get("duration"))
        origin, format_attr, tc_attr, audio_attr = "0s", "", "", ""
        if _source_timing and r.get("kind") in {"video", "film", "red"} and Path(r["path"]).is_file():
            from app.core.clips import _source_timing as read_timing, _time_string
            from fractions import Fraction
            rate, start, info = read_timing(r, Path(r["path"]))
            origin = _time_string(start)
            if info.get("duration"):
                duration = _time_string(round(Fraction(str(info["duration"])) * rate) / rate)
            dimensions = (f' width="{int(info["width"])}" height="{int(info["height"])}"'
                          if info.get("width") and info.get("height") else '')
            res.append(f'<format id="f{i + 1}" frameDuration="{_time_string(1 / rate)}"{dimensions}/>')
            format_attr = f' format="f{i + 1}"'
            tc_attr = ' tcFormat="DF"' if ';' in str(info.get("fcpxml_timecode", info.get("timecode")) or '') else ' tcFormat="NDF"'
            if info.get("has_audio"):
                audio_attr = ' hasAudio="1"'
                for source, target in (("audio_sources", "audioSources"), ("audio_channels", "audioChannels"), ("audio_rate", "audioRate")):
                    if info.get(source):
                        audio_attr += f' {target}="{int(info[source])}"'
        dur_attr = f' duration="{duration}"' if duration else ""
        # media-rep 是 FCPXML 1.9 起的原媒体引用写法；这里只写 URL，不接触源文件。
        res.append(
            f'<asset id="{rid}" name="{name}" start="{origin}"{dur_attr} hasVideo="1"{format_attr}{audio_attr}>'
            f'<media-rep kind="original-media" src="{_xattr(url)}"/></asset>'
        )

        range_attr = f' start="{origin}" duration="{duration}"' if duration else f' start="{origin}"'
        children: list[str] = []
        note = _fcpxml_note(r)
        if note:
            children.append(f'<note>{_xtext(note)}</note>')
        children.extend(
            f'<keyword{range_attr} value="{_xattr(keyword)}"/>'
            for keyword in _fcpxml_keywords(r)
        )
        try:
            score = int(r.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        if favorite_5star and score >= 5:
            children.append(f'<rating{range_attr} value="favorite"/>')
        metadata = [
            f'<md key="com.yeehx.miying.asset-id" value="{_xattr(r.get("asset_id"))}" '
            'type="string" editable="1" displayName="觅影素材 ID" source="玩椰 YEEHX · 觅影"/>'
        ]
        if score:
            metadata.append(
                f'<md key="com.yeehx.miying.rating" value="{_xattr(score)}/5" '
                'type="string" editable="1" displayName="觅影星级" source="玩椰 YEEHX · 觅影"/>'
            )
        children.append('<metadata>' + "".join(metadata) + '</metadata>')
        clips.append(
            f'<asset-clip ref="{rid}" name="{name}" offset="0s" start="{origin}"{dur_attr}{format_attr}{tc_attr}>'
            + "".join(children) + '</asset-clip>'
        )
    from app import __version__ as _v
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n'
        f'<!-- Generated by 觅影 v{_v} · 玩椰 YEEHX · yeehx.com -->\n<fcpxml version="1.9">\n'
        '  <import-options><option key="copy assets" value="0"/></import-options>\n'
        '  <resources>\n    ' + "\n    ".join(res) + "\n  </resources>\n"
        f'  <library>\n    <event name="{_xattr(event_name)}">\n      ' + "\n      ".join(clips) +
        "\n    </event>\n  </library>\n</fcpxml>\n"
    )


def _deduplicate_fcpxml_assets(root):
    """One media resource per original URL; saved browser clips remain distinct."""
    resources = root.find('resources')
    first_by_url, replacements = {}, {}
    for asset in list(resources):
        if asset.tag != 'asset':
            continue
        representation = asset.find('media-rep')
        url = representation.get('src') if representation is not None else None
        if not url:
            continue
        if url in first_by_url:
            replacements[asset.get('id')] = first_by_url[url]
            resources.remove(asset)
        else:
            first_by_url[url] = asset.get('id')
    for node in root.iter():
        if node.get('ref') in replacements:
            node.set('ref', replacements[node.get('ref')])


def _log(ex: str, entry: dict):
    # 读取、追加、写回必须处于同一个 db.write 临界区；旧代码在锁外读取，两个
    # export worker 会拿到同一份旧 JSON，后写者覆盖先写者，150 条实测可丢二十多条。
    def _append(conn):
        row = conn.execute("SELECT log_json FROM exports WHERE id=?", (ex,)).fetchone()
        if row is None:
            return
        log = db.jloads(row["log_json"], []) or []
        log.append(entry)
        conn.execute(
            "UPDATE exports SET log_json=?, updated_at=? WHERE id=?",
            (db.jdumps(log), db.now(), ex),
        )

    db.write(_append)


def register():
    tasks.register("export_run", _h_export, finalize=_finalize_export)


def export_project_selection(project_id: str, selection_ids: list[str], target: str,
                             fmt: str = 'fcpxml', *, favorite_5star=False) -> dict:
    """Export exactly the explicit saved selections, preserving mixed order/ranges."""
    from app.core import projects, clips
    import xml.etree.ElementTree as ET
    with tasks.active_operation():
        project = projects.require(project_id)
        selections = projects.selected_rows(project_id, selection_ids)
        if fmt not in {'fcpxml', 'json', 'csv', 'image', 'original'}:
            raise ValueError('不支持的导出方式')
        if fmt == 'original' and any(s['selection_type'] == 'clip' for s in selections):
            raise ValueError('所选内容包含片段；请送到 Final Cut 保留范围，或仅勾选整素材再复制主文件')
        _validate_manifest_sources([s['asset_id'] for s in selections])
        by_id = {a['asset_id']: a for a in assets_mod.get_many([s['asset_id'] for s in selections])}
        from app.core import folders
        for asset in by_id.values():
            if folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
                raise ValueError('所选素材已隐藏，请先在素材库中恢复显示')
            projects._allowed_path(volumes.abspath(asset))
        rows = []
        for selection in selections:
            asset = by_id[selection['asset_id']]
            row = _row_for(asset)
            row.update(selection_id=selection['selection_id'], selection_type=selection['selection_type'],
                       project_note=selection.get('project_note') or '', project_note_global=project.get('note') or '')
            if selection['selection_type'] == 'clip':
                if selection.get('stale'):
                    raise ValueError('有片段对应的原文件已变化，请先重新确认范围')
                row.update(title=selection['title'], in_seconds=selection['in_seconds'], out_seconds=selection['out_seconds'],
                           clip_id=selection['clip_id'])
            rows.append(row)
        destination = projects._allowed_path(target)
        if destination.exists() and not destination.is_dir():
            raise ValueError('导出目标必须是文件夹')
        destination.mkdir(parents=True, exist_ok=True)
        options = {'conflict': 'rename', 'image_preset': 'jpg4k', 'max_px': 3840, 'burn_lut': False}
        outputs = []
        if fmt in {'image', 'original'}:
            for selection in selections:
                asset = dict(by_id[selection['asset_id']])
                if selection['selection_type'] == 'clip':
                    asset['facts'] = {**asset.get('facts', {}), 'export_ts': selection['in_seconds']}
                    asset['name'] = selection['title'] + '.jpg'
                fn = _export_image if fmt == 'image' else _export_original
                path, _lut = fn(asset, volumes.abspath(asset), destination, options)
                outputs.append(str(path))
        else:
            if fmt == 'fcpxml':
                root = ET.fromstring(_fcpxml([], event_name=project['name']))
                root.set('version', '1.10')
                resources, event = root.find('resources'), root.find('./library/event')
                for index, (selection, row) in enumerate(zip(selections, rows)):
                    if selection['selection_type'] == 'clip':
                        piece = ET.fromstring(clips.fcpxml([selection]))
                        node = piece.find('./library/event/clip')
                        note = node.find('note')
                        if favorite_5star and int(row.get('score') or 0) >= 5:
                            rating = ET.Element('rating', {'start': node.get('start'), 'duration': node.get('duration'), 'value': 'favorite'})
                            metadata = node.find('metadata')
                            node.insert(list(node).index(metadata) if metadata is not None else len(node), rating)
                        if project.get('note'):
                            if note is None:
                                note = ET.Element('note'); node.insert(0, note)
                            note.text = _xml_clean((note.text or '') + '\n项目说明：' + project['note'])
                    else:
                        piece = ET.fromstring(_fcpxml([row], favorite_5star=favorite_5star))
                    mapping = {r.get('id'): f's{index}-{r.get("id")}' for r in piece.find('resources')}
                    for node in piece.iter():
                        for attr in ('id', 'ref', 'format'):
                            if node.get(attr) in mapping:
                                node.set(attr, mapping[node.get(attr)])
                    resources.extend(list(piece.find('resources')))
                    event.extend(list(piece.find('./library/event')))
                _deduplicate_fcpxml_assets(root)
                content = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(root, encoding='unicode')
                encoding = 'utf-8'
            elif fmt == 'csv':
                buf = io.StringIO()
                fields = ['selection_id', 'selection_type', 'asset_id', 'name', 'path', 'title', 'in_seconds',
                          'out_seconds', 'score', 'note', 'project_note', 'project_note_global']
                writer = csv.DictWriter(buf, fields, extrasaction='ignore')
                writer.writeheader(); writer.writerows(rows)
                content, encoding = buf.getvalue(), 'utf-8-sig'
            else:
                content, encoding = db.jdumps({'project': project['name'], 'count': len(rows), 'selections': rows}), 'utf-8'
            filename = _sanitize_stem(project['name']) + '_已选_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '.' + fmt
            with _MANIFEST_WRITE_LOCK:
                path = _write_output(destination / filename, options, None, 'selection:' + fmt,
                                     lambda p: p.write_text(content, encoding=encoding))
            outputs.append(str(path))
        return {'ok': True, 'generated': True, 'opened': False, 'imported': None,
                'count': len(selections), 'selection_ids': [r['selection_id'] for r in selections],
                'paths': outputs, 'format': fmt,
                'message': '已生成所选内容；尚未在 Final Cut 中确认导入。' if fmt == 'fcpxml' else '已写入所选目标文件夹。'}
