"""快扫 / 打标（以"有素材的文件夹"为单位）+ 封面准备 + 清理 的任务编排。

快扫流程（每个有素材的文件夹各跑一遍）：
1. 空文件夹跳过。
2. 登记该夹全部文件（卷+相对路径、大小、时间、类型；轻，不读画面）。
3. 取代表素材：<2 全取；≥2 均匀取 rep_samples 个（约 1/3、2/3，避开头尾）。
4. 收尾时只给代表素材准备封面并做 AI 分析，形成快速搜索底稿。
5. 已登记且未变化的文件夹自动跳过（按文件夹指纹）。
盘未挂载绝不判删除；隐藏夹跳过；可暂停/停止/继续（任务系统负责）。
"""
from __future__ import annotations
import os
from pathlib import Path
from collections.abc import Callable

from app import db
from app.config import get_cfg
from app.core import volumes, folders, assets as assets_mod, inheritance
from app.core import osplat
from app.core import files as fmod
from app.media import metadata, thumbnails
from app import tasks


# ── 枚举：从某根往下，找出所有"直接含媒体文件"的文件夹（相对卷根） ──
def enumerate_media_folders(mount: Path, root_abs: Path, volume_id: str | None = None,
                            *, checkpoint: Callable[[], None] | None = None) -> list[str]:
    mount, root_abs = mount.resolve(), root_abs.resolve()
    if not root_abs.is_relative_to(mount):
        raise ValueError("扫描目录超出所选卷")
    out: list[str] = []
    stack = [root_abs]
    visited: set[tuple[int, int]] = set()
    mount_device = mount.stat().st_dev
    while stack:
        if checkpoint:
            checkpoint()
        cur = stack.pop()
        try:
            if cur.is_symlink() or not cur.resolve().is_relative_to(root_abs):
                continue
            st = cur.stat()
        except OSError:
            continue
        identity = (st.st_dev, st.st_ino)
        if identity in visited or st.st_dev != mount_device:
            continue
        visited.add(identity)
        if fmod.is_ignored_library(cur):
            continue
        if volume_id:
            rel_cur = os.path.relpath(str(cur), str(mount)).replace(os.sep, "/")
            rel_cur = "" if rel_cur == "." else rel_cur
            if folders.is_hidden_path(volume_id, rel_cur):
                continue
        try:
            entries = list(cur.iterdir())
        except OSError:
            continue
        has_media = False
        for e in entries:
            if checkpoint:
                checkpoint()
            if osplat.should_skip_name(e.name) or e.is_symlink():
                continue
            if e.is_dir():
                if fmod.is_ignored_library(e):
                    continue
                stack.append(e)
            elif fmod.is_media(e):
                has_media = True
        if has_media:
            rel = os.path.relpath(str(cur), str(mount)).replace(os.sep, "/")
            out.append("" if rel == "." else rel)
    return out


def ensure_current_folder(volume_id: str, rel: str):
    """确保从根到该文件夹的每一级文件夹行都存在（浏览树+继承用）。"""
    parts = rel.split("/") if rel else []
    for i in range(len(parts) + 1):
        folders.ensure(volume_id, "/".join(parts[:i]))


def _media_files(folder_abs: Path) -> list[Path]:
    out = []
    try:
        for e in folder_abs.iterdir():
            if osplat.should_skip_name(e.name) or e.is_symlink():
                continue
            if e.is_dir() and fmod.is_ignored_library(e):
                continue
            if e.is_file() and fmod.is_media(e):
                out.append(e)
    except OSError:
        pass
    return out


def _pick_reps(asset_ids: list[str], kinds: list[str], n: int) -> list[str]:
    """可出缩略图的素材里，<n 全取；否则均匀取 n 个（避开头尾废镜）。"""
    thumbable = [aid for aid, k in zip(asset_ids, kinds) if k in fmod.THUMBABLE_KINDS]
    if len(thumbable) <= n:
        return thumbable
    idx = [round((i + 1) * len(thumbable) / (n + 1)) for i in range(n)]
    idx = sorted(set(min(len(thumbable) - 1, max(0, j)) for j in idx))
    return [thumbable[j] for j in idx]


def _folder_asset_scope(folder: dict) -> tuple[str, list]:
    """返回某文件夹及其子树的 SQL 范围；封面可来自直属素材或任一子夹。"""
    rel = (folder.get("rel_path") or "").strip("/")
    if rel:
        return (
            "fo.volume_id=? AND (fo.rel_path=? OR substr(fo.rel_path,1,length(?)+1)=?||'/')",
            [folder["volume_id"], rel, rel, rel],
        )
    return "fo.volume_id=?", [folder["volume_id"]]


def _cover_row_is_usable(row, mount: Path | None) -> bool:
    from app.media.saved_previews import valid
    return valid(row['thumb_path'])


