"""Lightweight SQLite layer for 觅影 v2.

The app now has one vocabulary: tags. Categories are only display labels and
colors. SQLite writes are serialized here so UI actions do not race background
tasks into ``database is locked``.
"""
from __future__ import annotations

import contextlib
import json
import os
import re as _re
import sqlite3
import threading
import tempfile
import time
from pathlib import Path
from typing import Callable, TypeVar

from app.config import get_cfg

_LOCAL = threading.local()
_WRITE_LOCK = threading.RLock()
_DB_GEN = 0      # 数据库"代数"：reset_db() 自增，所有线程的旧连接按代数判废
_WRITE_REVISION = 0
FTS_OK = True
SCHEMA_VERSION = 8
T = TypeVar("T")


def _db_path() -> Path:
    env = os.environ.get("YEEHX_DB")
    if env:
        p = Path(env)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    cfg = get_cfg()
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    return cfg.db_path


def connect() -> sqlite3.Connection:
    conn = getattr(_LOCAL, "conn", None)
    if conn is not None and getattr(_LOCAL, "gen", -1) != _DB_GEN:
        # 数据库被重置过：本线程攥着的是已删除旧文件的句柄（"幽灵库"——
        # 任务泵线程曾因此看不见重置后新建的任务，整个流水线卡死到重启）。换新。
        with contextlib.suppress(sqlite3.Error):
            conn.close()
        conn = None
        _LOCAL.conn = None
    if conn is None:
        conn = sqlite3.connect(str(_db_path()), timeout=60, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=60000")
        if not _try_journal(conn, "WAL"):
            _try_journal(conn, "DELETE")
        conn.execute("PRAGMA synchronous=NORMAL")
        _LOCAL.conn = conn
        _LOCAL.gen = _DB_GEN
    return conn


def _try_journal(conn: sqlite3.Connection, mode: str) -> bool:
    try:
        row = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()
        return bool(row and str(row[0]).upper() == mode.upper())
    except sqlite3.OperationalError:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()
        return False


def now() -> float:
    return time.time()


def jdumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def jloads(s, default=None):
    if not s:
        return default
    try:
        return json.loads(s)
    except (json.JSONDecodeError, TypeError):
        return default


def chunks(seq, n: int = 900):
    """把序列切块，绕开 SQLite 的 IN (?,?,...) 变量上限（32766）。"""
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def write(fn: Callable[[sqlite3.Connection], T], *, retries: int = 8) -> T:
    """Run a write transaction with process-wide serialization and retry."""
    global _WRITE_REVISION
    delay = 0.05
    last: Exception | None = None
    for _ in range(retries):
        with _WRITE_LOCK:
            conn = connect()
            try:
                res = fn(conn)
                conn.commit()
                _WRITE_REVISION += 1
                return res
            except sqlite3.OperationalError as e:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
                if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                    raise
                last = e
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
                raise
        time.sleep(delay)
        delay = min(delay * 1.8, 1.0)
    raise last or sqlite3.OperationalError("database is locked")


def cache_revision(conn: sqlite3.Connection | None = None) -> tuple:
    """Connection-scoped cache stamp: local, worker, external and database replacement writes.

    data_version is comparable only on the same connection. total_changes also
    catches callers committing directly on that connection. TEMP writes may
    conservatively miss a cache, but cannot conceal a persistent write.
    """
    conn = conn or connect()
    database = tuple((row[1], row[2]) for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    return (_DB_GEN, _WRITE_REVISION, id(conn), database, conn.total_changes,
            conn.execute("PRAGMA data_version").fetchone()[0])


SCHEMA = """
CREATE TABLE IF NOT EXISTS volumes (
  volume_id           TEXT PRIMARY KEY,
  name                TEXT,
  display_name        TEXT,
  uuid                TEXT,
  size                INTEGER,
  sample_fingerprint  TEXT,
  last_mount          TEXT,
  online              INTEGER DEFAULT 1,
  created_at          REAL,
  updated_at          REAL
);

CREATE TABLE IF NOT EXISTS app_state (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS folders (
  folder_id      TEXT PRIMARY KEY,
  volume_id      TEXT,
  rel_path       TEXT,
  name           TEXT,
  parent_rel     TEXT,
  fingerprint    TEXT,
  scan_state     TEXT DEFAULT 'none',
  cover_thumb    TEXT,
  preview_asset_id TEXT,
  save_previews INTEGER DEFAULT 0,
  asset_count    INTEGER DEFAULT 0,
  child_count    INTEGER DEFAULT 0,
  hidden         INTEGER DEFAULT 0,
  note           TEXT,
  desc_ai        TEXT,
  lut            TEXT,
  created_at     REAL,
  updated_at     REAL,
  UNIQUE(volume_id, rel_path)
);

CREATE TABLE IF NOT EXISTS assets (
  asset_id      TEXT PRIMARY KEY,
  volume_id     TEXT,
  folder_id     TEXT,
  rel_path      TEXT,
  name          TEXT,
  kind          TEXT,
  size          INTEGER,
  mtime         REAL,
  content_id    TEXT,
  facts_json    TEXT,
  thumb_path    TEXT,
  thumb_lut     TEXT,
  status        TEXT DEFAULT 'pending',
  score         INTEGER DEFAULT 0,
  desc_ai       TEXT,
  note          TEXT,
  desc_locked   INTEGER DEFAULT 0,
  locked        INTEGER DEFAULT 0,
  lut           TEXT,
  created_at    REAL,
  updated_at    REAL,
  UNIQUE(volume_id, rel_path)
);

CREATE TABLE IF NOT EXISTS categories (
  id          TEXT PRIMARY KEY,
  name        TEXT UNIQUE,
  color       TEXT,
  ord         INTEGER DEFAULT 0,
  is_default  INTEGER DEFAULT 0,
  created_at  REAL,
  updated_at  REAL
);

CREATE TABLE IF NOT EXISTS tags (
  id              TEXT PRIMARY KEY,
  name            TEXT UNIQUE,
  category_id     TEXT,
  aliases_json    TEXT,
  note            TEXT,
  ref_images_json TEXT,
  pinned          INTEGER DEFAULT 0,
  enabled         INTEGER DEFAULT 1,
  created_at      REAL,
  updated_at      REAL
);

CREATE TABLE IF NOT EXISTS folder_tags (
  folder_id TEXT,
  tag_id    TEXT,
  source    TEXT DEFAULT 'manual',
  created_at REAL,
  PRIMARY KEY(folder_id, tag_id)
);

CREATE TABLE IF NOT EXISTS asset_tags (
  asset_id TEXT,
  tag_id   TEXT,
  source   TEXT DEFAULT 'manual',
  created_at REAL,
  PRIMARY KEY(asset_id, tag_id)
);

CREATE TABLE IF NOT EXISTS asset_tag_excludes (
  asset_id TEXT,
  tag_id   TEXT,
  created_at REAL,
  PRIMARY KEY(asset_id, tag_id)
);

CREATE TABLE IF NOT EXISTS suggestions (
  id              TEXT PRIMARY KEY,
  name            TEXT,
  category_id     TEXT,
  aliases_json    TEXT,
  note            TEXT,
  ref_images_json TEXT,
  hits_json       TEXT,
  hit_count       INTEGER DEFAULT 0,
  status          TEXT DEFAULT 'pending',
  reason          TEXT,
  created_at      REAL,
  updated_at      REAL,
  UNIQUE(name)
);

CREATE TABLE IF NOT EXISTS tag_merge_suggestions (
  id            TEXT PRIMARY KEY,
  source_id     TEXT,
  target_id     TEXT,
  source_name   TEXT,
  target_name   TEXT,
  category      TEXT,
  confidence    REAL DEFAULT 0,
  reason        TEXT,
  model         TEXT,
  status        TEXT DEFAULT 'pending',
  created_at    REAL,
  updated_at    REAL,
  UNIQUE(source_id, target_id, status)
);

CREATE TABLE IF NOT EXISTS asset_effective (
  asset_id TEXT,
  field    TEXT,
  value    TEXT,
  PRIMARY KEY(asset_id, field, value)
);

CREATE TABLE IF NOT EXISTS tasks (
  task_id     TEXT PRIMARY KEY,
  queue       TEXT,
  kind        TEXT,
  title       TEXT,
  scope_json  TEXT,
  params_json TEXT,
  total       INTEGER DEFAULT 0,
  done        INTEGER DEFAULT 0,
  failed      INTEGER DEFAULT 0,
  status      TEXT DEFAULT 'pending',
  error       TEXT,
  created_at  REAL,
  updated_at  REAL
);

CREATE TABLE IF NOT EXISTS task_items (
  task_id  TEXT,
  item_key TEXT,
  status   TEXT DEFAULT 'pending',
  error    TEXT,
  PRIMARY KEY (task_id, item_key)
);

CREATE TABLE IF NOT EXISTS exports (
  id           TEXT PRIMARY KEY,
  type         TEXT,
  scope_json   TEXT,
  target       TEXT,
  options_json TEXT,
  total        INTEGER DEFAULT 0,
  done         INTEGER DEFAULT 0,
  failed       INTEGER DEFAULT 0,
  status       TEXT DEFAULT 'pending',
  log_json     TEXT,
  created_at   REAL,
  updated_at   REAL
);

CREATE INDEX IF NOT EXISTS idx_folders_vol      ON folders(volume_id, parent_rel);
CREATE INDEX IF NOT EXISTS idx_folders_hidden_path ON folders(hidden, volume_id, rel_path);
CREATE INDEX IF NOT EXISTS idx_assets_folder    ON assets(folder_id);
CREATE INDEX IF NOT EXISTS idx_assets_vol       ON assets(volume_id);
CREATE INDEX IF NOT EXISTS idx_assets_status    ON assets(status);
CREATE INDEX IF NOT EXISTS idx_assets_preview   ON assets(thumb_path);
CREATE INDEX IF NOT EXISTS idx_eff_field_value  ON asset_effective(field, value);
CREATE INDEX IF NOT EXISTS idx_eff_asset        ON asset_effective(asset_id);
CREATE INDEX IF NOT EXISTS idx_tags_name        ON tags(name);
CREATE INDEX IF NOT EXISTS idx_asset_tags_tag   ON asset_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_folder_tags_tag  ON folder_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_asset_tag_excludes_tag ON asset_tag_excludes(tag_id);
CREATE INDEX IF NOT EXISTS idx_suggestions_status ON suggestions(status, hit_count);
CREATE INDEX IF NOT EXISTS idx_tag_merge_suggestions_status ON tag_merge_suggestions(status, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_queue_status_created ON tasks(queue,status,created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_status_updated ON tasks(status,updated_at);
CREATE INDEX IF NOT EXISTS idx_task_items_task_status ON task_items(task_id,status);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
  asset_id UNINDEXED,
  text,
  tokenize = 'unicode61'
);
"""


def _has_app_schema(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='assets'"
    ).fetchone())


def _migration_backup(conn: sqlite3.Connection, old_version: int, new_version: int) -> Path | None:
    """正式 migration 前做 SQLite 在线快照。

    不能直接复制 ``miying.sqlite``：WAL 模式下最近提交可能仍在 ``-wal``。SQLite
    backup API 会拿到一致快照；失败时拒绝迁移，宁可不开机也不拿真实库冒险。
    """
    cfg = get_cfg()
    backup_dir = cfg.out_dir / "backups" / "database"
    backup_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        backup_dir.chmod(0o700)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"pre_migrate_v{old_version}_to_v{new_version}_{stamp}.sqlite"
    if dest.exists():
        dest = backup_dir / f"pre_migrate_v{old_version}_to_v{new_version}_{stamp}_{time.time_ns()}.sqlite"
    # sqlite3.connect() normally follows the process umask and may create a world-readable
    # file. Reserve the path at 0600 before SQLite opens it so migration snapshots never
    # briefly expose descriptions, tags or project notes.
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
        ok = target.execute("PRAGMA quick_check").fetchone()
        if not ok or ok[0] != "ok":
            raise sqlite3.DatabaseError("迁移前数据库快照校验失败")
        target.commit()
        with contextlib.suppress(OSError):
            dest.chmod(0o600)
    except Exception:
        target.close()
        with contextlib.suppress(OSError):
            dest.unlink()
        raise
    finally:
        with contextlib.suppress(Exception):
            target.close()
    # 升级只增加恢复点，不顺带删除用户已有的迁移快照。
    # 备份清理由明确的独立存储管理操作决定。
    return dest


def init_db():
    return _init_connection(connect())


def _init_connection(conn: sqlite3.Connection):
    old_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    had_schema = _has_app_schema(conn)
    if had_schema and old_version < SCHEMA_VERSION:
        _migration_backup(conn, old_version, SCHEMA_VERSION)
    conn.executescript(SCHEMA)
    global FTS_OK
    try:
        conn.executescript(FTS_SCHEMA)
        FTS_OK = True
    except sqlite3.OperationalError:
        FTS_OK = False
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS assets_fts (asset_id TEXT PRIMARY KEY, text TEXT);"
        )
    _migrate(conn, old_version)
    conn.commit()
    return conn


