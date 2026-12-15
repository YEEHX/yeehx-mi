"""Search and facet counts for the single-tag model."""
from __future__ import annotations

from pathlib import PurePosixPath
from collections import OrderedDict
from copy import deepcopy
import threading
import time

from app import db
from app.core.path_scope import descendant_pattern
from app.core import inheritance, tags as tags_mod, volumes, folders


_MEDIA_KINDS = {
    "image": ("photo", "raw", "timelapse"),
    "video": ("video", "film", "red"),
}

_MATCH_WEIGHTS = {
    "tag": 1000,
    "alias": 920,
    "name_exact": 880,
    "name": 840,
    "folder_exact": 800,
    "folder": 760,
    "description": 620,
    "note": 580,
    "text": 400,
}

_FACET_CACHE: OrderedDict[tuple, tuple[float, tuple, dict]] = OrderedDict()
_FACET_LOCK = threading.Lock()


def _facet_key(query, facets, scope):
    return db.jdumps([str(query or "").strip(), facets or {}, scope or {}])


def _cached_facets(key, conn):
    stamp = db.cache_revision(conn)
    with _FACET_LOCK:
        cached = _FACET_CACHE.get((id(conn), key))
        if cached and cached[0] > time.monotonic() and cached[1] == stamp:
            _FACET_CACHE.move_to_end((id(conn), key))
            return deepcopy(cached[2])
    return None


def _same_epoch(before, after):
    # total_changes includes our TEMP-table work; all concurrent persistent
    # writes are covered by the global revision or SQLite's data_version.
    return before[:-2] == after[:-2] and before[-1] == after[-1]


def _remember_facets(key, conn, result, started):
    stamp = db.cache_revision(conn)
    if not _same_epoch(started, stamp):
        return
    with _FACET_LOCK:
        _FACET_CACHE[(id(conn), key)] = (time.monotonic() + 10, stamp, deepcopy(result))
        while len(_FACET_CACHE) > 24:
            _FACET_CACHE.popitem(last=False)


def _like_fallback_hits(conn, term: str) -> dict[str, tuple[int, str]]:
    """FTS 表本身炸掉时的兜底：直接对 assets 字段做 LIKE（名字/AI描述/备注）。
    覆盖面比 FTS 文本窄（少了文件夹名），但保证搜索永远有结果。"""
    like = f"%{term}%"
    rows = conn.execute(
        "SELECT asset_id,name,rel_path,desc_ai,note FROM assets "
        "WHERE name LIKE ? OR desc_ai LIKE ? OR note LIKE ?",
        (like, like, like),
    ).fetchall()
    return {r["asset_id"]: _text_match_score(dict(r), term) for r in rows}


def _text_match_score(asset: dict, term: str) -> tuple[int, str]:
    """给已经由 FTS 命中的素材标出最强可解释字段。

    当前 FTS 仍包含继承标签与文件夹描述等合并文本，因此最后保留一个低权重的
    “索引文本命中”；它不会排在精确标签、文件名或文件夹名之前。
    """
    needle = (term or "").casefold()
    name = str(asset.get("name") or "")
    name_cf = name.casefold()
    if name_cf == needle:
        return _MATCH_WEIGHTS["name_exact"], "文件名精确命中"
    if needle and needle in name_cf:
        return _MATCH_WEIGHTS["name"], "文件名命中"

    rel = str(asset.get("rel_path") or "").replace("\\", "/")
    folders = PurePosixPath(rel).parts[:-1]
    if any(part.casefold() == needle for part in folders):
        return _MATCH_WEIGHTS["folder_exact"], "文件夹精确命中"
    if needle and any(needle in part.casefold() for part in folders):
        return _MATCH_WEIGHTS["folder"], "文件夹命中"
    if needle and needle in str(asset.get("desc_ai") or "").casefold():
        return _MATCH_WEIGHTS["description"], "描述命中"
    if needle and needle in str(asset.get("note") or "").casefold():
        return _MATCH_WEIGHTS["note"], "备注命中"
    return _MATCH_WEIGHTS["text"], "索引文本命中"


def _merge_hit(hits: dict[str, tuple[int, str]], aid: str, score: int, reason: str) -> None:
    old = hits.get(aid)
    if old is None or score > old[0]:
        hits[aid] = (score, reason)