def _repair_one_folder_cover(folder: dict, mount: Path | None) -> str:
    from app.media.saved_previews import select
    name, aid = select(folder)
    if name != (folder.get('cover_thumb') or ''):
        fields = {'cover_thumb': name}
        if folder.get('preview_asset_id') and aid != folder['preview_asset_id']:
            fields['preview_asset_id'] = ''
        folders.set_meta(folder['folder_id'], **fields)
    return name


def repair_folder_covers(folder_ids, *, include_ancestors: bool = True) -> dict[str, str]:
    """修复文件夹持久化封面，并可连同祖先一起清理/补位。

    删除素材、同步清理与重新打标共用这一条路径，避免只清空 cover_thumb 却没有
    重新选图。离线卷继续允许使用本地缩略图；在线卷不会选择原文件已丢失的记录。
    """
    pending: dict[str, dict] = {}
    for fid in dict.fromkeys(folder_ids or []):
        folder = folders.get(fid)
        if not folder:
            continue
        pending[folder["folder_id"]] = folder
        if include_ancestors:
            for ancestor in folders.ancestors(folder["volume_id"], folder["rel_path"]):
                pending[ancestor["folder_id"]] = ancestor
    if not pending:
        return {}

    mounts: dict[str, Path | None] = {}
    repaired: dict[str, str] = {}
    # 先修深层，再修父级；父级随后可从同一素材子树中得到稳定替代封面。
    ordered = sorted(
        pending.values(),
        key=lambda f: len((f.get("rel_path") or "").split("/")),
        reverse=True,
    )
    for folder in ordered:
        vid = folder["volume_id"]
        if vid not in mounts:
            mounts[vid] = None  # Saved pictures do not require an original-file probe.
        repaired[folder["folder_id"]] = _repair_one_folder_cover(folder, mounts[vid])
    return repaired


def _folders_needing_cover_repair(folder_ids) -> list[str]:
    """批量筛出空封面或缩略图文件已丢失的文件夹，避免大范围重扫产生 N 条查询。"""
    ids = list(dict.fromkeys(folder_ids or []))
    if not ids:
        return []
    out: list[str] = []
    thumbs_dir = get_cfg().thumbs_dir
    conn = db.connect()
    for chunk in db.chunks(ids):
        qs = ",".join("?" * len(chunk))
        for row in conn.execute(
                f"SELECT folder_id,cover_thumb FROM folders WHERE folder_id IN ({qs})", chunk).fetchall():
            cover = row["cover_thumb"] or ""
            if not cover or not (thumbs_dir / cover).is_file():
                out.append(row["folder_id"])
    return out


# ── 登记单个媒体文件（含内容指纹 + 搬家/改名识别） ──
def _needs_content_id(row: dict | None, size: int, mtime: float, mtime_ns: int | None = None) -> bool:
    if row is None:
        return True              # 新文件：必算（顺便用来找搬家的旧记录）
    if not row.get("content_id"):
        return True              # 旧记录还没指纹：补算
    old_ns = (row.get("facts") or {}).get("source_mtime_ns")
    changed_time = old_ns != mtime_ns if old_ns is not None and mtime_ns is not None else row.get("mtime") != mtime
    return row.get("size") != size or changed_time


def _find_moved(cid: str, source: Path | None = None, *, full_hash: str = "") -> dict | None:
    """抽样只召回候选；旧源的可信完整摘要与新源相同才允许自动接管。

    旧记录没有完整摘要时无法证明已消失文件的内容，保留两条记录供用户核对。
    多个同内容的缺失候选也不擅自决定哪份人工成果属于新文件。
    """
    if source is None:
        return None
    verified = []
    for cand in assets_mod.find_by_content(cid):
        old_full = (cand.get("facts") or {}).get("content_sha256") or ""
        if not old_full.startswith("sha256:"):
            continue
        m = volumes.resolve_mount(cand["volume_id"], refresh=True)
        if m is None:
            continue
        if not _confirmed_missing(cand["volume_id"], m, cand["rel_path"]):
            continue
        if not full_hash:
            full_hash, _ = fmod.full_content_id_ex(source)
        if full_hash and full_hash == old_full and _confirmed_missing(cand["volume_id"], m, cand["rel_path"]):
            verified.append(cand)
    return verified[0] if len(verified) == 1 else None