def _migration_v1(conn: sqlite3.Connection):
    """早期无版本迁移：候选置信度、内容指纹索引和重复忽略表。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(suggestions)").fetchall()}
    if "confidence" not in cols:
        conn.execute("ALTER TABLE suggestions ADD COLUMN confidence REAL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_content ON assets(content_id)")
    # 重复检测的"忽略此组"（有意多盘备份的指纹不再提示）
    conn.execute("CREATE TABLE IF NOT EXISTS dup_ignores (content_id TEXT PRIMARY KEY, created_at REAL)")


def _migration_v2(conn: sqlite3.Connection):
    """给 FTS 行建立稳定映射，单素材更新从全表扫变为按 rowid 定点更新。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS assets_fts_map ("
        "asset_id TEXT PRIMARY KEY, fts_rowid INTEGER UNIQUE NOT NULL)"
    )
    if FTS_OK:
        conn.execute(
            "INSERT OR IGNORE INTO assets_fts_map(asset_id,fts_rowid) "
            "SELECT asset_id,rowid FROM assets_fts WHERE asset_id IS NOT NULL AND asset_id!=''"
        )


def _migration_v3(conn: sqlite3.Connection):
    """创作项目篮：只保存素材 ID 虚拟引用，不复制或约束删除原素材。"""
    from app.core import projects
    projects.ensure_schema(conn)