def _term_asset_hits(conn, term: str, all_tags: list[dict]) -> tuple[dict[str, tuple[int, str]], bool]:
    """单个词的严格命中集合。

    FTS 使用连续词组；标签与别名只做完整相等，不再做双向包含。旧逻辑搜索
    “武当山”时会把单字标签“山”的数千条素材全部并入，这是结果失真的根因。
    """
    hits: dict[str, tuple[int, str]] = {}
    degraded = False
    if db.FTS_OK:
        expr = db.fts_match_expr(term)
        if expr:
            try:
                ids = [r[0] for r in conn.execute(
                    "SELECT asset_id FROM assets_fts WHERE assets_fts MATCH ?", (expr,)
                ).fetchall()]
                for ch in db.chunks(ids):
                    qs = ",".join("?" * len(ch))
                    for row in conn.execute(
                        f"SELECT asset_id,name,rel_path,desc_ai,note FROM assets "
                        f"WHERE asset_id IN ({qs})", ch,
                    ).fetchall():
                        hits[row["asset_id"]] = _text_match_score(dict(row), term)
            except Exception as exc:   # FTS 表损坏/扩展异常：降级而非装死
                print(f"[警告] FTS 查询失败，已降级 LIKE 匹配：{exc}", flush=True)
                degraded = True
                hits.update(_like_fallback_hits(conn, term))
    else:
        ids = [r[0] for r in conn.execute(
            "SELECT asset_id FROM assets_fts WHERE text LIKE ?", (f"%{term}%",)
        ).fetchall()]
        for ch in db.chunks(ids):
            qs = ",".join("?" * len(ch))
            for row in conn.execute(
                f"SELECT asset_id,name,rel_path,desc_ai,note FROM assets "
                f"WHERE asset_id IN ({qs})", ch,
            ).fetchall():
                hits[row["asset_id"]] = _text_match_score(dict(row), term)

    folded = term.casefold()
    exact_tags = [t for t in all_tags if str(t.get("name") or "").casefold() == folded]
    exact_aliases = [
        t for t in all_tags
        if any(str(alias or "").casefold() == folded for alias in (t.get("aliases") or []))
        and t not in exact_tags
    ]
    for matched, weight, reason in (
        (exact_tags, _MATCH_WEIGHTS["tag"], f"标签：{term}"),
        (exact_aliases, _MATCH_WEIGHTS["alias"], f"标签别名：{term}"),
    ):
        tagids = [t["id"] for t in matched]
        if not tagids:
            continue
        for ch in db.chunks(tagids):
            qs = ",".join("?" * len(ch))
            for row in conn.execute(
                f"SELECT asset_id FROM asset_effective "
                f"WHERE field='tag' AND value IN ({qs})", ch,
            ).fetchall():
                _merge_hit(hits, row[0], weight, reason)
    return hits, degraded


def _query_asset_hits(query: str) -> tuple[dict[str, tuple[int, str]] | None, bool]:
    """返回 (命中 id→相关度/原因, fts_degraded)。FTS 抛异常不再静默吞掉——
    记日志、落 LIKE 兜底、把降级标记带给前端。
    多词语义 = AND：每个词各自求严格命中集，词与词之间取交集；相关度累加。
    """
    query = (query or "").strip()
    if not query:
        return None, False
    terms = db.fts_like_terms(query)
    if not terms:
        return {}, False
    conn = db.connect()
    all_tags = tags_mod.list_()
    inter: dict[str, tuple[int, str]] | None = None
    degraded = False
    for term in terms:
        term_hits, d = _term_asset_hits(conn, term, all_tags)
        degraded = degraded or d
        if inter is None:
            inter = term_hits
        else:
            common = inter.keys() & term_hits.keys()
            inter = {
                aid: (
                    inter[aid][0] + term_hits[aid][0],
                    " · ".join(dict.fromkeys((inter[aid][1], term_hits[aid][1]))),
                )
                for aid in common
            }
        if not inter:   # 已经空了，后面的词不用再查
            break
    return inter or {}, degraded


