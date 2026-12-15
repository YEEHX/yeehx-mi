"""Assets for the lightweight tag model."""
from __future__ import annotations

from app import db
from app.core.ids import asset_id as mk_aid


def upsert(volume_id: str, folder_id: str, rel_path: str, name: str, kind: str,
           size: int, mtime: float, content_id: str = "", facts: dict | None = None) -> str:
    aid = mk_aid(volume_id, rel_path)

    def _w(conn):
        row = conn.execute("SELECT * FROM assets WHERE asset_id=?", (aid,)).fetchone()
        t = db.now()
        if row:
            nf = db.jloads(row["facts_json"], {}) or {}
            old_ns = nf.get("source_mtime_ns")
            new_ns = (facts or {}).get("source_mtime_ns")
            changed = (
                row["size"] != size
                or (old_ns != new_ns if old_ns is not None and new_ns is not None else row["mtime"] != mtime)
                or bool(content_id and row["content_id"] and content_id != row["content_id"])
            )
            # A timestamp-only touch with two complete matching digests is harmless.
            old_full, new_full = nf.get("content_sha256"), (facts or {}).get("content_sha256")
            if old_full and old_full == new_full and row["size"] == size:
                changed = False
            if changed:
                for key in ("content_sha256", "color", "duration", "fps", "width", "height",
                            "codec", "rotation", "rep_ts", "preview_ts", "auto_lut", "ai_provenance",
                            "capture_metadata"):
                    nf.pop(key, None)
                nf["source_changed_at"] = t
                if row["locked"]:
                    # Locked annotations are human decisions: keep them visible, but
                    # record that they refer to a prior source version for review.
                    nf["locked_source_changed"] = True
                else:
                    from app.scan.tagging import AI_MANAGED_SOURCES
                    qs = ",".join("?" * len(AI_MANAGED_SOURCES))
                    conn.execute(
                        f"DELETE FROM asset_tags WHERE asset_id=? AND source IN ({qs})",
                        [aid, *sorted(AI_MANAGED_SOURCES)],
                    )
                    conn.execute(
                        "UPDATE assets SET desc_ai=CASE WHEN desc_locked=1 THEN desc_ai ELSE '' END,"
                        "status=CASE WHEN status='ignored' THEN status ELSE 'pending' END WHERE asset_id=?",
                        (aid,),
                    )
                nf["preview_stale"] = True  # Keep the last usable picture until its replacement is verified.
                from app.core import semantic
                semantic.mark_dirty([aid], reason="source_content_changed", conn=conn)
            if facts:
                nf.update(facts)
            # content_id 传空串表示"这次没算"，保留旧值；算了才覆盖
            conn.execute(
                "UPDATE assets SET folder_id=?,name=?,kind=?,size=?,mtime=?,"
                "content_id=COALESCE(NULLIF(?,''),content_id),facts_json=?,updated_at=? "
                "WHERE asset_id=?",
                (folder_id, name, kind, size, mtime, content_id or "", db.jdumps(nf), t, aid),
            )
            if changed and not content_id:
                conn.execute("UPDATE assets SET content_id='' WHERE asset_id=?", (aid,))
            return changed
        else:
            conn.execute(
                "INSERT INTO assets(asset_id,volume_id,folder_id,rel_path,name,kind,size,mtime,content_id,"
                "facts_json,status,score,desc_locked,locked,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,0,0,0,?,?)",
                (aid, volume_id, folder_id, rel_path, name, kind, size, mtime, content_id or "",
                 db.jdumps(facts or {}), "pending", t, t),
            )
    changed = db.write(_w)
    if changed:
        from app.core import inheritance
        inheritance.recompute(aid)
    return aid


