"""觅影 v2 backend: clean single-tag workflow.

路由分两组（删改前先看这里，别误删 Agent 接口）：
- UI 用：web/index.html 实际调用的接口。
- Agent 用（UI 不调，给外部 AI/脚本，保留勿删）：
  /api/health · GET /api/ping · /api/asset/{aid}/tags(POST) · /api/asset/{aid}/lock ·
  /api/asset/{aid}/fine_tag · /api/folder/{fid}(GET/tags/tag/fine_tag/fill_thumbs/hide) ·
  /api/path/hide · /api/scan/cleanup · /api/tag/{tid}/alias · /api/tag/{tid}/ref_file ·
  /api/tasks/cancel_all · DELETE /api/lut/{name} · /api/db/reset
"""
from __future__ import annotations

import os
import re
import secrets
import hmac
import shutil
import socket
import sqlite3
import subprocess
import threading
from contextlib import ExitStack, closing
from functools import wraps
from collections import OrderedDict
from pathlib import Path

from fastapi import FastAPI, Body, Query, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from app import db, tasks, export, __version__ as APP_VERSION
from app import brand as brand_mod
from app.config import get_cfg
from app.core import volumes, folders, assets as A, tags as TG, candidates as C, tag_merges as TM, inheritance, search as S
from app.core import semantic_service
from app.core import tagging_state
from app.core import osplat
from app.core.path_scope import descendant_pattern
from app.core import tag_io
from app.core import files as fmod
from app.core.backup import _readonly_uri
from app.scan import scanner
from app.media import metadata, thumbnails, frames, saved_previews
from app.ai import vision
from app.ai.connections import config_for
from app.routers.backup import router as backup_router
from app.routers.projects import router as projects_router
from app.routers.semantic import router as semantic_router
from app.routers.clips import router as clips_router
from app.routers.media_tools import router as media_tools_router
from app.routers.reference_spec import router as reference_spec_router
from app.routers.dji_cleanup import router as dji_cleanup_router
from app.routers.maintenance import router as maintenance_router
from app.routers.ai_connections import router as ai_connections_router
from app.routers.previews import router as previews_router
from app.routers.storage import router as storage_router
from app.routers.hidden import router as hidden_router

app = FastAPI(title="玩椰 YEEHX · 觅影")
app.include_router(backup_router)
app.include_router(projects_router)
app.include_router(semantic_router)
app.include_router(clips_router)
app.include_router(media_tools_router)
app.include_router(reference_spec_router)
app.include_router(dji_cleanup_router)
app.include_router(maintenance_router)
app.include_router(ai_connections_router)
app.include_router(previews_router)
app.include_router(storage_router)
app.include_router(hidden_router)
WEB = Path(__file__).resolve().parent / "web"