def register_media_asset(vid: str, fid: str, mount: Path, primary: Path, kind: str,
                         extra: dict | None = None, *, compute_cid: bool = True,
                         snapshot: fmod.DirectorySnapshot | None = None) -> str:
    """登记一个媒体文件：算/补内容指纹；新路径先按指纹找搬家/改名的旧记录，
    找得到就把旧记录迁过来（标签/星级/缩略图全保留），找不到才新建。

    compute_cid=False（浏览即登记走这条，1-2）：不在 HTTP 请求里同步读文件算指纹
    （头尾各 8MB，机械盘 500 个新文件能卡几分钟）。浏览只以文件系统身份识别
    同卷改名；内容指纹和跨卷迁移核对留给用户明确的扫描/体检任务。"""
    rel = os.path.relpath(str(primary), str(mount)).replace(os.sep, "/")
    if primary.is_symlink() or not primary.resolve().is_relative_to(mount.resolve()):
        raise ValueError("素材路径超出所选卷或是符号链接")
    st = primary.stat()  # 读取失败不能写入伪造的 0 字节版本并破坏已有分析。
    size, mtime = st.st_size, st.st_mtime
    row = assets_mod.get_by_path(vid, rel)
    needs = _needs_content_id(row, size, mtime, st.st_mtime_ns)
    cid, cid_err = "", ""
    full_hash = ""
    if needs and compute_cid:
        cid, cid_err = fmod.content_id_ex(primary)
        # 小文件可低成本保存完整身份；大视频不在常规扫描时强制通读。
        if cid and size <= 16 * 1024 * 1024:
            full_hash, _ = fmod.full_content_id_ex(primary)
    if row is None and cid:
        moved = _find_moved(cid, primary, full_hash=full_hash)
        if moved:
            assets_mod.rehome(moved["asset_id"], volume_id=vid, folder_id=fid,
                              rel_path=rel, name=primary.name)
    # NTFS file IDs may exceed the signed SQLite INTEGER range. Keep them
    # as exact decimal strings in JSON and bind the same type for lookup.
    source_ino = st.st_ino if st.st_ino < 2**63 else str(st.st_ino)
    source_dev = st.st_dev if 0 <= st.st_dev < 2**63 else str(st.st_dev)
    if row is None and not cid and st.st_ino > 0:
        # Finder renames preserve filesystem identity. Match the original inode
        # without opening its contents; require size/time and a missing old path.
        candidate_rows = db.connect().execute(
            "SELECT * FROM assets WHERE volume_id=? AND size=? AND mtime=? "
            "AND json_extract(facts_json,'$.source_dev')=? "
            "AND json_extract(facts_json,'$.source_ino')=? "
            "AND json_extract(facts_json,'$.source_mtime_ns')=?",
            (vid, size, mtime, source_dev, source_ino, st.st_mtime_ns),
        ).fetchall()
        verified = [candidate for candidate in candidate_rows
                    if candidate["rel_path"] != rel and _confirmed_missing(vid, mount, candidate["rel_path"])]
        if len(verified) == 1:
            assets_mod.rehome(verified[0]["asset_id"], volume_id=vid, folder_id=fid,
                              rel_path=rel, name=primary.name)
    facts: dict = {"extra": extra or {}, "source_mtime_ns": st.st_mtime_ns,
                   "source_dev": source_dev, "source_ino": source_ino}
    if full_hash:
        facts["content_sha256"] = full_hash
    capture_changed = False
    if kind in ("video", "film"):
        # 同名 SRT 只作为主视频的拍摄元数据，不单独登记成一条素材。
        capture = metadata.read_capture_sidecar(primary, snapshot=snapshot)
        old_capture = ((row or {}).get("facts") or {}).get("capture_metadata")
        capture_changed = (row is not None and metadata.capture_semantic_summary(old_capture)
                           != metadata.capture_semantic_summary(capture))
        facts["capture_metadata"] = capture or None
    if cid_err:
        facts["fingerprint_error"] = cid_err      # 2-2：失败留痕，体检页可见可重试
    aid = assets_mod.upsert(vid, fid, rel, primary.name, kind, size, mtime,
                            content_id=cid, facts=facts)
    if capture_changed and not row.get("locked"):
        # 已打标素材发现新增/变化/删除的遥测后，下一次扫描会自然重新打标。
        assets_mod.set_fields(aid, status="pending")
    if cid and row is not None and (row.get("facts") or {}).get("fingerprint_error"):
        assets_mod.merge_facts(aid, {"fingerprint_error": None})   # 这次算成了：清掉旧错误
    if needs and not compute_cid and row is not None and row.get("content_id"):
        # 内容变了但这次没算：清掉旧指纹交给后台补算，防止陈旧指纹误判重复/搬家
        assets_mod.set_fields(aid, content_id="")
    return aid