def _migration_v4(conn: sqlite3.Connection):
    """混合语义检索：向量只保存于本地 SQLite，可随描述/标签重新生成。"""
    from app.core import semantic
    semantic.ensure_schema(conn)


def _migration_v5(conn: sqlite3.Connection):
    """Remove legacy project-library placeholders from metadata only.

    Final Cut/Photos/Lightroom libraries are directories owned by their host apps, not
    media assets. Older versions registered each container as a ``package`` asset. This
    migration removes those database/search rows while deliberately leaving the package
    and every file inside it untouched. Project-basket references remain as stale virtual
    references so a migration never silently rewrites a user's selection history.
    """
    from app.core.files import IGNORED_LIBRARY_EXT

    _migration_v2(conn)  # tolerate an old/partially repaired database missing the FTS map
    where = ["kind='package'"]
    args: list[str] = []
    for ext in sorted(IGNORED_LIBRARY_EXT):
        where.extend(["LOWER(rel_path) LIKE ?", "LOWER(rel_path) LIKE ?"])
        args.extend([f"%{ext}", f"%{ext}/%"])
    rows = conn.execute(
        f"SELECT asset_id,folder_id FROM assets WHERE {' OR '.join(where)}", args,
    ).fetchall()
    if not rows:
        return
    ids = [r["asset_id"] for r in rows]
    folder_ids = {r["folder_id"] for r in rows if r["folder_id"]}
    optional = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name='asset_embeddings'"
    ).fetchall()}
    for chunk in chunks(ids):
        qs = ",".join("?" * len(chunk))
        for table in ("asset_tags", "asset_tag_excludes", "asset_effective"):
            conn.execute(f"DELETE FROM {table} WHERE asset_id IN ({qs})", chunk)
        if "asset_embeddings" in optional:
            conn.execute(f"DELETE FROM asset_embeddings WHERE asset_id IN ({qs})", chunk)
        for asset_id in chunk:
            fts_delete(conn, asset_id)
        conn.execute(f"DELETE FROM assets WHERE asset_id IN ({qs})", chunk)
    for folder_id in folder_ids:
        conn.execute(
            "UPDATE folders SET asset_count=(SELECT COUNT(*) FROM assets WHERE folder_id=?),updated_at=? "
            "WHERE folder_id=?",
            (folder_id, now(), folder_id),
        )