def _idle_operation(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        with ExitStack() as stack:
            try:
                stack.enter_context(tasks.idle_guard())
            except RuntimeError as exc:
                raise HTTPException(409, str(exc)) from exc
            return function(*args, **kwargs)
    return guarded

# ── 访问守卫：本机 + 可选局域网（手机） ──────────────────────────────────
# 本机客户端：Host 必须是本机名（挡 DNS rebinding）；非 GET 校验 Origin（挡 CSRF）。
# 局域网客户端（设置页开启后才放行）：Host 必须是私网 IP（同样挡 rebinding 域名）
# + 必须携带访问口令（首次用 ?token= 打开，之后走 cookie）。
# "testserver"/"testclient" 是 FastAPI TestClient 的默认值，仅测试出现。
_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1", "testserver"}
_LOCAL_CLIENT_IPS = {"127.0.0.1", "::1", "testclient"}
_PRIVATE_HOST_RE = re.compile(r"^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|169\.254\.)")
_LAN_LOCAL_ONLY_PREFIXES = (
    "/api/settings", "/api/models", "/api/db", "/api/danger", "/api/upgrade",
    "/api/tags/import", "/api/luts", "/api/backup", "/api/semantic/index",
    "/api/semantic/status", "/api/dialog/", "/api/setup", "/api/clips/export",
    "/api/reference-spec", "/api/dji-cleanup", "/api/media-tools/reference", "/api/maintenance", "/api/storage",
)
_LAN_SAFE_WRITE_RE = re.compile(r"^/api/asset/[^/]+/score$")
_LAN_FRAME_CANDIDATES_RE = re.compile(r"^/api/asset/[^/]+/frame_candidates(?:/|$)")
_LAN_ASSET_DOWNLOAD_RE = re.compile(r"^/api/asset/[^/]+/download$")
# 这些接口虽然使用 POST 承载较复杂的查询 JSON，但语义上只读。若把所有 POST 都
# 当成写操作，默认只读的手机端会连普通搜索也用不了。这里只做精确路径白名单，
# 导出、建索引、打标等真正会改变状态的 POST 仍按下面的写权限规则处理。
_LAN_READ_ONLY_POST_PATHS = frozenset({
    "/api/search", "/api/search/selection", "/api/ai_search", "/api/semantic/search",
})


def _hostname_of(host: str) -> str:
    host = (host or "").strip().lower()
    if host.startswith("["):                      # [::1]:8788
        return host.split("]")[0].lstrip("[")
    return host.rsplit(":", 1)[0] if ":" in host else host


def _origin_hostname(origin: str) -> str:
    if not origin:
        return ""
    from urllib.parse import urlparse
    return (urlparse(origin).hostname or "").lower()


def _lan_is_read_only_request(method: str, path: str) -> bool:
    method = str(method or "").upper()
    return method in {"GET", "HEAD", "OPTIONS"} or (
        method == "POST" and path in _LAN_READ_ONLY_POST_PATHS
    )


def _lan_is_local_only(path: str, query_params=None) -> bool:
    """识别会操作宿主机 UI/持久文件的端点；GET 也不当然等于无副作用。"""
    if any(path.startswith(prefix) for prefix in _LAN_LOCAL_ONLY_PREFIXES):
        return True
    if _LAN_FRAME_CANDIDATES_RE.match(path):
        # 候选帧会持续写 out/cand，且选择/清理接口本来就不对 LAN 开放。
        return True
    if _LAN_ASSET_DOWNLOAD_RE.match(path) and query_params is not None:
        # 普通浏览器下载仍可用；只有写到“宿主电脑桌面”的快捷模式限本机。
        return str(query_params.get("to") or "").lower() == "desktop"
    return False


def _lan_request_allowed(host_name: str, token: str, origin_host: str | None, cfg) -> tuple[bool, int, str]:
    """局域网客户端的放行判定（纯函数，便于单测）。origin_host=None 表示无需校验 Origin。"""
    if not cfg.lan_access:
        return False, 403, "局域网访问未开启（电脑端设置页可开启）"
    if not (_PRIVATE_HOST_RE.match(host_name) or host_name in _LOCAL_HOSTNAMES):
        return False, 403, "Host 校验失败"
    if not cfg.lan_token or not hmac.compare_digest(str(token), str(cfg.lan_token)):
        return False, 401, "需要访问口令：请用电脑端设置页给出的带口令地址打开"
    if origin_host and not (_PRIVATE_HOST_RE.match(origin_host) or origin_host in _LOCAL_HOSTNAMES):
        return False, 403, "跨站请求被拒绝（Origin 校验失败）"
    return True, 200, ""


@app.middleware("http")
async def _access_guard(request, call_next):
    host_name = _hostname_of(request.headers.get("host", ""))
    client_ip = request.client.host if request.client else ""
    if client_ip in _LOCAL_CLIENT_IPS:
        if host_name not in _LOCAL_HOSTNAMES:
            return JSONResponse({"error": "觅影只接受本机访问（Host 校验失败）"}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = (request.headers.get("origin") or "").strip()
            if origin and _origin_hostname(origin) not in _LOCAL_HOSTNAMES:
                return JSONResponse({"error": "跨站请求被拒绝（Origin 校验失败）"}, status_code=403)
        return await call_next(request)

    # 局域网客户端（绑定 0.0.0.0 且设置页开启后才会走到这）
    cfg = get_cfg()
    token = request.query_params.get("token") or request.cookies.get("miying_token") or ""
    origin_host = None
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin_host = _origin_hostname((request.headers.get("origin") or "").strip())
    ok, code, msg = _lan_request_allowed(host_name, token, origin_host, cfg)
    if not ok:
        return JSONResponse({"error": msg}, status_code=code)
    path = request.url.path
    if _lan_is_local_only(path, request.query_params):
        return JSONResponse({"error": "这个管理功能只允许在电脑本机操作"}, status_code=403)
    if not _lan_is_read_only_request(request.method, path):
        if not getattr(cfg, "lan_write_access", False):
            return JSONResponse({"error": "局域网访问默认为只读；请在电脑端明确开启手机打星"}, status_code=403)
        if not _LAN_SAFE_WRITE_RE.match(path):
            return JSONResponse({"error": "局域网仅允许打星，管理与危险操作必须回电脑完成"}, status_code=403)
    resp = await call_next(request)
    if request.query_params.get("token") == cfg.lan_token and request.cookies.get("miying_token") != cfg.lan_token:
        resp.set_cookie("miying_token", cfg.lan_token, max_age=30 * 86400,
                        httponly=True, samesite="strict")   # 首次带口令打开后落 cookie，之后不用再带
    return resp


@app.exception_handler(sqlite3.OperationalError)
def _sqlite_error(_, exc: sqlite3.OperationalError):
    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
        return JSONResponse({"error": "数据库正在写入，请稍后重试"}, status_code=503)
    return JSONResponse({"error": str(exc)}, status_code=500)


def _check_tls_bundle():
    """TLS 证书包自检：certifi 的 cacert.pem 丢了（典型：项目目录改名后旧 venv 残留），
    所有 HTTPS 模型请求会变 OSError。启动时给一句明确提示，省得到处翻日志。"""
    try:
        import certifi
        p = Path(certifi.where())
        if not p.exists():
            print(f"[觅影] 警告：TLS 证书包缺失（{p}）。HTTPS 模型接口会连不上；"
                  f"修复：app/.venv/bin/pip install --force-reinstall certifi（或重建 .venv）", flush=True)
    except ImportError:
        pass


def _backfill_covers():
    """存量封面回填（v2，一次性、后台执行）。

    除旧库迁移外，也修复“封面素材记录已删除，但剩余素材已有缩略图”的历史状态；
    只改派生的 cover_thumb，不重新抽帧、不调用模型。
    """
    conn = db.connect()
    marker = conn.execute(
        "SELECT value FROM app_state WHERE key='cover_backfill_v2'"
    ).fetchone()
    if marker:
        return
    asset_thumbs = {r[0] for r in conn.execute(
        "SELECT DISTINCT thumb_path FROM assets WHERE thumb_path IS NOT NULL AND thumb_path!=''"
    ).fetchall()}
    broken = {r["folder_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM folders"
    ).fetchall() if not r["cover_thumb"] or r["cover_thumb"] not in asset_thumbs}
    if not broken:
        db.write(lambda c: c.execute(
            "INSERT OR REPLACE INTO app_state(key,value,updated_at) "
            "VALUES ('cover_backfill_v2','done',?)",
            (db.now(),),
        ))
        return
    # 1) 直属素材里挑最新的缩略图
    direct: dict[str, str] = {}
    for r in conn.execute(
            "SELECT folder_id, thumb_path FROM assets "
            "WHERE thumb_path IS NOT NULL AND thumb_path!='' ORDER BY updated_at").fetchall():
        if r["folder_id"] in broken:
            direct[r["folder_id"]] = r["thumb_path"]
    # 2) 子级已有封面的，沿父链向上填空（深路径优先，越近的子级越先占坑）
    rows = conn.execute(
        "SELECT volume_id,rel_path,cover_thumb FROM folders "
        "ORDER BY volume_id,LENGTH(rel_path),rel_path"
    ).fetchall()
    by_path = {
        (r["volume_id"], r["rel_path"]): (
            r["cover_thumb"] if r["cover_thumb"] in asset_thumbs else ""
        ) for r in rows
    }
    fills: dict[str, str] = dict(direct)
    for f in sorted(broken.values(), key=lambda x: len(x.get("rel_path") or ""), reverse=True):
        key = (f["volume_id"], f["rel_path"])
        if f["folder_id"] in fills:
            by_path[key] = fills[f["folder_id"]]
            continue
        rel = (f.get("rel_path") or "").strip("/")
        prefix = rel + "/" if rel else ""
        best = ""
        for (vid2, rp), cv in by_path.items():
            if vid2 == f["volume_id"] and cv and rp.startswith(prefix) and rp != rel:
                best = cv
                break
        if best:
            fills[f["folder_id"]] = best
            by_path[key] = best
    def _w(c):
        t = db.now()
        for fid in broken:
            c.execute("UPDATE folders SET cover_thumb=?, updated_at=? WHERE folder_id=?",
                      (fills.get(fid, ""), t, fid))
        c.execute(
            "INSERT OR REPLACE INTO app_state(key,value,updated_at) "
            "VALUES ('cover_backfill_v2','done',?)",
            (t,),
        )
    db.write(_w)


def _adaptive_ai_frame_extractor(src: Path, timestamps: list[float], out_dir: Path,
                                 asset: dict) -> list[dict]:
    """给长视频 AI 理解补帧；只读原素材，所有临时 JPG 随本次任务目录销毁。"""
    cfg = get_cfg()
    lut_name = thumbnails.effective_lut(asset)
    lut_filter = thumbnails.lut_filter_for(lut_name)
    max_px = max(512, min(int(getattr(cfg, "max_px", 1024) or 1024), 1600))
    made: list[dict] = []
    for index, ts in enumerate(timestamps):
        dest = out_dir / f"frame-{index:02d}-{float(ts):.3f}.jpg"
        if frames.export_jpg_capped(
                src, asset.get("kind") or "video", lut_filter, dest,
                ts=float(ts), max_px=max_px):
            made.append({"path": dest, "ts": float(ts)})
    return made


def _startup_maintenance():
    """不阻塞首屏的低优先级资料库维护。"""
    try:
        from app.media.storage import recover_stale
        recover_stale()
        C.cleanup_stale_pending()
        C.expire_watching(90)
    except Exception as exc:
        print(f"[觅影] 后台维护稍后重试：{exc}", flush=True)


@app.on_event("startup")
def _startup():
    from app.core.backup_bundle import apply_pending_restore
    apply_pending_restore(get_cfg())
    _check_tls_bundle()
    db.init_db()
    TG.seed_if_empty()
    TG.ensure_core_vocabulary()
    scanner.register_all()
    from app.scan import tagging as tagging_mod
    tagging_mod.configure_frame_extractor(_adaptive_ai_frame_extractor)
    semantic_service.register()
    from app.export import reference_spec
    reference_spec.register()
    from app.maintenance import dji_cleanup
    dji_cleanup.register()
    from app.ai import reference_jobs
    reference_jobs.register()
    tasks.MANAGER.start()
    semantic_service.start_auto_index()
    threading.Thread(
        target=_startup_maintenance, name="miying-maintenance", daemon=True,
    ).start()
    cfg = get_cfg()
    cfg.thumbs_dir.mkdir(parents=True, exist_ok=True)
    cfg.refimg_dir.mkdir(parents=True, exist_ok=True)

@app.on_event("shutdown")
def _shutdown_previews():
    semantic_service.stop_auto_index()
    # Release only decoders and memory owned by this service process.
    from app.media.previews import clear
    clear()

@app.get("/")
def index():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
def health(request: Request = None):
    cfg = get_cfg()
    local = request is None or (request.client and request.client.host in _LOCAL_CLIENT_IPS)
    capabilities = {"local": bool(local), "can_write": bool(local),
                    "can_rate": bool(local or cfg.lan_write_access),
                    "can_settings": bool(local), "can_export": bool(local)}
    return {"ok": True, "app": "觅影", "version": APP_VERSION, "desktop_protocol": 2, "fts": db.FTS_OK,
            "platform": osplat.PLATFORM, "file_manager": osplat.FILE_MANAGER,
            "desktop": str(osplat.desktop_dir()),
            "card_scrub_enabled": cfg.card_scrub_enabled,
            "lightbox_sound_enabled": cfg.lightbox_sound_enabled,
            "startup_welcome_enabled": cfg.startup_welcome_enabled,
            "semantic_search_enabled": cfg.semantic_search_enabled,
            "ui_layout": cfg.ui_layout, "ui_theme": cfg.ui_theme,
            "capabilities": capabilities}


_BRAND_TAMPERED: bool | None = None   # 启动后首次访问时算一次，进程内缓存


@app.get("/api/brand")
def api_brand():
    """关于页数据：内置署名（app/brand.py 烧包）+ brand.json 非署名覆盖 + 版本 + 最近更新。"""
    global _BRAND_TAMPERED
    base = Path(__file__).resolve().parent
    external = db.jloads((base / "web" / "brand.json").read_text(encoding="utf-8"), {}) \
        if (base / "web" / "brand.json").exists() else {}
    if _BRAND_TAMPERED is None:
        _BRAND_TAMPERED = brand_mod.assets_tampered(base)
    changelog = ""
    cl = base / "CHANGELOG.md"
    if cl.exists():
        # 只取最近两个版本段
        parts = cl.read_text(encoding="utf-8").split("\n## ")
        changelog = "\n## ".join(parts[:3]).strip()
    return {"brand": brand_mod.merged_brand(external), "version": APP_VERSION,
            "changelog": changelog, "tampered": _BRAND_TAMPERED,
            "download_page": brand_mod.DOWNLOAD_PAGE}


@app.get("/api/changelog")
def api_changelog():
    """The complete local release history; reading it never checks the network."""
    path = Path(__file__).resolve().parent / "CHANGELOG.md"
    return {"version": APP_VERSION,
            "changelog": path.read_text(encoding="utf-8") if path.exists() else "暂无更新记录"}


def _fetch_version_info() -> dict:
    """拉官网 version.json（拆出来方便测试注入）。"""
    import requests as _rq
    r = _rq.get(brand_mod.UPDATE_URL, timeout=4)
    r.raise_for_status()
    return r.json()


def _ver_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in str(v or "").strip().lstrip("v").split("."))
    except ValueError:
        return (0,)


@app.get("/api/update/check")
def api_update_check():
    """检查更新：比对官网 version.json。默认开启，可在设置关（隐私：仅此一处出站请求）。"""
    if not get_cfg().update_check:
        return {"enabled": False, "has_update": False}
    try:
        info = _fetch_version_info()
    except Exception as exc:
        return {"enabled": True, "ok": False, "has_update": False, "error": str(exc)[:120]}
    latest = str(info.get("version") or "")
    return {"enabled": True, "ok": True,
            "has_update": _ver_tuple(latest) > _ver_tuple(APP_VERSION),
            "current": APP_VERSION, "latest": latest,
            "url": info.get("url") or brand_mod.DOWNLOAD_PAGE,
            "notes": str(info.get("notes") or "")[:500]}


# ── 路径白名单（3-1/3-2/3-3）──────────────────────────────────────────────
# 浏览/读参考图/导出 只允许落在：mac=/Volumes（外接盘）+用户主目录；Windows=各盘符+主目录
# （但 Windows/Program Files/ProgramData/AppData 等系统区仍然拒绝）。
# 额外白名单走 YEEHX_FS_ROOTS（os.pathsep 分隔，给测试/特殊场景用）。系统目录一律 403。
def _allowed_roots() -> list[Path]:
    return osplat.allowed_browse_roots()


def _path_allowed(p: Path) -> bool:
    try:
        rp = p.expanduser().resolve()
    except OSError:
        return False
    for deny in osplat.denied_browse_roots():
        try:
            d = deny.resolve()
        except OSError:
            continue
        if rp == d or d in rp.parents:
            return False
    for root in _allowed_roots():
        try:
            r = root.resolve()
        except OSError:
            continue
        if rp == r or r in rp.parents:
            return True
    return False


# ── Browse / import ─────────────────────────────────────────────────────
def _root_cards() -> list[dict]:
    """根目录页的卡片：mac=/Volumes 各盘；Windows=各盘符（卷标显示名）。都追加桌面。"""
    roots = []

    def append_visible(path: Path) -> None:
        card = _fs_card(str(path), scan_counts=False)
        if not card.get("hidden"):
            roots.append(card)

    if osplat.IS_WIN:
        for p in osplat.win_drives():
            try:
                append_visible(p)
            except OSError:
                continue
    else:
        vroot = Path("/Volumes")
        if vroot.exists():
            for p in sorted(vroot.iterdir()):
                if not p.is_dir() or p.name.startswith(".") or fmod.is_ignored_library(p):
                    continue
                try:
                    if p.resolve() == Path("/"):
                        continue
                except OSError:
                    pass
                if p.name == "Macintosh HD":
                    continue
                append_visible(p)
    desktop = Path.home() / "Desktop"
    if not desktop.exists() and osplat.IS_WIN:
        onedrive = Path.home() / "OneDrive" / "Desktop"   # OneDrive 重定向桌面（Win11 常见）
        if onedrive.exists():
            desktop = onedrive
    if desktop.exists():
        append_visible(desktop)
    return roots


def _fs_asset_page(folder_id: str, media: str, limit: int, offset: int) -> tuple[list[str], int, dict]:
    """Return one filtered folder page plus stable all/image/video counts."""
    media = (media or "all").strip().lower()
    groups = {"image": fmod.IMAGE_KINDS, "video": fmod.VIDEO_KINDS}
    if media not in {"all", *groups}:
        raise HTTPException(400, "media 只支持 all / image / video")
    conn = db.connect()
    summary = conn.execute(
        "SELECT COUNT(*) total,"
        f" COALESCE(SUM(kind IN ({','.join('?' * len(fmod.IMAGE_KINDS))})),0) image_n,"
        f" COALESCE(SUM(kind IN ({','.join('?' * len(fmod.VIDEO_KINDS))})),0) video_n"
        " FROM assets WHERE folder_id=?",
        [*sorted(fmod.IMAGE_KINDS), *sorted(fmod.VIDEO_KINDS), folder_id],
    ).fetchone()
    counts = {
        "all": int(summary["total"] or 0),
        "image": int(summary["image_n"] or 0),
        "video": int(summary["video_n"] or 0),
    }
    where = "folder_id=?"
    args: list = [folder_id]
    if media != "all":
        kinds = sorted(groups[media])
        where += f" AND kind IN ({','.join('?' * len(kinds))})"
        args.extend(kinds)
    ids = [r[0] for r in conn.execute(
        f"SELECT asset_id FROM assets WHERE {where} "
        "ORDER BY name COLLATE NOCASE LIMIT ? OFFSET ?",
        [*args, limit, offset],
    ).fetchall()]
    return ids, counts[media], counts


@app.get("/api/fs")
def api_fs(dir: str = Query(""), limit: int = Query(240), offset: int = Query(0),
           media: str = "all"):
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    media = (media or "all").strip().lower()
    if media not in {"all", "image", "video"}:
        raise HTTPException(400, "media 只支持 all / image / video")
    resolved = Path(dir).resolve() if dir and not osplat.IS_WIN else None
    # macOS 的 /Volumes 只是各挂载卷的系统容器；把它作为普通文件夹浏览时，
    # 子项会被错误地套用容器所在卷的身份，导致与素材库主页的封面/入库状态不一致。
    # 因此 /Volumes 与 / 一样都规范为“外挂硬盘 / 桌面入口”主页。
    is_library_root = (
        not dir
        or (resolved == Path("/") if resolved is not None else False)
        or (osplat.IS_MAC and resolved == Path("/Volumes").resolve())
    )
    if is_library_root:
        return {"dir": "", "crumbs": [], "roots": _root_cards(), "subdirs": [], "assets": [],
                "asset_total": 0, "kind_counts": {"all": 0, "image": 0, "video": 0},
                "limit": limit, "offset": offset, "direct_media": 0}

    base = Path(dir)
    if not _path_allowed(base):
        raise HTTPException(403, "该路径不在允许浏览的范围（仅各硬盘/盘符和用户目录）")
    if fmod.is_ignored_library(base):
        raise HTTPException(404, "工程资料库包不会作为素材浏览或入库")
    if not base.exists():
        raise HTTPException(404, "路径不存在")
    info = volumes.peek(dir)
    vid, rel = info["volume_id"], info["rel_path"]
    if folders.is_hidden_path(vid, rel):
        raise HTTPException(404, "该硬盘或文件夹已在觅影中隐藏")
    f = folders.get_by_path(vid, rel)
    if offset and f:
        ids, total, counts = _fs_asset_page(f["folder_id"], media, limit, offset)
        return {"dir": dir, "assets": _cards(A.get_many(ids)), "asset_total": total,
                "kind_counts": counts,
                "limit": limit, "offset": offset, "volume_id": vid, "rel_path": rel}
    entries, direct_media = [], 0
    snapshot = None
    try:
        snapshot = fmod.directory_snapshot(base)
        for e in sorted(snapshot.directories, key=lambda x: x.name.lower()):
            if osplat.should_skip_name(e.name):
                continue
            if fmod.is_ignored_library(e):
                continue
            entries.append((e.name, str(e), f"{rel}/{e.name}".strip("/")))
        direct_media = sum(fmod.is_media(e) and not osplat.should_skip_name(e.name)
                           for e in snapshot.files)
    except OSError:
        pass
    subdirs = _fs_cards_batch(vid, entries)   # 1-3：50 个子文件夹 ≤3 条查询（旧实现≈每卡 4-5 条）

    if direct_media:
        _index_current_layer(base, vid, rel, snapshot=snapshot)
    f = folders.get_by_path(vid, rel)
    total = 0
    counts = {"all": 0, "image": 0, "video": 0}
    cards = []
    if f:
        ids, total, counts = _fs_asset_page(f["folder_id"], media, limit, offset)
        cards = _cards(A.get_many(ids))
    return {"dir": dir, "crumbs": _fs_crumbs(dir), "subdirs": subdirs, "assets": cards,
            "asset_total": total, "kind_counts": counts, "limit": limit, "offset": offset,
            "direct_media": direct_media, "imported": bool(f),
            "folder": f and {**f, **saved_previews.folder_fields(f, registered_now=snapshot is not None), "tags_resolved": _resolve_folder(f),
                              "tagging_progress": tagging_state.progress(f, registered_now=snapshot is not None)},
            "volume_id": vid, "rel_path": rel}


@app.post("/api/scan/quick_import")
def api_quick_import(payload: dict = Body(...)):
    root = payload.get("root_path")
    if payload.get("volume_id"):
        mnt = volumes.resolve_mount(payload["volume_id"])
        if mnt is None:
            raise HTTPException(409, "硬盘离线")
        root = str(mnt / (payload.get("rel_path") or "").strip("/"))
    if not root or not Path(root).exists():
        raise HTTPException(400, "路径不存在")
    return scanner.quick_import(root, mode=payload.get("mode") or "quick")


@app.get("/api/dialog/folder")
def api_dialog_folder():
    return _choose_folder("选择文件夹")


@app.get("/api/dialog/export_folder")
def api_dialog_export_folder():
    return _choose_folder("选择导出目标文件夹")


@app.get("/api/dialog/lut_file")
def api_dialog_lut_file():
    try:
        path = osplat.choose_file("选择 .cube LUT 文件", ext=".cube", filter_name="LUT")
    except osplat.DialogCancelled as e:
        raise HTTPException(409, str(e))
    except osplat.DialogUnsupported as e:
        raise HTTPException(409, f"当前系统不支持系统选择：{e}")
    p = Path(path)
    if p.suffix.lower() != ".cube":
        raise HTTPException(400, "请选择 .cube 文件")
    return {"path": str(p), "name": p.stem}


def _choose_folder(prompt: str):
    try:
        return {"path": osplat.choose_folder(prompt)}
    except osplat.DialogCancelled as e:
        raise HTTPException(409, str(e))
    except osplat.DialogUnsupported as e:
        # 取消和“不支持系统对话框”必须能被前端区分：取消就安静结束，只有
        # 系统确实不支持时才回退到手动路径输入。
        raise HTTPException(501, f"当前系统不支持系统选择：{e}")


# ── Search / facets ─────────────────────────────────────────────────────
def _search_facets(payload: dict, base: dict | None = None) -> dict:
    """Merge the visible media selector into search facets.

    ``media`` stays outside the tag facet UI, but belongs in the same SQL
    candidate query so totals, pagination, semantic search and AI search all
    observe the exact same image/video boundary.
    """
    raw = base if base is not None else payload.get("facets")
    facets = dict(raw) if isinstance(raw, dict) else {}
    media = str(payload.get("media") or "all").strip().lower()
    if media not in {"all", "image", "video"}:
        raise HTTPException(400, "media 只支持 all / image / video")
    if media == "all":
        facets.pop("media", None)
    else:
        facets["media"] = [media]
    return facets


@app.post("/api/search")
def api_search(payload: dict = Body(default={})):
    facets = _search_facets(payload)
    if payload.get("hybrid"):
        result = semantic_service.hybrid_search(
            payload.get("q", ""), facets=facets, scope=payload.get("scope"),
            limit=1 if payload.get("facets_only") else int(payload.get("limit", 200)),
            offset=0 if payload.get("facets_only") else int(payload.get("offset", 0)),
            sort=payload.get("sort") or "default",
            with_facets=True if payload.get("facets_only") else payload.get("with_facets", True),
        )
        if payload.get("facets_only"):
            return {key: value for key, value in result.items() if key != "assets"}
        return result
    if payload.get("facets_only"):
        return S.search_facets(payload.get("q", ""), facets, payload.get("scope"))
    return S.search(
        query=payload.get("q", ""),
        facets=facets,
        scope=payload.get("scope"),
        limit=int(payload.get("limit", 200)),
        offset=int(payload.get("offset", 0)),
        sort=payload.get("sort") or "default",
        with_facets=payload.get("with_facets", True),
    )


@app.post("/api/search/selection")
def api_search_selection(payload: dict = Body(default={})):
    """Return the exact IDs matching a search, independent of loaded UI pages."""
    facets = _search_facets(payload)
    query = str(payload.get("q") or "").strip()
    scope = payload.get("scope")
    sort = payload.get("sort") or "default"
    if payload.get("hybrid") and query:
        result = semantic_service.hybrid_search(
            query, facets=facets, scope=scope, limit=1, sort=sort,
            with_facets=False, include_ids=True,
        )
        ids = result["asset_ids"]
    else:
        ids = S.ordered_ids(query, facets, scope)
        if sort not in ("", "default", "relevance"):
            ids = S._order(ids, sort)
    return {"asset_ids": ids, "total": len(ids)}


@app.post("/api/ai_search")
def api_ai_search(payload: dict = Body(...)):
    """把本次自然语言查询转换为可见标签和关键词，再执行只读搜索。

    不继承上一轮条件，不解析导出动作。范围只接受前端显式范围选择器传来的
    ``scope``，避免模型猜测或历史状态把结果悄悄限制在别处。
    """
    q = (payload.get("q") or "").strip()
    if not q:
        raise HTTPException(400, "说一句你要找什么")
    from app.scan import tagging as tagging_mod
    use_hybrid = bool(payload.get("hybrid"))
    search_fn = semantic_service.hybrid_search if use_hybrid else S.search
    scope_in = payload.get("scope")
    scope_q = None
    if isinstance(scope_in, dict) and scope_in.get("volume_id"):
        scope_q = {"volume_id": scope_in["volume_id"],
                   "rel_path": str(scope_in.get("rel_path") or "")}
    # 前台 AI 搜索必须在可感知的时间内结束；批量打标仍使用模型配置里的长超时。
    res = vision.parse_command(
        q, tagging_mod._tag_library(), config_for('search'), timeout=12,
    )
    if not res.get("ok"):
        # 降级：模型不可用不再 500/400，自动回退普通关键词搜索，前端按 degraded 提示
        out = search_fn(query=q, facets=_search_facets(payload, {}), scope=scope_q,
                        limit=int(payload.get("limit", 120)), sort=payload.get("sort") or "default",
                        with_facets=True)
        out["degraded"] = True
        out["degraded_reason"] = res.get("error") or "AI 解析失败"
        out["parsed"] = {"tag_ids": [], "tags": [], "keywords": q,
                         "note": "", "model": None}
        return out
    obj = res.get("json") or {}
    ids = []
    for nm in obj.get("tags") or []:
        t = TG.get_by_name(str(nm))
        if t and t["id"] not in ids:
            ids.append(t["id"])
    kw = str(obj.get("keywords") or "").strip()
    out = search_fn(query=kw, facets=_search_facets(
                        payload, {"tag": ids} if ids else {}),
                    scope=scope_q,
                    limit=int(payload.get("limit", 120)), sort=payload.get("sort") or "default",
                    with_facets=True)
    out["parsed"] = {"tag_ids": ids, "tags": [(TG.get(i) or {}).get("name") for i in ids],
                     "keywords": kw, "note": obj.get("note") or "",
                     "model": res.get("model")}
    return out


@app.get("/api/duplicates")
def api_duplicates(limit: int = Query(80), include_ignored: int = Query(0)):
    """完全重复素材（内容指纹相同）。多盘备份场景：同一条素材在几块盘上都有。"""
    conn = db.connect()
    limit = max(1, min(limit, 200))
    ignored = {r[0] for r in conn.execute("SELECT content_id FROM dup_ignores").fetchall()}
    groups = conn.execute(
        "SELECT content_id, COUNT(*) n FROM assets WHERE content_id IS NOT NULL AND content_id!='' "
        "GROUP BY content_id HAVING n>1 ORDER BY n DESC LIMIT ?", (limit + len(ignored),),
    ).fetchall()
    if include_ignored:
        groups = [g for g in groups if g["content_id"] in ignored][:limit]
    else:
        groups = [g for g in groups if g["content_id"] not in ignored][:limit]
    group_assets = {g['content_id']: A.find_by_content(g['content_id']) for g in groups}
    vols = volumes.registered_many(a['volume_id'] for rows in group_assets.values() for a in rows)
    out = []
    for g in groups:
        items = []
        for a in group_assets[g['content_id']]:
            vol = vols.get(a["volume_id"], {})
            items.append({"asset_id": a["asset_id"], "name": a["name"], "kind": a["kind"],
                          "thumb": a.get("thumb_path") or "", "size": a.get("size") or 0,
                          "score": a.get("score") or 0, "rel_path": a["rel_path"],
                          "volume": vol.get("display_name") or vol.get("name") or "",
                          "source_state": "unknown", "online": None})
        out.append({"content_id": g["content_id"], "count": g["n"], "items": items})
    no_fp = conn.execute("SELECT COUNT(*) FROM assets WHERE content_id IS NULL OR content_id=''").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    return {"groups": out, "no_fingerprint": no_fp, "total_assets": total,
            "ignored_count": len(ignored)}


@app.post("/api/duplicates/backfill")
def api_duplicates_backfill():
    return scanner.backfill_content_ids()


@app.post("/api/duplicates/ignore")
def api_duplicates_ignore(payload: dict = Body(...)):
    cid = (payload.get("content_id") or "").strip()
    if not cid:
        raise HTTPException(400, "content_id 为空")
    if payload.get("restore"):
        db.write(lambda conn: conn.execute("DELETE FROM dup_ignores WHERE content_id=?", (cid,)))
    else:
        db.write(lambda conn: conn.execute(
            "INSERT OR IGNORE INTO dup_ignores(content_id, created_at) VALUES (?,?)", (cid, db.now())))
    return {"ok": True}


@app.get("/api/facets")
def api_facets(volume_id: str = Query(None), rel_path: str = Query("")):
    scope = {"volume_id": volume_id, "rel_path": rel_path} if (volume_id or rel_path) else None
    return S.facets_for_scope(scope)


# ── Tags / categories ───────────────────────────────────────────────────
def _tags_backup(reason: str):
    """破坏性词表操作的统一前置：备份失败就不执行（宁可拒绝操作，不冒丢词风险）。"""
    try:
        tag_io.backup(reason)
    except OSError as exc:
        raise HTTPException(500, f"自动备份失败，操作已取消：{exc}")


@app.get("/api/tags")
def api_tags():
    tags = [_tag_with_refs(t) for t in TG.list_()]
    return {"categories": TG.list_categories(), "tags": tags, "grouped": _group_tags(tags)}


@app.get("/api/tags/export")
def api_tags_export(with_refs: int = Query(0)):
    """标签库导出（词表定义；不含素材打标关系——完整备份请复制 out/miying.sqlite）。
    with_refs=1 时打包参考图为 zip。"""
    import time as _t
    from urllib.parse import quote
    stamp = _t.strftime("%Y%m%d")
    if with_refs:
        cn = quote(f"觅影标签库-{stamp}.zip")
        return Response(tag_io.export_zip_bytes(), media_type="application/zip",
                        headers={"Content-Disposition":
                                 f"attachment; filename=miying-tags-{stamp}.zip; filename*=UTF-8''{cn}"})
    cn = quote(f"觅影标签库-{stamp}.json")
    return Response(tag_io.export_json_text(), media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition":
                             f"attachment; filename=miying-tags-{stamp}.json; filename*=UTF-8''{cn}"})