def get(asset_id: str) -> dict | None:
    r = db.connect().execute("SELECT * FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
    return _row(r) if r else None


def get_by_path(volume_id: str, rel_path: str) -> dict | None:
    r = db.connect().execute(
        "SELECT * FROM assets WHERE volume_id=? AND rel_path=?", (volume_id, rel_path)
    ).fetchone()
    return _row(r) if r else None


def find_by_content(content_id: str, volume_id: str | None = None) -> list[dict]:
    """按内容指纹找素材（重复检测/搬家识别）。"""
    if not content_id:
        return []
    q = "SELECT * FROM assets WHERE content_id=?"
    args: list = [content_id]
    if volume_id:
        q += " AND volume_id=?"
        args.append(volume_id)
    return [_row(r) for r in db.connect().execute(q, args).fetchall()]


def rehome(old_id: str, *, volume_id: str, folder_id: str, rel_path: str, name: str) -> str:
    """改名/移动后的素材迁到新路径：asset_id 由 卷+相对路径 派生，所以连主键一起迁，
    标签/排除/生效索引/缩略图全部保留。返回新 asset_id。"""
    new_id_ = mk_aid(volume_id, rel_path)
    if new_id_ == old_id:
        return old_id
    old = get(old_id)
    if not old or get(new_id_):
        return old_id

    def _w(conn):
        t = db.now()
        conn.execute(
            "UPDATE assets SET asset_id=?, volume_id=?, folder_id=?, rel_path=?, name=?, updated_at=? "
            "WHERE asset_id=?",
            (new_id_, volume_id, folder_id, rel_path, name, t, old_id),
        )
        for table in ("asset_tags", "asset_tag_excludes", "asset_effective"):
            conn.execute(f"UPDATE OR IGNORE {table} SET asset_id=? WHERE asset_id=?", (new_id_, old_id))
            conn.execute(f"DELETE FROM {table} WHERE asset_id=?", (old_id,))
        # 新子系统的表可能尚未初始化，也可能来自比本版本新的库；只在表存在时迁移。
        # project_items 的失效引用清理策略由项目模块负责，这里只处理素材改名/搬家时的主键接管。
        optional = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('project_items','asset_embeddings','asset_embedding_dirty','asset_semantic_state','asset_clips','project_asset_sources','project_selection_order')"
        ).fetchall()}
        for table in ("project_items", "asset_embeddings", "asset_embedding_dirty", "asset_semantic_state", "asset_clips", "project_asset_sources"):
            if table in optional:
                conn.execute(f"UPDATE OR IGNORE {table} SET asset_id=? WHERE asset_id=?", (new_id_, old_id))
                conn.execute(f"DELETE FROM {table} WHERE asset_id=?", (old_id,))
        if "project_selection_order" in optional:
            conn.execute("UPDATE OR IGNORE project_selection_order SET selection_id=? WHERE selection_id=?", ('asset:' + new_id_, 'asset:' + old_id))
            conn.execute("DELETE FROM project_selection_order WHERE selection_id=?", ('asset:' + old_id,))
        if "asset_embeddings" in optional:
            from app.core import semantic
            semantic.mark_dirty([new_id_], reason="path_changed", conn=conn)
        db.fts_delete(conn, old_id)   # FTS 由调用方 recompute 重建

    db.write(_w)

    if old.get("thumb_path"):
        from app.config import get_cfg
        cfg = get_cfg()
        src = cfg.thumbs_dir / old["thumb_path"]
        new_name = f"{new_id_}.jpg"
        try:
            if src.exists():
                src.rename(cfg.thumbs_dir / new_name)
                set_fields(new_id_, thumb_path=new_name)
            else:
                # 旧缩略图文件已丢失：清掉引用，避免悬空路径（空白卡）
                set_fields(new_id_, thumb_path="", thumb_lut="")
        except OSError:
            pass
    return new_id_


def get_many(asset_ids: list[str]) -> list[dict]:
    if not asset_ids:
        return []
    conn = db.connect()
    by = {}
    for ch in db.chunks(asset_ids):
        qs = ",".join("?" * len(ch))
        for r in conn.execute(f"SELECT * FROM assets WHERE asset_id IN ({qs})", ch).fetchall():
            by[r["asset_id"]] = _row(r)
    return [by[a] for a in asset_ids if a in by]


def in_folder(folder_id: str) -> list[dict]:
    rows = db.connect().execute("SELECT * FROM assets WHERE folder_id=? ORDER BY name", (folder_id,)).fetchall()
    return [_row(r) for r in rows]