def _migration_v6(conn: sqlite3.Connection):
    from app.core import clips, annotations, projects
    # Older v3-v5 libraries already have the original two project tables, so
    # their v3 migration will not run again. Current clip migration needs the
    # unified selection table before it backfills legacy clip positions.
    projects.ensure_schema(conn)
    clips.ensure_schema(conn)
    annotations.ensure_schema(conn)


def _migration_v7(conn: sqlite3.Connection):
    """Upgrade existing v6 projects to real-folder references and mixed selections.

    Extending the CREATE statements used by v3 only fixes newly created DBs.
    Existing v6 libraries need their own versioned, backed-up migration.
    Existing project/item/clip rows are retained; missing order rows append.
    """
    from app.core import projects, clips
    projects.ensure_schema(conn)
    clips.ensure_schema(conn)


def _migration_v8(conn: sqlite3.Connection):
    """Keep legacy covers; opt-in saving and manual folder choice start unset."""
    columns = {r[1] for r in conn.execute('PRAGMA table_info(folders)')}
    for name, definition in (('preview_asset_id', 'TEXT'), ('save_previews', 'INTEGER DEFAULT 0')):
        if name not in columns:
            conn.execute(f'ALTER TABLE folders ADD COLUMN {name} {definition}')


_MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _migration_v1,
    2: _migration_v2,
    3: _migration_v3,
    4: _migration_v4,
    5: _migration_v5,
    6: _migration_v6,
    7: _migration_v7,
    8: _migration_v8,
}