@app.post("/api/tags/import")
async def api_tags_import(request: Request, mode: str = Query("merge")):
    """标签库导入。merge（默认）：并入现有库，绝不删除；replace：备份后清空重建。
    请求体直接是 JSON 或 zip 的字节流（前端 file input 直传）。"""
    if mode not in ("merge", "replace"):
        raise HTTPException(400, "mode 只能是 merge 或 replace")
    if mode == "replace" and tasks.snapshot()["active"]:
        raise HTTPException(409, "有任务正在运行，请先取消全部任务再替换标签库")
    max_bytes = 50 * 1024 * 1024
    try:
        announced = int(request.headers.get("content-length") or 0)
    except ValueError:
        announced = 0
    if announced > max_bytes:
        raise HTTPException(413, "标签库导入文件不能超过 50 MB")
    raw_buf = bytearray()
    async for chunk in request.stream():
        raw_buf.extend(chunk)
        if len(raw_buf) > max_bytes:
            raise HTTPException(413, "标签库导入文件不能超过 50 MB")
    raw = bytes(raw_buf)
    if not raw:
        raise HTTPException(400, "空文件")
    try:
        result = tag_io.import_blob(raw, mode=mode)
        _audit("tags_import", mode=mode, bytes=len(raw))
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"自动备份失败，导入已取消：{exc}")


@app.post("/api/tags")
def api_tag_create(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "标签名不能为空")
    try:
        tag = TG.add(name, payload.get("category"), category_id=payload.get("category_id"),
                     aliases=payload.get("aliases"), note=payload.get("note"), ref_images=payload.get("ref_images"),
                     reuse_existing=False)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _tag_with_refs(tag)