def search(query: str = "", facets: dict | None = None, scope: dict | None = None,
           limit: int = 200, offset: int = 0, sort: str = "default", with_facets: bool = True) -> dict:
    """分页搜索。

    查询词的 FTS/标签并集仍沿用经过回归验证的中文 AND 语义；范围、分面、排序、
    COUNT 和分页全部交给 SQLite。空搜索不再把全库十万级 id 搬进 Python 排序。
    """
    facets = facets or {}
    facet_key = _facet_key(query, facets, scope)
    started = db.cache_revision(db.connect())
    cached = _cached_facets(facet_key, db.connect()) if with_facets else None
    limit = max(1, min(int(limit or 200), 500))
    offset = max(0, int(offset or 0))
    conn, from_sql, where_sql, args, fts_degraded = _candidate_query(query, facets, scope)
    candidate_sql = f"{from_sql}{where_sql}"
    total = int(conn.execute(f"SELECT COUNT(*) {candidate_sql}", args).fetchone()[0])
    has_query = bool((query or "").strip())
    order_sql = _order_sql(sort, has_query)
    rows = conn.execute(
        f"SELECT a.asset_id{',qi.relevance,qi.match_reason' if has_query else ''} "
        f"{candidate_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        [*args, limit, offset],
    ).fetchall()
    page = [r["asset_id"] for r in rows]
    cards = _hydrate(page)
    if has_query:
        match = {r["asset_id"]: (int(r["relevance"]), r["match_reason"]) for r in rows}
        for card in cards:
            card["relevance"] = match[card["asset_id"]][0]
            card["match_reason"] = match[card["asset_id"]][1]
    out = {"total": total, "assets": cards, "limit": limit, "offset": offset, "sort": sort}
    if fts_degraded:
        out["fts_degraded"] = True
    if with_facets:
        if not _same_epoch(started, db.cache_revision(conn)):
            cached = None
        out["facets"] = cached["facets"] if cached else _facet_counts_query(conn, candidate_sql, args)
        _remember_facets(facet_key, conn, {"total": total, "facets": out["facets"]}, started)
    return out


def search_facets(query: str = "", facets: dict | None = None, scope: dict | None = None) -> dict:
    """Second-stage sidebar response; does not hydrate a redundant result page."""
    key = _facet_key(query, facets, scope)
    conn = db.connect()
    started = db.cache_revision(conn)
    cached = _cached_facets(key, conn)
    if cached is not None:
        return cached
    conn, from_sql, where_sql, args, degraded = _candidate_query(query, facets or {}, scope)
    candidate_sql = f"{from_sql}{where_sql}"
    total = int(conn.execute(f"SELECT COUNT(*) {candidate_sql}", args).fetchone()[0])
    result = {"total": total, "facets": _facet_counts_query(conn, candidate_sql, args)}
    if degraded:
        result["fts_degraded"] = True
    _remember_facets(key, conn, result, started)
    return result


def has_exact_filename(query: str) -> bool:
    """Recognize a visible file name or stem before semantic expansion.

    Look across the visible library, not the currently selected facet/scope: a
    known file filtered out by a color or folder must remain a zero-result query.
    """
    needle = str(query or "").strip().casefold()
    if not needle:
        return False
    conn, from_sql, where_sql, args, _ = _candidate_query("", {}, None)
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        f"SELECT a.name {from_sql}{where_sql} "
        "AND (lower(a.name)=? OR lower(a.name) LIKE ? ESCAPE '\\')",
        [*args, needle, escaped + '.%'],
    )
    return any(str(r['name']).casefold() == needle or
               PurePosixPath(str(r['name'])).stem.casefold() == needle for r in rows)


_ORDER_SQL = {
    "default": "COALESCE(a.score,0) DESC, COALESCE(a.mtime,0) DESC, a.name COLLATE NOCASE",
    "relevance": "COALESCE(a.score,0) DESC, COALESCE(a.mtime,0) DESC, a.name COLLATE NOCASE",
    "mtime": "COALESCE(a.mtime,0) DESC, a.name COLLATE NOCASE",
    "mtime_asc": "COALESCE(a.mtime,0), a.name COLLATE NOCASE",
    "score": "COALESCE(a.score,0) DESC, COALESCE(a.mtime,0) DESC, a.name COLLATE NOCASE",
    "size": "COALESCE(a.size,0) DESC, a.name COLLATE NOCASE",
    "name": "a.name COLLATE NOCASE",
}


def _order_sql(sort: str, has_query: bool) -> str:
    if has_query and sort in ("", "default", "relevance"):
        return (
            "qi.relevance DESC, COALESCE(a.score,0) DESC, "
            "COALESCE(a.mtime,0) DESC, a.name COLLATE NOCASE"
        )
    return _ORDER_SQL.get(sort) or _ORDER_SQL["default"]


