"""创作项目篮：只保存对素材的虚拟引用，不复制、移动或改写原素材。

这个模块刻意不在 import 时建表。应用的正式数据库迁移应调用
``ensure_schema(conn)``；测试或独立脚本也可以显式调用 ``ensure_schema()``。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from collections.abc import Iterable, Mapping

from app import db
from app.core.ids import new_id


PROJECT_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  project_id  TEXT PRIMARY KEY,
  name        TEXT NOT NULL COLLATE NOCASE UNIQUE,
  note        TEXT NOT NULL DEFAULT '',
  created_at  REAL NOT NULL,
  updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS project_items (
  project_id  TEXT NOT NULL,
  asset_id    TEXT NOT NULL,
  ord         INTEGER NOT NULL DEFAULT 0,
  note        TEXT NOT NULL DEFAULT '',
  created_at  REAL NOT NULL,
  updated_at  REAL NOT NULL,
  PRIMARY KEY(project_id, asset_id),
  FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_project_items_order
  ON project_items(project_id, ord, created_at);
CREATE INDEX IF NOT EXISTS idx_project_items_asset
  ON project_items(asset_id);
CREATE TABLE IF NOT EXISTS project_sources (
  source_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
  volume_id TEXT NOT NULL, rel_path TEXT NOT NULL, name TEXT NOT NULL,
  source_type TEXT NOT NULL DEFAULT 'unknown', created_at REAL NOT NULL,
  UNIQUE(project_id, volume_id, rel_path),
  FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS project_selection_order (
  project_id TEXT NOT NULL, selection_id TEXT NOT NULL, ord INTEGER NOT NULL,
  PRIMARY KEY(project_id,selection_id),
  FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS project_asset_sources (
  project_id TEXT NOT NULL, asset_id TEXT NOT NULL, source_type TEXT NOT NULL DEFAULT 'unknown',
  PRIMARY KEY(project_id,asset_id),
  FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);
"""


class ProjectError(Exception):
    """项目篮操作失败。"""


class ProjectNotFound(ProjectError, LookupError):
    pass


class ProjectItemNotFound(ProjectError, LookupError):
    pass


class InvalidProject(ProjectError, ValueError):
    pass


def ensure_schema(conn=None) -> None:
    """幂等创建项目篮表；调用方负责决定何时迁移，import 本模块不会写库。"""
    def migrate(c):
        c.executescript(PROJECT_SCHEMA)
        for row in c.execute("SELECT project_id,asset_id FROM project_items ORDER BY project_id,ord,created_at").fetchall():
            _order_append(c, row['project_id'], 'asset:' + row['asset_id'])
    if conn is not None:
        migrate(conn)
        return
    db.write(migrate)


def _clean_name(value: str | None) -> str:
    name = " ".join(str(value or "").strip().split())
    if not name:
        raise InvalidProject("项目名称不能为空")
    if len(name) > 120:
        raise InvalidProject("项目名称不能超过 120 个字符")
    return name


def _clean_note(value: str | None) -> str:
    note = str(value or "").strip()
    if len(note) > 10_000:
        raise InvalidProject("备注不能超过 10000 个字符")
    return note


