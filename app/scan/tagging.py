"""AI tagging for the single tag model.

短视频按保存的代表时间临时取帧；长视频按需使用 3--5 张小图。
打标不依赖浏览封面，临时证据用完即清理。模型只自动应用已有标签。
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from app import db
from app.config import get_cfg
from app.core import folders, assets as assets_mod, tags as tags_mod, candidates, inheritance
from app.core.files import clean_folder_name, filename_date, filename_desc
from app.ai import provenance, vision, source_rules
from app.ai.capabilities import permanent_model_error
from app.media import metadata, previews, storage, thumbnails, color
from app import tasks

AI_CAT = {"主体": "内容", "镜头": "拍法", "氛围": "氛围", "风格": "氛围", "时间": "天气"}
EXISTING_TAG_MIN_CONF = 0.55
NEW_CANDIDATE_MIN_CONF = 0.82
LANDMARK_CANDIDATE_MIN_CONF = 0.62
OPEN_CANDIDATE_MIN_HITS = 3
OPEN_PLACE_CANDIDATE_MIN_HITS = 2
_NOISY_TERM = re.compile(r"^(?:\d{4,8}|[A-Z]?\d{2,}[A-Z0-9_-]*|IMG_\d+|DJI_\d+|C\d{4,})$", re.I)
VIDEO_KINDS = frozenset({"video", "film", "red"})
AI_MANAGED_SOURCES = frozenset({
    "ai", "ai_hit", "ai_candidate_hit", "ai_place", "source", "stale_candidate_hit",
})
_AI_SOURCE_PRIORITY = {"ai": 1, "ai_candidate_hit": 2, "ai_hit": 3, "ai_place": 3, "source": 4}


@dataclass(frozen=True)
class FrameSample:
    path: Path
    ts: float | None = None
    reused: bool = False


@dataclass(frozen=True)
class FrameSelection:
    samples: tuple[FrameSample, ...]
    planned_ts: tuple[float, ...] = ()
    degraded: bool = False
    error: str | None = None

    @property
    def paths(self) -> list[Path]:
        return [sample.path for sample in self.samples]

    @property
    def frame_ts(self) -> list[float]:
        return [sample.ts for sample in self.samples if sample.ts is not None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": "adaptive_multi_frame",
            "planned_ts": list(self.planned_ts),
            "frame_ts": self.frame_ts,
            "degraded": self.degraded,
            "error": self.error,
            "frames": [
                {"path": sample.path.name, "ts": sample.ts, "reused": sample.reused}
                for sample in self.samples
            ],
        }


# 签名: extractor(src, timestamps, out_dir, asset) -> Sequence[Path | (Path, ts) | {path, ts}]
FrameExtractor = Callable[[Path, list[float], Path, dict], Sequence[Any]]
_FRAME_EXTRACTOR: FrameExtractor | None = None
_USE_CONFIGURED_EXTRACTOR = object()
_TASK_CONFIG = ContextVar("tagging_task_config", default=None)


def configure_frame_extractor(extractor: FrameExtractor | None) -> None:
    """注入视频抽帧实现；传 None 恢复内建原片临时抽帧器。"""
    global _FRAME_EXTRACTOR
    _FRAME_EXTRACTOR = extractor


def adaptive_frame_times(duration: float | None, *, kind: str = "video",
                         rep_ts: float | None = None) -> list[float]:
    """返回视频采样时间：短片 1 帧，时长增加后依次为 3、4、5 帧。"""
    if kind not in VIDEO_KINDS:
        return []
    try:
        dur = float(duration or 0)
    except (TypeError, ValueError):
        dur = 0.0
    try:
        representative = None if rep_ts is None else float(rep_ts)
    except (TypeError, ValueError):
        representative = None
    if not math.isfinite(dur):
        dur = 0.0
    if representative is not None and not math.isfinite(representative):
        representative = None
    elif representative is not None:
        representative = max(0.0, representative)
    if dur <= 0:
        return [round(representative, 3)] if representative is not None else [0.0]
    if dur <= 45:
        fractions = (0.5,)
    elif dur <= 300:
        fractions = (0.15, 0.5, 0.85)
    elif dur <= 1800:
        fractions = (0.10, 0.38, 0.65, 0.90)
    else:
        fractions = (0.08, 0.28, 0.50, 0.72, 0.92)
    end = max(0.0, dur - 0.05)
    times = [min(end, max(0.0, dur * fraction)) for fraction in fractions]
    if representative is not None:
        representative = min(end, representative)
        nearest = min(range(len(times)), key=lambda i: abs(times[i] - representative))
        times[nearest] = representative
    return sorted(dict.fromkeys(round(value, 3) for value in times))


def _sample_from_item(item: Any, fallback_ts: float | None) -> FrameSample | None:
    reused = False
    if isinstance(item, FrameSample):
        sample = item
    elif isinstance(item, Mapping):
        path = item.get("path")
        ts = item.get("ts", item.get("timestamp", fallback_ts))
        reused = bool(item.get("reused", False))
        sample = FrameSample(Path(path), ts, reused) if path else None
    elif isinstance(item, (tuple, list)) and item:
        ts = item[1] if len(item) > 1 else fallback_ts
        sample = FrameSample(Path(item[0]), ts, reused)
    elif isinstance(item, (str, Path)):
        sample = FrameSample(Path(item), fallback_ts, reused)
    else:
        sample = None
    if sample is None or not sample.path.exists():
        return None
    try:
        raw_ts = None if sample.ts is None else float(sample.ts)
    except (TypeError, ValueError):
        raw_ts = None
    ts = (round(max(0.0, raw_ts), 3)
          if raw_ts is not None and math.isfinite(raw_ts) else fallback_ts)
    return FrameSample(sample.path, ts, sample.reused)


def prepare_ai_frames(asset: dict, src: Path, out_dir: Path, *,
                      extractor: FrameExtractor | None | object = _USE_CONFIGURED_EXTRACTOR,
                      thumbnail: Path | None = None) -> FrameSelection:
    """Prepare bounded temporary original-file evidence; explicit legacy fallback is optional."""
    # A durable browser cover must never become implicit AI evidence. The optional
    # thumbnail argument exists only for explicit legacy integrations/tests.
    facts = asset.get("facts") or {}
    kind = str(asset.get("kind") or "")
    if thumbnail is not None and not thumbnail.is_file():
        thumbnail = None
    if kind not in VIDEO_KINDS:
        if thumbnail is not None:
            return FrameSelection(samples=(FrameSample(thumbnail, None, True),))
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / "tagging.jpg"
        try:
            lf = thumbnails.lut_filter_for(thumbnails.effective_lut(asset))
            previews.render_to(asset, src, dest, px=min(1024, get_cfg().max_px), lut_filter=lf)
            return FrameSelection(samples=(FrameSample(dest, None, False),))
        except (RuntimeError, ValueError, OSError) as exc:
            return FrameSelection(samples=(), degraded=True, error=str(exc))

    planned = adaptive_frame_times(facts.get("duration"), kind=kind, rep_ts=facts.get("rep_ts"))
    rep_ts = facts.get("rep_ts")
    try:
        raw_rep = None if rep_ts is None else float(rep_ts)
    except (TypeError, ValueError):
        raw_rep = None
    rep = (round(max(0.0, raw_rep), 3)
           if raw_rep is not None and math.isfinite(raw_rep) else None)
    samples: list[FrameSample] = []
    remaining = list(planned)
    error = None
    if thumbnail:
        # 新数据有精确 rep_ts；旧数据仍可复用缩略图，但不能伪造它的实际时间点。
        thumb_ts = rep
        if remaining:
            reuse_index = (min(range(len(remaining)), key=lambda i: abs(remaining[i] - rep))
                           if rep is not None else len(remaining) // 2)
            remaining.pop(reuse_index)
        if thumb_ts is None:
            error = "代表缩略图缺少准确 rep_ts"
        samples.append(FrameSample(thumbnail, thumb_ts, True))

    # 省略参数=使用应用启动时注入的抽帧器；显式 extractor=None=调用方要求安全降级。
    chosen = _FRAME_EXTRACTOR if extractor is _USE_CONFIGURED_EXTRACTOR else extractor
    if chosen is None and extractor is _USE_CONFIGURED_EXTRACTOR:
        chosen = _extract_original_frames
    if remaining and chosen is not None:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            raw = chosen(src, remaining, out_dir, asset) or []
            for index, item in enumerate(raw):
                if index >= len(remaining):
                    break
                fallback = remaining[index] if index < len(remaining) else None
                sample = _sample_from_item(item, fallback)
                if sample is not None:
                    samples.append(sample)
        except Exception as exc:  # 注入实现可能来自 ffmpeg/RED SDK，统一降级到已有代表帧。
            error = f"补充抽帧失败: {exc}"
    elif remaining:
        error = "未配置多帧抽取器，已复用代表缩略图"

    unique: list[FrameSample] = []
    seen: set[str] = set()
    for sample in samples:
        key = str(sample.path)
        if key not in seen:
            seen.add(key)
            unique.append(sample)
    missing = max(0, len(planned) - len(unique))
    if not unique and error is None:
        error = "没有可用的临时打标画面"
    return FrameSelection(samples=tuple(unique), planned_ts=tuple(planned),
                          degraded=bool(error or missing), error=error)



def _extract_original_frames(src: Path, timestamps: list[float], out_dir: Path, asset: dict):
    lf = thumbnails.lut_filter_for(thumbnails.effective_lut(asset))
    output = []
    for i, ts in enumerate(timestamps):
        dest = out_dir / f"tagging-{i}.jpg"
        actual = previews.render_to(asset, src, dest, ts=ts,
                                   px=min(1024, get_cfg().max_px), lut_filter=lf)
        output.append((dest, actual))
    return output

def _words(obj: dict) -> list[tuple[str, str]]:
    out = []
    for field, cat in AI_CAT.items():
        for name in (obj.get(field) or []):
            out.append((str(name).strip(), cat))
    for name in (obj.get("地标") or []):
        out.append((str(name).strip(), "地点"))
    return [(n, c) for n, c in out if n]


def _tag_library() -> dict[str, list[str]]:
    """标签库（按类目分组）。1-5 起走 tags.library_grouped() 模块级缓存——
    批量打标 100 条不再全量读 100 次表，AI 搜索同享。"""
    return tags_mod.library_grouped()


def _context(asset: dict, src: Path, folder: dict | None, meta: dict, det: dict,
             capture: dict | None = None) -> dict:
    rel_parts = [p for p in asset["rel_path"].split("/")[:-1] if p]
    cleaned = [clean_folder_name(p) for p in rel_parts]
    cleaned = [p for p in cleaned if p]
    stem = Path(asset["name"]).stem
    return {
        "kind": asset.get("kind"),
        "folder_path": cleaned[-10:],
        "folder_name": clean_folder_name((folder or {}).get("name") or "") if folder else "",
        "filename": asset["name"],
        "filename_text": filename_desc(stem),
        "filename_date": filename_date(stem),
        "source_hint": {k: det.get(k) for k in ("source_kind", "source_name", "source_category", "color_profile", "evidence")},
        "camera_hint": metadata.camera_hint(meta) if meta else None,
        "capture_metadata": metadata.capture_prompt_context(meta, capture),
    }


def _source_names(det: dict, ai_gen: bool) -> list[str]:
    out = []
    mapping = {
        "大疆无人机": "DJI",
        "大疆Pocket": "大疆Pocket",
        "索尼相机": "索尼相机",
        "尼康相机": "尼康相机",
        "佳能相机": "佳能相机",
        "松下相机": "松下相机",
        "富士相机": "富士相机",
        "GoPro": "GoPro",
        "iPhone": "iPhone",
    }
    if det.get("source_kind") == "ai":
        if det.get("source_name"):
            out.append(det["source_name"])
        out.append("AI")
    else:
        source_name = det.get("source_name")
        if source_name in mapping:
            out.append(mapping[source_name])
        if det.get("source_category") in ("camera", "drone", "phone") and source_name not in (None, "其他"):
            out.append("实拍")
    if ai_gen:
        out.append("AI")
    seen, res = set(), []
    for name in out:
        if name and name not in seen:
            seen.add(name)
            res.append(name)
    return res


def _add_existing(asset_id: str, name: str, *, source: str = "ai"):
    tag = tags_mod.get_by_name(name)
    if tag:
        assets_mod.add_own(asset_id, tag["id"], source=source)
        return True
    return False


def _mapped_category(category: str | None) -> str:
    return candidates.CAT_MAP.get(category or "", category or "未分类")


def _maybe_candidate(asset_id: str, name: str, category: str, confidence: float, reason: str = "",
                     *, min_hits: int = 1, min_confidence: float = NEW_CANDIDATE_MIN_CONF):
    name = (name or "").strip()
    if not name or len(name) > 18 or _NOISY_TERM.match(name):
        return
    # 已有标签由本轮 desired 集合统一对账；这里不能再增量写入，否则旧 AI 标签只增不减。
    if tags_mod.get_by_name(name):
        return
    if confidence >= min_confidence:
        candidates.add(name, category, asset_id=asset_id, kind="ai",
                       reason=reason, confidence=confidence, min_hits=min_hits)



def _run_ai(asset: dict, cfg=None):
    from app.core import volumes

    if cfg is None:
        cfg = _TASK_CONFIG.get()
    if cfg is None:
        from app.ai.connections import config_for
        cfg = config_for('tagging')
    src = volumes.abspath(asset)
    if src is None or not src.exists():
        raise RuntimeError("卷离线")
    capture = (asset.get("facts") or {}).get("capture_metadata")
    if not isinstance(capture, dict) or not capture:
        capture = metadata.read_capture_sidecar(src)
    meta = metadata.merge_capture_metadata(metadata.read_metadata(src), capture)
    det = source_rules.detect(src, meta, cfg)
    folder = folders.get(asset["folder_id"]) if asset.get("folder_id") else None
    hint = clean_folder_name(folder["name"]) if folder else None
    with storage.workspace("tagging") as td:
        selection = prepare_ai_frames(asset, src, Path(td))
        if not selection.samples:
            raise RuntimeError(selection.error or "没有可用的临时打标画面")
        rep = (asset.get("facts") or {}).get("rep_ts")
        color_sample = min(selection.samples, key=lambda item: abs((item.ts or 0) - float(rep))) if rep is not None else selection.samples[len(selection.samples) // 2]
        colors = color.extract_color_tags(color_sample.path)
        res = vision.tag_images(
            selection.paths,
            hint,
            metadata.camera_hint(meta) if meta else None,
            cfg,
            context=_context(asset, src, folder, meta, det, capture),
            tag_library=_tag_library(),
            frame_ts=selection.frame_ts,
        )
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "AI 调用失败")
    obj = dict(res.get("json") or {})
    # 保持 _run_ai 的二元返回值，兼容现有测试/插件；附加元数据使用保留键传给应用阶段。
    obj["_provenance"] = res.get("provenance")
    obj["_privacy"] = res.get("privacy")
    obj["_frame_sampling"] = selection.to_dict()
    obj["_capture_metadata"] = capture
    obj["_colors"] = colors
    return obj, det


def _description(obj: dict) -> str:
    desc = str(obj.get("描述") or "").strip()
    keywords = [str(x).strip() for x in (obj.get("keywords") or []) if str(x).strip()]
    if keywords:
        tail = "关键词：" + "、".join(list(dict.fromkeys(keywords))[:10])
        return f"{desc}\n{tail}" if desc else tail
    return desc


def _desired_existing(desired: dict[str, str], name: str, source: str) -> dict | None:
    tag = tags_mod.get_by_name((name or "").strip())
    if not tag:
        return None
    tid = tag["id"]
    old = desired.get(tid)
    if old is None or _AI_SOURCE_PRIORITY.get(source, 0) > _AI_SOURCE_PRIORITY.get(old, 0):
        desired[tid] = source
    return tag


def _reconcile_ai_tags(asset_id: str, desired: Mapping[str, str]) -> dict[str, int]:
    """把本轮 AI 标签视为完整快照，只清理 AI 管理来源，永不改人工来源/排除。"""
    wanted = {str(tid): str(source) for tid, source in desired.items()
              if tid and source in AI_MANAGED_SOURCES}

    def _write(conn):
        rows = conn.execute(
            "SELECT tag_id,source FROM asset_tags WHERE asset_id=?", (asset_id,)
        ).fetchall()
        current = {str(row["tag_id"]): str(row["source"] or "") for row in rows}
        excluded = {str(row[0]) for row in conn.execute(
            "SELECT tag_id FROM asset_tag_excludes WHERE asset_id=?", (asset_id,)
        ).fetchall()}
        stats = {"inserted": 0, "updated": 0, "removed": 0,
                 "skipped_excluded": 0, "preserved_manual": 0}
        for tid, old_source in list(current.items()):
            if old_source in AI_MANAGED_SOURCES and tid not in wanted:
                conn.execute("DELETE FROM asset_tags WHERE asset_id=? AND tag_id=?", (asset_id, tid))
                current.pop(tid, None)
                stats["removed"] += 1
        now = db.now()
        for tid, source in wanted.items():
            old_source = current.get(tid)
            if tid in excluded:
                if old_source in AI_MANAGED_SOURCES:
                    conn.execute("DELETE FROM asset_tags WHERE asset_id=? AND tag_id=?", (asset_id, tid))
                    stats["removed"] += 1
                stats["skipped_excluded"] += 1
                continue
            if old_source is None:
                conn.execute(
                    "INSERT INTO asset_tags(asset_id,tag_id,source,created_at) VALUES (?,?,?,?)",
                    (asset_id, tid, source, now),
                )
                stats["inserted"] += 1
            elif old_source not in AI_MANAGED_SOURCES:
                stats["preserved_manual"] += 1
            elif old_source != source:
                conn.execute(
                    "UPDATE asset_tags SET source=?,created_at=? WHERE asset_id=? AND tag_id=?",
                    (source, now, asset_id, tid),
                )
                stats["updated"] += 1
        return stats

    return db.write(_write)


def _has_protected_place(asset: dict, desired: Mapping[str, str]) -> bool:
    """地点覆盖仅看本轮 AI、文件夹继承和人工自有标签，忽略即将清掉的旧 AI 地点。"""
    asset_id = asset["asset_id"]
    own_rows = db.connect().execute(
        "SELECT tag_id,source FROM asset_tags WHERE asset_id=?", (asset_id,)
    ).fetchall()
    own = {str(row["tag_id"]): str(row["source"] or "") for row in own_rows}
    effective = inheritance.effective(assets_mod.get(asset_id) or asset)
    inherited = set(effective["tags"]) - set(own)
    protected_own = {tid for tid, source in own.items() if source not in AI_MANAGED_SOURCES}
    for tid in set(desired) | inherited | protected_own:
        if (tags_mod.get(tid) or {}).get("category") in tags_mod.PLACE_CATS:
            return True
    return False


def _as_confidence(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number)) if math.isfinite(number) else default


def _apply_ai_result(asset: dict, obj: dict, det: dict):
    asset_id = asset["asset_id"]
    desc = _description(obj)
    if desc:
        assets_mod.set_description(asset_id, desc_ai=desc)

    desired: dict[str, str] = {}
    # 固定视觉词表在启动时同步进标签库；缺失/禁用时不再把普通视觉词转成开放候选。
    # 只有明确识别出的地标仍允许进待复核。
    conf_default = _as_confidence(obj.get("confidence"), 0.7)
    for name, cat in _words(obj):
        if _desired_existing(desired, name, "ai"):
            continue
        if cat == "地点":
            _maybe_candidate(asset_id, name, cat, conf_default, "AI 认出的地标，标签库还没有",
                             min_confidence=LANDMARK_CANDIDATE_MIN_CONF)

    for item in obj.get("existing_tags") or []:
        name = item.get("name") if isinstance(item, dict) else str(item)
        conf = _as_confidence(item.get("confidence", 1.0), 1.0) if isinstance(item, dict) else 1.0
        if conf >= EXISTING_TAG_MIN_CONF:
            _desired_existing(desired, name, "ai_hit")

    for item in obj.get("new_candidates") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if _desired_existing(desired, name, "ai_candidate_hit"):
            continue
        conf = _as_confidence(item.get("confidence"), 0.5)
        mapped = _mapped_category(item.get("category") or "未分类")
        if mapped in tags_mod.PLACE_CATS:
            _maybe_candidate(asset_id, name, mapped, conf, item.get("reason") or "",
                             min_hits=OPEN_PLACE_CANDIDATE_MIN_HITS,
                             min_confidence=LANDMARK_CANDIDATE_MIN_CONF)
        else:
            _maybe_candidate(asset_id, name, mapped, conf, item.get("reason") or "",
                             min_hits=OPEN_CANDIDATE_MIN_HITS)

    for source_name in _source_names(det, bool(obj.get("ai生成"))):
        _desired_existing(desired, source_name, "source")
    capture = obj.get("_capture_metadata")
    if metadata.indicates_aerial(capture):
        _desired_existing(desired, "航拍", "source")
    if isinstance(capture, dict) and capture:
        assets_mod.merge_facts(asset_id, {"capture_metadata": capture})

    place = obj.get("place_guess")
    if not _has_protected_place(asset, desired) and isinstance(place, dict) and place.get("name"):
        conf = _as_confidence(place.get("confidence"), 0.0)
        if conf >= get_cfg().guess_conf_min:
            _desired_existing(desired, str(place["name"]), "ai_place")

    stats = _reconcile_ai_tags(asset_id, desired)
    value = obj.get("_provenance")
    if value:
        provenance.record_asset_provenance(asset_id, value)
    return stats


_NO_RETRY_ERRORS = ("卷离线", "无可用缩略图", "没有可用的临时打标画面")
# 临时性错误特征（2-3）：超时/连接/限流/服务端 5xx——指数退避后大概率自己好
_TRANSIENT_MARKERS = ("timeout", "timed out", "超时", "连不上", "connection", "connect",
                      "refused", "reset", "429", "500", "502", "503", "504",
                      "busy", "overload", "过载", "too many")
_RETRY_DELAYS = (2, 4, 8)


def _is_transient(msg: str) -> bool:
    m = (msg or "").lower()
    return any(k in m for k in _TRANSIENT_MARKERS)


def _h_fine_tag(task, asset_id):
    """打标重试分级（2-3）：
    - 永久性（卷离线/无缩略图）→ 立即停，不浪费模型调用；
    - 临时性（超时/连接拒绝/429/5xx）→ 指数退避 2s/4s/8s 最多重试 3 次；
    - 其他（如模型偶发吐非法 JSON）→ 与旧行为一致再试 1 次。
    最终失败置 status=failed，可在任务面板/重打入口批量重来。"""
    asset = assets_mod.get(asset_id)
    if not asset or asset.get("locked"):
        return
    from app.core.annotations import source_snapshot, SourceChangedError
    started_source = source_snapshot(asset)
    started_rep = (asset.get("facts") or {}).get("rep_ts")
    params = db.jloads(task.get("params_json"), {})
    snapshot = params.get("ai_snapshot")
    last_error = None
    transient_used = generic_used = 0
    while True:
        try:
            if not isinstance(snapshot, dict) or not snapshot:
                raise RuntimeError('旧打标任务缺少模型快照，已停止；请按设置中选定的连接重新创建任务')
            from app.ai.connections import config_for
            try:
                task_cfg = config_for("tagging", snapshot)
            except (ValueError, OSError) as exc:
                raise RuntimeError(f"任务模型快照不可用：{exc}") from exc
            token = _TASK_CONFIG.set(task_cfg)
            try:
                obj, det = _run_ai(asset)
            finally:
                _TASK_CONFIG.reset(token)
            # The index queue can register a replacement while a model request
            # is in flight. Keep the check and all metadata writes under the
            # same writer lock so old results cannot overwrite the new revision.
            with db._WRITE_LOCK:
                current = assets_mod.get(asset_id)
                if current is None or source_snapshot(current) != started_source:
                    raise SourceChangedError("原素材已变化，旧 AI 结果未写入，请重试")
                if (current.get("facts") or {}).get("rep_ts") != started_rep:
                    raise SourceChangedError("打标画面已变化，旧 AI 结果未写入，请重新打标")
                if current.get("locked") or current.get("status") == "ignored":
                    return
                _apply_ai_result(current, obj, det)
                patch = {"tagging_stale": False, "tagged_rep_ts": started_rep}
                if "_colors" in obj:
                    patch["color"] = obj["_colors"]
                assets_mod.set_facts(asset_id, patch)
                assets_mod.set_fields(asset_id, status="tagged")
                inheritance.recompute(asset_id)
            return
        except SourceChangedError:
            raise  # Preserve the new revision's pending status; do not retry stale inputs.
        except RuntimeError as exc:
            last_error = exc
            msg = str(exc)
            if permanent_model_error(msg):
                # A wrong model/key affects the batch, not just this image. Stop
                # issuing requests until the user fixes it and resumes AI work.
                tasks.pause_ai()
                tid = task.get("task_id")
                if tid:
                    tasks.pause_task(tid)
                    db.write(lambda conn: conn.execute(
                        "UPDATE tasks SET error=? WHERE task_id=?",
                        ("模型配置需要处理，已暂停 AI：" + msg[:300], tid),
                    ))
                break
            if msg in _NO_RETRY_ERRORS or "模型快照" in msg:
                break   # 卷离线/没缩略图：重试没意义，省下模型调用
            if _is_transient(msg) and transient_used < len(_RETRY_DELAYS):
                time.sleep(_RETRY_DELAYS[transient_used])
                transient_used += 1
                continue
            if not _is_transient(msg) and generic_used < 1:
                generic_used += 1
                continue
            break
    with db._WRITE_LOCK:
        current = assets_mod.get(asset_id)
        if (current is None or source_snapshot(current) != started_source
                or (current.get("facts") or {}).get("rep_ts") != started_rep):
            raise SourceChangedError("原素材或打标画面已变化，旧 AI 错误未覆盖新版本状态，请重试")
        assets_mod.set_fields(asset_id, status="failed")
    raise last_error or RuntimeError("AI 调用失败")


def register():
    tasks.register("fine_tag", _h_fine_tag)