# ════════════════ 任务处理器 ════════════════
def _h_quick_index(task: dict, folder_rel: str):
    cfg = get_cfg()
    scope = db.jloads(task["scope_json"], {})
    vid = scope.get("volume_id")
    mount = volumes.resolve_mount(vid)
    if mount is None:
        raise RuntimeError("卷离线")
    folder_abs = mount / folder_rel if folder_rel else mount
    if folder_abs.is_symlink() or not folder_abs.resolve().is_relative_to(mount.resolve()):
        raise RuntimeError("扫描目录已变化或超出所选卷")
    snapshot = fmod.directory_snapshot(folder_abs)
    media = [p for p in snapshot.files if not osplat.should_skip_name(p.name) and fmod.is_media(p)]
    if not media:
        return
    ensure_current_folder(vid, folder_rel)
    fid = folders.ensure(vid, folder_rel)
    fp = fmod.folder_fingerprint(media, snapshot=snapshot)
    existing = folders.get(fid)
    if existing and existing.get("fingerprint") == fp:
        if existing.get("scan_state") == "queued":
            folders.set_meta(fid, scan_state="none")
        # A previous browse has already recorded the directory fingerprint but
        # deliberately read no file contents. Explicit scanning still completes
        # the duplicate/move identities before skipping unchanged metadata.
        for asset in assets_mod.in_folder(fid):
            if not asset.get("content_id"):
                if task.get("task_id"):
                    tasks.checkpoint(task["task_id"])
                _h_content_id(task, asset["asset_id"])
        inheritance.recompute_subtree(vid, folder_rel)
        return   # 内容未变化，只补齐本次显式扫描要求的指纹

    descs = fmod.classify(folder_abs, media, cfg)
    asset_ids, kinds, seen_rels = [], [], set()
    for d in descs:
        if task.get("task_id"):
            tasks.checkpoint(task["task_id"])
        aid = register_media_asset(vid, fid, mount, d["primary"], d["kind"], d.get("extra", {}), snapshot=snapshot)
        asset_ids.append(aid)
        kinds.append(d["kind"])
        seen_rels.add(os.path.relpath(str(d["primary"]), str(mount)).replace(os.sep, "/"))

    # 顺手同步：本夹里文件已消失的记录直接清掉（重扫只增不减的问题）。
    # 有人工痕迹的（标签/星级/锁定/备注）保留——给搬家识别或手动「同步」处理，避免误删人工成果。
    tagged_ids = {r[0] for r in db.connect().execute(
        "SELECT DISTINCT asset_id FROM asset_tags WHERE asset_id IN "
        "(SELECT asset_id FROM assets WHERE folder_id=?)", (fid,)).fetchall()}
    for old in assets_mod.in_folder(fid):
        if old["rel_path"] in seen_rels or not _confirmed_missing(vid, mount, old["rel_path"]):
            continue
        valuable = (old.get("score") or old.get("locked") or old.get("note")
                    or old["asset_id"] in tagged_ids)
        if valuable:
            continue
        thumb = old.get("thumb_path")
        if thumb:
            tp = cfg.thumbs_dir / thumb
            if tp.exists():
                try:
                    tp.unlink()
                except OSError:
                    pass
        assets_mod.delete(old["asset_id"])

    reps = set(_pick_reps(asset_ids, kinds, cfg.rep_samples))
    for aid in asset_ids:
        assets_mod.set_facts(aid, {"is_rep": 1 if aid in reps else 0})

    folders.set_meta(fid, fingerprint=fp, asset_count=len(asset_ids), scan_state="none")
    inheritance.recompute_many(asset_ids)


def _assets_for_scope(scope: dict, *, reps_only: bool = False) -> list[dict]:
    vid = scope.get("volume_id")
    root = (scope.get("rel_path") or "").strip("/")
    if not vid:
        return []
    sql = (
        "SELECT asset_id, folder_id, thumb_path, thumb_lut, status, locked FROM assets "
        "WHERE volume_id=? AND (?='' OR rel_path=? OR substr(rel_path,1,length(?)+1)=?||'/') "
        "AND kind IN ('photo','video','film','timelapse','raw','red')"
    )
    args = [vid, root, root, root, root]
    if reps_only:
        sql += " AND (facts_json LIKE ? OR facts_json LIKE ?)"
        args += ['%"is_rep": 1%', '%"is_rep":1%']
    rows = db.connect().execute(sql + " ORDER BY rel_path", args).fetchall()
    return [dict(r) for r in rows]


def _needs_tag(status: str | None) -> bool:
    return (status or "pending") in ("pending", "failed")


