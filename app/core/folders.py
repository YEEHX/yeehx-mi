"""Folders with lightweight inherited tags."""
from __future__ import annotations

from app import db
from app.core.path_scope import descendant_pattern
from app.core.ids import folder_id as mk_fid


def _home_rel() -> str:
    from pathlib import Path
    from app.core import osplat
    return Path.home().as_posix().strip('/') if osplat.IS_MAC else ''


def _in_home(rel_path: str) -> bool:
    home = _home_rel()
    return bool(home and (rel_path == home or rel_path.startswith(home + '/')))


def hidden_volume_sql(hidden: str, source: str) -> str:
    """Visibility compatibility only; never reassign assets between disk identities."""
    home = _home_rel()
    exact = f'{hidden}.volume_id={source}.volume_id'
    if not home:
        return exact
    literal = "'" + home.replace("'", "''") + "'"
    return (f"({exact} OR (({hidden}.rel_path={literal} OR "
            f"substr({hidden}.rel_path,1,length({literal})+1)={literal}||'/') "
            f"AND EXISTS (SELECT 1 FROM volumes hv WHERE hv.volume_id={hidden}.volume_id AND hv.last_mount='/') "
            f"AND EXISTS (SELECT 1 FROM volumes sv WHERE sv.volume_id={source}.volume_id AND sv.last_mount='/')))")


def local_home_volume(volume_id: str) -> bool:
    from pathlib import Path
    from app.core import volumes
    if not _home_rel():
        return False
    recorded = volumes.get(volume_id)
    if recorded:
        return recorded.get('last_mount') == '/'
    # A new macOS system snapshot may not have been registered by browsing yet.
    # Check only the current user's local home; never alias an external disk.
    try:
        current = volumes.peek(Path.home())
        return current['volume_id'] == volume_id and current['mount'] == '/'
    except OSError:
        return False


def hidden_paths_for_volume(volume_id: str) -> set[str]:
    paths = {r[0] for r in db.connect().execute(
        'SELECT rel_path FROM folders WHERE volume_id=? AND hidden=1', (volume_id,))}
    if local_home_volume(volume_id):
        paths.update(r[0] for r in db.connect().execute(
            "SELECT f.rel_path FROM folders f JOIN volumes v ON v.volume_id=f.volume_id "
            "WHERE f.hidden=1 AND v.last_mount='/'") if _in_home(r[0]))
    return paths


def hidden_record_aliases(folder: dict) -> list[dict]:
    """Same local home path across system snapshots; external disks stay distinct."""
    if _in_home(folder['rel_path']) and local_home_volume(folder['volume_id']):
        return [dict(r) for r in db.connect().execute(
            "SELECT f.* FROM folders f JOIN volumes v ON v.volume_id=f.volume_id "
            "WHERE f.rel_path=? AND v.last_mount='/'", (folder['rel_path'],))]
    return [folder]


def ensure(volume_id: str, rel_path: str, name: str | None = None) -> str:
    rel_path = rel_path.strip("/")
    fid = mk_fid(volume_id, rel_path)
    if db.connect().execute("SELECT 1 FROM folders WHERE folder_id=?", (fid,)).fetchone():
        return fid
    parent_rel = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
    nm = name or (rel_path.rsplit("/", 1)[-1] if rel_path else "(根)")

    def _w(conn):
        t = db.now()
        conn.execute(
            "INSERT OR IGNORE INTO folders(folder_id,volume_id,rel_path,name,parent_rel,fingerprint,scan_state,"
            "asset_count,child_count,hidden,created_at,updated_at) VALUES (?,?,?,?,?,?,?,0,0,0,?,?)",
            (fid, volume_id, rel_path, nm, parent_rel, "", "none", t, t),
        )
    db.write(_w)
    return fid


def get(folder_id: str, *, include_tags: bool = False) -> dict | None:
    r = db.connect().execute("SELECT * FROM folders WHERE folder_id=?", (folder_id,)).fetchone()
    return _row(r, include_tags=include_tags) if r else None


def get_by_path(volume_id: str, rel_path: str, *, include_tags: bool = False) -> dict | None:
    r = db.connect().execute(
        "SELECT * FROM folders WHERE volume_id=? AND rel_path=?", (volume_id, rel_path.strip("/"))
    ).fetchone()
    return _row(r, include_tags=include_tags) if r else None


