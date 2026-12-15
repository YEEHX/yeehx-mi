"""Manual, non-destructive clip ranges referencing original library assets."""
from __future__ import annotations

import hashlib
import math
import re
from fractions import Fraction

from app import db
from app.core import assets, folders, projects
from app.core.ids import new_id


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS asset_clips(
        clip_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL,project_id TEXT,
        title TEXT NOT NULL,note TEXT DEFAULT '',in_seconds REAL NOT NULL,
        out_seconds REAL NOT NULL,source_version TEXT NOT NULL,
        created_at REAL,updated_at REAL,deleted_at REAL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_clips_asset ON asset_clips(asset_id,deleted_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_clips_project ON asset_clips(project_id,deleted_at)")
    for row in conn.execute("SELECT project_id,clip_id FROM asset_clips WHERE project_id IN (SELECT project_id FROM projects) AND deleted_at IS NULL ORDER BY created_at,clip_id").fetchall():
        projects._order_append(conn, row['project_id'], 'clip:' + row['clip_id'])


def source_version(asset):
    facts = asset.get("facts") or {}
    # Background fingerprint backfill changes content_id without changing the file.
    # Source-change revision and file stat, rather than cache availability, identify it.
    values = [asset.get("size"), facts.get("source_mtime_ns") or asset.get("mtime"),
              facts.get("source_changed_at")]
    return hashlib.sha256(db.jdumps(values).encode()).hexdigest()


def require_asset(aid):
    asset = assets.get(aid)
    if not asset or folders.is_hidden_path(asset["volume_id"], asset["rel_path"]):
        raise ValueError("素材不存在或已隐藏")
    if asset.get("kind") not in {"video", "film", "red"}:
        raise ValueError("片段入点和出点仅用于视频素材")
    return asset


def save(aid, *, title, start, end, note="", project_id=None, clip_id=None):
    asset = require_asset(aid)
    start, end = float(start), float(end)
    if not all(math.isfinite(x) for x in (start, end)) or start < 0 or end <= start or end > 86400:
        raise ValueError("请输入有效范围：0 ≤ 入点 < 出点 ≤ 24 小时")
    duration = (asset.get("facts") or {}).get("duration")
    if duration and end > float(duration) + 0.05:
        raise ValueError("出点超出了素材时长")
    title = str(title or "").strip()
    if not title or len(title) > 120 or len(str(note)) > 10000:
        raise ValueError("片段名称必填且不超过 120 字，备注不超过 10000 字")
    if project_id:
        try:
            projects.require(project_id)
        except projects.ProjectNotFound as exc:
            raise ValueError("项目不存在") from exc
    now = db.now()
    if clip_id:
        old = db.connect().execute("SELECT asset_id FROM asset_clips WHERE clip_id=? AND deleted_at IS NULL", (clip_id,)).fetchone()
        if not old or old[0] != aid:
            raise ValueError("片段不存在")
    cid = clip_id or new_id("clip")
    def write(conn):
        current_asset = require_asset(aid)
        if project_id:
            try:
                projects.require(project_id)
            except projects.ProjectNotFound as exc:
                raise ValueError("项目不存在") from exc
        if source_version(current_asset) != source_version(asset):
            raise ValueError("原文件已变化，请重新确认片段范围")
        if clip_id and not conn.execute("SELECT 1 FROM asset_clips WHERE clip_id=? AND asset_id=? AND deleted_at IS NULL", (clip_id, aid)).fetchone():
            raise ValueError("片段已移除，请先撤销移除")
        conn.execute("""INSERT INTO asset_clips(
            clip_id,asset_id,project_id,title,note,in_seconds,out_seconds,source_version,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(clip_id) DO UPDATE SET
            project_id=excluded.project_id,title=excluded.title,note=excluded.note,
            in_seconds=excluded.in_seconds,out_seconds=excluded.out_seconds,
            source_version=excluded.source_version,updated_at=excluded.updated_at,deleted_at=NULL""",
            (cid, aid, project_id or None, title, str(note), start, end, source_version(asset), now, now))
        if project_id:
            projects._order_append(conn, project_id, 'clip:' + cid)
        conn.execute("DELETE FROM project_selection_order WHERE selection_id=? AND project_id != ?", ('clip:' + cid, project_id or ''))
    db.write(write)
    return next((row for row in listing(asset_id=aid) if row["clip_id"] == cid),
                {"clip_id": cid, "asset_id": aid, "hidden": True})


def listing(*, asset_id=None, project_id=None, query="", include_deleted=False):
    if project_id and projects.get(project_id) is None:
        return []
    where, args = [], []
    if not include_deleted:
        where.append("deleted_at IS NULL")
    if asset_id:
        where.append("asset_id=?"); args.append(asset_id)
    if project_id:
        where.append("project_id=?"); args.append(project_id)
    if query:
        # instr treats '_' and '%' as literal query characters.
        where.append("(instr(lower(title),lower(?))>0 OR instr(lower(note),lower(?))>0)")
        args.extend([query, query])
    sql = "SELECT * FROM asset_clips" + (" WHERE " + " AND ".join(where) if where else "")
    rows = [dict(row) for row in db.connect().execute(sql + " ORDER BY created_at,clip_id", args)]
    by = {a["asset_id"]: a for a in assets.get_many(list({r["asset_id"] for r in rows}))}
    hidden = {(vid, path) for vid in {a["volume_id"] for a in by.values()}
              for path in folders.hidden_paths_for_volume(vid)}
    result = []
    project_ids = {r[0] for r in db.connect().execute("SELECT project_id FROM projects")}
    for row in rows:
        asset = by.get(row["asset_id"])
        if not asset or any(vid == asset["volume_id"] and (
                not path or asset["rel_path"] == path or asset["rel_path"].startswith(path + "/"))
                for vid, path in hidden):
            continue
        row.update(name=asset["name"], stale=row["source_version"] != source_version(asset),
                   duration=row["out_seconds"] - row["in_seconds"])
        if row.get("project_id") and row["project_id"] not in project_ids:
            row.update(project_id=None, project_missing=True)
        result.append(row)
    return result


def remove(cid, *, undo=False):
    row = db.connect().execute("SELECT asset_id FROM asset_clips WHERE clip_id=?", (cid,)).fetchone()
    if not row:
        raise ValueError("片段不存在")
    require_asset(row[0])
    db.write(lambda conn: conn.execute("UPDATE asset_clips SET deleted_at=?,updated_at=? WHERE clip_id=?",
                                      (None if undo else db.now(), db.now(), cid)))


def _frame_rate(value) -> Fraction:
    try:
        rate = Fraction(str(value))
        if not 0 < rate <= 240:
            raise ValueError
        for exact in (Fraction(24000, 1001), Fraction(30000, 1001), Fraction(60000, 1001), Fraction(120000, 1001)):
            if abs(float(rate - exact)) < 0.001:
                return exact
        return rate.limit_denominator(1_000_000)
    except (ValueError, ZeroDivisionError):
        raise ValueError("无法确认原片帧率，暂不能导出 FCPXML；可先导出片段 JSON") from None


def _timecode_seconds(value, rate: Fraction) -> Fraction:
    if not value:
        return Fraction(0)
    match = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2})([:;])(\d{2,3})", str(value).strip())
    if not match:
        raise ValueError("无法解析原片时间码，可先导出片段 JSON")
    hours, minutes, seconds, separator, frame = match.groups()
    hours, minutes, seconds, frame = map(int, (hours, minutes, seconds, frame))
    nominal = round(rate)
    if minutes >= 60 or seconds >= 60 or frame >= nominal:
        raise ValueError("原片时间码超出有效范围")
    count = (hours * 3600 + minutes * 60 + seconds) * nominal + frame
    if separator == ";":
        if rate not in {Fraction(30000, 1001), Fraction(60000, 1001)}:
            raise ValueError("原片丢帧时间码与帧率不匹配")
        dropped = 2 if nominal == 30 else 4
        if minutes % 10 and seconds == 0 and frame < dropped:
            raise ValueError("原片包含无效的丢帧时间码编号")
        total_minutes = hours * 60 + minutes
        count -= dropped * (total_minutes - total_minutes // 10)
    return Fraction(count, 1) / rate


def _source_timing(asset, path):
    from app.media import frames
    info = frames.video_info(path)
    rate = _frame_rate(info.get("fps"))
    # Container metadata such as Sony rtmd is not a QuickTime timecode track.
    # Final Cut imports that media at zero (verified with a native roundtrip).
    origin = info.get("fcpxml_timecode", info.get("timecode"))
    return rate, _timecode_seconds(origin, rate), info


def _time_string(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}s" if value.denominator != 1 else f"{value.numerator}s"


def _verify_source_file(asset, path):
    from app.core import osplat
    resolved = path.resolve()
    denied = osplat.denied_browse_roots()
    allowed = osplat.allowed_browse_roots()
    if (any(resolved == p.resolve() or p.resolve() in resolved.parents for p in denied)
            or not any(resolved == p.resolve() or p.resolve() in resolved.parents for p in allowed)):
        raise ValueError("原素材路径不在允许访问的范围内")
    try:
        st = path.stat()
    except OSError:
        raise ValueError("有片段的原素材离线或缺失，请挂载后导出") from None
    facts = asset.get("facts") or {}
    expected_ns = facts.get("source_mtime_ns")
    changed_time = (st.st_mtime_ns != expected_ns if expected_ns is not None else
                    not math.isclose(st.st_mtime, float(asset.get("mtime") or 0), rel_tol=0, abs_tol=0.000001))
    if st.st_size != asset.get("size") or changed_time:
        raise ValueError("原文件已变化但尚未重新扫描，请扫描并重新确认片段范围")


def fcpxml(rows):
    """Export ranges as Event subclips referencing source media; never trim originals."""
    from app.core import volumes
    from app.export.exporter import _fcpxml, _row_for, _xml_clean, _deduplicate_fcpxml_assets
    import xml.etree.ElementTree as ET
    usable, source_rows, timings, snapshots = [], [], {}, []
    for row in rows:
        # Re-read the saved selection: a previously loaded row can become stale,
        # deleted or edited before the export request reaches this function.
        saved = db.connect().execute("SELECT * FROM asset_clips WHERE clip_id=? AND deleted_at IS NULL", (row["clip_id"],)).fetchone()
        if not saved:
            raise ValueError("有片段已移除，请刷新后导出")
        current_project = saved["project_id"] if saved["project_id"] and projects.get(saved["project_id"]) else None
        if row.get("asset_id") != saved["asset_id"] or row.get("project_id") != current_project:
            raise ValueError("片段所属素材或项目已变化，请刷新后导出")
        if any(row.get(key) != saved[key] for key in ('title', 'note', 'in_seconds', 'out_seconds', 'source_version')):
            raise ValueError("片段范围或备注已变化，请刷新并重新确认后导出")
        row = dict(saved)
        snapshot = dict(row)
        row["duration"] = row["out_seconds"] - row["in_seconds"]
        asset = require_asset(row["asset_id"])
        if row["source_version"] != source_version(asset):
            raise ValueError("有片段对应的原文件已变化，请重新确认入点和出点")
        path = volumes.abspath(asset)
        if not path or not path.is_file():
            raise ValueError("有片段的原素材离线或缺失，请挂载后导出")
        _verify_source_file(asset, path)
        if asset["asset_id"] not in timings:
            timings[asset["asset_id"]] = _source_timing(asset, path)
        rate, origin, info = timings[asset["asset_id"]]
        first = round(Fraction(str(row["in_seconds"])) * rate)
        last = round(Fraction(str(row["out_seconds"])) * rate)
        if last <= first:
            raise ValueError("有片段短于一帧，请调整入点和出点")
        if info.get("duration") and last > round(Fraction(str(info["duration"])) * rate):
            raise ValueError("片段范围超出原片实际时长，请重新确认")
        row.update(xml_start=origin + first / rate, xml_duration=(last - first) / rate, xml_origin=origin)
        _verify_source_file(asset, path)
        source_rows.append(_row_for(asset)); usable.append(row)
        source_rows[-1]["path"] = str(path)
        if info.get("duration"):
            source_rows[-1]["duration"] = info["duration"]
        snapshots.append((snapshot, asset, path))
    # Probing may take seconds. Recheck visibility, scope and edits after all I/O,
    # so a hide/move/remove while probing cannot escape through an old snapshot.
    for saved, asset, path in snapshots:
        current = db.connect().execute("SELECT * FROM asset_clips WHERE clip_id=? AND deleted_at IS NULL", (saved["clip_id"],)).fetchone()
        current_asset = require_asset(saved["asset_id"])
        if (not current or dict(current) != saved or source_version(current_asset) != saved["source_version"]
                or (asset["volume_id"], asset["rel_path"]) != (current_asset["volume_id"], current_asset["rel_path"])):
            raise ValueError("片段或原素材已变化，请刷新并重新确认后导出")
        _verify_source_file(current_asset, path)
    root = ET.fromstring(_fcpxml(source_rows, event_name="觅影片段", _source_timing=False))
    root.set("version", "1.10")
    for node, row in zip(root.findall("./library/event/asset-clip"), usable):
        start, duration = _time_string(row["xml_start"]), _time_string(row["xml_duration"])
        resource = root.find(f"./resources/asset[@id='{node.get('ref')}']")
        resource.set("start", _time_string(row["xml_origin"]))
        rate, _origin, info = timings[row["asset_id"]]
        if info.get("has_audio"):
            resource.set("hasAudio", "1")
            for source, target in (("audio_sources", "audioSources"), ("audio_channels", "audioChannels"), ("audio_rate", "audioRate")):
                if info.get(source):
                    resource.set(target, str(int(info[source])))
        if info.get("duration"):
            resource.set("duration", _time_string(round(Fraction(str(info["duration"])) * rate) / rate))
        format_id = f"format-{node.get('ref')}"
        attrs = {"id": format_id, "frameDuration": _time_string(1 / rate)}
        if info.get("width") and info.get("height"):
            attrs.update(width=str(info["width"]), height=str(info["height"]))
        root.find("./resources").insert(0, ET.Element("format", attrs))
        resource.set("format", format_id)
        node.set("format", format_id)
        node.set("tcFormat", "DF" if ";" in str(info.get("fcpxml_timecode", info.get("timecode")) or "") else "NDF")
        node.set("name", _xml_clean(row["title"])); node.set("start", start); node.set("duration", duration)
        for child in node:
            if child.tag in {"keyword", "rating"}:
                child.set("start", start); child.set("duration", duration)
        note = node.find("note")
        if note is None:
            note = ET.Element("note"); node.insert(0, note)
        note.text = _xml_clean(((note.text or "") + "\n片段备注：" + row["note"] +
                                f"\n原片范围：{row['in_seconds']:g}–{row['out_seconds']:g} 秒").strip())
        metadata = node.find("metadata")
        if metadata is None:
            metadata = ET.SubElement(node, "metadata")
        ET.SubElement(metadata, "md", {"key": "com.yeehx.miying.clip-id", "value": row["clip_id"],
                                      "type": "string", "editable": "1", "displayName": "觅影片段 ID"})
        # Repeated asset-clip references are consolidated by Final Cut's browser.
        # A named browser clip preserves each saved range as a distinct item;
        # it contains media components only and creates no project/timeline.
        node.tag = "clip"
        ref = node.attrib.pop("ref")
        video = ET.Element("video", {"ref": ref, "offset": start, "start": start, "duration": duration})
        node.insert(1 if node.find("note") is not None else 0, video)
        if info.get("has_audio"):
            for audio_index in range(int(info.get("audio_sources") or 1)):
                attrs = {"ref": ref, "lane": str(-audio_index - 1), "offset": start,
                         "start": start, "duration": duration, "role": "dialogue"}
                if audio_index:
                    attrs["srcID"] = str(audio_index + 1)
                ET.SubElement(video, "audio", attrs)
    _deduplicate_fcpxml_assets(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(root, encoding="unicode")