def _capture_lut_refresh_ids(rows: list[dict]) -> list[str]:
    """Existing DJI previews whose stored LUT no longer matches trusted SRT.

    This runs in scan finalization even when a folder fingerprint was unchanged,
    so libraries indexed before DJI SRT auto-LUT support are upgraded by one
    ordinary rescan.  Manual asset/folder LUTs (including ``__none__``) win.
    """
    eligible = [r for r in rows if r.get("thumb_path") and not r.get("locked")]
    if not eligible:
        return []
    row_by_id = {r["asset_id"]: r for r in eligible}
    candidates, profiles = [], {}
    for asset in assets_mod.get_many(list(row_by_id)):
        profile = metadata.capture_lut_profile(
            (asset.get("facts") or {}).get("capture_metadata")
        )
        if profile is None:
            continue
        candidates.append(asset)
        profiles[asset["asset_id"]] = profile
    if not candidates:
        return []

    effective = inheritance.effective_many(candidates)
    auto_enabled = bool(getattr(get_cfg(), "auto_lut", True))
    refresh = []
    for asset in candidates:
        aid = asset["asset_id"]
        manual = (effective.get(aid) or {}).get("lut")
        desired = manual if manual else (profiles[aid] if auto_enabled else "")
        # generate() stores every form of explicit original/straight-through as "".
        desired_stored = "" if desired in (None, "", "原片", "无LUT", thumbnails.NONE_LUT) else desired
        current = row_by_id[aid].get("thumb_lut") or ""
        if current != desired_stored:
            refresh.append(aid)
    return refresh


def _inherited_ai_snapshot(params: dict) -> dict:
    """A resumed parent cannot choose today's model for a new child task."""
    snapshot = params.get('ai_snapshot')
    if not isinstance(snapshot, dict) or not snapshot:
        raise RuntimeError('旧扫描任务缺少模型快照，已停止后续 AI；请按设置中选定的连接重新创建任务')
    from app.ai.connections import config_for
    try:
        config_for('tagging', snapshot)
    except (ValueError, OSError) as exc:
        raise RuntimeError(f'扫描任务模型快照不可用：{exc}') from exc
    return snapshot


def _finalize_quick_index(task: dict):
    """收尾默认增量；「打标」可显式要求用当前模型重新分析已有结果。"""
    scope = db.jloads(task["scope_json"], {})
    params = db.jloads(task["params_json"], {})
    if task.get("task_id"):
        tasks.checkpoint(task["task_id"])
    mode = params.get("mode") or "quick"
    reanalyze = bool(params.get("reanalyze")) and mode == "full"
    rows = _assets_for_scope(scope, reps_only=(mode != "full"))
    repair_folder_covers(_folders_needing_cover_repair(r["folder_id"] for r in rows), include_ancestors=True)
    # Indexing and tagging no longer need a persistent thumbnail stage. The AI
    # worker decodes just its bounded sample set and removes it after the request.
    ids = [r["asset_id"] for r in rows
           if not r["locked"] and r["status"] != "ignored"
           and (reanalyze or _needs_tag(r["status"]))]
    if ids:
        snapshot = _inherited_ai_snapshot(params)
        title = "打标·生成描述与标签" if mode == "full" else "快扫·生成描述与标签"
        tasks.create_task("ai", "fine_tag", title, ids, scope=scope,
                          params={"ai_snapshot": snapshot},
                          idempotency_key=f"{task['task_id']}:ready-analysis" if task.get("task_id") else None)


def _finalize_thumb_gen(task: dict):
    params = db.jloads(task["params_json"], {})
    if params.get("next") != "fine":
        return
    if task.get("task_id"):
        tasks.checkpoint(task["task_id"])
    reanalyze = bool(params.get("reanalyze"))
    rows = db.connect().execute(
        "SELECT item_key FROM task_items WHERE task_id=? AND status='done'",
        (task["task_id"],),
    ).fetchall()
    ids = []
    for r in rows:
        a = assets_mod.get(r[0])
        if (a and not a.get("locked")
                and a.get("status") != "ignored"
                and (reanalyze or _needs_tag(a.get("status")))):
            ids.append(a["asset_id"])
    if ids:
        snapshot = _inherited_ai_snapshot(params)
        if task.get("task_id"):
            tasks.checkpoint(task["task_id"])
        scope = db.jloads(task["scope_json"], {})
        tasks.create_task(
            "ai", "fine_tag", params.get("ai_title") or "打标·生成描述与标签",
            list(dict.fromkeys(ids)), scope=scope,
            params={"ai_snapshot": snapshot},
            idempotency_key=f"{task['task_id']}:prepared-analysis" if task.get("task_id") else None,
        )