def _migrate(conn: sqlite3.Connection, old_version: int | None = None):
    """按 ``PRAGMA user_version`` 顺序升级；每一级完成后才推进版本号。"""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0]) if old_version is None else old_version
    if current > SCHEMA_VERSION:
        raise RuntimeError(f"数据库版本 {current} 高于当前程序支持的 {SCHEMA_VERSION}，请使用更新版本觅影")
    for version in range(current + 1, SCHEMA_VERSION + 1):
        fn = _MIGRATIONS[version]
        fn(conn)
        conn.execute(f"PRAGMA user_version={version}")
        conn.commit()


_CJK_RUN = _re.compile(r"[一-鿿]+")
_LATIN = _re.compile(r"[A-Za-z0-9]+")


def _cjk_split(text: str) -> str:
    return _re.sub(r"([一-鿿])", r" \1 ", text or "").strip()


def fts_match_expr(query: str) -> str:
    if not query:
        return ""
    parts: list[str] = []
    for run in _CJK_RUN.findall(query):
        parts.append(f'"{" ".join(list(run))}"')
    for tok in _LATIN.findall(query):
        parts.append(f"{tok}*")
    return " AND ".join(parts)


def fts_like_terms(query: str) -> list[str]:
    return [t for t in (_CJK_RUN.findall(query or "") + _LATIN.findall(query or "")) if t]


def fts_set(conn: sqlite3.Connection, asset_id: str, text: str):
    stored = _cjk_split(text or "")
    if FTS_OK:
        mapped = conn.execute(
            "SELECT fts_rowid FROM assets_fts_map WHERE asset_id=?", (asset_id,)
        ).fetchone()
        if mapped:
            rowid = int(mapped[0])
            conn.execute("DELETE FROM assets_fts WHERE rowid=?", (rowid,))
            conn.execute(
                "INSERT INTO assets_fts(rowid,asset_id,text) VALUES (?,?,?)",
                (rowid, asset_id, stored),
            )
        else:
            # FTS5 的 ``lastrowid`` 在 DELETE 后可能复用旧值；映射表又要求 rowid
            # 全局唯一，会在批量重建时撞 UNIQUE。由映射表显式单调分配，写事务已由
            # db.write 的进程锁串行化，因此这里不会竞态。
            rowid = int(conn.execute(
                "SELECT COALESCE(MAX(fts_rowid),0)+1 FROM assets_fts_map"
            ).fetchone()[0])
            conn.execute(
                "INSERT INTO assets_fts(rowid,asset_id,text) VALUES (?,?,?)",
                (rowid, asset_id, stored),
            )
            conn.execute(
                "INSERT INTO assets_fts_map(asset_id,fts_rowid) VALUES (?,?)",
                (asset_id, rowid),
            )
    else:
        conn.execute(
            "INSERT INTO assets_fts(asset_id, text) VALUES (?,?) "
            "ON CONFLICT(asset_id) DO UPDATE SET text=excluded.text",
            (asset_id, text or ""),
        )