@app.patch("/api/tag/{tid}")
def api_tag_update(tid: str, payload: dict = Body(...)):
    try:
        TG.update(tid, **payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    tag = TG.get(tid)
    if not tag:
        raise HTTPException(404, "标签不存在")
    return _tag_with_refs(tag)


@app.delete("/api/tag/{tid}")
def api_tag_delete(tid: str):
    old = TG.get(tid)
    _tags_backup("delete")
    TG.delete(tid)
    _audit("tag_delete", tag_id=tid, name=(old or {}).get("name"))
    return {"ok": True}


@app.post("/api/tag/{tid}/alias")
def api_tag_alias(tid: str, payload: dict = Body(...)):
    alias = str(payload.get("alias") or "").strip()
    if not alias:
        raise HTTPException(400, "别名不能为空")
    try:
        TG.add_alias(tid, alias)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _tag_with_refs(TG.get(tid))


@app.post("/api/tag/{tid}/merge")
def api_tag_merge(tid: str, payload: dict = Body(...)):
    target_id = payload.get("target_id")
    if not target_id:
        raise HTTPException(400, "目标标签为空")
    _tags_backup("merge")
    try:
        result = TG.merge(tid, target_id)
        _audit("tag_merge", source_id=tid, target_id=target_id)
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/tag_merge_suggestions")
def api_tag_merge_suggestions(status: str = Query("pending")):
    return {"suggestions": TM.list_(status=status)}


@app.post("/api/tag_merge_suggestions/generate")
def api_tag_merge_suggestions_generate(payload: dict = Body(default={})):
    tags = TG.list_(include_disabled=False)
    mode = (payload.get("mode") or "normal").strip().lower()
    from app.ai.connections import config_for
    try:
        cfg = config_for('search')
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if payload.get('model') and payload['model'] != cfg.model:
        raise HTTPException(400, '请在设置中选择搜索理解／标签整理使用的已保存模型')
    failed_batches = 0
    category = (payload.get("category") or "").strip()
    append = bool(payload.get("append"))
    if mode == "deep" and category:
        # 单类目模式：前端逐类目调用，实时显示进度；append=1 在已有 pending 上追加
        by_cat: dict[str, list[dict]] = {}
        for tag in tags:
            by_cat.setdefault(tag.get("category") or "未分类", []).append(tag)
        cat_tags = by_cat.get(category) or []
        if len(cat_tags) < 2:
            saved = {"ok": True, "count": 0} if append else TM.replace_pending([], model=None)
            return {**saved, "model": None, "mode": "deep", "category": category,
                    "calls": 0, "failed_batches": 0, "suggestions": TM.list_()}
        res = vision.suggest_tag_merges(cat_tags, cfg, model=cfg.model, max_suggestions=60)
        if not res.get("ok"):
            raise HTTPException(400, res.get("error") or "AI 整理失败")
        items = _resolve_tag_merge_suggestions(tags, (res.get("json") or {}).get("suggestions") or [],
                                               min_confidence=0.62, limit=60)
        saved = TM.append_pending(items, model=res.get("model")) if append \
            else TM.replace_pending(items, model=res.get("model"))
        return {**saved, "model": res.get("model"), "mode": "deep", "category": category,
                "calls": 1, "failed_batches": 0, "suggestions": TM.list_()}
    if mode == "deep":
        raw, model, calls = [], None, 0
        last_err = None
        by_cat: dict[str, list[dict]] = {}
        for tag in tags:
            by_cat.setdefault(tag.get("category") or "未分类", []).append(tag)
        for cat_tags in by_cat.values():
            if len(cat_tags) < 2:
                continue
            res = vision.suggest_tag_merges(cat_tags, cfg, model=cfg.model, max_suggestions=60)
            calls += 1
            model = res.get("model") or model
            if not res.get("ok"):
                # 单批失败跳过继续，不作废前面批次的结果
                failed_batches += 1
                last_err = res.get("error")
                continue
            raw.extend((res.get("json") or {}).get("suggestions") or [])
        if failed_batches and not raw:
            raise HTTPException(400, f"AI 整理失败（{failed_batches} 批全部出错）：{last_err or ''}")
        items = _resolve_tag_merge_suggestions(tags, raw, min_confidence=0.62, limit=160)
    else:
        res = vision.suggest_tag_merges(tags, cfg, model=cfg.model, max_suggestions=100)
        calls = 1
        model = res.get("model")
        if not res.get("ok"):
            raise HTTPException(400, res.get("error") or "AI 整理失败")
        items = _resolve_tag_merge_suggestions(tags, (res.get("json") or {}).get("suggestions") or [],
                                               min_confidence=0.7, limit=100)
    saved = TM.replace_pending(items, model=model)
    return {**saved, "model": model, "mode": "deep" if mode == "deep" else "normal",
            "calls": calls, "failed_batches": failed_batches, "suggestions": TM.list_()}


@app.post("/api/tag_merge_suggestion/{sid}/accept")
def api_tag_merge_suggestion_accept(sid: str):
    _tags_backup("merge")
    try:
        return TM.accept(sid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/tag_merge_suggestion/{sid}/reject")
def api_tag_merge_suggestion_reject(sid: str):
    try:
        return TM.reject(sid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/tag/{tid}/ref_asset")
def api_tag_ref_asset(tid: str, payload: dict = Body(...)):
    asset_id = str(payload.get("asset_id") or "").strip()
    if not asset_id:
        raise HTTPException(400, "参考素材不能为空")
    TG.set_ref_asset(tid, asset_id, payload.get("on", True))
    return _tag_with_refs(TG.get(tid))


@app.post("/api/tag/{tid}/ref_file")
def api_tag_ref_file(tid: str, payload: dict = Body(...)):
    raw_path = str(payload.get("path") or "").strip()
    if not raw_path:
        raise HTTPException(400, "参考图路径不能为空")
    src = Path(raw_path).expanduser()
    if src.suffix.lower() not in tag_io._REF_IMG_EXTS:
        raise HTTPException(400, "参考图只接受图片文件（jpg/png/webp/gif/bmp/heic）")
    if not _path_allowed(src):
        raise HTTPException(403, "该路径不在允许读取的范围（仅各硬盘/盘符和用户目录）")
    if not src.exists() or not src.is_file():
        raise HTTPException(400, "图片不存在")
    cfg = get_cfg()
    cfg.refimg_dir.mkdir(parents=True, exist_ok=True)
    dest = cfg.refimg_dir / f"{tid}_{src.name}"
    shutil.copy2(src, dest)
    TG.add_ref_file(tid, dest.name)
    return _tag_with_refs(TG.get(tid))


@app.post("/api/tag/{tid}/ref_remove")
def api_tag_ref_remove(tid: str, payload: dict = Body(...)):
    TG.remove_ref(tid, payload.get("ref") or payload)
    return _tag_with_refs(TG.get(tid))


@app.post("/api/categories")
def api_category_create(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "类目名称不能为空")
    cid = TG.ensure_category(name, payload.get("color"))
    return {"category": next(c for c in TG.list_categories() if c["id"] == cid)}


@app.post("/api/categories/reorder")
def api_category_reorder(payload: dict = Body(...)):
    ids = payload.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "类目顺序为空")
    current = TG.list_categories()
    known = {c["id"] for c in current}
    ids = [str(x) for x in ids if str(x) in known]
    ids += [c["id"] for c in current if c["id"] not in ids]
    for i, cid in enumerate(ids):
        TG.update_category(cid, ord=i)
    return {"ok": True, "categories": TG.list_categories()}


@app.patch("/api/category/{cid}")
def api_category_update(cid: str, payload: dict = Body(...)):
    TG.update_category(cid, **payload)
    return {"category": next((c for c in TG.list_categories() if c["id"] == cid), None)}


@app.delete("/api/category/{cid}")
def api_category_delete(cid: str):
    TG.delete_category(cid)
    return {"ok": True, "categories": TG.list_categories()}


# ── Assets / folders ────────────────────────────────────────────────────
@app.get("/api/asset/{aid}")
def api_asset(aid: str):
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    return _asset_detail(a)


@app.post("/api/asset/{aid}/tags")
def api_asset_add_tags(aid: str, payload: dict = Body(...)):
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    tag_ids = _ensure_tag_ids(payload)
    for tid in tag_ids:
        A.add_own(aid, tid)
    inheritance.recompute(aid)
    return _asset_detail(A.get(aid))


@app.delete("/api/asset/{aid}/tag/{tid}")
def api_asset_remove_tag(aid: str, tid: str):
    if not A.get(aid):
        raise HTTPException(404, "素材不存在")
    A.remove_own(aid, tid)
    A.exclude(aid, tid)
    inheritance.recompute(aid)
    return {"ok": True}


@app.post("/api/asset/{aid}/desc")
def api_asset_desc(aid: str, payload: dict = Body(...)):
    desc = payload.get("desc_ai")
    if payload.get("manual", True) and desc is not None and not str(desc).strip():
        # 手动清空 = 解除锁定交还 AI（重新打标可再写）；非空手动保存则锁定防 AI 覆盖
        A.set_fields(aid, desc_ai="", desc_locked=0)
        if payload.get("note") is not None:
            A.set_description(aid, note=payload.get("note"))
    else:
        A.set_description(aid, desc_ai=desc, note=payload.get("note"), manual=payload.get("manual", True))
    inheritance.recompute(aid)
    return {"ok": True}


@app.post("/api/asset/{aid}/score")
def api_asset_score(aid: str, payload: dict = Body(...)):
    A.set_fields(aid, score=int(payload.get("score", 0)))
    inheritance.recompute(aid)
    return {"ok": True}


@app.post("/api/asset/{aid}/lock")
def api_asset_lock(aid: str, payload: dict = Body(...)):
    A.set_fields(aid, locked=1 if payload.get("locked") else 0)
    return {"ok": True}


@app.post("/api/asset/{aid}/fine_tag")
def api_asset_fine(aid: str):
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    return scanner.organize_assets([aid], reanalyze=True)


def _render_frame(a: dict, src: Path, dest: Path,
                  ts: float | None = None, preset: str = "original") -> bool:
    """按缩略图同款逻辑抽代表帧（含 LUT），单张下载/批量 zip/大图导帧共用。
    ts=None → 用 rep_ts（封面帧）；给了 ts（大图里暂停的那一刻）→ 抽那一帧。
    preset="jpg4k" → 长边 ≤3840 的 JPG（喂 AI 直接用）。"""
    eff_lut = thumbnails.effective_lut(a)
    lut_filter = thumbnails.lut_filter_for(eff_lut)
    facts = a.get("facts") or {}
    if a["kind"] in ("video", "film", "red"):
        if ts is None:
            ts = facts.get("export_ts")
    else:
        ts = None
    if preset == "jpg4k":
        return frames.export_jpg_capped(src, a["kind"], lut_filter, dest, ts=ts)
    return frames.extract_fullres(src, a["kind"], lut_filter, dest, ts=ts)


def _frame_preset(value: object) -> str:
    """下载接口只接受明确的两种帧规格，避免拼写错误静默退回超大原图。"""
    preset = str(value or "original").strip().lower()
    if preset not in {"jpg4k", "original"}:
        raise HTTPException(400, "图片规格无效，只支持 jpg4k 或 original")
    return preset


def _unique_path(folder: Path, name: str) -> Path:
    """目标已存在则自动加 _1/_2… 后缀，绝不覆盖用户桌面上的文件。"""
    dst = folder / name
    if not dst.exists():
        return dst
    stem, suf = dst.stem, dst.suffix
    i = 1
    while True:
        cand = folder / f"{stem}_{i}{suf}"
        if not cand.exists():
            return cand
        i += 1


@app.get("/api/asset/{aid}/download")
def api_asset_download(aid: str, to: str = Query(""),
                       ts: float | None = Query(None), preset: str = Query("original")):
    """单张帧下载。默认代表帧（rep_ts）流式下载；to=desktop → 直接写到桌面，
    免掉窗口壳每次弹「另存为」。ts= 大图里暂停的时间点（导出这一帧）；
    preset=jpg4k → ≤4K 的 JPG。"""
    preset = _frame_preset(preset)
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    src = volumes.abspath(a)
    if src is None or not src.exists():
        raise HTTPException(409, "原文件离线或已删除")
    stem = Path(a["name"]).stem
    fname = f"{stem}_{ts:.2f}s.jpg" if ts is not None else f"{stem}.jpg"
    if to == "desktop":
        folder = osplat.desktop_dir()
        folder.mkdir(parents=True, exist_ok=True)
        dest = _unique_path(folder, fname)
        if not _render_frame(a, src, dest, ts=ts, preset=preset):
            raise HTTPException(500, "抽帧生成失败")
        return {"ok": True, "path": str(dest), "filename": dest.name}
    cfg = get_cfg()
    out_dir = cfg.out_dir / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{aid}_frame.jpg"
    if not _render_frame(a, src, dest, ts=ts, preset=preset):
        raise HTTPException(500, "抽帧下载生成失败")
    return FileResponse(
        str(dest),
        filename=fname,
        media_type="image/jpeg",
        background=BackgroundTask(lambda p=dest: p.exists() and p.unlink()),
    )


@app.post("/api/assets/download_zip")
def api_assets_download_zip(payload: dict = Body(...)):
    """批量下载代表帧（≤40 个，同步生成；更多请走导出队列）。
    默认打 zip 流式下载（浏览器/手机）；payload.to=desktop → 直接在桌面建一个
    「觅影帧_时间戳」文件夹放散帧（不用解压，拖进 AI/剪辑就能用）。
    payload.preset 可选 jpg4k / original；工具栏会明确传 jpg4k。"""
    import time as _time
    import zipfile
    preset = _frame_preset(payload.get("preset", "original"))
    ids = _expand_asset_targets(payload)
    if not ids:
        raise HTTPException(400, "没有选中素材（未导入的文件夹请先快扫）")
    if len(ids) > 40:
        raise HTTPException(400, f"共 {len(ids)} 个素材，一次最多 40 帧；更多请用「导出 → 图片/帧」")
    if payload.get("to") == "desktop":
        desk = osplat.desktop_dir()
        desk.mkdir(parents=True, exist_ok=True)
        folder = _unique_path(desk, f"觅影帧_{_time.strftime('%Y%m%d_%H%M%S')}")
        folder.mkdir(parents=True, exist_ok=True)
        done = failed = 0
        for aid in ids:
            a = A.get(aid)
            src = volumes.abspath(a) if a else None
            if not a or src is None or not src.exists():
                failed += 1
                continue
            dest = _unique_path(folder, f"{Path(a['name']).stem}.jpg")
            if _render_frame(a, src, dest, preset=preset):
                done += 1
            else:
                failed += 1
        if not done:
            try:
                folder.rmdir()
            except OSError:
                pass
            raise HTTPException(500, "全部素材抽帧失败（离线或不可解码）")
        return {"ok": True, "path": str(folder), "filename": folder.name,
                "done": done, "failed": failed}
    cfg = get_cfg()
    out_dir = cfg.out_dir / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    zpath = out_dir / f"觅影帧_{_time.strftime('%Y%m%d_%H%M%S')}.zip"
    used, done, failed = set(), 0, 0
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for aid in ids:
            a = A.get(aid)
            src = volumes.abspath(a) if a else None
            if not a or src is None or not src.exists():
                failed += 1
                continue
            tmp = out_dir / f"{aid}_frame.jpg"
            if not _render_frame(a, src, tmp, preset=preset):
                failed += 1
                continue
            stem = Path(a["name"]).stem
            arc, i = f"{stem}.jpg", 1
            while arc in used:
                arc = f"{stem}_{i}.jpg"
                i += 1
            used.add(arc)
            zf.write(tmp, arc)
            done += 1
            try:
                tmp.unlink()
            except OSError:
                pass
    if not done:
        try:
            zpath.unlink()
        except OSError:
            pass
        raise HTTPException(500, "全部素材抽帧失败（离线或不可解码）")
    return FileResponse(
        str(zpath),
        filename=zpath.name,
        media_type="application/zip",
        headers={"X-Frames-Done": str(done), "X-Frames-Failed": str(failed)},
        background=BackgroundTask(lambda p=zpath: p.exists() and p.unlink()),
    )


def _clear_candidates(aid: str):
    """删掉一条素材的换帧候选图（选定/取消/重开前都清，零残留）。"""
    d = _CAND_DIR / aid
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    from app.media.previews import release
    release(f'candidates-{aid}', purge=True)


@app.get("/api/asset/{aid}/frame_candidates")
def api_frame_candidates(aid: str, n: int = 12):
    """换一帧：沿整段时长均匀抽 n 张候选帧（套同款生效 LUT、缩略图尺寸），按时间排序返回。
    候选图写在隔离的 out/cand/<aid>/ 下，由 /cand 静态路由临时托管，不与正式缩略图/孤儿清理相干。"""
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    if a["kind"] not in ("video", "film", "red"):
        raise HTTPException(400, "只有视频可以换帧")
    src = volumes.abspath(a)
    if src is None or not src.exists():
        raise HTTPException(409, "原文件离线或已删除")
    facts = a.get("facts") or {}
    dur = facts.get("duration") or frames.video_duration(src)
    if not dur or dur <= 0:
        raise HTTPException(409, "读不到视频时长，换帧不可用")
    n = max(3, min(int(n), 24))
    _clear_candidates(aid)
    cands = []
    for i in range(n):
        ts = round(float(dur) * (i + 1) / (n + 1), 3)
        cands.append({"ts": ts, "url": f"/api/asset/{aid}/preview?ts={ts}&px=480&session_id=candidates-{aid}"})
    return {"ok": True, "candidates": cands, "current_ts": facts.get("rep_ts"),
            "duration": round(float(dur), 3)}


@app.post("/api/asset/{aid}/reframe")
def api_asset_reframe(aid: str, payload: dict = Body(...)):
    """选定某个候选帧：写回 rep_ts、按生效 LUT 重生成缩略图，并清掉候选。下游下载/导出自动跟随。"""
    try:
        res = thumbnails.set_rep_frame(aid, payload.get("ts"))
    finally:
        _clear_candidates(aid)   # 无论成败都清候选，零残留
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "换帧失败")
    a = A.get(aid)
    return {**res, "thumb_v": _thumb_version(a) if a else 0,
            "tagging_state": tagging_state.state(a) if a else 'pending'}


@app.post("/api/asset/{aid}/frame_candidates/clear")
def api_frame_candidates_clear(aid: str):
    """取消换帧：丢弃候选图。"""
    _clear_candidates(aid)
    return {"ok": True}


# ── 视频预览：原片流媒体 / 服务端逐帧 ──────────────────────────────────
@app.get("/api/asset/{aid}/media")
def api_asset_media(aid: str):
    """大图预览的原片流媒体：FileResponse 自带 Range（拖进度条要 206）。
    只服务已登记素材；全程只读。浏览器解不了的格式由前端自动切到 frame_at 模式。"""
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    src = volumes.abspath(a)
    if src is None or not src.exists():
        raise HTTPException(409, "原文件离线或已删除")
    import mimetypes
    mt = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    return FileResponse(
        str(src), media_type=mt,
        headers={"Cache-Control": "private, no-transform", "Accept-Ranges": "bytes"},
    )


@app.get("/api/asset/{aid}/playback")
def api_asset_playback(aid: str):
    """Return a read-only direct-play plan; opening a clip never starts transcoding."""
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    if a.get("kind") not in ("video", "film", "red"):
        raise HTTPException(400, "只有视频可以播放")
    src = volumes.abspath(a)
    if src is None or not src.exists():
        raise HTTPException(409, "原文件离线或已删除")
    if src.suffix.lower() in {".r3d", ".mxf", ".braw", ".ari"}:
        return {"mode": "scrub", "status": "ready", "reason": "browser_unsupported"}
    return {
        "mode": "original", "status": "ready", "reason": "direct",
        "url": f"/api/asset/{aid}/media",
    }


@app.get("/api/asset/{aid}/frame_at")
async def api_asset_frame_at(aid: str, request: Request, ts: float = Query(...), px: int = Query(1280), session_id: str = ''):
    # All native-incompatible playback shares the same bounded decoder/cache.
    from app.routers.previews import preview
    a = A.get(aid)
    if not a:
        raise HTTPException(404, '素材不存在')
    if a['kind'] not in {'video', 'film', 'red'}:
        raise HTTPException(400, '只有视频可以逐帧预览')
    return await preview(aid, request, ts=ts, px=px, session_id=session_id, apply_lut=True)


@app.post("/api/asset/{aid}/reveal")
def api_asset_reveal(aid: str):
    """在文件管理器中显示原文件（mac: Finder / Windows: 资源管理器）。"""
    a = A.get(aid)
    if not a:
        raise HTTPException(404, "素材不存在")
    src = volumes.abspath(a)
    if src is None or not src.exists():
        raise HTTPException(409, "原文件离线或已删除")
    try:
        osplat.reveal(src)
    except osplat.DialogUnsupported as e:
        raise HTTPException(409, str(e))
    except (subprocess.SubprocessError, OSError) as e:
        raise HTTPException(500, str(e))
    return {"ok": True}


@app.get("/api/folder/{fid}")
def api_folder(fid: str):
    f = folders.get(fid)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    return {**f, **saved_previews.folder_fields(f), "tags_resolved": _resolve_folder(f), "tagging_progress": tagging_state.progress(f)}


@app.post("/api/folder/{fid}/tags")
def api_folder_tags(fid: str, payload: dict = Body(...)):
    f = folders.get(fid)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    tag_ids = _ensure_tag_ids(payload)
    folders.add_tags(fid, tag_ids)
    inheritance.recompute_subtree(f["volume_id"], f["rel_path"])
    return api_folder(fid)


@app.delete("/api/folder/{fid}/tag/{tid}")
def api_folder_remove_tag(fid: str, tid: str):
    f = folders.get(fid)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    folders.remove_tags(fid, [tid])
    inheritance.recompute_subtree(f["volume_id"], f["rel_path"])
    return {"ok": True}


@app.delete("/api/folder/{fid}/common_tag/{tid}")
def api_folder_remove_common_tag(fid: str, tid: str):
    f = folders.get(fid)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    folders.remove_tags(fid, [tid])
    for aid in _asset_ids_under_folder(f):
        A.remove_own(aid, tid)
        A.exclude(aid, tid)
    inheritance.recompute_subtree(f["volume_id"], f["rel_path"])
    return {"ok": True}


@app.post("/api/folder/{fid}/fine_tag")
def api_folder_fine(fid: str):
    f = folders.get(fid)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    return scanner.organize_assets(_asset_ids_under_folder(f), reanalyze=True)


@app.post("/api/folder/{fid}/fill_thumbs")
def api_folder_fill(fid: str, payload: dict = Body(default={})):
    f = folders.get(fid)
    if not f:
        raise HTTPException(404, "文件夹不存在")
    return scanner.fill_thumbs(f["volume_id"], f["rel_path"], mode=payload.get("mode", "fill"))


@app.post("/api/folder/{fid}/hide")
def api_folder_hide(fid: str, payload: dict = Body(default={})):
    try:
        return semantic_service.set_folder_hidden(
            fid, bool(payload.get("hidden", True)),
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/path/hide")
def api_path_hide(payload: dict = Body(...)):
    path = payload.get("path")
    if not path:
        raise HTTPException(400, "路径为空")
    info = volumes.identify(path)
    fid = folders.ensure(info["volume_id"], info["rel_path"])
    result = semantic_service.set_folder_hidden(
        fid, bool(payload.get("hidden", True)),
    )
    return {**result, "folder_id": fid}


@app.get("/api/hidden")
def api_hidden():
    rows = db.connect().execute(
        "SELECT f.*, v.last_mount AS recorded_mount FROM folders f "
        "LEFT JOIN volumes v ON v.volume_id=f.volume_id "
        "WHERE f.hidden=1 ORDER BY f.updated_at DESC, f.name"
    ).fetchall()
    items = []
    for r in rows:
        f = folders._row(r)
        # Settings only lists saved records. Probing/remounting offline disks here
        # can block every settings panel, and is not proof needed for a file action.
        recorded_mount = f.pop("recorded_mount", None)
        path = str(Path(recorded_mount) / f["rel_path"]) if recorded_mount else None
        items.append({**f, "path": path, "path_state": "recorded", "online": None})
    return {"folders": items}


@app.post("/api/hidden/{fid}/restore")
def api_hidden_restore(fid: str):
    try:
        return semantic_service.set_folder_hidden(fid, False)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/apply")
def api_apply(payload: dict = Body(...)):
    targets = payload.get("targets", [])
    op = payload.get("op")
    if not targets:
        raise HTTPException(400, "没有选中对象")
    tag_ids = _ensure_tag_ids(payload) if op in ("add_tags", "remove_tags") else []
    changed_assets, changed_subtrees, scans, full_scans, cleanup_scopes, fine_assets, thumb_assets = set(), set(), [], [], [], [], []
    organize_scans: list[tuple[str, bool]] = []
    organize_assets: list[str] = []
    sync_scans: list[str] = []
    deleted = 0
    clear_assets: list[str] = []
    clear_folder_scopes: list[tuple[str, str]] = []
    cover_repair_folders: set[str] = set()
    for tgt in targets:
        typ = tgt.get("type")
        if typ == "path":
            if op == "scan":
                scans.append(tgt["path"])
            elif op == "full_scan":
                full_scans.append(tgt["path"])
            elif op == "organize":
                organize_scans.append((tgt["path"], bool(payload.get("reanalyze"))))
            elif op == "hide":
                info = volumes.identify(tgt["path"])
                fid = folders.ensure(info["volume_id"], info["rel_path"])
                semantic_service.set_folder_hidden(fid, True)
            elif op == "add_tags":
                info = volumes.identify(tgt["path"])
                scanner.ensure_current_folder(info["volume_id"], info["rel_path"])
                fid = folders.ensure(info["volume_id"], info["rel_path"])
                folders.add_tags(fid, tag_ids)
                changed_subtrees.add((info["volume_id"], info["rel_path"]))
            elif op == "remove_tags":
                info = volumes.identify(tgt["path"])
                fid = folders.ensure(info["volume_id"], info["rel_path"])
                folders.remove_tags(fid, tag_ids)
                changed_subtrees.add((info["volume_id"], info["rel_path"]))
            elif op == "cleanup":
                info = volumes.identify(tgt["path"])
                cleanup_scopes.append((info["volume_id"], info["rel_path"]))
            elif op == "sync":
                # 同步=双向对账：先登记新增、准备封面并补打未完成项，再清理丢失。
                # 任务同队列串行，扫描在前保证 搬家/改名识别 先于清理执行，标签不丢。
                info = volumes.identify(tgt["path"])
                sync_scans.append(tgt["path"])
                cleanup_scopes.append((info["volume_id"], info["rel_path"]))
            elif op == "clear_tagging":
                # 路径形态的目标（如根视图的盘卡片）也要能清，否则静默跳过
                info = volumes.peek(tgt["path"])
                pf = folders.get_by_path(info["volume_id"], info["rel_path"])
                if pf:
                    clear_assets += _asset_ids_under_folder(pf)
                    clear_folder_scopes.append((pf["volume_id"], pf["rel_path"]))
            continue
        if typ == "folder":
            f = folders.get(tgt.get("id"))
            if not f:
                continue
            scoped_assets = _asset_ids_under_folder(f)
            if op == "scan":
                mnt = volumes.resolve_mount(f["volume_id"])
                if mnt:
                    scans.append(str(mnt / f["rel_path"]))
            elif op == "full_scan":
                mnt = volumes.resolve_mount(f["volume_id"])
                if mnt:
                    full_scans.append(str(mnt / f["rel_path"]))
            elif op == "organize":
                mnt = volumes.resolve_mount(f["volume_id"])
                if mnt:
                    organize_scans.append((
                        str(mnt / f["rel_path"]), bool(payload.get("reanalyze")),
                    ))
            elif op == "fine":
                _all = _asset_ids_under_folder(f, unlocked_only=True)
                fine_assets += _all
            elif op == "thumbs":
                thumb_assets += _asset_ids_under_folder(f, kinds=fmod.THUMBABLE_KINDS)
            elif op == "add_tags":
                folders.add_tags(f["folder_id"], tag_ids)
                changed_subtrees.add((f["volume_id"], f["rel_path"]))
            elif op == "remove_tags":
                folders.remove_tags(f["folder_id"], tag_ids)
                changed_subtrees.add((f["volume_id"], f["rel_path"]))
            elif op == "lock":
                for aid in scoped_assets:
                    A.set_fields(aid, locked=1 if payload.get("locked", True) else 0)
            elif op == "score":
                score = max(0, min(5, int(payload.get("score", 0))))
                for aid in scoped_assets:
                    A.set_fields(aid, score=score)
            elif op == "hide":
                semantic_service.set_folder_hidden(f["folder_id"], True)
            elif op == "delete_records":
                for aid in scoped_assets:
                    fid = _delete_asset_record(aid)
                    if fid:
                        cover_repair_folders.add(fid)
                    deleted += 1
            elif op == "clear_tagging":
                clear_assets += scoped_assets
                clear_folder_scopes.append((f["volume_id"], f["rel_path"]))
            elif op == "set_lut":
                lut = payload.get("lut")
                # 文件夹“直出”必须作为显式覆盖保留下来，否则会再次落到
                # DJI SRT / Sony / RED 的自动 LUT。
                folders.set_lut(f["folder_id"], None if lut in ("", "继承", None) else lut)
                changed_subtrees.add((f["volume_id"], f["rel_path"]))
                thumb_assets += _asset_ids_under_folder(f, kinds=fmod.THUMBABLE_KINDS)
            elif op == "cleanup":
                cleanup_scopes.append((f["volume_id"], f["rel_path"]))
            elif op == "sync":
                mnt = volumes.resolve_mount(f["volume_id"])
                if mnt:   # 盘离线：不扫描；cleanup_scope 自己也会拒绝（绝不判删除）
                    sync_scans.append(str(mnt / f["rel_path"]))
                cleanup_scopes.append((f["volume_id"], f["rel_path"]))
            continue
        if typ == "asset":
            aid = tgt.get("id")
            a = A.get(aid)
            if not a:
                continue
            if op == "add_tags":
                for tid in tag_ids:
                    A.add_own(aid, tid)
                changed_assets.add(aid)
            elif op == "remove_tags":
                for tid in tag_ids:
                    A.remove_own(aid, tid); A.exclude(aid, tid)
                changed_assets.add(aid)
            elif op == "fine":
                fine_assets.append(aid)
            elif op == "organize":
                organize_assets.append(aid)
            elif op == "thumbs":
                if a.get("kind") in fmod.THUMBABLE_KINDS:
                    thumb_assets.append(aid)
            elif op == "lock":
                A.set_fields(aid, locked=1 if payload.get("locked", True) else 0)
            elif op == "score":
                A.set_fields(aid, score=max(0, min(5, int(payload.get("score", 0)))))
            elif op == "ignore":
                A.set_fields(aid, status="ignored")
                changed_assets.add(aid)
            elif op == "clear_tagging":
                clear_assets.append(aid)
            elif op == "delete_records":
                fid = _delete_asset_record(aid)
                if fid:
                    cover_repair_folders.add(fid)
                deleted += 1
            elif op == "set_lut":
                lut = payload.get("lut")
                A.set_lut(aid, None if lut in ("", "继承", None) else lut)
                changed_assets.add(aid)
                if a.get("kind") in fmod.THUMBABLE_KINDS:
                    thumb_assets.append(aid)
    cleared = locked_skipped = folder_tags_cleared = 0
    if clear_assets or clear_folder_scopes:
        with_thumbs = bool(payload.get("with_thumbs"))
        done_ids = []
        for aid in dict.fromkeys(clear_assets):
            before = A.get(aid) if with_thumbs and not clear_folder_scopes else None
            res = _clear_tagging(aid, with_thumbs)
            if res is True:
                done_ids.append(aid)
                cleared += 1
                if before and before.get("folder_id"):
                    cover_repair_folders.add(before["folder_id"])
            elif res is False:
                locked_skipped += 1
        # 清文件夹时，连文件夹层挂的标签（继承来源）一起清——否则下级素材的
        # effective 里仍带着继承标签，看起来"没清干净"
        for vol, rel in clear_folder_scopes:
            fids = folders.descendants_ids(vol, rel)
            for ch in db.chunks(fids):
                qs = ",".join("?" * len(ch))

                def _w(conn, _ch=ch, _qs=qs):
                    n = conn.execute(f"DELETE FROM folder_tags WHERE folder_id IN ({_qs})", _ch).rowcount
                    if with_thumbs:
                        # 范围内文件夹的封面缩略图刚被删，存档的 cover_thumb 一并清掉
                        conn.execute(f"UPDATE folders SET cover_thumb='' WHERE folder_id IN ({_qs})", _ch)
                    return n
                folder_tags_cleared += db.write(_w) or 0
        # 子树重算覆盖文件夹目标（含锁定素材的继承变化）；单选素材目标单独补算
        scoped = set()
        for vol, rel in dict.fromkeys(clear_folder_scopes):
            inheritance.recompute_subtree(vol, rel)
            scoped.update(_asset_ids_under_folder({"volume_id": vol, "rel_path": rel}))
            if with_thumbs:
                root_folder = folders.get_by_path(vol, rel)
                if root_folder:
                    cover_repair_folders.add(root_folder["folder_id"])
        inheritance.recompute_many([a for a in done_ids if a not in scoped])
    for vol, rel in changed_subtrees:
        inheritance.recompute_subtree(vol, rel)
    inheritance.recompute_many(changed_assets)
    if cover_repair_folders:
        scanner.repair_folder_covers(cover_repair_folders, include_ancestors=True)
    for path in scans:
        scanner.quick_import(path, mode="quick")
    for path in full_scans:
        scanner.quick_import(path, mode="full")
    organize_results = []
    for path, reanalyze in organize_scans:
        organize_results.append(scanner.quick_import(
            path, mode="full", title=f"打标 {Path(path).name or path}",
            reanalyze=reanalyze,
        ))
    for path in sync_scans:
        # 扫描任务必须先于清理任务创建（index 队列按创建顺序串行执行）
        scanner.quick_import(path, mode="full", title=f"同步 {Path(path).name or path}")
    cleanup_tasks = []
    for vol, rel in cleanup_scopes:
        cleanup_tasks.append(scanner.cleanup_scope(vol, rel))
    thumb_task = None
    if op == "set_lut":
        thumb_assets = _existing_offline_preview_ids(thumb_assets)
    if thumb_assets:
        thumb_task = saved_previews.queue(list(dict.fromkeys(thumb_assets)),
                    mode='regenerate' if op == 'set_lut' else payload.get('mode', 'fill'))['task_id']
    organized_assets = None
    if organize_assets:
        organized_assets = scanner.organize_assets(
            organize_assets, reanalyze=bool(payload.get("reanalyze")),
        )
    out = {"ok": True, "scanned": len(scans), "deleted": deleted, "thumb_task": thumb_task,
           "cleared": cleared, "locked_skipped": locked_skipped,
           "folder_tags_cleared": folder_tags_cleared}
    if organize_results or organized_assets:
        out["organized"] = {
            "folders": len(organize_results),
            "assets": organized_assets,
            "reanalyze": bool(payload.get("reanalyze")),
        }
    if fine_assets:
        fine_assets = list(dict.fromkeys(fine_assets))
        out["fine"] = scanner.organize_assets(fine_assets, reanalyze=True)
    if full_scans:
        out["full_scan"] = len(full_scans)
    if sync_scans:
        out["synced"] = len(sync_scans)
    if cleanup_tasks:
        out["cleanup"] = cleanup_tasks
    return out


# ── Review suggestions ─────────────────────────────────────────────────
@app.get("/api/candidates")
def api_candidates(status: str = Query("pending")):
    items = C.list_(status=status)
    for c in items:
        c["samples"] = _candidate_samples(c)
        c["folders_n"] = len(c["hits"].get("folders", []))
        c["assets_n"] = len(c["hits"].get("assets", []))
    watching = C.list_watching(30)
    need = lambda c: 2 if (c.get("category") in TG.PLACE_CATS) else 3   # 地点 2 次，其他 3 次
    return {"candidates": items, "counts": C.counts(), "categories": TG.list_categories(),
            "watching": {"count": C.watching_count(),
                         "items": [{"term": c["term"], "hits": c["hit_count"], "need": need(c)} for c in watching]}}


@app.post("/api/candidates/clear_watching")
def api_candidates_clear_watching():
    C.clear_watching()
    return {"ok": True}


@app.get("/api/tags/lowuse")
def api_tags_lowuse(max_uses: int = Query(2)):
    """低频标签瘦身候选：使用次数 ≤ max_uses，排除 固定词表/置顶/有卡片（别名/备注/参考图）的标签。"""
    conn = db.connect()
    max_uses = max(0, min(int(max_uses), 50))
    eff = {r["value"]: r["n"] for r in conn.execute(
        "SELECT value, COUNT(DISTINCT asset_id) n FROM asset_effective WHERE field='tag' GROUP BY value").fetchall()}
    fol = {r["tag_id"]: r["n"] for r in conn.execute(
        "SELECT tag_id, COUNT(*) n FROM folder_tags GROUP BY tag_id").fetchall()}
    core = TG.core_vocabulary_terms()
    items = []
    for t in TG.list_():
        if t.get("pinned") or t.get("has_card"):
            continue
        if TG.normalize_term(t["name"]) in core:
            continue
        uses = eff.get(t["id"], 0) + fol.get(t["id"], 0)
        if uses <= max_uses:
            items.append({"id": t["id"], "name": t["name"], "category": t["category"],
                          "color": t["color"], "uses": uses})
    items.sort(key=lambda x: (x["uses"], x["category"], x["name"]))
    return {"tags": items, "max_uses": max_uses}


@app.post("/api/tags/prune")
def api_tags_prune(payload: dict = Body(...)):
    """批量删除低频标签（存量治理）。固定词表双保险不可删；只动觅影库记录。"""
    ids = [x for x in (payload.get("tag_ids") or []) if x]
    if not ids:
        raise HTTPException(400, "没有选中标签")
    _tags_backup("prune")
    core = TG.core_vocabulary_terms()
    deleted = 0
    for tid in ids:
        t = TG.get(tid)
        if not t or TG.normalize_term(t["name"]) in core:
            continue
        TG.delete(tid)
        deleted += 1
    _audit("tags_prune", requested=len(ids), deleted=deleted)
    return {"ok": True, "deleted": deleted}


@app.post("/api/candidate/{cid}/confirm")
def api_candidate_confirm(cid: str, payload: dict = Body(default={})):
    return C.confirm(cid, category=payload.get("category"))


@app.post("/api/candidate/{cid}/merge")
def api_candidate_merge(cid: str, payload: dict = Body(...)):
    target_id = payload.get("target_id")
    if not target_id:
        raise HTTPException(400, "目标标签为空")
    res = C.merge_into_tag(cid, target_id)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "合并失败")
    return res


@app.post("/api/candidate/{cid}/ignore")
def api_candidate_ignore(cid: str):
    C.reject(cid)
    return {"ok": True}


@app.post("/api/candidates/reject_all")
def api_candidate_reject_all():
    C.reject_all()
    return {"ok": True}


@app.post("/api/candidates/confirm_all")
def api_candidate_confirm_all():
    return C.confirm_all()


@app.get("/api/featured")
def api_featured(limit: int = Query(120), offset: int = Query(0)):
    limit = max(1, min(limit, 500))
    offset = max(0, int(offset))
    conn = db.connect()
    total = int(conn.execute("SELECT COUNT(*) FROM assets WHERE score>0").fetchone()[0])
    ids = [r[0] for r in db.connect().execute(
        "SELECT asset_id FROM assets WHERE score>0 ORDER BY score DESC, updated_at DESC, mtime DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()]
    return {"assets": S._hydrate(ids), "total": total, "limit": limit, "offset": offset}


# ── Tasks / settings / export ───────────────────────────────────────────
@app.get("/api/tasks")
def api_tasks():
    snap = tasks.snapshot()
    snap["pending_candidates"] = C.counts()["total"]
    for t in snap.get("tasks", []):
        t["current_label"] = _task_current_label(t.get("current") or "")
    return snap


@app.get("/api/task/{tid}")
def api_task_detail(tid: str):
    result = tasks.detail(tid)
    if result is None:
        raise HTTPException(404, "任务不存在")
    export_id = (result.get("params") or {}).get("export_id")
    if export_id:
        result["export"] = export.export_record(export_id)
    return result


@app.post("/api/tasks/pause_ai")
def api_pause_ai():
    tasks.pause_ai(); return {"ok": True}


@app.post("/api/tasks/resume_ai")
def api_resume_ai():
    tasks.resume_ai(); return {"ok": True}


@app.post("/api/tasks/cancel_all")
def api_cancel_all():
    for t in tasks.snapshot()["tasks"]:
        tasks.cancel_task(t["task_id"])
    return {"ok": True}


@app.post("/api/task/{tid}/{action}")
def api_task_action(tid: str, action: str):
    if action == "dismiss":
        if not tasks.dismiss_task_result(tid):
            raise HTTPException(409, "这条异常不存在、已关闭或仍在运行")
        return {"ok": True}
    handler = {"pause": tasks.pause_task, "resume": tasks.resume_task, "cancel": tasks.cancel_task}.get(action)
    if handler is None:
        raise HTTPException(400, "任务操作只支持 pause / resume / cancel / dismiss")
    if handler(tid) is False:
        raise HTTPException(409, "任务状态已变化，或后台尚未退出；请刷新后重试")
    return {"ok": True}


def _lan_addresses() -> list[str]:
    """本机的私网 IPv4 地址（给手机访问地址用）。"""
    ips: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if _PRIVATE_HOST_RE.match(ip))


def _configured_port() -> int:
    """启动器通过 YEEHX_PORT 传入实际端口；无效值安全退回默认端口。"""
    try:
        port = int(os.environ.get("YEEHX_PORT", "8788"))
    except (TypeError, ValueError):
        return 8788
    return port if 1 <= port <= 65535 else 8788


def _lan_listening(ips: list[str], port: int | None = None) -> bool:
    """实测服务是否真的在局域网口监听（区分"开关开了但还没重启/被防火墙拦"）。"""
    port = port or _configured_port()
    for ip in ips[:2]:
        try:
            with socket.create_connection((ip, port), timeout=0.4):
                return True
        except OSError:
            continue
    return False


def _public_app_settings(cfg) -> dict:
    """返回前端可直接回填的完整开关快照，避免保存响应缺字段造成视觉回弹。"""
    return {
        "auto_lut": cfg.auto_lut,
        "card_scrub_enabled": cfg.card_scrub_enabled,
        "lightbox_sound_enabled": cfg.lightbox_sound_enabled,
        "startup_welcome_enabled": cfg.startup_welcome_enabled,
        "semantic_search_enabled": cfg.semantic_search_enabled,
        "lan_access": cfg.lan_access,
        "lan_write_access": cfg.lan_write_access,
        "update_check": cfg.update_check,
        "window_mode": cfg.window_mode,
        "ui_layout": cfg.ui_layout,
        "ui_theme": cfg.ui_theme,
        "settings_revision": cfg.settings_revision,
    }


@app.get("/api/settings")
def api_settings():
    cfg = get_cfg()
    lan = {"enabled": cfg.lan_access, "token": cfg.lan_token, "urls": [], "listening": None}
    if cfg.lan_access and cfg.lan_token:
        ips = _lan_addresses()
        port = _configured_port()
        lan["urls"] = [f"http://{ip}:{port}/?token={cfg.lan_token}" for ip in ips]
        lan["listening"] = _lan_listening(ips, port)
    return {"model": cfg.model_settings(redact_secrets=True), "provider": cfg.provider,
            "app": _public_app_settings(cfg), "lan": lan}


@app.post("/api/settings/app")
def api_settings_app(payload: dict = Body(...)):
    cfg = get_cfg()
    updates: dict = {}
    if "auto_lut" in payload:
        updates["auto_lut"] = bool(payload.get("auto_lut", True))
    if "card_scrub_enabled" in payload:
        updates["card_scrub_enabled"] = bool(payload.get("card_scrub_enabled", True))
    if "lightbox_sound_enabled" in payload:
        updates["lightbox_sound_enabled"] = bool(payload.get("lightbox_sound_enabled", True))
    if "startup_welcome_enabled" in payload:
        updates["startup_welcome_enabled"] = bool(payload.get("startup_welcome_enabled", False))
    if "semantic_search_enabled" in payload:
        wanted = bool(payload.get("semantic_search_enabled", False))
        if wanted:
            sem = semantic_service.status()
            if not sem.get("configured"):
                raise HTTPException(
                    409,
                    "含义相似搜索尚未准备好，请使用设置页的「一键开启」完成模型检查和索引",
                )
        updates["semantic_search_enabled"] = wanted
    if "ui_layout" in payload:
        ui_layout = str(payload.get("ui_layout") or "").strip().lower()
        if ui_layout in {"desk", "cinema"}:
            updates["ui_layout"] = ui_layout
    if "ui_theme" in payload:
        ui_theme = str(payload.get("ui_theme") or "").strip().lower()
        if ui_theme in {"noir", "ocean", "violet", "forest", "cloud"}:
            updates["ui_theme"] = ui_theme
    if "update_check" in payload:
        updates["update_check"] = bool(payload["update_check"])
    if "window_mode" in payload:
        updates["window_mode"] = bool(payload["window_mode"])
    if "lan_access" in payload:
        updates["lan_access"] = bool(payload["lan_access"])
        if updates["lan_access"] and not cfg.lan_token:
            updates["lan_token"] = secrets.token_hex(6)   # 首次开启生成 12 位口令
    if "lan_write_access" in payload:
        updates["lan_write_access"] = bool(payload["lan_write_access"])
    if payload.get("regen_lan_token"):
        updates["lan_token"] = secrets.token_hex(6)
    if updates:
        try:
            cfg.save_app_settings(updates, expected_revision=payload.get('expected_revision'))
        except (TypeError, ValueError) as exc:
            raise HTTPException(409, {'message': str(exc), 'app': _public_app_settings(cfg)}) from exc
        if 'semantic_search_enabled' in updates:
            semantic_service.settings_changed()
    cfg = get_cfg()
    return {"ok": True, "app": _public_app_settings(cfg)}


@app.get("/api/setup/status")
def api_setup_status():
    """首跑向导判定 + 环境探测。老库（已有素材）自动视为已完成，升级用户不被打扰。"""
    cfg = get_cfg()
    has_data = bool(db.connect().execute("SELECT 1 FROM assets LIMIT 1").fetchone())
    if has_data and not cfg.setup_done:
        cfg.save_app_settings({"setup_done": True})
    first_run = not (cfg.setup_done or has_data)
    ollama_alive = False
    try:
        import requests as _rq
        origin = (cfg.local_base_url or "http://localhost:11434/v1").split("/v1")[0].rstrip("/")
        ollama_alive = _rq.get(origin + "/api/tags", timeout=1.2).status_code == 200
    except Exception:
        pass
    import platform as _pf
    return {"first_run": first_run, "ollama_alive": ollama_alive,
            "has_api_key": bool(cfg.remote_api_key), "provider": cfg.provider,
            "arch": _pf.machine()}


@app.post("/api/setup/done")
def api_setup_done(payload: dict = Body(default={})):
    get_cfg().save_app_settings({"setup_done": True})
    return {"ok": True}


# ═══════════ 升级助手：发现旧版本的库，一键搬进新家（v2.1.1）═══════════
# 场景：用户下载新版 zip 解压出 MiYing-v新版/，旧版 MiYing-v旧版/ 还在旁边，
# 库、标签、设置全住在旧文件夹 app/out/ 里。这里自动发现 + 一键迁移，
# 用户不需要知道 app/out 是什么。

_UPGRADE_SCAN_PARENT: Path | None = None    # 测试注入扫描根；None = 仓库根的父目录


def _upgrade_candidates(scan_parent: Path | None = None) -> list[dict]:
    """自己库空时，扫兄弟目录找旧安装（*/app/out/miying.sqlite）。库有数据则返回空。"""
    try:
        if db.connect().execute("SELECT 1 FROM assets LIMIT 1").fetchone():
            return []
    except sqlite3.Error:
        pass
    me = Path(__file__).resolve().parent.parent          # 仓库根（app/ 的上一层）
    parent = (scan_parent or _UPGRADE_SCAN_PARENT or me.parent).resolve()
    found: list[dict] = []
    try:
        siblings = list(parent.iterdir())
    except OSError:
        return []
    for sib in siblings:
        try:
            if not sib.is_dir() or sib.resolve() == me.resolve():
                continue
            dbf = sib / "app" / "out" / "miying.sqlite"
            if not dbf.exists():
                continue
            c = sqlite3.connect(_readonly_uri(dbf), uri=True, timeout=3)
            n = c.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            c.close()
            if n == 0:
                continue
            ver = ""
            m = re.search(r'__version__\s*=\s*"([^"]+)"',
                          (sib / "app" / "__init__.py").read_text(encoding="utf-8"))
            if m:
                ver = m.group(1)
        except (OSError, sqlite3.Error, UnicodeDecodeError):
            continue
        found.append({"path": str(sib), "name": sib.name, "assets": n,
                      "version": ver, "mtime": dbf.stat().st_mtime})
    found.sort(key=lambda x: -x["mtime"])
    return found


@app.get("/api/upgrade/candidates")
def api_upgrade_candidates():
    return {"candidates": _upgrade_candidates()}


@app.post("/api/upgrade/migrate")
def api_upgrade_migrate(payload: dict = Body(...)):
    """把旧安装的 app/out 搬进当前数据目录。只收候选列表里的路径（防任意路径注入）。
    资料库先校验再迁移，附属资源同盘改名，跨盘拷贝。"""
    src_root = Path(str(payload.get("path", ""))).resolve()
    if str(src_root) not in {c["path"] for c in _upgrade_candidates()}:
        raise HTTPException(400, "该路径不在可迁移列表里（或当前库已有数据）")
    src_out = src_root / "app" / "out"
    src_db = src_out / "miying.sqlite"
    # 旧实例若还在运行会锁着库——先独占试锁，锁不住就请用户先停旧版
    try:
        with closing(sqlite3.connect(str(src_db), timeout=1)) as probe:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
    except sqlite3.OperationalError:
        raise HTTPException(409, "旧版本觅影可能还在运行：请先双击旧文件夹里的「停止觅影」，再回来点一次")

    cfg = get_cfg()
    dst_out = cfg.out_dir
    dst_out.mkdir(parents=True, exist_ok=True)

    def _move(s: Path, d: Path):
        if d.exists():
            shutil.rmtree(d) if d.is_dir() else d.unlink()
        try:
            os.rename(s, d)              # 同卷瞬间完成
        except OSError:
            shutil.copytree(s, d) if s.is_dir() else shutil.copy2(s, d)

    moved: list[str] = []
    # Do not unlink a database with open readers. Stage and verify all migrations
    # first, then publish the complete snapshot using SQLite's backup transaction.
    try:
        db.import_library(src_db)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise HTTPException(409, "资料库迁移未完成，请检查版本、磁盘空间和占用情况") from exc
    moved.append("miying.sqlite")
    # 缩略图、参考图、模型设置、用户 LUT——原样搬；应用设置只在自己没有时才带
    for name in ("thumbs", "refimg", "model_settings.json", "luts_user.json"):
        s = src_out / name
        if s.exists():
            _move(s, dst_out / name)
            moved.append(name)
    s = src_out / "app_settings.json"
    if s.exists() and not (dst_out / "app_settings.json").exists():
        shutil.copy2(s, dst_out / "app_settings.json")
        moved.append("app_settings.json")
    # 便携版 Python（旧版下载过就一起搬，新版免重复下载 ~24MB；venv 不搬，重建才干净）
    src_rt = src_root / "app" / "runtime"
    dst_rt = Path(__file__).resolve().parent / "runtime"
    if src_rt.is_dir() and not dst_rt.exists():
        try:
            os.rename(src_rt, dst_rt)
            moved.append("runtime")
        except OSError:
            pass                         # 跨盘就算了，新版自己再下，不值得等拷贝

    # Preserve an inactive recovery copy. If still in use, leave it untouched
    # so the cleanup guard will refuse to trash the old directory.
    if not any(Path(str(src_db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        try:
            src_db.rename(src_out / f"miying.migrated-{secrets.token_hex(8)}.sqlite")
        except OSError:
            pass
    import app.config as _cfgmod         # 模型设置等是启动时读入内存的——置空让下次现取
    _cfgmod._CFG = None
    # 记住来源：前端问"旧文件夹要不要移到废纸篓"、cleanup 接口校验都靠它
    get_cfg().save_app_settings({"last_migrated_from": str(src_root)})
    n = db.connect().execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    return {"ok": True, "moved": moved, "assets": n, "from": str(src_root)}


@app.post("/api/upgrade/cleanup")
def api_upgrade_cleanup(payload: dict = Body(default={})):
    """把已搬空的旧版本文件夹移进废纸篓（可恢复）。三重校验，绝不误删：
    ① 路径必须等于搬家时记录的来源；② 该目录得像一个觅影安装（有 app/__init__.py）；
    ③ 它的 out 里不能再有素材库（真搬空了）。"""
    cfg = get_cfg()
    recorded = cfg.last_migrated_from
    target = str(Path(str(payload.get("path", recorded))).resolve()) if (payload.get("path") or recorded) else ""
    if not recorded or target != str(Path(recorded).resolve()):
        raise HTTPException(400, "没有可清理的旧版本记录")
    old = Path(target)
    if not old.exists():
        cfg.save_app_settings({"last_migrated_from": None})
        return {"ok": True, "already_gone": True}
    if not (old / "app" / "__init__.py").exists():
        raise HTTPException(400, "该目录不像觅影安装目录，拒绝操作")
    if (old / "app" / "out" / "miying.sqlite").exists():
        raise HTTPException(409, "旧目录里还有素材库，先完成搬家再清理")
    try:
        osplat.move_to_trash(old)
    except RuntimeError as e:
        raise HTTPException(500, f"移入废纸篓失败：{e}。可以手动删除：{old}")
    cfg.save_app_settings({"last_migrated_from": None})
    return {"ok": True, "trashed": str(old)}


@app.post("/api/settings/model")
def api_settings_model(payload: dict = Body(...)):
    if set(payload) - {'timeout', 'temperature'}:
        raise HTTPException(400, '连接和用途请通过 AI 连接管理保存，并从已保存的模型列表选择')
    get_cfg().save_model_settings(payload)
    return {"ok": True, "model": get_cfg().model_settings(redact_secrets=True)}


def _saved_probe(payload: dict):
    from app.ai import connections
    if not str(payload.get('connection_id') or '').strip():
        raise HTTPException(400, '请先在 AI 设置中保存连接，再从保存列表选择模型')
    try:
        return connections.saved_config(payload)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/settings/models")
def api_settings_models(connection_id: str = Query("")):
    """兼容入口仅返回保存列表；获取最新列表使用显式 POST。"""
    from app.ai import connections
    if not connection_id:
        raise HTTPException(400, '请指定已保存的连接')
    row = next((row for row in connections.public_settings()['connections'] if row['id'] == connection_id), None)
    if row is None:
        raise HTTPException(400, '连接尚未保存或已删除')
    return {'ok': True, 'models': row.get('models', []), 'saved': True}


@app.post("/api/models/list")
def api_models_list(payload: dict = Body(...)):
    from app.ai import connections
    ident = str(payload.get('connection_id') or '').strip()
    if not ident:
        raise HTTPException(400, '请先保存连接，再获取并保存模型列表')
    try:
        return connections.refresh_models(ident)
    except connections.SettingsConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/settings/models")
def api_settings_models_post(payload: dict = Body(...)):
    return api_models_list(payload)


@app.post("/api/models/test_capabilities")
def api_model_capabilities(payload: dict = Body(...)):
    from app.ai import capabilities
    return capabilities.test(_saved_probe(payload), multi_image=bool(payload.get("multi_image", True)))


@app.get("/api/ping")
def api_ping(connection_id: str = Query(""), model: str = Query("")):
    if not connection_id:
        from app.ai.connections import config_for
        try:
            fixed = config_for('tagging')
        except ValueError as exc:
            return {'ok': False, 'message': str(exc)}
        return _ping_saved_config(fixed)
    return api_ping_post({'connection_id': connection_id, 'model': model})


@app.post("/api/ping")
def api_ping_post(payload: dict = Body(...)):
    """只探测已保存连接；连通不等于支持看图或转写。"""
    return _ping_saved_config(_saved_probe(payload))


def _ping_saved_config(fixed):
    ok, msg = vision.ping(fixed)
    if fixed.api_key:
        msg = str(msg).replace(fixed.api_key, '[已隐藏]')
    return {"ok": ok, "message": msg, 'note': '连通性不代表看图或转写能力'}


@app.get("/api/luts")
def api_luts():
    cfg = get_cfg()
    builtin = list(cfg.luts.keys())
    all_luts = cfg.all_luts()
    return {"luts": [{"name": n, "builtin": n in builtin, "exists": (cfg.lut_path(n) or Path("/x")).exists()} for n in all_luts],
            "modes": ["原片"] + list(all_luts.keys())}


@app.post("/api/luts/add")
def api_lut_add(payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()
    path = Path(payload.get("path") or "").expanduser()
    if not name:
        raise HTTPException(400, "LUT 名称为空")
    if not path.exists() or path.suffix.lower() != ".cube":
        raise HTTPException(400, "请选择 .cube 文件")
    get_cfg().add_user_lut(name, str(path))
    return api_luts()


@app.delete("/api/lut/{name}")
def api_lut_delete(name: str):
    res = thumbnails.remove_lut_preset(name)
    offline_ids = _existing_offline_preview_ids(res.get("affected") or [])
    if offline_ids:
        saved_previews.queue(offline_ids, mode="regenerate")
    return res


@app.post("/api/luts/delete")
def api_lut_delete_post(payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "LUT 名称为空")
    return api_lut_delete(name)


@app.post("/api/scan/cleanup")
def api_scan_cleanup(payload: dict = Body(...)):
    volume_id = str(payload.get("volume_id") or "").strip()
    if not volume_id:
        raise HTTPException(400, "volume_id 不能为空")
    return scanner.cleanup_scope(volume_id, payload.get("rel_path") or "")


@app.get("/api/ref_candidates")
def api_ref_candidates(q: str = Query(""), limit: int = Query(30)):
    limit = max(1, min(limit, 160))
    items = []
    if q:
        res = S.search(query=q, limit=limit, with_facets=False)
        for a in res.get("assets", []):
            items.append({"asset_id": a["asset_id"], "name": a["name"], "thumb": a.get("thumb", ""),
                          "preview_url": f"/api/asset/{a['asset_id']}/preview", "score": a.get("score", 0)})
    if not q and len(items) < limit:
        rows = db.connect().execute(
            "SELECT a.asset_id,a.name,a.thumb_path,a.score FROM assets a "
            "JOIN folders fo ON fo.folder_id=a.folder_id "
            "WHERE a.status!='ignored' AND NOT EXISTS ("
            f" SELECT 1 FROM folders h WHERE {folders.hidden_volume_sql('h', 'fo')} AND h.hidden=1"
            " AND (h.rel_path='' OR fo.rel_path=h.rel_path OR substr(fo.rel_path,1,length(h.rel_path)+1)=h.rel_path||'/')"
            ") ORDER BY a.score DESC, a.updated_at DESC LIMIT ?",
            (limit - len(items),),
        ).fetchall()
        seen = {x["asset_id"] for x in items}
        for r in rows:
            if r["asset_id"] not in seen:
                items.append({"asset_id": r["asset_id"], "name": r["name"], "thumb": r["thumb_path"],
                              "preview_url": f"/api/asset/{r['asset_id']}/preview", "score": r["score"]})
    items.sort(key=lambda x: (-(x.get("score") or 0), x.get("name") or ""))
    return {"assets": items[:limit]}


def _expand_asset_targets(payload: dict) -> list[str]:
    """asset_ids + targets（asset/folder/path 混选）展开为素材 id 列表（文件夹含子夹）。"""
    ids = list(payload.get("asset_ids") or [])
    for tgt in payload.get("targets") or []:
        typ = tgt.get("type")
        if typ == "asset":
            ids.append(tgt.get("id"))
        elif typ == "folder":
            f = folders.get(tgt.get("id"))
            if f:
                ids += _asset_ids_under_folder(f, visible_only=True)
        elif typ == "path":
            info = volumes.peek(tgt.get("path") or "")
            f = folders.get_by_path(info["volume_id"], info["rel_path"])
            if f:
                ids += _asset_ids_under_folder(f, visible_only=True)
    unique = list(dict.fromkeys([x for x in ids if x]))
    if not unique:
        return []
    visible: set[str] = set()
    for chunk in db.chunks(unique):
        qs = ",".join("?" * len(chunk))
        rows = db.connect().execute(
            f"SELECT a.asset_id FROM assets a JOIN folders fo ON fo.folder_id=a.folder_id "
            f"WHERE a.asset_id IN ({qs}) AND NOT EXISTS ("
            f" SELECT 1 FROM folders h WHERE {folders.hidden_volume_sql('h', 'fo')} AND h.hidden=1"
            " AND (h.rel_path='' OR fo.rel_path=h.rel_path OR substr(fo.rel_path,1,length(h.rel_path)+1)=h.rel_path||'/')"
            ")",
            chunk,
        ).fetchall()
        visible.update(r[0] for r in rows)
    return [asset_id for asset_id in unique if asset_id in visible]


@app.post("/api/export")
def api_export(payload: dict = Body(...)):
    etype = str(payload.get("type") or "").strip()
    if etype not in {"original", "image", "manifest"}:
        raise HTTPException(400, "不支持的导出方式")
    target = os.path.expanduser((payload.get("target") or "").strip())
    if not target:
        raise HTTPException(400, "请选择导出目标文件夹")
    if not os.path.isabs(target):
        raise HTTPException(400, "导出目标需要绝对路径")
    target_path = Path(target)
    if os.path.lexists(target_path) and not target_path.is_dir():
        raise HTTPException(400, "导出目标必须是文件夹，不能是普通文件")
    if not _path_allowed(target_path):
        raise HTTPException(403, "导出目标只能在硬盘/盘符或用户目录里（拒绝系统目录）")
    ids = _expand_asset_targets(payload)
    if not ids:
        raise HTTPException(400, "选中对象里没有已登记素材（未导入的文件夹请先快扫）")
    try:
        return export.start_export(etype, ids, target, payload.get("options"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/db/reset")
@_idle_operation
def api_db_reset(payload: dict = Body(default={})):
    if payload.get("confirm") not in ("YEEHX", "RESET"):   # RESET 兼容老脚本
        raise HTTPException(400, "需要 confirm=YEEHX")
    if tasks.busy():
        raise HTTPException(409, "有任务正在运行，请先取消任务并等待后台停止后再重置数据库")
    wiped = 0
    if payload.get("wipe_thumbs"):
        # 账本删了之后缩略图就是孤儿文件（重扫同名覆盖、不扫白占空间），默认一起清
        cfg = get_cfg()
        if cfg.thumbs_dir.exists():
            for p in cfg.thumbs_dir.glob("*"):
                if p.is_file():
                    p.unlink(missing_ok=True)
                    wiped += 1
    db.reset_db()
    TG.invalidate_term_cache()
    TG.seed_if_empty()
    TG.ensure_core_vocabulary()   # 不用等下次重启就有完整固定词表（与 4-3 恢复出厂一致）
    _audit("db_reset", thumbs_wiped=wiped)
    return {"ok": True, "thumbs_wiped": wiped}


# ── 危险区（设置页）：统一规范 = confirm短语 + 任务运行409 + 影响预览 + 备份前置 + 审计行 ──
def _audit(op: str, **info):
    """破坏性操作审计行：结构化一行进日志（stdout → out/app.log）。"""
    import time as _t
    print("[审计] " + db.jdumps({"time": _t.strftime("%Y-%m-%d %H:%M:%S"), "op": op, **info}),
          flush=True)


def _thumbs_stats() -> dict:
    cfg = get_cfg()
    files = [p for p in cfg.thumbs_dir.glob("*") if p.is_file()] if cfg.thumbs_dir.exists() else []
    return {"count": len(files), "bytes": sum(p.stat().st_size for p in files)}


# ── 素材库体检（4-1）────────────────────────────────────────────────────
_PING_CACHE = {"t": 0.0, "ok": None, "msg": ""}


def _model_health() -> dict:
    import time as _t
    import hashlib
    from app.ai.connections import config_for
    try:
        cfg = config_for('tagging')
    except ValueError as exc:
        return {'ok': False, 'message': str(exc)}
    identity = hashlib.sha256((cfg.base_url + '\0' + cfg.model + '\0' + cfg.api_key).encode()).hexdigest()
    if (_PING_CACHE.get('identity') != identity or _PING_CACHE['ok'] is None
            or _t.time() - _PING_CACHE['t'] > 300):
        ok, msg = vision.ping(cfg)
        if cfg.api_key:
            msg = str(msg).replace(cfg.api_key, '[已隐藏]')
        _PING_CACHE.update(t=_t.time(), ok=ok, msg=msg, identity=identity)
    return {'ok': bool(_PING_CACHE['ok']), 'message': _PING_CACHE['msg']}


def _dangling_thumb_assets(conn) -> list[str]:
    cfg = get_cfg()
    existing = {p.name for p in cfg.thumbs_dir.glob("*")} if cfg.thumbs_dir.exists() else set()
    return [r[0] for r in conn.execute(
        "SELECT asset_id, thumb_path FROM assets WHERE thumb_path IS NOT NULL AND thumb_path!=''").fetchall()
        if r[1] not in existing]


@app.get("/api/checkup")
def api_checkup():
    """素材库体检：一屏看清 离线卷/缺图/悬空引用/指纹失败/候选词/模型连通/任务。"""
    conn = db.connect()
    n = lambda q: conn.execute(q).fetchone()[0]
    vols = []
    online_ids = set()
    for v in volumes.list_volumes():
        on = volumes.resolve_mount(v["volume_id"]) is not None
        if on:
            online_ids.add(v["volume_id"])
        cnt = conn.execute("SELECT COUNT(*) FROM assets WHERE volume_id=?", (v["volume_id"],)).fetchone()[0]
        vols.append({"name": v.get("display_name") or v.get("name") or "?", "online": on, "assets": cnt})
    missing_rows = conn.execute(
        "SELECT volume_id, COUNT(*) cnt FROM assets WHERE thumb_path IS NULL OR thumb_path='' "
        "GROUP BY volume_id").fetchall()
    miss_off = sum(r["cnt"] for r in missing_rows if r["volume_id"] not in online_ids)
    miss_on = sum(r["cnt"] for r in missing_rows if r["volume_id"] in online_ids)
    dangling = _dangling_thumb_assets(conn)
    recent = [f'{r["item_key"][:20]}: {(r["error"] or "")[:60]}' for r in conn.execute(
        "SELECT ti.item_key, ti.error FROM task_items ti JOIN tasks t ON t.task_id=ti.task_id "
        "WHERE ti.status='failed' AND ti.error IS NOT NULL ORDER BY t.updated_at DESC LIMIT 5").fetchall()]
    return {
        "assets_total": n("SELECT COUNT(*) FROM assets"),
        "volumes": vols,
        "thumbs": {"missing_total": miss_off + miss_on, "offline": miss_off, "pending": miss_on,
                   "dangling": len(dangling)},
        "fingerprints": {"missing": n("SELECT COUNT(*) FROM assets WHERE content_id IS NULL OR content_id=''"),
                         "errors": n("SELECT COUNT(*) FROM assets WHERE facts_json LIKE '%\"fingerprint_error\"%'")},
        "candidates": {"pending": n("SELECT COUNT(*) FROM suggestions WHERE status IN ('pending','watching')"),
                       "total": n("SELECT COUNT(*) FROM suggestions")},
        "model": _model_health(),
        "tasks_active": tasks.snapshot()["active"],
        "recent_errors": recent,
    }


@app.post("/api/checkup/clean_dangling")
def api_checkup_clean_dangling():
    """清理悬空缩略图引用：thumb_path 指向已不存在的文件 → 置空（含文件夹封面）。"""
    conn = db.connect()
    ids = _dangling_thumb_assets(conn)
    cfg = get_cfg()
    existing = {p.name for p in cfg.thumbs_dir.glob("*")} if cfg.thumbs_dir.exists() else set()
    broken_folder_ids = [r["folder_id"] for r in conn.execute(
        "SELECT folder_id,cover_thumb FROM folders "
        "WHERE cover_thumb IS NOT NULL AND cover_thumb!=''"
    ).fetchall() if r["cover_thumb"] not in existing]

    def _w(c):
        t = db.now()
        for ch in db.chunks(ids):
            qs = ",".join("?" * len(ch))
            c.execute(f"UPDATE assets SET thumb_path='', thumb_lut='', updated_at=? "
                      f"WHERE asset_id IN ({qs})", [t] + ch)
        for r in c.execute("SELECT folder_id, cover_thumb FROM folders "
                           "WHERE cover_thumb IS NOT NULL AND cover_thumb!=''").fetchall():
            if r["cover_thumb"] not in existing:
                c.execute("UPDATE folders SET cover_thumb='', updated_at=? WHERE folder_id=?",
                          (t, r["folder_id"]))
    db.write(_w)
    scanner.repair_folder_covers(broken_folder_ids, include_ancestors=True)
    _audit("clean_dangling_thumbs", assets=len(ids))
    return {"ok": True, "cleaned": len(ids)}


@app.post("/api/checkup/retry_fingerprints")
def api_checkup_retry_fingerprints():
    """重试指纹失败/缺失项（仅在线卷），复用 index 队列。"""
    conn = db.connect()
    online = [v["volume_id"] for v in volumes.list_volumes()
              if volumes.resolve_mount(v["volume_id"]) is not None]
    ids: list[str] = []
    for ch in db.chunks(online):
        qs = ",".join("?" * len(ch))
        ids += [r[0] for r in conn.execute(
            "SELECT asset_id FROM assets WHERE (content_id IS NULL OR content_id='' "
            f"OR facts_json LIKE '%\"fingerprint_error\"%') AND volume_id IN ({qs})", ch).fetchall()]
    if not ids:
        return {"ok": True, "count": 0, "task_id": None}
    tid = tasks.create_task("index", "content_id", "指纹重试", ids)
    return {"ok": True, "count": len(ids), "task_id": tid}


@app.get("/api/danger/preview")
def api_danger_preview():
    """危险区操作的影响范围预览（数字给确认弹窗用）。"""
    conn = db.connect()
    return {"thumbs": _thumbs_stats(),
            "tags": tag_io.tags_stats(),
            "assets_total": conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
            "original_files_affected": 0}   # 永远为 0：原始素材只读，写明给前端展示


@app.post("/api/thumbs/clear")
@_idle_operation
def api_thumbs_clear(payload: dict = Body(default={})):
    """一键清空封面缓存（4-2）。只删 out/thumbs/ 派生图和库内引用，原始素材 0 接触。
    打标入口会在需要时自动补齐这些代表画面。"""
    if payload.get("confirm") not in ("YEEHX", "CLEAR-THUMBS"):
        raise HTTPException(400, "需要 confirm=YEEHX")
    if tasks.busy():
        raise HTTPException(409, "有任务正在运行，请先取消任务并等待后台停止后再清空缩略图")
    cfg = get_cfg()
    stats = _thumbs_stats()
    if cfg.thumbs_dir.exists():
        for p in cfg.thumbs_dir.glob("*"):
            if p.is_file():
                p.unlink(missing_ok=True)

    def _w(conn):
        conn.execute("UPDATE assets SET thumb_path='', thumb_lut='', updated_at=? "
                     "WHERE thumb_path IS NOT NULL AND thumb_path!=''", (db.now(),))
        conn.execute("UPDATE folders SET cover_thumb='', updated_at=? "
                     "WHERE cover_thumb IS NOT NULL AND cover_thumb!=''", (db.now(),))
    db.write(_w)
    _audit("thumbs_clear", files=stats["count"], bytes=stats["bytes"])
    return {"ok": True, "deleted": stats["count"], "bytes": stats["bytes"]}


@app.post("/api/thumbs/rebuild")
def api_thumbs_rebuild():
    """清空后立即为在线素材补齐封面；离线盘挂载后再通过打标入口补齐。"""
    conn = db.connect()
    online = [v["volume_id"] for v in volumes.list_volumes()
              if volumes.resolve_mount(v["volume_id"]) is not None]
    ids: list[str] = []
    for ch in db.chunks(online):
        qs = ",".join("?" * len(ch))
        ids += [r[0] for r in conn.execute(
            "SELECT asset_id FROM assets WHERE (thumb_path IS NULL OR thumb_path='') "
            f"AND volume_id IN ({qs})", ch).fetchall()]
    if not ids:
        return {"ok": True, "count": 0, "task_id": None}
    tid = tasks.create_task("thumb", "thumb_gen", "补齐封面", ids)
    return {"ok": True, "count": len(ids), "task_id": tid}


@app.post("/api/tags/clear")
@_idle_operation
def api_tags_clear(payload: dict = Body(default={})):
    """一键清空标签库（4-3）。scope=all 恢复出厂 / scope=taggings 只清打标关系。
    两种范围都先强制 zip 备份（含参考图）到 out/backups，备份失败不执行。"""
    if payload.get("confirm") not in ("YEEHX", "CLEAR-TAGS"):
        raise HTTPException(400, "需要 confirm=YEEHX")
    if tasks.busy():
        raise HTTPException(409, "有任务正在运行，请先取消任务并等待后台停止后再清空标签库")
    scope = (payload.get("scope") or "all").strip()
    keep_locked = bool(payload.get("keep_locked", True))
    try:
        res = tag_io.clear_tags(scope, keep_locked=keep_locked)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"自动备份失败，清空已取消：{exc}")
    _audit("tags_clear", scope=scope, keep_locked=keep_locked,
           **{k: v for k, v in res["cleared"].items()})
    return res


# ── Helpers ─────────────────────────────────────────────────────────────
def _resolve_tag_merge_suggestions(tags: list[dict], raw: list[dict], *,
                                   min_confidence: float = 0.7, limit: int = 80) -> list[dict]:
    lookup: dict[str, dict] = {}
    for tag in tags:
        lookup[TG.normalize_term(tag.get("name"))] = tag
        for alias in tag.get("aliases") or []:
            lookup.setdefault(TG.normalize_term(alias), tag)

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            confidence = float(item.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0
        if confidence < min_confidence:
            continue
        source = lookup.get(TG.normalize_term(item.get("source")))
        target = lookup.get(TG.normalize_term(item.get("target")))
        if not source or not target or source["id"] == target["id"]:
            continue
        if source.get("category") != target.get("category"):
            continue
        source_compact = _compact_tag_term(source["name"])
        target_compact = _compact_tag_term(target["name"])
        if source_compact != target_compact and (source_compact in target_compact or target_compact in source_compact):
            continue
        key = (source["id"], target["id"])
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "source_id": source["id"],
            "target_id": target["id"],
            "source_name": source["name"],
            "target_name": target["name"],
            "category": source.get("category") or "未分类",
            "confidence": confidence,
            "reason": (item.get("reason") or "")[:160],
        })
    return out[:limit]


def _compact_tag_term(value: str | None) -> str:
    return "".join(ch for ch in TG.normalize_term(value) if ch.isalnum())


def _ensure_tag_ids(payload: dict) -> list[str]:
    ids = list(payload.get("tag_ids") or [])
    names = payload.get("names") or []
    if isinstance(names, str):
        names = [x.strip() for x in names.replace("，", ",").split(",")]
    for name in names:
        if name:
            ids.append(TG.resolve(name, payload.get("category") or "未分类", create=True))
    return list(dict.fromkeys([x for x in ids if x]))


def _task_current_label(item_key: str) -> str:
    if not item_key:
        return ""
    a = A.get(item_key)
    if a:
        return a["name"]
    f = folders.get(item_key)
    if f:
        return f["name"]
    return Path(item_key).name or item_key


def _fs_card(path: str, *, scan_counts: bool = True, volume_info: dict | None = None) -> dict:
    p = Path(path)
    info = volume_info or volumes.peek(path)
    child_dirs = direct_media = 0
    if scan_counts:
        try:
            for e in os.scandir(path):
                if osplat.should_skip_name(e.name):
                    continue
                try:
                    isdir = e.is_dir()
                except OSError:
                    continue
                if isdir:
                    if fmod.is_ignored_library(e.name):
                        continue
                    child_dirs += 1
                elif fmod.is_media(Path(e.name)):
                    direct_media += 1
        except OSError:
            pass
    f = folders.get_by_path(info["volume_id"], info["rel_path"])
    hidden = folders.is_hidden_path(info["volume_id"], info["rel_path"])
    indexed, cover, status = 0, "", ""
    if f:
        indexed = db.connect().execute("SELECT COUNT(*) FROM assets WHERE folder_id=?", (f["folder_id"],)).fetchone()[0]
        # 封面只读持久化字段（封面任务负责写入并向祖先回填，1-3），不再现场扫子树
        cover = f.get("cover_thumb") or ""
        if cover and not (get_cfg().thumbs_dir / cover).exists():
            cover = ""   # 缩略图被清除后 cover_thumb 可能指向已删文件 → 显示占位
    # 盘根（rel_path 为空）用卷显示名：Windows 盘符根 p.name 是空串，卷标才是人话
    card_name = (info["name"] if not info["rel_path"] else p.name) or str(p)
    progress = tagging_state.progress(f) if f else {'tagged': 0, 'total': 0,
                'scope': '本层已登记素材', 'registration_complete': False}
    from urllib.parse import quote
    return {"name": card_name, "path": str(p), "child_dirs": child_dirs, "direct_media": direct_media,
            "imported": bool(f), "folder_id": f["folder_id"] if f else None, "indexed": indexed, "cover": cover,
            "tagging_progress": progress, **saved_previews.folder_fields(f),
            "preview_url": '/api/previews/folder?path=' + quote(str(p), safe=''),
            "status": status, "hidden": hidden}


def _fs_cards_batch(vid: str, entries: list[tuple[str, str, str]]) -> list[dict]:
    """浏览页子文件夹卡片批量版（1-3）：folders/隐藏链/计数 各一条查询，
    封面只读 cover_thumb。entries = [(名字, 绝对路径, child_rel)]，隐藏的直接剔除。"""
    from urllib.parse import quote
    if not entries:
        return []
    conn = db.connect()
    fol_map: dict[str, dict] = {}
    rels = [c for _, _, c in entries]
    for ch in db.chunks(rels):
        qs = ",".join("?" * len(ch))
        for r in conn.execute(f"SELECT * FROM folders WHERE volume_id=? AND rel_path IN ({qs})",
                              [vid] + ch).fetchall():
            fol_map[r["rel_path"]] = dict(r)
    hidden_rels = folders.hidden_paths_for_volume(vid)
    counts: dict[str, int] = {}
    progress_by = {}
    fids = [f["folder_id"] for f in fol_map.values()]
    for ch in db.chunks(fids):
        qs = ",".join("?" * len(ch))
        for r in conn.execute(
                f"SELECT folder_id, COUNT(*) n, SUM({tagging_state.COMPLETE_SQL}) tagged,MIN(asset_id) preview_id "
                f"FROM assets a WHERE folder_id IN ({qs}) GROUP BY folder_id",
                ch).fetchall():
            counts[r["folder_id"]] = r["n"]
            progress_by[r['folder_id']] = {'tagged': int(r['tagged'] or 0), 'total': r['n'],
                'scope': '本层已登记素材', 'registration_complete': False, 'preview_asset_id': r['preview_id']}

    def _chain(relp: str) -> set:
        parts = relp.split("/") if relp else []
        return {"/".join(parts[:i]) for i in range(len(parts) + 1)}

    thumbs_dir = get_cfg().thumbs_dir
    cards = []
    for name, path, child_rel in entries:
        if _chain(child_rel) & hidden_rels:
            continue   # 自己或祖先被隐藏 → 与旧行为一致，直接不出卡
        f = fol_map.get(child_rel)
        progress = progress_by.get((f or {}).get('folder_id'), {'tagged': 0, 'total': 0,
                     'scope': '本层已登记素材', 'registration_complete': False})
        preview_id = progress.get('preview_asset_id')
        cover = (f or {}).get("cover_thumb") or ""
        if cover and not (thumbs_dir / cover).exists():
            cover = ""
        cards.append({"name": name, "path": path, "child_dirs": 0, "direct_media": 0,
                      "imported": bool(f), "folder_id": f["folder_id"] if f else None,
                      "indexed": counts.get((f or {}).get("folder_id"), 0), "cover": cover,
                      "tagging_progress": progress, **saved_previews.folder_fields(f),
                      "preview_url": '/api/previews/folder?path=' + quote(path, safe=''),
                      "status": "", "hidden": False})
    return cards


def _fs_crumbs(dir: str) -> list[dict]:
    parts = Path(dir).parts
    crumbs, acc = [{"name": "觅影素材库", "path": ""}], ""
    for i, part in enumerate(parts):
        acc = part if i == 0 else str(Path(acc) / part)
        if part == "/":
            continue
        crumbs.append({"name": part, "path": acc})
    return crumbs


def _index_current_layer(base: Path, vid: str, rel: str,
                         *, snapshot: fmod.DirectorySnapshot | None = None):
    """Register only media in the opened folder; no recursion, no thumbnail, no AI."""
    if folders.is_hidden_path(vid, rel):
        return
    try:
        snapshot = snapshot or fmod.directory_snapshot(base)
        media = [e for e in snapshot.files if not osplat.should_skip_name(e.name) and fmod.is_media(e)]
    except OSError:
        return
    if not media:
        return
    # 指纹没变就不重复登记：否则每次进文件夹都做 N 次 upsert+recompute，是浏览卡顿的最大来源
    fp = fmod.folder_fingerprint(media, snapshot=snapshot)
    f = folders.get_by_path(vid, rel)
    if f and f.get("fingerprint") == fp:
        return
    mount = volumes.resolve_mount(vid)
    if mount is None:
        # 第一次见这块盘：登记卷身份（peek 不写库，所以这里补一次 identify）
        mount = Path(volumes.identify(str(base))["mount"])
    scanner.ensure_current_folder(vid, rel)
    fid = folders.ensure(vid, rel)
    descs = fmod.classify(base, media, get_cfg())
    # 1-2：浏览即登记不再同步算指纹（机械盘上 500 个新文件 = 在这个 GET 里读 8GB），
    # 登记完丢进 content_id 队列后台补算，搬家识别/去重延迟到补算完成时
    aids = [scanner.register_media_asset(vid, fid, mount, d["primary"], d["kind"], d.get("extra", {}),
                                         compute_cid=False, snapshot=snapshot)
            for d in descs]
    inheritance.recompute_many(aids)
    folders.set_meta(fid, fingerprint=fp, asset_count=len(descs))
    # Opening a folder must remain metadata-only. Content fingerprints belong to
    # an explicit scan, not an invisible full-media read after browsing.


def _candidate_samples(c: dict, limit: int = 4) -> list[str]:
    ids = [aid for aid in c["hits"].get("assets", []) if A.get(aid)][:limit]
    for fid in c["hits"].get("folders", []):
        if len(ids) >= limit:
            break
        rows = db.connect().execute("SELECT asset_id FROM assets WHERE folder_id=? LIMIT ?", (fid, limit)).fetchall()
        ids.extend(row[0] for row in rows if row[0] not in ids)
    return [f"/api/asset/{aid}/preview?px=320" for aid in ids[:limit]]


def _existing_offline_preview_ids(asset_ids: list[str]) -> list[str]:
    """LUT edits refresh explicitly saved offline pictures, never create new ones."""
    ids = list(dict.fromkeys(asset_ids))
    kept = set()
    root = get_cfg().thumbs_dir
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        rows = db.connect().execute(
            f"SELECT asset_id,thumb_path FROM assets WHERE asset_id IN ({','.join('?' * len(batch))}) AND thumb_path!=''",
            batch,
        ).fetchall()
        kept.update(r["asset_id"] for r in rows if (root / r["thumb_path"]).is_file())
    return [aid for aid in ids if aid in kept]


def _asset_ids_under_folder(f: dict, *, unlocked_only: bool = False,
                            kinds: set[str] | None = None, visible_only: bool = False) -> list[str]:
    rel = (f.get("rel_path") or "").strip("/")
    if rel:
        sql = ("SELECT a.asset_id FROM assets a JOIN folders fo ON fo.folder_id=a.folder_id "
               "WHERE fo.volume_id=? AND (fo.rel_path=? OR fo.rel_path LIKE ? ESCAPE '\\')")
        args: list = [f["volume_id"], rel, descendant_pattern(rel)]
    else:
        sql = ("SELECT a.asset_id FROM assets a JOIN folders fo ON fo.folder_id=a.folder_id "
               "WHERE fo.volume_id=?")
        args = [f["volume_id"]]
    if unlocked_only:
        sql += " AND a.locked=0"
    if kinds:
        ks = sorted(kinds)
        sql += f" AND a.kind IN ({','.join('?' * len(ks))})"
        args += ks
    if visible_only:
        sql += (
            " AND NOT EXISTS ("
            f"SELECT 1 FROM folders h WHERE {folders.hidden_volume_sql('h', 'fo')} AND h.hidden=1 "
            "AND (h.rel_path='' OR fo.rel_path=h.rel_path OR substr(fo.rel_path,1,length(h.rel_path)+1)=h.rel_path||'/')"
            ")"
        )
    rows = db.connect().execute(sql + " ORDER BY a.name", args).fetchall()
    return [r[0] for r in rows]


def _cards(assets_list: list[dict]) -> list[dict]:
    """整层批量水合（同搜索页 1-1 的教训）：旧版逐条 effective_named，
    每个素材都全量加载标签表 + 卷内全部文件夹 + 整张 folder_tags，
    打标越多进文件夹越卡；现在整层只载入一次。"""
    if not assets_list:
        return []
    tmap = TG.label_map()
    eff_all = inheritance.effective_many(assets_list)
    vols = volumes.registered_many(a['volume_id'] for a in assets_list)
    active_tagging = tagging_state.active_states([a['asset_id'] for a in assets_list])
    preview_states = saved_previews.states(assets_list)
    out = []
    for a in assets_list:
        eff = inheritance.named_from_effective(eff_all[a["asset_id"]], tmap)
        facts = a.get("facts") or {}
        vol = vols.get(a["volume_id"], {})
        out.append({"volume_label": vol.get("display_name") or vol.get("name") or "",
                    "source_state": "unknown",
                    "width": facts.get("width"), "height": facts.get("height"),
                    "asset_id": a["asset_id"], "name": a["name"], "kind": a["kind"],
                    "thumb": a.get("thumb_path") or "", "thumb_v": _thumb_version(a),
                    "preview_state": preview_states[a["asset_id"]],
                    "status": a["status"], "score": a["score"], "locked": bool(a.get("locked")),
                    "tagging_state": tagging_state.state(a, active_tagging.get(a['asset_id'])),
                    "preview_url": f"/api/asset/{a['asset_id']}/preview",
                    "rel_path": a['rel_path'], "folder_id": a.get('folder_id'),
                    "tags": eff["tags"], "color": eff["color"], "lut": eff["lut"],
                    "duration": facts.get("duration"), "fps": facts.get("fps")})
    return out


def _thumb_version(a: dict) -> int:
    try:
        return int(float(a.get("updated_at") or 0) * 1000)
    except (TypeError, ValueError):
        return 0


def _resolve_folder(f: dict) -> dict:
    tmap = TG.label_map()
    own = [{"id": tid, "name": (tmap.get(tid) or {}).get("name", tid),
            "category": (tmap.get(tid) or {}).get("category", "未分类"),
            "color": (tmap.get(tid) or {}).get("color", "#8b8b96")}
           for tid in folders.tag_ids(f["folder_id"])]
    common = _folder_common_tags(f, tmap)
    return {"tags": common, "common_tags": common, "own_tags": own,
            "lut": f.get("lut"), "note": f.get("note"), "description_ai": f.get("desc_ai")}


def _folder_common_tags(f: dict, tmap: dict | None = None) -> list[dict]:
    rel = (f.get("rel_path") or "").strip("/")
    if rel:
        args = [f["volume_id"], rel, descendant_pattern(rel)]
        scope_sql = "fo.volume_id=? AND (fo.rel_path=? OR fo.rel_path LIKE ? ESCAPE '\\')"
    else:
        args = [f["volume_id"]]
        scope_sql = "fo.volume_id=?"
    # CROSS JOIN 固定连接顺序：范围文件夹 → 素材 → asset_effective（都走索引）。
    # 旧写法 SQLite 从整张 asset_effective(field='tag') 入手，库越大越慢，
    # 每次进文件夹固定白付 200ms+，与目标文件夹大小无关。
    total = db.connect().execute(
        f"SELECT COUNT(*) FROM folders fo CROSS JOIN assets a ON a.folder_id=fo.folder_id WHERE {scope_sql}",
        args,
    ).fetchone()[0]
    if not total:
        return []
    rows = db.connect().execute(
        f"SELECT ae.value tag_id, COUNT(DISTINCT ae.asset_id) n "
        f"FROM folders fo "
        f"CROSS JOIN assets a ON a.folder_id=fo.folder_id "
        f"CROSS JOIN asset_effective ae ON ae.asset_id=a.asset_id AND ae.field='tag' "
        f"WHERE {scope_sql} "
        f"GROUP BY ae.value HAVING n=?",
        args + [total],
    ).fetchall()
    tmap = tmap or TG.label_map()
    out = []
    for r in rows:
        t = tmap.get(r["tag_id"])
        if t:
            out.append({"id": t["id"], "name": t["name"], "category": t["category"], "color": t["color"]})
    out.sort(key=lambda x: (x["category"], x["name"]))
    return out


def _asset_detail(a: dict) -> dict:
    eff = inheritance.effective_named(a)
    f = folders.get(a["folder_id"]) if a.get("folder_id") else None
    vol = volumes.get(a["volume_id"]) or {}
    src = volumes.abspath(a)
    source_state = "offline" if src is None else ("online" if src.exists() else "missing")
    facts = dict(a.get("facts") or {})
    if src and src.exists() and not facts.get("capture_metadata"):
        # DJI 视频的同名 SRT 已在扫描时持久化；普通照片/RAW（以及没有
        # sidecar 的视频）在打开详情时读取内嵌 EXIF/QuickTime。这样旧库无需
        # 为了新增展示再次全盘跑 ExifTool，也不会把原始元数据写回数据库。
        embedded = metadata.embedded_capture_metadata(metadata.read_metadata(src))
        if embedded:
            facts["capture_metadata"] = embedded
    if a.get("kind") in ("video", "film", "red") and src and src.exists() and not facts.get("fps"):
        # 详情/逐帧需要真实 fps。只扩充响应，不在 GET 中改库；下次准备封面会持久化。
        facts.update({k: v for k, v in frames.video_info(src).items() if v is not None})
    hidden = folders.is_hidden_path(a["volume_id"], (f or {}).get("rel_path") or a["rel_path"])
    return {**{k: a[k] for k in ("asset_id", "name", "kind", "size", "status", "score", "rel_path")},
            "thumb": a.get("thumb_path") or "", "thumb_v": _thumb_version(a),
            "preview_state": saved_previews.states([a])[a["asset_id"]], "folder_id": a.get("folder_id"),
            "tagging_state": tagging_state.state(a, tagging_state.active_states([a['asset_id']]).get(a['asset_id'])),
            "preview_url": f"/api/asset/{a['asset_id']}/preview",
            "auto_lut": (a.get("facts") or {}).get("auto_lut") or "",
            "locked": bool(a.get("locked")),
            "desc_ai": a.get("desc_ai") or "", "note": a.get("note") or "", "facts": facts,
            "volume": vol.get("display_name") or vol.get("name") or "",
            "folder": f and {"folder_id": f["folder_id"], "name": f["name"]},
            "abspath": str(src) if src else None,
            "folder_path": str(src.parent) if src else None,
            "source_state": source_state, "source_available": source_state == "online",
            "hidden": hidden, "effective": eff}


def _clear_tagging(asset_id: str, with_thumbs: bool):
    """清掉一个素材的打标数据：全部标签（含手动）+排除记录+AI描述，状态回 pending；
    with_thumbs 再连缩略图一起删。锁定返回 False（跳过），不存在返回 None，成功 True。"""
    a = A.get(asset_id)
    if not a:
        return None
    if a.get("locked"):
        return False
    facts = dict(a.get("facts") or {})
    if with_thumbs:
        # 只有连缩略图一起清时才丢 代表帧时间点/主色/时长——否则缩略图还在，
        # 之后换 LUT 重生成会跳帧、主色筛选失效
        for k in ("color", "rep_ts", "duration"):
            facts.pop(k, None)

    def _w(conn):
        t = db.now()
        conn.execute("DELETE FROM asset_tags WHERE asset_id=?", (asset_id,))
        conn.execute("DELETE FROM asset_tag_excludes WHERE asset_id=?", (asset_id,))
        cols = "desc_ai=NULL, desc_locked=0, status='pending', facts_json=?, updated_at=?"
        args: list = [db.jdumps(facts), t]
        if with_thumbs:
            cols += ", thumb_path='', thumb_lut=''"
        conn.execute(f"UPDATE assets SET {cols} WHERE asset_id=?", args + [asset_id])
    db.write(_w)

    if with_thumbs and a.get("thumb_path"):
        p = get_cfg().thumbs_dir / a["thumb_path"]
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
        if a.get("folder_id"):
            f = folders.get(a["folder_id"])
            if f and f.get("cover_thumb") == a["thumb_path"]:
                folders.set_meta(a["folder_id"], cover_thumb="")
    return True


def _delete_asset_record(asset_id: str) -> str | None:
    a = A.get(asset_id)
    if not a:
        return None
    folder_id = a.get("folder_id")
    thumb = a.get("thumb_path")
    if thumb:
        p = get_cfg().thumbs_dir / thumb
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
        if a.get("folder_id"):
            f = folders.get(a["folder_id"])
            if f and f.get("cover_thumb") == thumb:
                folders.set_meta(a["folder_id"], cover_thumb="")
    A.delete(asset_id)
    return folder_id


def _tag_with_refs(tag: dict | None) -> dict | None:
    if not tag:
        return None
    out = dict(tag)
    refs = []
    for ref in out.get("ref_images") or []:
        if ref.get("type") == "asset":
            a = A.get(ref.get("id"))
            if a:
                refs.append({**ref, "url": f"/api/asset/{a['asset_id']}/preview", "name": a["name"]})
        elif ref.get("type") == "file":
            refs.append({**ref, "url": f"/refimg/{ref.get('path')}"})
    out["refs"] = refs
    out["has_card"] = bool(out.get("aliases") or out.get("note") or refs or out.get("pinned"))
    return out


def _group_tags(tags: list[dict]) -> dict:
    out = {c["name"]: [] for c in TG.list_categories()}
    for t in tags:
        out.setdefault(t["category"], []).append(t)
    return out


_cfg = get_cfg()
_cfg.thumbs_dir.mkdir(parents=True, exist_ok=True)
_cfg.refimg_dir.mkdir(parents=True, exist_ok=True)
_CAND_DIR = _cfg.out_dir / "cand"   # 换帧候选图（临时；选定/取消即清，与正式缩略图隔离）
_CAND_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/thumbs", StaticFiles(directory=str(_cfg.thumbs_dir)), name="thumbs")
app.mount("/refimg", StaticFiles(directory=str(_cfg.refimg_dir)), name="refimg")
app.mount("/cand", StaticFiles(directory=str(_CAND_DIR)), name="cand")
app.mount("/web", StaticFiles(directory=str(WEB)), name="web")