def _h_preview_tree(task: dict, root_rel: str):
    """Explicit discovery for a whole folder/disk, without fingerprinting or AI."""
    scope = db.jloads(task['scope_json'], {})
    params = db.jloads(task['params_json'], {})
    vid = scope['volume_id']
    from app.media.saved_previews import excluded
    if excluded(task.get('task_id'), {'volume_id': vid, 'rel_path': root_rel}): return
    mount = volumes.resolve_mount(vid)
    if mount is None: raise RuntimeError('卷离线；可压缩已有预览图，连接后继续生成')
    root = mount / root_rel
    discovered = enumerate_media_folders(mount, root, vid, checkpoint=lambda: tasks.checkpoint(task['task_id']))
    for rel in discovered:
        tasks.checkpoint(task['task_id'])
        from app.media.saved_previews import excluded
        if excluded(task.get('task_id'), {'volume_id': vid, 'rel_path': rel}): continue
        ensure_current_folder(vid, rel)
        fid = folders.ensure(vid, rel)
        snapshot = fmod.directory_snapshot(mount / rel)
        media = [p for p in snapshot.files if not osplat.should_skip_name(p.name) and fmod.is_media(p)]
        ids = []
        for item in fmod.classify(mount / rel, media, get_cfg()):
            tasks.checkpoint(task['task_id'])
            ids.append(register_media_asset(vid, fid, mount, item['primary'], item['kind'], item.get('extra', {}), compute_cid=False, snapshot=snapshot))
        folders.set_meta(fid, fingerprint=fmod.folder_fingerprint(media, snapshot=snapshot), asset_count=len(ids))
        inheritance.recompute_many(ids)
        # Append durable asset items to this same task. The task manager picks
        # them up on its next pass, keeping pause/cancel/restart one lifecycle.
        from app.media import saved_previews
        selected = []
        for aid in ids:
            tasks.checkpoint(task['task_id'])
            a = assets_mod.get(aid)
            if params.get('preview_mode') == 'fill' and not saved_previews.needs_generation(a): continue
            selected.append('asset:' + aid)
        def append(conn):
            conn.executemany("INSERT OR IGNORE INTO task_items(task_id,item_key,status) VALUES (?,?,'pending')", [(task['task_id'], k) for k in selected])
            conn.execute('UPDATE tasks SET total=(SELECT COUNT(*) FROM task_items WHERE task_id=?) WHERE task_id=?', (task['task_id'], task['task_id']))
        db.write(append)


def _h_preview_scope(task: dict, key: str):
    if key.startswith('asset:'):
        return _h_thumb_gen(task, key[6:])
    return _h_preview_tree(task, key)


class _PreviewTaskStop:
    def __init__(self, tid, asset):
        self.tid, self.asset = tid, asset
    def is_set(self):
        from app.media.saved_previews import excluded
        return bool((self.tid and tasks.should_stop(self.tid)) or excluded(self.tid, self.asset))


def _h_thumb_gen(task: dict, asset_id: str):
    from app.media import saved_previews, cancellation
    a = assets_mod.get(asset_id)
    if not a or saved_previews.excluded(task.get('task_id'), a):
        return
    mode = db.jloads(task.get('params_json'), {}).get('preview_mode', 'fill')
    if mode == 'fill' and not saved_previews.needs_generation(a):
        return
    try:
        with cancellation.scope(_PreviewTaskStop(task.get('task_id'), a)):
            res = (saved_previews.compress(asset_id) if mode == 'compress'
                   else thumbnails.regenerate_effective(asset_id))
    except cancellation.PreviewCancelled:
        if saved_previews.excluded(task.get('task_id'), a):
            return
        raise tasks.TaskInterrupted('预览图任务已暂停或停止')
    if not res.get('ok'):
        if res.get('error') == 'hidden': return
        raise RuntimeError('卷离线，已有预览图保留' if res.get('error') == 'offline' else res.get('error') or '预览图生成失败')
    repair_folder_covers([a['folder_id']], include_ancestors=True)


def _h_content_id(task: dict, asset_id: str):
    """补算内容指纹（重复检测/搬家识别的前提）。

    1-2 之后浏览登记不再同步算指纹，这里多了延迟搬家识别：本行还是"干净占位"
    （无标签/星级/备注/锁定/缩略图，即浏览刚登记的样子）且旧位置有同指纹记录、
    其文件确实已不在（卷在线）→ 把旧记录整体迁过来（标签/星级/缩略图全保留），
    删掉占位行。若用户在补算前已经对新行打了标/生了图，则不合并（交给「同步」清旧行）。"""
    a = assets_mod.get(asset_id)
    if not a or a.get("content_id"):
        return
    src = volumes.abspath(a)
    if src is None:
        raise RuntimeError("卷离线")
    if not src.exists():
        return
    cid, cid_err = fmod.content_id_ex(src)
    if not cid:
        # 2-2：失败留痕（权限/占用等），体检页显示计数并提供"重试失败项"
        assets_mod.merge_facts(asset_id, {"fingerprint_error": cid_err or "未知原因"})
        return
    if (a.get("facts") or {}).get("fingerprint_error"):
        assets_mod.merge_facts(asset_id, {"fingerprint_error": None})
    full_hash = ""
    if src.stat().st_size <= 16 * 1024 * 1024:
        full_hash, _ = fmod.full_content_id_ex(src)
    placeholder = not (a.get("score") or a.get("locked") or a.get("note")
                       or a.get("thumb_path") or assets_mod.own_tag_ids(asset_id))
    if placeholder:
        conn = db.connect()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_items'").fetchone():
            placeholder = conn.execute("SELECT 1 FROM project_items WHERE asset_id=? LIMIT 1", (asset_id,)).fetchone() is None
    if placeholder:
        moved = _find_moved(cid, src, full_hash=full_hash)
        if moved and moved["asset_id"] != asset_id:
            assets_mod.delete(asset_id)
            new_id = assets_mod.rehome(moved["asset_id"], volume_id=a["volume_id"],
                                       folder_id=a["folder_id"], rel_path=a["rel_path"],
                                       name=a["name"])
            assets_mod.set_fields(new_id, content_id=cid)
            inheritance.recompute(new_id)
            return
    assets_mod.set_fields(asset_id, content_id=cid)
    if full_hash:
        assets_mod.merge_facts(asset_id, {"content_sha256": full_hash})