def is_hidden_path(volume_id: str, rel_path: str) -> bool:
    """True when this folder or any ancestor has been hidden in the library."""
    rel_path = rel_path.strip("/")
    parts = rel_path.split("/") if rel_path else []
    paths = ["/".join(parts[:i]) for i in range(len(parts), -1, -1)]
    if not paths:
        paths = [""]
    qs = ",".join("?" * len(paths))
    row = db.connect().execute(
        f"SELECT 1 FROM folders WHERE volume_id=? AND rel_path IN ({qs}) AND hidden=1 LIMIT 1",
        [volume_id] + paths,
    ).fetchone()
    if row:
        return True
    if _in_home(rel_path) and local_home_volume(volume_id):
        return any(path in hidden_paths_for_volume(volume_id) for path in paths)
    return False


def ancestors(volume_id: str, rel_path: str, *, include_tags: bool = False) -> list[dict]:
    rel_path = rel_path.strip("/")
    parts = rel_path.split("/") if rel_path else []
    paths = ["/".join(parts[:i]) for i in range(len(parts), -1, -1)]
    qs = ",".join("?" * len(paths))
    rows = db.connect().execute(
        f"SELECT * FROM folders WHERE volume_id=? AND rel_path IN ({qs})",
        [volume_id] + paths,
    ).fetchall()
    by_path = {r["rel_path"]: r for r in rows}
    return [_row(by_path[p], include_tags=include_tags) for p in paths if p in by_path]


def add_tags(folder_id: str, ids: list[str], source: str = "manual"):
    def _w(conn):
        t = db.now()
        conn.executemany(
            "INSERT OR IGNORE INTO folder_tags(folder_id,tag_id,source,created_at) VALUES (?,?,?,?)",
            [(folder_id, i, source, t) for i in ids if i],
        )
    db.write(_w)


def remove_tags(folder_id: str, ids: list[str]):
    if not ids:
        return
    qs = ",".join("?" * len(ids))
    db.write(lambda conn: conn.execute(f"DELETE FROM folder_tags WHERE folder_id=? AND tag_id IN ({qs})", [folder_id] + ids))


def set_lut(folder_id: str, lut: str | None):
    db.write(lambda conn: conn.execute("UPDATE folders SET lut=?, updated_at=? WHERE folder_id=?", (lut, db.now(), folder_id)))


def set_meta(folder_id: str, **fields):
    allowed = ("fingerprint", "scan_state", "cover_thumb", "asset_count", "child_count", "hidden", "name", "preview_asset_id", "save_previews")
    cols, args = [], []
    for k in allowed:
        if k in fields:
            cols.append(f"{k}=?"); args.append(fields[k])
    if not cols:
        return
    cols.append("updated_at=?"); args.append(db.now()); args.append(folder_id)
    db.write(lambda conn: conn.execute(f"UPDATE folders SET {', '.join(cols)} WHERE folder_id=?", args))


def descendants_ids(volume_id: str, rel_path: str) -> list[str]:
    rel = rel_path.strip("/")
    conn = db.connect()
    if rel:
        rows = conn.execute(
            "SELECT folder_id FROM folders WHERE volume_id=? AND (rel_path=? OR rel_path LIKE ? ESCAPE '\\')",
            (volume_id, rel, descendant_pattern(rel)),
        ).fetchall()
    else:
        rows = conn.execute("SELECT folder_id FROM folders WHERE volume_id=?", (volume_id,)).fetchall()
    return [r[0] for r in rows]


def tag_ids(folder_id: str) -> list[str]:
    return [r[0] for r in db.connect().execute(
        "SELECT tag_id FROM folder_tags WHERE folder_id=? ORDER BY created_at", (folder_id,)
    ).fetchall()]


def _row(r, *, include_tags: bool = False) -> dict:
    d = dict(r)
    if include_tags:
        tids = tag_ids(d["folder_id"])
        d["tags"] = {
            "tags": tids,
            "note": d.get("note"),
            "description_ai": d.get("desc_ai"),
            "lut": d.get("lut"),
        }
    return d