def _candidate_query(query: str, facets: dict, scope: dict | None):
    """返回可复用的 ``FROM/WHERE``。查询词集合放 TEMP 表，后续 COUNT/分页/facet 共用。"""
    conn = db.connect()
    from_sql = "FROM assets a"
    where: list[str] = []
    args: list = []

    qhits, degraded = _query_asset_hits(query)
    if qhits is not None:
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _search_query_hits("
            "asset_id TEXT PRIMARY KEY,relevance INTEGER NOT NULL,match_reason TEXT NOT NULL"
            ") WITHOUT ROWID"
        )
        conn.execute("DELETE FROM _search_query_hits")
        conn.executemany(
            "INSERT INTO _search_query_hits(asset_id,relevance,match_reason) VALUES (?,?,?)",
            ((aid, score, reason) for aid, (score, reason) in qhits.items()),
        )
        # TEMP 表的 DELETE/INSERT 也会开启 sqlite3 隐式事务。若不提交，这个
        # 线程会一直持有首次查询时的 WAL 读快照，随后看不到其他线程刚提交的
        # FTS、任务状态等更新（表现为搜索漏结果、危险操作漏判 paused 任务）。
        conn.commit()
        # 必须把已经由 FTS/标签缩小过的命中集放在最左边。普通 JOIN 会被
        # SQLite 重排成先扫描整张 assets，再逐条检查隐藏目录；九万条素材上
        # 即便只命中几百条也会卡到几十秒。CROSS JOIN 固定从 TEMP 命中表
        # 出发，再按 assets 主键取行，使“孤独感”一类搜索保持交互速度。
        from_sql = (
            "FROM _search_query_hits qi "
            "CROSS JOIN assets a ON a.asset_id=qi.asset_id"
        )

    scope = scope or {}
    vid = scope.get("volume_id")
    rel = (scope.get("rel_path") or "").strip("/")
    # “隐藏”是素材库的可见性边界，不只是左侧目录树的显示偏好。
    # 普通搜索、AI 搜索、语义融合和 Agent 导出都复用本候选查询，因此在这里
    # 排除隐藏文件夹及其所有后代，避免任何上层入口重新把它们带回来。
    where.append(
        "NOT EXISTS (SELECT 1 FROM folders hf "
        f"WHERE hf.hidden=1 AND {folders.hidden_volume_sql('hf', 'a')} AND "
        "(hf.rel_path='' OR a.rel_path=hf.rel_path OR substr(a.rel_path,1,length(hf.rel_path)+1)=hf.rel_path||'/'))"
    )
    if vid:
        where.append("a.volume_id=?")
        args.append(vid)
    if rel:
        where.append("(a.rel_path=? OR a.rel_path LIKE ? ESCAPE '\\')")
        args.extend([rel, descendant_pattern(rel)])

    media = facets.get("media") or []
    if isinstance(media, str):
        media = [media]
    kinds = sorted({
        kind
        for group in media
        for kind in _MEDIA_KINDS.get(str(group), ())
    })
    if kinds:
        qs = ",".join("?" * len(kinds))
        where.append(f"a.kind IN ({qs})")
        args.extend(kinds)

    # 同类标签逐项 AND；color/lut 同一分面内 OR、分面之间 AND。
    for tid in facets.get("tag", []) or []:
        where.append("EXISTS (SELECT 1 FROM asset_effective e WHERE e.asset_id=a.asset_id AND e.field='tag' AND e.value=?)")
        args.append(tid)
    for field in ("color", "lut"):
        vals = list(facets.get(field) or [])
        if vals:
            qs = ",".join("?" * len(vals))
            where.append(
                f"EXISTS (SELECT 1 FROM asset_effective e WHERE e.asset_id=a.asset_id "
                f"AND e.field=? AND e.value IN ({qs}))"
            )
            args.extend([field, *vals])
    statuses = list(facets.get("status") or [])
    if statuses:
        from app.core.tagging_state import COMPLETE_SQL, STATE_SQL
        choices = []
        if 'incomplete' in statuses:
            choices.append(f'NOT {COMPLETE_SQL}')
        visible = [s for s in statuses if s in {'pending', 'tagged', 'failed', 'stale', 'queued', 'processing'}]
        if visible:
            choices.append(f"{STATE_SQL} IN ({','.join('?' * len(visible))})")
            args.extend(visible)
        ordinary = [s for s in statuses if s not in {'incomplete', 'pending', 'tagged', 'failed', 'stale', 'queued', 'processing'}]
        if ordinary:
            choices.append(f"a.status IN ({','.join('?' * len(ordinary))})")
            args.extend(ordinary)
        where.append('(' + ' OR '.join(choices) + ')')
    if facets.get("locked"):
        where.append("a.locked=1")
    scores = [int(x) for x in (facets.get("score") or []) if str(x).isdigit() and 0 < int(x) <= 5]
    if scores:
        qs = ",".join("?" * len(scores))
        where.append(f"a.score IN ({qs})")
        args.extend(scores)

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    return conn, from_sql, where_sql, args, degraded