_HUMAN_SOURCE_RANK = {"ai_reviewed_alias": 1, "ai_reviewed": 2, "manual": 3}


def add_own(asset_id: str, tag_id: str, source: str = "manual"):
    """添加素材自有标签。

    用户手动确认一个已由 AI 添加的标签时，必须把 source 升级成人工来源；否则下一次
    AI 对账会把它误认为旧 AI 结果删除。反方向永不发生：AI 不能覆盖 manual/已复核来源。
    """
    def _w(conn):
        t = db.now()
        human = source in _HUMAN_SOURCE_RANK
        effective_before = conn.execute(
            "SELECT 1 FROM asset_effective WHERE asset_id=? AND field='tag' AND value=?",
            (asset_id, tag_id),
        ).fetchone() is not None
        semantic_changed = False
        excluded = conn.execute(
            "SELECT 1 FROM asset_tag_excludes WHERE asset_id=? AND tag_id=?", (asset_id, tag_id)
        ).fetchone()
        # “排除”是用户的显式否定。自动流程不能通过重新命中同一标签把它撤销；
        # 只有人工重新添加才代表用户改变了主意。
        if excluded and not human:
            return
        row = conn.execute(
            "SELECT source FROM asset_tags WHERE asset_id=? AND tag_id=?", (asset_id, tag_id)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO asset_tags(asset_id,tag_id,source,created_at) VALUES (?,?,?,?)",
                (asset_id, tag_id, source, t),
            )
            semantic_changed = not effective_before
        else:
            old_source = str(row["source"] or "")
            if _HUMAN_SOURCE_RANK.get(source, 0) > _HUMAN_SOURCE_RANK.get(old_source, 0):
                conn.execute(
                    "UPDATE asset_tags SET source=?, created_at=? WHERE asset_id=? AND tag_id=?",
                    (source, t, asset_id, tag_id),
                )
        if human:
            removed_exclusion = conn.execute(
                "DELETE FROM asset_tag_excludes WHERE asset_id=? AND tag_id=?", (asset_id, tag_id)
            ).rowcount
            semantic_changed = semantic_changed or bool(removed_exclusion and not effective_before)
        if semantic_changed:
            from app.core import semantic
            semantic.mark_dirty([asset_id], reason="tag_changed", conn=conn)
    db.write(_w)


def remove_own(asset_id: str, tag_id: str):
    def _w(conn):
        changed = conn.execute(
            "DELETE FROM asset_tags WHERE asset_id=? AND tag_id=?", (asset_id, tag_id)
        ).rowcount
        if changed:
            from app.core import semantic
            semantic.mark_dirty([asset_id], reason="tag_changed", conn=conn)
    db.write(_w)


def exclude(asset_id: str, tag_id: str):
    def _w(conn):
        t = db.now()
        effective_before = conn.execute(
            "SELECT 1 FROM asset_effective WHERE asset_id=? AND field='tag' AND value=?",
            (asset_id, tag_id),
        ).fetchone() is not None
        removed_own = conn.execute(
            "DELETE FROM asset_tags WHERE asset_id=? AND tag_id=?", (asset_id, tag_id)
        ).rowcount
        conn.execute(
            "INSERT OR IGNORE INTO asset_tag_excludes(asset_id,tag_id,created_at) VALUES (?,?,?)",
            (asset_id, tag_id, t),
        )
        if removed_own or effective_before:
            from app.core import semantic
            semantic.mark_dirty([asset_id], reason="tag_changed", conn=conn)
    db.write(_w)


def set_lut(asset_id: str, lut: str | None):
    db.write(lambda conn: conn.execute("UPDATE assets SET lut=?, updated_at=? WHERE asset_id=?", (lut, db.now(), asset_id)))


def set_facts(asset_id: str, patch: dict):
    """原子合并 facts，避免封面、元数据和 AI 队列互相覆盖彼此刚写入的键。"""
    merge_facts(asset_id, patch)