def fts_delete(conn: sqlite3.Connection, asset_id: str):
    if FTS_OK:
        mapped = conn.execute(
            "SELECT fts_rowid FROM assets_fts_map WHERE asset_id=?", (asset_id,)
        ).fetchone()
        if mapped:
            conn.execute("DELETE FROM assets_fts WHERE rowid=?", (int(mapped[0]),))
        conn.execute("DELETE FROM assets_fts_map WHERE asset_id=?", (asset_id,))
    else:
        conn.execute("DELETE FROM assets_fts WHERE asset_id=?", (asset_id,))


def close_local():
    conn = getattr(_LOCAL, "conn", None)
    if conn is not None:
        conn.close()
        _LOCAL.conn = None


def reset_db():
    with _WRITE_LOCK:
        # 先在内存中建完整空库，再让 SQLite 一次事务替换内容。
        # 保留文件和 WAL 句柄，读线程只看到完整快照，Windows 也无需删除打开中的文件。
        target = connect()
        page_size = int(target.execute("PRAGMA page_size").fetchone()[0])
        with contextlib.closing(sqlite3.connect(":memory:")) as fresh:
            fresh.row_factory = sqlite3.Row
            fresh.execute(f"PRAGMA page_size={page_size}")
            fresh.execute("PRAGMA foreign_keys=ON")
            _init_connection(fresh)
            return _replace_contents(fresh, target)


def _replace_contents(fresh, target):
    global _DB_GEN
    deadline = time.monotonic() + 60

    def check_busy(status, remaining, total):
        # Python 3.10 does not expose SQLITE_BUSY (5) and SQLITE_LOCKED (6).
        if status in (5, 6) and time.monotonic() >= deadline:
            raise sqlite3.OperationalError("数据库正在使用，请稍后重试")

    fresh.backup(target, progress=check_busy, sleep=0.05)
    _DB_GEN += 1
    _LOCAL.gen = _DB_GEN
    return target


def import_library(source: Path):
    """Stage the old WAL snapshot and migrate it before touching the empty target."""
    from app.core.backup import online_backup
    with _WRITE_LOCK:
        target = connect()
        if target.execute("SELECT 1 FROM assets LIMIT 1").fetchone():
            raise ValueError("当前资料库已有素材，不能覆盖")
        with tempfile.TemporaryDirectory(dir=_db_path().parent, prefix=".import-") as temp:
            copy = Path(temp) / "library.sqlite"
            online_backup(source, copy)
            with contextlib.closing(sqlite3.connect(copy)) as staged:
                staged.row_factory = sqlite3.Row
                if staged.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
                    raise ValueError("旧资料库来自更新的觅影版本，请先升级")
                staged.execute("PRAGMA foreign_keys=ON")
                _init_connection(staged)
                if staged.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("迁移后的资料库未通过完整性校验")
                return _replace_contents(staged, target)


def adopt_db():
    """升级助手搬来旧版本的库文件后调用：不删任何文件，只让全部线程换上新句柄。

    与 reset_db 的区别：reset 是"用空库原子替换内容"，adopt 是"库文件已被外部替换，
    重新打开 + 跑一遍幂等建表把老库结构补齐到当前版本"。切代数的顺序同 reset_db
    （先建好再切，避免其他线程撞上半初始化状态）。
    """
    global _DB_GEN
    close_local()
    conn = init_db()        # 幂等：CREATE IF NOT EXISTS + _migrate 补列，老库无损升级
    _DB_GEN += 1
    _LOCAL.gen = _DB_GEN
    return conn