def _empty_facets() -> dict:
    return {"categories": {c["name"]: [] for c in tags_mod.list_categories()},
            "color": [], "lut": [], "status": [], "locked": [], "score": []}


def _facet_counts_query(conn, candidate_sql: str, args: list) -> dict:
    base = _empty_facets()
    # Resolve expensive scope/hidden predicates once, then aggregate the exact
    # same candidate set. TEMP tables belong to this thread's SQLite connection.
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _facet_candidates(asset_id TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.execute("DELETE FROM _facet_candidates")
    conn.execute(f"INSERT INTO _facet_candidates SELECT a.asset_id {candidate_sql}", args)
    conn.commit()  # do not leave the connection pinned to an old WAL snapshot
    candidate_sql = "FROM _facet_candidates fc CROSS JOIN assets a ON a.asset_id=fc.asset_id"
    args = []
    # filtered 只选择 id；一条 GROUP BY 完成标签/颜色/LUT 统计。
    # CROSS JOIN 是刻意的：固定为「候选素材 → 该素材的 effective 行」。普通 JOIN
    # 会被 SQLite 重排成先扫描整张 asset_effective，大库点高频标签会卡数秒。
    rows = conn.execute(
        f"WITH filtered AS (SELECT a.asset_id {candidate_sql}) "
        "SELECT e.field,e.value,COUNT(*) n FROM filtered f "
        "CROSS JOIN asset_effective e ON e.asset_id=f.asset_id "
        "WHERE e.field IN ('tag','color','lut') GROUP BY e.field,e.value",
        args,
    ).fetchall()
    summary = conn.execute(
        f"SELECT COALESCE(SUM(a.locked=1),0) locked_n, "
        f"SUM(a.score=1) s1,SUM(a.score=2) s2,SUM(a.score=3) s3,SUM(a.score=4) s4,SUM(a.score=5) s5 "
        f"{candidate_sql}", args,
    ).fetchone()
    locked_n = int(summary["locked_n"] or 0)
    score_rows = [int(summary[f"s{i}"] or 0) for i in range(1, 6)]
    if locked_n:
        base["locked"].append({"value": "1", "name": "已锁定", "count": int(locked_n)})
    for score, n in enumerate(score_rows, 1):
        if n:
            base["score"].append({"value": str(score), "name": f"{score} 星", "count": int(n)})
    from app.core.tagging_state import STATE_SQL
    for r in conn.execute(
        f"WITH filtered AS (SELECT a.asset_id {candidate_sql}) "
        f"SELECT {STATE_SQL} status,COUNT(*) n FROM assets a JOIN filtered f ON f.asset_id=a.asset_id "
        "GROUP BY 1", args,
    ).fetchall():
        base["status"].append({"value": r["status"], "name": r["status"], "count": int(r["n"])})
    tmap = tags_mod.label_map()
    for r in rows:
        field, value, n = r["field"], r["value"], int(r["n"])
        if field == "tag":
            tag = tmap.get(value)
            if tag:
                base["categories"].setdefault(tag["category"], []).append({
                    "value": value, "name": tag["name"], "count": n, "color": tag["color"],
                })
        else:
            base[field].append({"value": value, "name": value, "count": n})
    for items in base["categories"].values():
        items.sort(key=lambda x: -x["count"])
    for key in ("color", "lut", "status", "score"):
        base[key].sort(key=lambda x: -x["count"])
    return base


def ordered_ids(query: str = "", facets: dict | None = None, scope: dict | None = None,
                sort: str = "default", limit: int | None = None) -> list[str]:
    """导出/Agent 共用的全量有序 id；仍在 SQL 排序，不水合素材。"""
    conn, from_sql, where_sql, args, _ = _candidate_query(query, facets or {}, scope)
    sql = (
        f"SELECT a.asset_id {from_sql}{where_sql} "
        f"ORDER BY {_order_sql(sort, bool((query or '').strip()))}"
    )
    if limit is not None:
        sql += " LIMIT ?"
        args = [*args, max(0, int(limit))]
    return [r[0] for r in conn.execute(sql, args).fetchall()]


def facets_for_scope(scope: dict | None = None) -> dict:
    """浏览页侧栏：不水合素材，只做 SQL COUNT + facet 聚合。"""
    return search_facets(scope=scope)


def _order(ids: list[str], sort: str = "default") -> list[str]:
    """排序在 Python 里做：分块取列，绕开 SQLite IN 变量上限（3 万条素材以上必撞）。"""
    if not ids:
        return []
    conn = db.connect()
    rows = []
    for ch in db.chunks(ids):
        qs = ",".join("?" * len(ch))
        rows += conn.execute(
            f"SELECT asset_id, score, mtime, size, name FROM assets WHERE asset_id IN ({qs})", ch
        ).fetchall()
    keys = {
        "default":   lambda r: (-(r["score"] or 0), -(r["mtime"] or 0), r["name"] or ""),
        "mtime":     lambda r: (-(r["mtime"] or 0), r["name"] or ""),
        "mtime_asc": lambda r: ((r["mtime"] or 0), r["name"] or ""),
        "score":     lambda r: (-(r["score"] or 0), -(r["mtime"] or 0), r["name"] or ""),
        "size":      lambda r: (-(r["size"] or 0), r["name"] or ""),
        "name":      lambda r: (r["name"] or "",),
    }
    rows.sort(key=keys.get(sort) or keys["default"])
    return [r["asset_id"] for r in rows]


def _hydrate(ids: list[str]) -> list[dict]:
    """整页批量水合（1-1）：own/excludes/文件夹链由 effective_many 各载入一次，
    不再每条结果现场爬祖先链（旧实现一页 200 条 ≈ 上千次查询）。"""
    if not ids:
        return []
    from app.core import assets as assets_mod
    tmap = tags_mod.label_map()
    assets = assets_mod.get_many(ids)
    vols = volumes.registered_many(a['volume_id'] for a in assets)
    from app.core.tagging_state import active_states, state
    tagging = active_states(ids)
    from app.media import saved_previews
    preview_states = saved_previews.states(assets)
    from app.core.annotations import texts_for_assets
    extracted = texts_for_assets(assets)
    eff_all = inheritance.effective_many(assets)
    out = []
    for a in assets:
        eff = inheritance.named_from_effective(eff_all[a["asset_id"]], tmap)
        f = eff_all[a["asset_id"]]["folder"]
        vol = vols.get(a["volume_id"], {})
        facts = a.get("facts") or {}
        out.append({
            "asset_id": a["asset_id"], "name": a["name"], "kind": a["kind"],
            "thumb": a.get("thumb_path") or "", "status": a["status"], "score": a["score"],
            "tagging_state": state(a, tagging.get(a['asset_id'])),
            "preview_state": preview_states[a["asset_id"]], "folder_id": a.get("folder_id"),
            "preview_url": f"/api/asset/{a['asset_id']}/preview",
            "thumb_v": _thumb_version(a),
            "locked": bool(a.get("locked")),
            "volume": vol.get("display_name") or vol.get("name") or "",
            "volume_label": vol.get("display_name") or vol.get("name") or "",
            "source_state": "unknown",
            "width": facts.get("width"), "height": facts.get("height"),
            "folder": (f or {}).get("name", ""), "rel_path": a["rel_path"],
            "tags": eff["tags"], "color": eff["color"], "lut": eff["lut"],
            "duration": facts.get("duration"), "fps": facts.get("fps"),
            "desc": a.get("desc_ai") or "", "note": a.get("note") or "",
            "extracted_text": extracted.get(a["asset_id"], ""),
        })
    return out


def _thumb_version(a: dict) -> int:
    try:
        return int(float(a.get("updated_at") or 0) * 1000)
    except (TypeError, ValueError):
        return 0


def facet_counts(ids: list[str]) -> dict:
    if not ids:
        return _empty_facets()
    conn = db.connect()
    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS _facet_asset_ids("
        "asset_id TEXT PRIMARY KEY) WITHOUT ROWID"
    )
    conn.execute("DELETE FROM _facet_asset_ids")
    conn.executemany(
        "INSERT OR IGNORE INTO _facet_asset_ids(asset_id) VALUES (?)",
        ((str(asset_id),) for asset_id in ids),
    )
    conn.commit()
    return _facet_counts_query(
        conn,
        "FROM _facet_asset_ids fi CROSS JOIN assets a ON a.asset_id=fi.asset_id",
        [],
    )