def set_fields(asset_id: str, **fields):
    allowed = ("kind", "thumb_path", "thumb_lut", "status", "score", "desc_ai", "note",
               "desc_locked", "locked", "lut", "content_id")
    cols, args = [], []
    for k in allowed:
        if k in fields:
            cols.append(f"{k}=?"); args.append(fields[k])
    if not cols:
        return
    cols.append("updated_at=?"); args.append(db.now()); args.append(asset_id)
    def _w(conn):
        semantic_changed = False
        semantic_keys = [key for key in ("desc_ai", "note") if key in fields]
        if semantic_keys:
            row = conn.execute(
                f"SELECT {','.join(semantic_keys)} FROM assets WHERE asset_id=?", (asset_id,)
            ).fetchone()
            semantic_changed = bool(row and any(row[key] != fields[key] for key in semantic_keys))
        conn.execute(f"UPDATE assets SET {', '.join(cols)} WHERE asset_id=?", args)
        if semantic_changed:
            from app.core import semantic
            semantic.mark_dirty([asset_id], reason="description_changed", conn=conn)
    db.write(_w)


def set_description(asset_id: str, *, desc_ai: str | None = None, note: str | None = None, manual: bool = False):
    a = get(asset_id)
    if not a:
        return
    fields = {}
    if desc_ai is not None:
        if manual:
            fields["desc_ai"] = desc_ai; fields["desc_locked"] = 1
        elif not a.get("desc_locked"):
            fields["desc_ai"] = desc_ai
    if note is not None:
        fields["note"] = note
    if fields:
        set_fields(asset_id, **fields)


def delete(asset_id: str):
    def _w(conn):
        conn.execute("DELETE FROM asset_tags WHERE asset_id=?", (asset_id,))
        conn.execute("DELETE FROM asset_tag_excludes WHERE asset_id=?", (asset_id,))
        conn.execute("DELETE FROM asset_effective WHERE asset_id=?", (asset_id,))
        # 项目篮故意保留失效引用供用户发现；语义向量只是可重建缓存，应随素材记录清掉。
        optional = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('asset_embeddings','asset_embedding_dirty','asset_semantic_state')"
        ).fetchall()}
        if "asset_embeddings" in optional:
            conn.execute("DELETE FROM asset_embeddings WHERE asset_id=?", (asset_id,))
        if "asset_embedding_dirty" in optional:
            conn.execute("DELETE FROM asset_embedding_dirty WHERE asset_id=?", (asset_id,))
        if "asset_semantic_state" in optional:
            conn.execute("DELETE FROM asset_semantic_state WHERE asset_id=?", (asset_id,))
        conn.execute("DELETE FROM assets WHERE asset_id=?", (asset_id,))
        db.fts_delete(conn, asset_id)
    db.write(_w)


def merge_facts(asset_id: str, updates: dict):
    """合并 facts 键值；值为 None 表示删除该键（给 fingerprint_error 这类状态位用）。"""
    def _w(conn):
        row = conn.execute("SELECT facts_json FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
        if not row:
            return
        facts = db.jloads(row["facts_json"], {}) or {}
        for k, v in updates.items():
            if v is None:
                facts.pop(k, None)
            else:
                facts[k] = v
        conn.execute("UPDATE assets SET facts_json=?, updated_at=? WHERE asset_id=?",
                     (db.jdumps(facts), db.now(), asset_id))
    db.write(_w)


def own_tag_ids(asset_id: str) -> set[str]:
    return {r[0] for r in db.connect().execute("SELECT tag_id FROM asset_tags WHERE asset_id=?", (asset_id,)).fetchall()}


def excluded_tag_ids(asset_id: str) -> set[str]:
    return {r[0] for r in db.connect().execute("SELECT tag_id FROM asset_tag_excludes WHERE asset_id=?", (asset_id,)).fetchall()}


def _row(r) -> dict:
    # 注意：不要在这里附带 own_tags/excludes（旧版每次 get() 多查两次，全局 N+1；
    # 需要时调用 own_tag_ids()/excluded_tag_ids()）。
    d = dict(r)
    d["facts"] = db.jloads(d.pop("facts_json", "{}"), {}) or {}
    return d