def _confirmed_missing(volume_id: str, mount: Path, rel_path: str) -> bool:
    """Only a genuine ENOENT on a still-identical, readable mount permits deletion."""
    path = mount / rel_path
    if not path.resolve().is_relative_to(mount.resolve()):
        return False
    try:
        path.stat()
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    verified = volumes.resolve_mount(volume_id, refresh=True)
    if verified is None or verified.resolve() != mount.resolve():
        return False
    parent = path.parent
    while parent.is_relative_to(mount):
        try:
            # Distinguish an accessible but removed folder from permissions/I/O failure.
            with os.scandir(parent) as entries:
                next(entries, None)
            return True
        except FileNotFoundError:
            if parent == mount:
                return False
            parent = parent.parent
        except OSError:
            return False
    return False


def _h_cleanup(task: dict, folder_id: str):
    f = folders.get(folder_id)
    if not f:
        return
    mount = volumes.resolve_mount(f["volume_id"], refresh=True)
    if mount is None:
        return   # 盘未挂载 → 绝不判删除
    for a in assets_mod.in_folder(folder_id):
        if task.get("task_id"):
            tasks.checkpoint(task["task_id"])
        if _confirmed_missing(f["volume_id"], mount, a["rel_path"]):
            thumb = a.get("thumb_path")
            if thumb:
                tp = get_cfg().thumbs_dir / thumb
                if tp.exists():
                    try:
                        tp.unlink()
                    except OSError:
                        pass
            assets_mod.delete(a["asset_id"])
    repair_folder_covers([folder_id], include_ancestors=True)


def _h_quick_tree(task: dict, root_rel: str):
    """Keep discovery in the same queue lifecycle as indexing and subsequent sync cleanup."""
    tid = task["task_id"]
    tasks.checkpoint(tid)
    scope = db.jloads(task["scope_json"], {})
    # Discovery is read-only with respect to original files; an unverified fallback
    # volume can be browsed/indexed, while deletion and ownership transfer stay blocked.
    mount = volumes.resolve_mount(scope["volume_id"])
    if mount is None:
        raise RuntimeError("卷离线，目录发现已暂停")
    root = mount / root_rel
    if not root.is_dir():
        raise RuntimeError("扫描目录不存在或无法读取")
    discovered = enumerate_media_folders(
        mount, root, scope["volume_id"], checkpoint=lambda: tasks.checkpoint(tid),
    )
    for rel in discovered:
        tasks.checkpoint(tid)
        _h_quick_index(task, rel)


def register_all():
    """注册本模块的任务处理器。AI 打标在 tagging.py。"""
    tasks.register("quick_index", _h_quick_index, finalize=_finalize_quick_index)
    tasks.register("quick_tree", _h_quick_tree, finalize=_finalize_quick_index)
    tasks.register("thumb_gen", _h_thumb_gen, finalize=_finalize_thumb_gen)
    tasks.register("preview_compress", _h_thumb_gen)
    tasks.register("preview_tree", _h_preview_scope, workers=1)
    tasks.register("cleanup", _h_cleanup)
    tasks.register("content_id", _h_content_id)
    from app.scan import tagging
    from app import export
    tagging.register()
    export.register()


def backfill_content_ids() -> dict:
    """给所有还没内容指纹、且卷在线的素材补算指纹（在 text 队列后台跑）。"""
    rows = db.connect().execute(
        "SELECT asset_id, volume_id FROM assets WHERE content_id IS NULL OR content_id=''"
    ).fetchall()
    online = {v["volume_id"] for v in volumes.list_volumes() if v.get("online")}
    ids = [r["asset_id"] for r in rows if r["volume_id"] in online]
    skipped = len(rows) - len(ids)
    if not ids:
        return {"ok": True, "count": 0, "task_id": None, "offline_skipped": skipped}
    tid = tasks.create_task("text", "content_id", "补算指纹", ids)
    return {"ok": True, "count": len(ids), "task_id": tid, "offline_skipped": skipped}


