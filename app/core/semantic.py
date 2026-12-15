"""轻量语义索引：SQLite float32 BLOB + 精确余弦检索。

这是供主线程接路由/现有搜索的基础层，不会自行替换关键词搜索。embedding 调用失败时
``index_texts`` / ``semantic_search`` 返回 ``degraded=True``，上层应继续使用原搜索。
个人素材库当前用流式精确余弦即可；数据量进一步增大时可在不改调用接口的情况下换 ANN。
"""
from __future__ import annotations

import hashlib
import heapq
import sqlite3
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

import numpy as np

from app import db
from app.core import folders


TABLE = "asset_embeddings"
DIRTY_TABLE = "asset_embedding_dirty"
STATE_TABLE = "asset_semantic_state"


def _vector(value: Any, *, normalize: bool = False) -> np.ndarray:
    arr = np.asarray(value, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0 or not np.isfinite(arr).all():
        raise ValueError("向量必须是非空、有限的一维 float32")
    arr = np.ascontiguousarray(arr, dtype=np.dtype("<f4"))
    if normalize:
        norm = float(np.linalg.norm(arr))
        if norm <= 0.0:
            raise ValueError("零向量不能用于余弦检索")
        arr = np.ascontiguousarray(arr / norm, dtype=np.dtype("<f4"))
    return arr


def vector_to_blob(value: Any, *, normalize: bool = True) -> bytes:
    return _vector(value, normalize=normalize).tobytes(order="C")


def blob_to_vector(blob: bytes | bytearray | memoryview, dimension: int | None = None) -> np.ndarray:
    raw = bytes(blob)
    if len(raw) % 4:
        raise ValueError("float32 BLOB 长度不是 4 的倍数")
    arr = np.frombuffer(raw, dtype=np.dtype("<f4"))
    if dimension is not None and arr.size != int(dimension):
        raise ValueError(f"向量维度不匹配：{arr.size} != {dimension}")
    if arr.size == 0 or not np.isfinite(arr).all():
        raise ValueError("BLOB 中的向量为空或含非有限值")
    return arr.copy()


def cosine_similarity(left: Any, right: Any) -> float:
    a = _vector(left, normalize=True)
    b = _vector(right, normalize=True)
    if a.size != b.size:
        raise ValueError(f"向量维度不匹配：{a.size} != {b.size}")
    return float(np.clip(np.dot(a, b), -1.0, 1.0))


def _ensure(conn: sqlite3.Connection) -> None:
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
          asset_id   TEXT NOT NULL,
          model      TEXT NOT NULL,
          dimension  INTEGER NOT NULL,
          vector     BLOB NOT NULL,
          text_hash  TEXT,
          profile_hash TEXT NOT NULL DEFAULT '',
          updated_at REAL NOT NULL,
          PRIMARY KEY(asset_id, model)
        )
    """)
    columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({TABLE})").fetchall()}
    if "profile_hash" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN profile_hash TEXT NOT NULL DEFAULT ''")
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_model ON {TABLE}(model)")
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_model_profile ON {TABLE}(model,profile_hash)"
    )
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {DIRTY_TABLE} (
          asset_id   TEXT NOT NULL,
          model      TEXT NOT NULL,
          changed_at REAL NOT NULL,
          reason     TEXT,
          PRIMARY KEY(asset_id, model)
        )
    """)
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{DIRTY_TABLE}_model ON {DIRTY_TABLE}(model)")
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
          asset_id   TEXT PRIMARY KEY,
          revision   INTEGER NOT NULL DEFAULT 0,
          changed_at REAL NOT NULL,
          reason     TEXT
        )
    """)


def ensure_schema(conn: sqlite3.Connection | None = None) -> None:
    if conn is not None:
        _ensure(conn)
        return
    db.write(_ensure)


def _record(value: Any) -> tuple[str, Any, str | None]:
    if isinstance(value, Mapping):
        return str(value.get("asset_id") or ""), value.get("vector"), value.get("text_hash")
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)) and len(value) >= 2:
        return str(value[0]), value[1], str(value[2]) if len(value) > 2 and value[2] is not None else None
    raise ValueError("embedding 记录需为 {asset_id, vector, text_hash?} 或 tuple")


def upsert_embeddings(records: Iterable[Any], *, model: str, profile_hash: str = "",
                      conn: sqlite3.Connection | None = None) -> int:
    prepared = []
    now = time.time()
    for item in records:
        asset_id, value, text_hash = _record(item)
        if not asset_id:
            raise ValueError("asset_id 不能为空")
        vector = _vector(value, normalize=True)
        prepared.append((asset_id, model, int(vector.size), vector.tobytes(order="C"),
                         text_hash, str(profile_hash or ""), now))
    if not prepared:
        return 0

    def _write(target: sqlite3.Connection) -> int:
        _ensure(target)
        target.executemany(
            f"INSERT INTO {TABLE}(asset_id,model,dimension,vector,text_hash,profile_hash,updated_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(asset_id,model) DO UPDATE SET "
            "dimension=excluded.dimension,vector=excluded.vector,text_hash=excluded.text_hash,"
            "profile_hash=excluded.profile_hash,updated_at=excluded.updated_at",
            prepared,
        )
        ids = [row[0] for row in prepared]
        for chunk in db.chunks(ids):
            qs = ",".join("?" * len(chunk))
            target.execute(
                f"DELETE FROM {DIRTY_TABLE} WHERE model=? AND asset_id IN ({qs})",
                [model, *chunk],
            )
        return len(prepared)

    return _write(conn) if conn is not None else db.write(_write)


def delete_embeddings(asset_ids: Sequence[str], *, model: str | None = None,
                      conn: sqlite3.Connection | None = None) -> int:
    ids = [str(x) for x in asset_ids if str(x)]
    if not ids:
        return 0

    def _write(target: sqlite3.Connection) -> int:
        _ensure(target)
        total = 0
        for chunk in db.chunks(ids):
            qs = ",".join("?" * len(chunk))
            args: list[Any] = list(chunk)
            sql = f"DELETE FROM {TABLE} WHERE asset_id IN ({qs})"
            if model is not None:
                sql += " AND model=?"
                args.append(model)
            total += target.execute(sql, args).rowcount
            dirty_sql = f"DELETE FROM {DIRTY_TABLE} WHERE asset_id IN ({qs})"
            dirty_args: list[Any] = list(chunk)
            if model is not None:
                dirty_sql += " AND model=?"
                dirty_args.append(model)
            target.execute(dirty_sql, dirty_args)
        return total

    return _write(conn) if conn is not None else db.write(_write)


def query_by_vector(value: Any, *, model: str, limit: int = 50,
                    min_score: float | None = None, asset_ids: Sequence[str] | None = None,
                    profile_hash: str | None = None,
                    conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    if conn is None:
        ensure_schema()
        target = db.connect()
    else:
        target = conn
        _ensure(target)
    query = _vector(value, normalize=True)
    allowed = set(str(x) for x in asset_ids) if asset_ids is not None else None
    top_n = max(1, min(int(limit or 50), 1000))
    threshold = -1.0 if min_score is None else float(min_score)
    heap: list[tuple[float, str, float]] = []
    profile_sql = " AND e.profile_hash=?" if profile_hash is not None else ""
    profile_args = [model, str(profile_hash)] if profile_hash is not None else [model]
    app_tables = {
        str(row[0]) for row in target.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('assets','folders')"
        ).fetchall()
    }
    if {"assets", "folders"} <= app_tables:
        # 主资料库查询必须在 SQL 层排除隐藏目录，避免向量结果把普通搜索已经隐藏的
        # 素材重新带回来。
        sql = (
            f"SELECT e.asset_id,e.dimension,e.vector,e.updated_at FROM {TABLE} e "
            "JOIN assets a ON a.asset_id=e.asset_id "
            f"LEFT JOIN {DIRTY_TABLE} d ON d.asset_id=e.asset_id AND d.model=e.model "
            f"WHERE e.model=? AND d.asset_id IS NULL{profile_sql} "
            "AND NOT EXISTS (SELECT 1 FROM folders hf "
            f"WHERE hf.hidden=1 AND {folders.hidden_volume_sql('hf', 'a')} AND "
            "(hf.rel_path='' OR a.rel_path=hf.rel_path OR "
            "substr(a.rel_path,1,length(hf.rel_path)+1)=hf.rel_path||'/'))"
        )
    else:
        # 独立向量库、迁移工具和单元测试不一定带觅影的 assets/folders 表。
        sql = (
            f"SELECT e.asset_id,e.dimension,e.vector,e.updated_at FROM {TABLE} e "
            f"LEFT JOIN {DIRTY_TABLE} d ON d.asset_id=e.asset_id AND d.model=e.model "
            f"WHERE e.model=? AND d.asset_id IS NULL{profile_sql}"
        )

    def candidates():
        if allowed is None:
            yield from target.execute(sql, profile_args)
            return
        # Filter before loading BLOBs: a ten-asset folder should read ten vectors,
        # not hundreds of megabytes belonging to the whole library.
        for chunk in db.chunks(sorted(allowed)):
            marks = ",".join("?" for _ in chunk)
            yield from target.execute(sql + f" AND e.asset_id IN ({marks})",
                                      [*profile_args, *chunk])

    for asset_id, dimension, blob, updated_at in candidates():
        if int(dimension) != query.size:
            continue
        stored = np.frombuffer(blob, dtype=np.dtype("<f4"))
        if stored.size != query.size or not np.isfinite(stored).all():
            continue
        score = float(np.clip(np.dot(query, stored), -1.0, 1.0))
        if score < threshold:
            continue
        item = (score, str(asset_id), float(updated_at))
        if len(heap) < top_n:
            heapq.heappush(heap, item)
        elif item > heap[0]:
            heapq.heapreplace(heap, item)
    return [
        {"asset_id": asset_id, "score": score, "model": model, "updated_at": updated_at}
        for score, asset_id, updated_at in sorted(heap, reverse=True)
    ]


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def metadata_text(card: Mapping[str, Any]) -> str:
    """生成语义索引的唯一规范文本，供建索引和元数据失效检测共用。"""
    raw_tags = card.get("tags") or []
    tag_names = []
    for tag in raw_tags:
        name = tag.get("name") if isinstance(tag, Mapping) else tag
        if str(name or "").strip():
            tag_names.append(str(name).strip())
    folder = card.get("folder")
    if isinstance(folder, Mapping):
        folder = folder.get("name")
    desc = card.get("desc") if "desc" in card else card.get("desc_ai")
    fields = [
        ("名称", card.get("name")),
        ("文件夹", folder),
        ("相对路径", card.get("rel_path")),
        ("标签", "、".join(tag_names)),
        ("AI 描述", desc),
        ("人工备注", card.get("note")),
        ("画面与语音文字", card.get("extracted_text")),
    ]
    return "\n".join(f"{label}：{value}" for label, value in fields
                     if str(value or "").strip())


def revisions(asset_ids: Sequence[str], *, conn: sqlite3.Connection | None = None) -> dict[str, int]:
    ids = list(dict.fromkeys(str(x) for x in asset_ids if str(x)))
    if conn is None:
        ensure_schema()
        target = db.connect()
    else:
        target = conn
        _ensure(target)
    out = {asset_id: 0 for asset_id in ids}
    for chunk in db.chunks(ids):
        qs = ",".join("?" * len(chunk))
        for asset_id, revision in target.execute(
                f"SELECT asset_id,revision FROM {STATE_TABLE} WHERE asset_id IN ({qs})",
                chunk).fetchall():
            out[str(asset_id)] = int(revision or 0)
    return out


def _bump_revisions(target: sqlite3.Connection, asset_ids: Sequence[str], reason: str) -> None:
    ids = list(dict.fromkeys(str(x) for x in asset_ids if str(x)))
    if not ids:
        return
    now = time.time()
    target.executemany(
        f"INSERT INTO {STATE_TABLE}(asset_id,revision,changed_at,reason) VALUES (?,1,?,?) "
        "ON CONFLICT(asset_id) DO UPDATE SET revision=revision+1,"
        "changed_at=excluded.changed_at,reason=excluded.reason",
        [(asset_id, now, str(reason or "metadata_changed")[:120]) for asset_id in ids],
    )


def mark_dirty(asset_ids: Sequence[str], *, reason: str = "metadata_changed",
               conn: sqlite3.Connection | None = None) -> int:
    """把素材已有的全部模型向量标脏；没有向量的素材不制造无意义记录。"""
    ids = list(dict.fromkeys(str(x) for x in asset_ids if str(x)))
    if not ids:
        return 0

    def _write(target: sqlite3.Connection) -> int:
        _ensure(target)
        _bump_revisions(target, ids, reason)
        pairs: list[tuple[str, str]] = []
        for chunk in db.chunks(ids):
            qs = ",".join("?" * len(chunk))
            pairs.extend((str(row[0]), str(row[1])) for row in target.execute(
                f"SELECT asset_id,model FROM {TABLE} WHERE asset_id IN ({qs})", chunk
            ).fetchall())
        now = time.time()
        target.executemany(
            f"INSERT INTO {DIRTY_TABLE}(asset_id,model,changed_at,reason) VALUES (?,?,?,?) "
            "ON CONFLICT(asset_id,model) DO UPDATE SET "
            "changed_at=excluded.changed_at,reason=excluded.reason",
            [(asset_id, model, now, str(reason or "metadata_changed")[:120])
             for asset_id, model in pairs],
        )
        return len(pairs)

    return _write(conn) if conn is not None else db.write(_write)


def mark_dirty_if_text_changed(items: Sequence[Mapping[str, Any]], *,
                               reason: str = "metadata_changed",
                               conn: sqlite3.Connection | None = None) -> int:
    """对照向量的 text_hash 定向标脏，适合标签改名和文件夹继承的子树重算。"""
    hashes = {
        str(item.get("asset_id") or ""): text_hash(str(item.get("text") or ""))
        for item in items if str(item.get("asset_id") or "")
    }
    if not hashes:
        return 0

    def _write(target: sqlite3.Connection) -> int:
        _ensure(target)
        _bump_revisions(target, list(hashes), reason)
        changed: list[tuple[str, str]] = []
        for chunk in db.chunks(list(hashes)):
            qs = ",".join("?" * len(chunk))
            for asset_id, model, stored_hash in target.execute(
                    f"SELECT asset_id,model,text_hash FROM {TABLE} WHERE asset_id IN ({qs})",
                    chunk).fetchall():
                if stored_hash != hashes.get(str(asset_id)):
                    changed.append((str(asset_id), str(model)))
        now = time.time()
        target.executemany(
            f"INSERT INTO {DIRTY_TABLE}(asset_id,model,changed_at,reason) VALUES (?,?,?,?) "
            "ON CONFLICT(asset_id,model) DO UPDATE SET "
            "changed_at=excluded.changed_at,reason=excluded.reason",
            [(asset_id, model, now, str(reason or "metadata_changed")[:120])
             for asset_id, model in changed],
        )
        return len(changed)

    return _write(conn) if conn is not None else db.write(_write)


def clear_dirty(asset_ids: Sequence[str], *, model: str | None = None,
                conn: sqlite3.Connection | None = None) -> int:
    ids = list(dict.fromkeys(str(x) for x in asset_ids if str(x)))
    if not ids:
        return 0

    def _write(target: sqlite3.Connection) -> int:
        _ensure(target)
        total = 0
        for chunk in db.chunks(ids):
            qs = ",".join("?" * len(chunk))
            args: list[Any] = list(chunk)
            sql = f"DELETE FROM {DIRTY_TABLE} WHERE asset_id IN ({qs})"
            if model is not None:
                sql += " AND model=?"
                args.append(model)
            total += target.execute(sql, args).rowcount
        return total

    return _write(conn) if conn is not None else db.write(_write)


def has_clean_embeddings(model: str, *, profile_hash: str | None = None,
                         conn: sqlite3.Connection | None = None) -> bool:
    if conn is None:
        ensure_schema()
        target = db.connect()
    else:
        target = conn
        _ensure(target)
    profile_sql = " AND e.profile_hash=?" if profile_hash is not None else ""
    args = [model, str(profile_hash)] if profile_hash is not None else [model]
    return target.execute(
        f"SELECT 1 FROM {TABLE} e LEFT JOIN {DIRTY_TABLE} d "
        "ON d.asset_id=e.asset_id AND d.model=e.model "
        f"WHERE e.model=? AND d.asset_id IS NULL{profile_sql} LIMIT 1",
        args,
    ).fetchone() is not None


def index_texts(items: Sequence[Mapping[str, Any]], embedder: Callable[[Sequence[str]], dict], *,
                model: str | None = None, profile_hash: str = "",
                conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """只嵌入文本发生变化的素材；embedder 失败时不写半批数据。"""
    if conn is None:
        ensure_schema()
        target = db.connect()
    else:
        target = conn
        _ensure(target)
    requested = str(model or "")
    rows = [(str(x.get("asset_id") or ""), str(x.get("text") or ""), x.get("revision"))
            for x in items]
    rows = [(asset_id, text, revision) for asset_id, text, revision in rows if asset_id]
    current_revisions = revisions([x[0] for x in rows], conn=target)
    rows = [(asset_id, text, int(revision) if revision is not None
             else current_revisions.get(asset_id, 0))
            for asset_id, text, revision in rows]
    existing: dict[str, tuple[str | None, bool]] = {}
    if requested and rows:
        for chunk in db.chunks([x[0] for x in rows]):
            qs = ",".join("?" * len(chunk))
            for aid, stored_hash, dirty in target.execute(
                    f"SELECT e.asset_id,e.text_hash,(d.asset_id IS NOT NULL) FROM {TABLE} e "
                    f"LEFT JOIN {DIRTY_TABLE} d ON d.asset_id=e.asset_id AND d.model=e.model "
                    f"WHERE e.model=? AND e.profile_hash=? AND e.asset_id IN ({qs})",
                    [requested, str(profile_hash or ""), *chunk]):
                existing[str(aid)] = (stored_hash, bool(dirty))
    prepared = [(asset_id, text, text_hash(text), revision)
                for asset_id, text, revision in rows]
    pending = [(asset_id, text, digest, revision)
               for asset_id, text, digest, revision in prepared
               if existing.get(asset_id, (None, False))[0] != digest]
    cleanable = [(asset_id, revision) for asset_id, _text, digest, revision in prepared
                 if existing.get(asset_id, (None, False)) == (digest, True)]

    def _revisions_still_match(target_conn: sqlite3.Connection,
                               expected: Sequence[tuple[str, int]]) -> bool:
        expected_map = dict(expected)
        current = revisions(list(expected_map), conn=target_conn)
        return all(current.get(asset_id, 0) == revision
                   for asset_id, revision in expected_map.items())

    if not pending:
        def _clear_if_current(target_conn: sqlite3.Connection) -> tuple[int, bool]:
            if not _revisions_still_match(target_conn, cleanable):
                return 0, False
            return clear_dirty([aid for aid, _revision in cleanable], model=requested,
                               conn=target_conn), True

        cleaned, current = (_clear_if_current(target) if conn is not None
                            else db.write(_clear_if_current))
        if not current:
            return {"ok": False, "degraded": True, "indexed": 0,
                    "skipped": len(rows), "model": requested,
                    "error": "素材元数据在索引期间发生变化，请重试"}
        return {"ok": True, "degraded": False, "indexed": 0, "skipped": len(rows),
                "cleaned": cleaned, "model": requested, "error": None}
    result = embedder([x[1] for x in pending])
    if not result.get("ok"):
        return {**result, "degraded": True, "indexed": 0,
                "skipped": len(rows) - len(pending)}
    vectors = result.get("vectors") or []
    if len(vectors) != len(pending):
        return {"ok": False, "degraded": True, "indexed": 0,
                "skipped": len(rows) - len(pending), "model": result.get("model") or requested,
                "error": "embedder 返回向量数量与待索引文本不一致"}
    # SQLite 的索引命名必须以“用户配置的模型标识”为准。部分 OpenAI 兼容服务会把
    # alias（例如配置名）解析成带日期/版本的 response model；若按返回名落库，下一次
    # 会按配置名查不到 text_hash，导致同一批素材永远重复嵌入。
    actual_model = str(result.get("model") or requested)
    index_model = requested or actual_model
    def _commit_if_current(target_conn: sqlite3.Connection) -> tuple[int, int, bool]:
        expected = [(aid, revision) for aid, _text, _digest, revision in pending] + cleanable
        if not _revisions_still_match(target_conn, expected):
            return 0, 0, False
        count = upsert_embeddings(
            [{"asset_id": aid, "vector": vector, "text_hash": digest}
             for (aid, _text, digest, _revision), vector in zip(pending, vectors)],
            model=index_model, profile_hash=profile_hash, conn=target_conn,
        )
        cleaned = clear_dirty([aid for aid, _revision in cleanable], model=index_model,
                              conn=target_conn)
        return count, cleaned, True

    count, cleaned, current = (_commit_if_current(target) if conn is not None
                               else db.write(_commit_if_current))
    if not current:
        return {**result, "ok": False, "degraded": True, "indexed": 0,
                "skipped": len(rows) - len(pending), "model": index_model,
                "response_model": actual_model,
                "error": "素材元数据在索引期间发生变化，请重试"}
    return {**result, "indexed": count, "skipped": len(rows) - len(pending),
            "cleaned": cleaned, "model": index_model, "response_model": actual_model}


def semantic_search(text: str, embedder: Callable[[Sequence[str]], dict], *, model: str,
                    limit: int = 50, min_score: float | None = None,
                    asset_ids: Sequence[str] | None = None,
                    profile_hash: str | None = None,
                    conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    if not str(text or "").strip():
        return {"ok": True, "degraded": False, "matches": [], "model": model, "error": None}
    result = embedder([str(text)])
    if not result.get("ok") or not result.get("vectors"):
        return {**result, "matches": [], "degraded": True}
    actual_model = str(result.get("model") or model)
    # 查询与建索引使用同一个稳定的配置名；服务端返回的实际模型另行回报，不能拿来
    # 选择 SQLite 分区，否则 alias 解析会造成“索引明明存在却 0 命中”。
    matches = query_by_vector(result["vectors"][0], model=model, limit=limit,
                              min_score=min_score, asset_ids=asset_ids,
                              profile_hash=profile_hash, conn=conn)
    return {**result, "matches": matches, "model": model, "response_model": actual_model}