def _clean_ids(values: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value is None:
            continue
        item = str(value).strip()
        if item and item not in seen:
            out.append(item)
            seen.add(item)
    return out


def _project_row(row, *, item_count: int | None = None, stale_count: int | None = None) -> dict:
    out = dict(row)
    if item_count is not None:
        out["item_count"] = int(item_count)
    if stale_count is not None:
        out["stale_count"] = int(stale_count)
    return out


def list_() -> list[dict]:
    """按最近更新列出项目，同时返回素材数和失效引用数。"""
    rows = db.connect().execute(
        "SELECT p.*, COUNT(pi.asset_id) AS item_count, "
        "SUM(CASE WHEN pi.asset_id IS NOT NULL AND a.asset_id IS NULL THEN 1 ELSE 0 END) AS stale_count "
        "FROM projects p LEFT JOIN project_items pi ON pi.project_id=p.project_id "
        "LEFT JOIN assets a ON a.asset_id=pi.asset_id "
        "GROUP BY p.project_id ORDER BY p.updated_at DESC, p.created_at DESC"
    ).fetchall()
    result = [_project_row(r, item_count=r["item_count"], stale_count=r["stale_count"] or 0) for r in rows]
    _saved_project_previews(result)
    return result


def _saved_project_previews(project_rows: list[dict]) -> None:
    """One candidate query, saved JPEG reads only; no original/volume probing."""
    from urllib.parse import quote
    from app.core import folders
    from app.media import saved_previews
    by_id = {row['project_id']: row for row in project_rows}
    for row in project_rows:
        row.update(saved_preview_url='', preview_asset_id='', preview_state='missing')
    if not by_id:
        return
    candidates = db.connect().execute(f"""
        WITH refs AS (
          SELECT project_id,asset_id,'asset:'||asset_id selection_id,ord,created_at FROM project_items
          UNION ALL
          SELECT project_id,asset_id,'clip:'||clip_id selection_id,0 ord,created_at
            FROM asset_clips WHERE deleted_at IS NULL AND project_id IS NOT NULL
        )
        SELECT r.project_id,a.asset_id,a.thumb_path
          FROM refs r JOIN assets a ON a.asset_id=r.asset_id
          LEFT JOIN project_selection_order o ON o.project_id=r.project_id AND o.selection_id=r.selection_id
         WHERE a.thumb_path IS NOT NULL AND a.thumb_path<>''
           AND NOT EXISTS (SELECT 1 FROM folders f WHERE f.hidden=1 AND {folders.hidden_volume_sql('f', 'a')}
             AND (f.rel_path='' OR a.rel_path=f.rel_path OR substr(a.rel_path,1,length(f.rel_path)+1)=f.rel_path||'/'))
         ORDER BY r.project_id,CASE WHEN o.ord IS NULL THEN 1 ELSE 0 END,o.ord,r.ord,r.created_at
    """)
    chosen = set()
    for candidate in candidates:
        pid, name = candidate['project_id'], candidate['thumb_path']
        if pid not in by_id or pid in chosen or not saved_previews.valid(name):
            continue
        path = saved_previews.path_for(name)
        try:
            version = path.stat().st_mtime_ns
        except OSError:
            continue
        by_id[pid].update(saved_preview_url='/thumbs/' + quote(name) + '?v=' + str(version),
                         preview_asset_id=candidate['asset_id'], preview_state='saved')
        chosen.add(pid)
        if len(chosen) == len(by_id):
            break


def get(project_id: str, *, include_items: bool = False) -> dict | None:
    row = db.connect().execute(
        "SELECT p.*, COUNT(pi.asset_id) AS item_count, "
        "SUM(CASE WHEN pi.asset_id IS NOT NULL AND a.asset_id IS NULL THEN 1 ELSE 0 END) AS stale_count "
        "FROM projects p LEFT JOIN project_items pi ON pi.project_id=p.project_id "
        "LEFT JOIN assets a ON a.asset_id=pi.asset_id "
        "WHERE p.project_id=? GROUP BY p.project_id",
        (project_id,),
    ).fetchone()
    if not row:
        return None
    out = _project_row(row, item_count=row["item_count"], stale_count=row["stale_count"] or 0)
    if include_items:
        out["items"] = list_items(project_id)
    return out


def require(project_id: str, *, include_items: bool = False) -> dict:
    project = get(project_id, include_items=include_items)
    if project is None:
        raise ProjectNotFound(f"项目不存在: {project_id}")
    return project


def create(name: str, note: str = "") -> dict:
    name, note = _clean_name(name), _clean_note(note)
    project_id, t = new_id("prj"), db.now()

    def _write(conn):
        try:
            conn.execute(
                "INSERT INTO projects(project_id,name,note,created_at,updated_at) VALUES (?,?,?,?,?)",
                (project_id, name, note, t, t),
            )
        except sqlite3.IntegrityError as exc:
            # 不依赖 sqlite3 的具体错误文案，让路由可以稳定地返回 409/400。
            if conn.execute("SELECT 1 FROM projects WHERE name=? COLLATE NOCASE", (name,)).fetchone():
                raise InvalidProject(f"项目名称已存在: {name}") from exc
            raise

    db.write(_write)
    return require(project_id)


def update(project_id: str, *, name: str | None = None, note: str | None = None) -> dict:
    if name is None and note is None:
        return require(project_id)
    fields: list[str] = []
    args: list = []
    if name is not None:
        fields.append("name=?")
        args.append(_clean_name(name))
    if note is not None:
        fields.append("note=?")
        args.append(_clean_note(note))
    fields.append("updated_at=?")
    args.extend([db.now(), project_id])

    def _write(conn):
        try:
            cur = conn.execute(f"UPDATE projects SET {', '.join(fields)} WHERE project_id=?", args)
        except sqlite3.IntegrityError as exc:
            if name is not None and conn.execute(
                    "SELECT 1 FROM projects WHERE name=? COLLATE NOCASE AND project_id!=?",
                    (_clean_name(name), project_id),
            ).fetchone():
                raise InvalidProject(f"项目名称已存在: {_clean_name(name)}") from exc
            raise
        if cur.rowcount != 1:
            raise ProjectNotFound(f"项目不存在: {project_id}")

    db.write(_write)
    return require(project_id)


def delete(project_id: str) -> bool:
    def _write(conn):
        conn.execute("DELETE FROM project_items WHERE project_id=?", (project_id,))
        conn.execute("DELETE FROM project_sources WHERE project_id=?", (project_id,))
        conn.execute("DELETE FROM project_selection_order WHERE project_id=?", (project_id,))
        conn.execute("DELETE FROM project_asset_sources WHERE project_id=?", (project_id,))
        return conn.execute("DELETE FROM projects WHERE project_id=?", (project_id,)).rowcount == 1

    return bool(db.write(_write))


def list_items(project_id: str, *, limit: int | None = None, offset: int = 0) -> list[dict]:
    """列出项目项；素材被移走时仍保留引用，并以 ``exists=False`` 明示。"""
    require(project_id)
    sql = (
        "SELECT pi.project_id,pi.asset_id,pi.ord,pi.note AS project_note,"
        "pi.created_at AS added_at,pi.updated_at,"
        "a.name,a.kind,a.volume_id,a.folder_id,a.rel_path,a.size,a.mtime,a.facts_json,"
        "a.thumb_path,a.status,a.score,a.desc_ai,a.note AS asset_note "
        "FROM project_items pi LEFT JOIN assets a ON a.asset_id=pi.asset_id "
        "WHERE pi.project_id=? ORDER BY pi.ord,pi.created_at,pi.asset_id"
    )
    args: list = [project_id]
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        args.extend([max(0, int(limit)), max(0, int(offset))])
    rows = db.connect().execute(sql, args).fetchall()
    return [_item_row(row) for row in rows]


def _item_row(row) -> dict:
    item = dict(row)
    item["exists"] = item["name"] is not None
    item["facts"] = db.jloads(item.pop("facts_json", "{}"), {}) or {}
    return item


def _get_item(project_id: str, asset_id: str) -> dict | None:
    row = db.connect().execute(
        "SELECT pi.project_id,pi.asset_id,pi.ord,pi.note AS project_note,"
        "pi.created_at AS added_at,pi.updated_at,"
        "a.name,a.kind,a.volume_id,a.folder_id,a.rel_path,a.size,a.mtime,a.facts_json,"
        "a.thumb_path,a.status,a.score,a.desc_ai,a.note AS asset_note "
        "FROM project_items pi LEFT JOIN assets a ON a.asset_id=pi.asset_id "
        "WHERE pi.project_id=? AND pi.asset_id=?",
        (project_id, asset_id),
    ).fetchone()
    return _item_row(row) if row else None


def asset_ids(project_id: str, *, existing_only: bool = True) -> list[str]:
    require(project_id)
    join = "JOIN assets a ON a.asset_id=pi.asset_id" if existing_only else ""
    return [r[0] for r in db.connect().execute(
        f"SELECT pi.asset_id FROM project_items pi {join} "
        "WHERE pi.project_id=? ORDER BY pi.ord,pi.created_at,pi.asset_id",
        (project_id,),
    ).fetchall()]


def add_items(project_id: str, ids: Iterable[str], *, notes: Mapping[str, str] | None = None) -> dict:
    """批量加入素材，重复加入是幂等的；不存在的素材只报告、不创建悬空引用。"""
    project = require(project_id)
    wanted = _clean_ids(ids)
    notes = notes or {}
    if not wanted:
        return {"added": [], "existing": [], "missing": [],
                "item_count": int(project.get("item_count") or 0)}

    def _write(c):
        found: set[str] = set()
        prior: set[str] = set()
        for chunk in db.chunks(wanted):
            qs = ",".join("?" * len(chunk))
            found.update(r[0] for r in c.execute(
                f"SELECT asset_id FROM assets WHERE asset_id IN ({qs})", chunk
            ))
            prior.update(r[0] for r in c.execute(
                f"SELECT asset_id FROM project_items WHERE project_id=? AND asset_id IN ({qs})",
                [project_id, *chunk],
            ))
        added = [aid for aid in wanted if aid in found and aid not in prior]
        missing = [aid for aid in wanted if aid not in found]
        existing = [aid for aid in wanted if aid in prior]
        t = db.now()
        next_ord = c.execute(
            "SELECT COALESCE(MAX(ord),-1)+1 FROM project_items WHERE project_id=?", (project_id,)
        ).fetchone()[0]
        for offset, aid in enumerate(added):
            c.execute(
                "INSERT INTO project_items(project_id,asset_id,ord,note,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (project_id, aid, next_ord + offset, _clean_note(notes.get(aid, "")), t, t),
            )
        for aid in added:
            _order_append(c, project_id, 'asset:' + aid)
        if added:
            c.execute("UPDATE projects SET updated_at=? WHERE project_id=?", (t, project_id))
        count = c.execute(
            "SELECT COUNT(*) FROM project_items WHERE project_id=?", (project_id,)
        ).fetchone()[0]
        return added, existing, missing, int(count)

    added, existing, missing, count = db.write(_write)
    # Do not echo the entire project after a write: a 20k-item basket otherwise turns one
    # small add operation into a multi-megabyte response. The read endpoint remains paged.
    return {"added": added, "existing": existing, "missing": missing, "item_count": count}


def remove_items(project_id: str, ids: Iterable[str]) -> int:
    require(project_id)
    wanted = _clean_ids(ids)
    if not wanted:
        return 0

    def _write(conn):
        removed = 0
        for chunk in db.chunks(wanted):
            qs = ",".join("?" * len(chunk))
            removed += conn.execute(
                f"DELETE FROM project_items WHERE project_id=? AND asset_id IN ({qs})",
                [project_id, *chunk],
            ).rowcount
        for aid in wanted:
            conn.execute("DELETE FROM project_selection_order WHERE project_id=? AND selection_id=?", (project_id, 'asset:' + aid))
        if removed:
            _compact_order(conn, project_id)
            conn.execute("UPDATE projects SET updated_at=? WHERE project_id=?", (db.now(), project_id))
        return removed

    return int(db.write(_write))


def update_item(project_id: str, asset_id: str, *, note: str) -> dict:
    require(project_id)
    clean = _clean_note(note)

    def _write(conn):
        t = db.now()
        cur = conn.execute(
            "UPDATE project_items SET note=?,updated_at=? WHERE project_id=? AND asset_id=?",
            (clean, t, project_id, asset_id),
        )
        if cur.rowcount != 1:
            raise ProjectItemNotFound(f"项目中没有这条素材: {asset_id}")
        conn.execute("UPDATE projects SET updated_at=? WHERE project_id=?", (t, project_id))

    db.write(_write)
    item = _get_item(project_id, asset_id)
    if item is None:  # defensive: the row was present inside the serialized write above
        raise ProjectItemNotFound(f"项目中没有这条素材: {asset_id}")
    return item


def reorder(project_id: str, ordered_asset_ids: Iterable[str]) -> dict:
    """以完整 ID 列表重排；严格校验可避免旧页面误把项目项静默删掉。"""
    require(project_id)
    ordered = [str(x) for x in ordered_asset_ids]
    if len(ordered) != len(set(ordered)):
        raise InvalidProject("排序列表包含重复素材")
    def _write(conn):
        current = [r[0] for r in conn.execute(
            "SELECT asset_id FROM project_items WHERE project_id=? ORDER BY ord,created_at,asset_id",
            (project_id,),
        ).fetchall()]
        if set(ordered) != set(current) or len(ordered) != len(current):
            raise InvalidProject("排序列表必须完整包含项目内现有素材")
        t = db.now()
        conn.executemany(
            "UPDATE project_items SET ord=?,updated_at=? WHERE project_id=? AND asset_id=?",
            [(i, t, project_id, aid) for i, aid in enumerate(ordered)],
        )
        mixed = [r[0] for r in conn.execute("SELECT selection_id FROM project_selection_order WHERE project_id=? ORDER BY ord", (project_id,))]
        asset_order = iter('asset:' + aid for aid in ordered)
        mixed = [next(asset_order) if key.startswith('asset:') else key for key in mixed]
        conn.executemany("UPDATE project_selection_order SET ord=? WHERE project_id=? AND selection_id=?",
                         [(i, project_id, key) for i, key in enumerate(mixed)])
        conn.execute("UPDATE projects SET updated_at=? WHERE project_id=?", (t, project_id))

    db.write(_write)
    return {"ok": True, "count": len(ordered)}


def export_context(project_id: str, *, favorite_5star: bool = False) -> dict:
    """给导出器/路由的稳定约定；仅返回引用和元数据，不接触任何媒体文件。"""
    project = require(project_id)
    items = list_items(project_id)
    return {
        "project_id": project_id,
        "project_name": project["name"],
        "project_note": project.get("note") or "",
        "asset_ids": [x["asset_id"] for x in items if x["exists"]],
        "project_item_notes": {x["asset_id"]: x["project_note"] for x in items if x["project_note"]},
        "favorite_5star": bool(favorite_5star),
        "stale_asset_ids": [x["asset_id"] for x in items if not x["exists"]],
    }


def _compact_order(conn, project_id: str) -> None:
    rows = conn.execute(
        "SELECT asset_id FROM project_items WHERE project_id=? ORDER BY ord,created_at,asset_id",
        (project_id,),
    ).fetchall()
    conn.executemany(
        "UPDATE project_items SET ord=? WHERE project_id=? AND asset_id=?",
        [(i, project_id, r[0]) for i, r in enumerate(rows)],
    )


# 路由层可选用的显式命名；上面的短名与 app.core.tags/assets 的现有风格一致。
list_projects = list_
get_project = get
create_project = create
update_project = update
delete_project = delete
reorder_items = reorder


# Unified selections preserve existing IDs, notes and source-bound clip records.
def _order_append(conn, project_id, selection_id):
    conn.execute("INSERT OR IGNORE INTO project_selection_order(project_id,selection_id,ord) "
                 "SELECT ?,?,COALESCE(MAX(ord),-1)+1 FROM project_selection_order WHERE project_id=?",
                 (project_id, selection_id, project_id))


def selection_rows(project_id: str) -> list[dict]:
    from app.core import assets, clips, search
    require(project_id)
    full = list_items(project_id)
    ranges = clips.listing(project_id=project_id)
    rows = [{**r, 'selection_id': 'asset:' + r['asset_id'], 'selection_type': 'asset'} for r in full]
    range_ids = list(dict.fromkeys(r['asset_id'] for r in ranges))
    raw_assets = {a['asset_id']: a for a in assets.get_many(range_ids)}
    by_id = {a['asset_id']: {**raw_assets.get(a['asset_id'], {}), **a} for a in search._hydrate(range_ids)}
    for r in ranges:
        rows.append({**by_id.get(r['asset_id'], {}), **r, 'exists': True,
                     'selection_id': 'clip:' + r['clip_id'], 'selection_type': 'clip',
                     'project_note': r.get('note') or '', 'added_at': r['created_at']})
    order = {r[0]: r[1] for r in db.connect().execute(
        "SELECT selection_id,ord FROM project_selection_order WHERE project_id=?", (project_id,))}
    # Old records remain in their previous order; no read mutates user data.
    rows.sort(key=lambda r: (0, order[r['selection_id']]) if r['selection_id'] in order else
              (1, r.get('added_at') or 0, r.get('ord', 0)))
    overrides = dict(db.connect().execute("SELECT asset_id,source_type FROM project_asset_sources WHERE project_id=?", (project_id,)))
    sources = list_sources(project_id)
    for index, row in enumerate(rows):
        row['ord'] = index
        row['source_type'] = source_type_for(row, sources, overrides)
    return rows


def selected_rows(project_id: str, selection_ids: list[str]) -> list[dict]:
    ids = _clean_ids(selection_ids)
    if not ids:
        raise InvalidProject('请明确勾选要导出的整素材或片段')
    wanted = set(ids)
    rows = [r for r in selection_rows(project_id) if r['selection_id'] in wanted]
    if len(rows) != len(ids):
        raise InvalidProject('所选内容已经变化，请刷新项目后重新选择')
    return rows


def reorder_selection(project_id: str, selection_ids: list[str]) -> dict:
    require(project_id)
    def write(conn):
        existing = [r['selection_id'] for r in selection_rows(project_id)]
        if len(selection_ids) != len(set(selection_ids)) or set(existing) != set(selection_ids):
            raise InvalidProject('排序必须完整包含当前项目的整素材和片段，请刷新后重试')
        conn.execute('DELETE FROM project_selection_order WHERE project_id=?', (project_id,))
        conn.executemany('INSERT INTO project_selection_order VALUES (?,?,?)',
                         [(project_id, sid, i) for i, sid in enumerate(selection_ids)])
        conn.execute('UPDATE projects SET updated_at=? WHERE project_id=?', (db.now(), project_id))
    db.write(write)
    return {'ok': True, 'count': len(selection_ids)}


def list_sources(project_id):
    from app.core import volumes
    rows = [dict(r) for r in db.connect().execute('SELECT * FROM project_sources WHERE project_id=? ORDER BY created_at,source_id', (project_id,))]
    saved = volumes.registered_many(row['volume_id'] for row in rows)
    for row in rows:
        mount = saved.get(row['volume_id'], {}).get('last_mount')
        # Recorded position is a display hint only. Opening the chosen source
        # below verifies its volume again; listing a project touches no disks.
        row['path'] = str(Path(mount) / row['rel_path']) if mount else None
        row['source_state'] = 'unknown'
        row['online'] = None
    return rows


def _allowed_path(path):
    from app.core import osplat
    path = Path(path).expanduser().resolve()
    if any(path == p.resolve() or p.resolve() in path.parents for p in osplat.denied_browse_roots()):
        raise InvalidProject('该路径不允许作为素材来源')
    if not any(path == p.resolve() or p.resolve() in path.parents for p in osplat.allowed_browse_roots()):
        raise InvalidProject('请选择用户目录或已挂载硬盘中的真实文件夹')
    return path


def add_paths(project_id, paths, source_type='unknown'):
    from app.core import files, folders, volumes
    from app.scan import scanner
    require(project_id)
    if source_type not in {'ai', 'real', 'unknown'}:
        raise InvalidProject('来源只能是 AI、实拍或未确认')
    added_sources, added_ids, errors = [], [], []
    for raw in _clean_ids(paths)[:1000]:
        try:
            path = _allowed_path(raw)
            if files.is_ignored_library(path) or not path.exists():
                raise InvalidProject('路径不存在或是应用资料库，不能加入')
            info = volumes.identify(path)
            if folders.is_hidden_path(info['volume_id'], info['rel_path']):
                raise InvalidProject('该文件夹已隐藏，请先在素材库中取消隐藏')
            if path.is_dir():
                sid = new_id('psrc')
                db.write(lambda c: c.execute('INSERT OR IGNORE INTO project_sources VALUES (?,?,?,?,?,?,?)',
                    (sid, project_id, info['volume_id'], info['rel_path'], path.name, source_type, db.now())))
                added_sources.append(str(path))
            elif files.is_media(path):
                parent_rel = str(Path(info['rel_path']).parent)
                fid = folders.ensure(info['volume_id'], '' if parent_rel == '.' else parent_rel)
                aid = scanner.register_media_asset(info['volume_id'], fid, Path(info['mount']), path, files.kind_of(path), compute_cid=False)
                add_items(project_id, [aid])
                if source_type != 'unknown':
                    set_asset_source(project_id, aid, source_type)
                added_ids.append(aid)
            else:
                raise InvalidProject('暂不支持这类文件')
        except (OSError, ValueError, ProjectError) as exc:
            errors.append({'path': raw, 'error': str(exc)})
    return {'ok': not errors, 'sources': added_sources, 'asset_ids': added_ids, 'errors': errors,
            'reference_only': True}


def source_type_for(asset, sources, overrides=None):
    if overrides and asset['asset_id'] in overrides:
        return overrides[asset['asset_id']]
    matches = [s for s in sources if s['volume_id'] == asset.get('volume_id') and
               (not s['rel_path'] or asset.get('rel_path', '').startswith(s['rel_path'] + '/'))]
    # A nested explicitly classified source overrides its parent source.
    return max(matches, key=lambda s: len(s['rel_path']))['source_type'] if matches else 'unknown'


def set_asset_source(project_id, asset_id, source_type):
    if source_type not in {'ai', 'real', 'unknown'}:
        raise InvalidProject('无效来源')
    require(project_id)
    if not db.connect().execute('SELECT 1 FROM assets WHERE asset_id=?', (asset_id,)).fetchone():
        raise InvalidProject('素材不存在')
    db.write(lambda c: c.execute('INSERT INTO project_asset_sources VALUES (?,?,?) ON CONFLICT(project_id,asset_id) DO UPDATE SET source_type=excluded.source_type',
                                (project_id, asset_id, source_type)))


def browse_source(project_id, source_id, path=''):
    from app.core import files, folders, osplat, search, volumes
    from app.scan import scanner
    from app.config import get_cfg
    require(project_id)
    source = next((s for s in list_sources(project_id) if s['source_id'] == source_id), None)
    if not source:
        raise InvalidProject('来源不存在')
    mount = volumes.resolve_mount(source['volume_id'])
    if mount is None:
        raise InvalidProject('暂时无法确认来源硬盘，请连接原硬盘后重试')
    root = _allowed_path(mount / source['rel_path'])
    base = _allowed_path(path or str(root))
    if base != root and root not in base.parents:
        raise InvalidProject('目录不在本项目关联的来源内')
    info = volumes.identify(base)
    if info['volume_id'] != source['volume_id']:
        raise InvalidProject('来源硬盘身份已变化，请重新打开原文件夹')
    if folders.is_hidden_path(info['volume_id'], info['rel_path']):
        raise InvalidProject('该目录已隐藏')
    snap = files.directory_snapshot(base)
    media = [p for p in snap.files if files.is_media(p) and not osplat.should_skip_name(p.name)]
    fid = folders.ensure(info['volume_id'], info['rel_path'])
    ids = [scanner.register_media_asset(info['volume_id'], fid, Path(info['mount']), d['primary'], d['kind'],
            d.get('extra'), compute_cid=False, snapshot=snap) for d in files.classify(base, media, get_cfg())]
    sources = list_sources(project_id)
    overrides = dict(db.connect().execute('SELECT asset_id,source_type FROM project_asset_sources WHERE project_id=?', (project_id,)))
    cards = search._hydrate(ids)
    for card in cards:
        card['volume_id'] = info['volume_id']
        card['source_type'] = source_type_for(card, sources, overrides)
    dirs = []
    for sub in sorted(snap.directories):
        if sub.is_symlink() or osplat.should_skip_name(sub.name) or files.is_ignored_library(sub):
            continue
        rel = str(sub.relative_to(Path(info['mount'])))
        if not folders.is_hidden_path(info['volume_id'], rel):
            dirs.append({'name': sub.name, 'path': str(sub)})
    source = {**source, 'path': str(root), 'source_state': 'online', 'online': True}
    return {'source': source, 'path': str(base), 'parent': str(base.parent) if base != root else None,
            'directories': dirs, 'items': cards, 'total': len(cards)}