# ════════════════ 对外入口（建任务） ════════════════
def quick_import(root_path: str, mode: str = "quick", title: str | None = None,
                 reanalyze: bool = False) -> dict:
    """快扫/打标文件夹：登记素材并临时取样分析。默认只补未完成项。"""
    root_abs = Path(root_path).resolve()
    if not root_abs.is_dir():
        raise ValueError("请选择存在且可读取的文件夹")
    info = volumes.identify(root_abs)
    scope = {"volume_id": info["volume_id"], "rel_path": info["rel_path"]}
    mode = "full" if mode == "full" else "quick"
    title = title or f"{'打标' if mode == 'full' else '快扫'} {info['name']}"
    tid = tasks.create_task(
        "index", "quick_tree", title, [info["rel_path"]], scope=scope,
        params={"mode": mode, "reanalyze": bool(reanalyze)},
    )
    return {"ok": True, "folders": 0, "discovering": True, "task_id": tid, "volume": info}


def fill_thumbs(volume_id: str, rel_path: str, *, mode: str = 'fill') -> dict:
    """Explicit save scope; durable task items preserve progress over pause/restart."""
    from app.media import saved_previews
    fid = folders.ensure(volume_id, rel_path)
    folders.set_meta(fid, save_previews=1)
    rows = saved_previews.scope_assets(volume_id, rel_path)
    if mode != 'compress':
        tid = tasks.create_task('thumb', 'preview_tree', '生成预览图 · ' + ('重新生成' if mode == 'regenerate' else '补齐'), [rel_path], scope={'volume_id': volume_id, 'rel_path': rel_path}, params={'preview_mode': mode})
        return {'ok': True, 'task_id': tid, 'count': len(rows), 'discovering': True}
    return saved_previews.queue([a['asset_id'] for a in rows], mode=mode,
                               scope={'volume_id': volume_id, 'rel_path': rel_path})


def fine_tag(volume_id: str, rel_path: str | None = None,
             asset_ids: list[str] | None = None, title: str = "AI分析") -> dict:
    """兼容入口：逐素材生成 AI 标签与描述。新界面统一从「打标」进入。"""
    if asset_ids is None:
        conn = db.connect()
        rel = (rel_path or "").strip("/")
        asset_ids = [r[0] for r in conn.execute(
            "SELECT asset_id FROM assets WHERE volume_id=? AND (?='' OR rel_path=? OR substr(rel_path,1,length(?)+1)=?||'/') "
            "AND locked=0 AND status!='ignored'",
            (volume_id, rel, rel, rel, rel)).fetchall()]
    if not asset_ids:
        return {"ok": True, "count": 0, "task_id": None}
    tid = tasks.create_task("ai", "fine_tag", title, asset_ids,
                            scope={"volume_id": volume_id, "rel_path": rel_path or ""})
    return {"ok": True, "count": len(asset_ids), "task_id": tid}


def organize_assets(asset_ids: list[str], *, reanalyze: bool = False) -> dict:
    """Tag registered originals directly; temporary evidence is owned by each job."""
    rows = [a for a in assets_mod.get_many(list(dict.fromkeys(asset_ids))) if a]
    unlocked = [a for a in rows if not a.get("locked") and a.get("status") != "ignored"]
    ready = [a["asset_id"] for a in unlocked if reanalyze or _needs_tag(a.get("status"))]
    scope = {"volume_id": unlocked[0]["volume_id"], "rel_path": ""} if unlocked else {}
    fine_task = (tasks.create_task("ai", "fine_tag", "打标·生成描述与标签", ready, scope=scope)
                 if ready else None)
    return {"ok": True, "count": len(unlocked), "prepare_count": 0,
            "analyze_count": len(ready), "locked_skipped": sum(1 for a in rows if a.get("locked")),
            "ignored_skipped": sum(1 for a in rows if a.get("status") == "ignored"),
            "thumb_task": None, "fine_task": fine_task, "reanalyze": bool(reanalyze)}


def cleanup_scope(volume_id: str, rel_path: str = "") -> dict:
    """清理丢失：盘在线时同步清掉已删除文件的库记录（不碰原文件）。"""
    if volumes.resolve_mount(volume_id, refresh=True) is None:
        return {"ok": False, "error": "卷离线，跳过清理（绝不判删除）"}
    conn = db.connect()
    rel = rel_path.strip("/")
    fids = [r[0] for r in conn.execute(
        "SELECT folder_id FROM folders WHERE volume_id=? AND (?='' OR rel_path=? OR substr(rel_path,1,length(?)+1)=?||'/')",
        (volume_id, rel, rel, rel, rel)).fetchall()]
    if not fids:
        return {"ok": True, "count": 0, "task_id": None}
    tid = tasks.create_task("index", "cleanup", "清理丢失", fids,
                            scope={"volume_id": volume_id, "rel_path": rel})
    return {"ok": True, "folders": len(fids), "task_id": tid}
