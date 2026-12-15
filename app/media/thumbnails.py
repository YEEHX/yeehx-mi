"""Optional offline JPEGs and tagging-frame selection.

Normal browsing and AI tagging read originals through ephemeral previews. Legacy
thumbnail generation remains available only as an explicit offline-image feature.
Choosing a tagging frame saves its time, marks old labels stale, and calls no AI.
LUT helpers remain shared by detail viewing, explicit exports and AI evidence.
"""
from __future__ import annotations
import os
import math
import re
import tempfile
from pathlib import Path

from app import db
from app.config import get_cfg
from app.media import frames, luts, color, metadata, cancellation
from app.core import volumes, assets as assets_mod, inheritance
from app.core.files import RAW_EXT

NONE_LUT = "__none__"   # 单张"无 LUT" = 直出原片


def lut_filter_for(lut_name: str | None) -> str | None:
    """把 LUT 名解析成 ffmpeg 滤镜串。原片/无LUT/空 → None。"""
    if not lut_name or lut_name in ("原片", NONE_LUT, "无LUT"):
        return None
    cfg = get_cfg()
    p = cfg.lut_path(lut_name)
    if p and p.exists():
        return luts.ffmpeg_lut_filter(p, "cube")
    return None   # 缺 .cube → 不套（觅影不造假色，提示在 UI）


def generate(asset_id: str, lut_name: str | None = None, *, preview_ts: float | None = None) -> dict:
    """生成/重生成一条素材的当前缩略图（套指定 LUT；None=原片），并重算主色。"""
    cfg = get_cfg()
    cancellation.checkpoint()
    a = assets_mod.get(asset_id)
    if not a:
        return {"ok": False, "error": "素材不存在"}
    from app.core import folders
    if folders.is_hidden_path(a['volume_id'], a['rel_path']):
        return {'ok': False, 'error': 'hidden'}
    src = volumes.abspath(a)
    if src is None or not src.exists():
        return {"ok": False, "error": "offline", "kind": a["kind"]}
    from app.core.annotations import source_snapshot
    started_source = source_snapshot(a)
    cfg.thumbs_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".miying-thumb-", dir=cfg.thumbs_dir) as directory:
        return _generate_staged(asset_id, lut_name, a, src, Path(directory), started_source, preview_ts)


def _generate_staged(asset_id: str, lut_name: str | None, a: dict, src: Path,
                     work_dir: Path, started_source: tuple, preview_ts: float | None = None) -> dict:
    from copy import copy
    from app.media import saved_previews
    cfg = copy(get_cfg())
    cfg.thumb_max_px = cfg.max_px = saved_previews.MAX_PX
    source_revision = metadata.source_revision(src)
    initial_manual_lut = inheritance.effective(a).get("lut")
    dest = work_dir / f"{asset_id}.jpg"
    lf = lut_filter_for(lut_name)
    if lut_name not in (None, '', '原片', '无LUT', NONE_LUT) and not lf:
        return {'ok': False, 'error': f'所选 LUT「{lut_name}」不可用，已有预览图已保留；请选择可用 LUT 或直出'}
    kind = a["kind"]
    facts = a.get("facts") or {}
    ok = False
    decode_error = ""
    patch = {}

    if kind in ("photo", "timelapse", "raw"):
        real_src = src
        tmp = None
        if kind == "raw" or src.suffix.lower() in RAW_EXT:
            fd, tmp_name = tempfile.mkstemp(suffix=".jpg")
            os.close(fd)   # mkstemp 的 fd 不关会泄漏，批量扫 RAW 必撞 fd 上限
            tmp = Path(tmp_name)
            # 先 exiftool 提内嵌预览；提不出再用 rawpy 解（都没有则保持原文件，走 ffmpeg 碰运气）
            if metadata.extract_embedded_preview(src, tmp) or frames.raw_to_jpeg(src, tmp):
                real_src = tmp
        if lf:
            ok = frames._grab(real_src, None, dest, cfg.thumb_max_px, lf)
            if not ok:
                # HEIC 等 ffmpeg 不认的格式：先用 PIL 转成 jpg 再套 LUT
                fd2, tmp2_name = tempfile.mkstemp(suffix=".jpg")
                os.close(fd2)
                tmp2 = Path(tmp2_name)
                if frames.pil_to_jpeg(real_src, tmp2):
                    ok = frames._grab(tmp2, None, dest, cfg.thumb_max_px, lf)
                try:
                    tmp2.unlink()
                except OSError:
                    pass
        else:
            outs, _ = frames.photo_derivative(real_src, work_dir, asset_id, cfg)
            ok = bool(outs)
        if tmp and tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    elif kind in ("video", "film", "red"):
        chosen_ts = preview_ts if preview_ts is not None else facts.get("preview_ts")
        if chosen_ts is None:
            outs, info = frames.video_derivative(src, work_dir, asset_id, cfg, lf)
            ok = bool(outs)
            decode_error = str(info.get("error") or "")
            dur = info.get("duration")
            fp = info.get("frame_position")
            if dur:
                patch["duration"] = round(float(dur), 3)
            if dur and isinstance(fp, str) and fp.endswith("%"):
                try:
                    patch["preview_ts"] = round(dur * float(fp[:-1]) / 100, 3)
                except ValueError:
                    pass
        else:
            ok, decode_error = frames._grab_detailed(src, chosen_ts, dest, cfg.thumb_max_px, lf)
            if ok:
                patch["preview_ts"] = chosen_ts
    else:
        return {"ok": False, "kind": kind, "error": "该类型无缩略图", "unsupported": True}

    if not ok or not dest.exists():
        if kind == "red":
            return {"ok": False, "error": "RED .R3D 抽帧失败：请确认 REDCINE-X PRO/REDline 可用",
                    "kind": kind, "unsupported": True}
        if kind == "raw" or src.suffix.lower() in RAW_EXT:
            return {"ok": False, "error": "RAW 解码失败：建议安装 exiftool（mac：brew install exiftool；Windows：exiftool.org 下载）或 pip 装 rawpy", "kind": kind}
        return {"ok": False, "error": decode_error or "缩略图生成失败", "kind": kind}

    from app.core.annotations import source_snapshot
    current_before_encode = assets_mod.get(asset_id)
    if current_before_encode is None or source_snapshot(current_before_encode) != started_source:
        return {"ok": False, "error": "原素材已变化，旧预览图未写入，请重试", "kind": kind}
    # Verify compact rendered pixels before touching a usable old picture.
    compact = work_dir / 'verified.jpg'
    try:
        saved_previews.encode(dest, compact)
    except (OSError, ValueError, SyntaxError):
        return {"ok": False, "error": "新预览图校验失败，已有图片已保留", "kind": kind}
    os.replace(compact, dest)
    cancellation.checkpoint()
    # 主色（套 LUT 后重算）
    try:
        colors = color.extract_color_tags(dest)
    except Exception:
        colors = []
    from app.core.annotations import source_snapshot
    with db._WRITE_LOCK:
        cancellation.checkpoint()
        from app.core import folders
        if folders.is_hidden_path(a['volume_id'], a['rel_path']):
            return {'ok': False, 'error': 'hidden'}
        if metadata.source_revision(src) != source_revision:
            return {'ok': False, 'error': '原片已变化，保留已有预览图，请重试'}
        current = assets_mod.get(asset_id)
        if current is None or source_snapshot(current) != started_source:
            return {"ok": False, "error": "原素材已变化，旧缩略图未写入，请重试", "kind": kind}
        if (current.get('facts') or {}).get('preview_hidden_at') != facts.get('preview_hidden_at'):
            return {'ok': False, 'error': 'hidden'}
        if inheritance.effective(current).get("lut") != initial_manual_lut:
            return {"ok": False, "error": "文件夹 LUT 已变化，已有图片保留，请重试"}
        if (current.get("lut") != a.get("lut")
                or (current.get("facts") or {}).get("preview_ts") != facts.get("preview_ts")):
            return {"ok": False, "error": "封面或 LUT 选择已变化，旧缩略图未写入，请重试", "kind": kind}
        os.replace(dest, cfg.thumbs_dir / f"{asset_id}.jpg")
        assets_mod.set_facts(asset_id, {**patch, "color": colors, "preview_stale": False,
                                      "preview_encoding": {"max_px": saved_previews.MAX_PX, "quality": saved_previews.JPEG_QUALITY},
                                      "preview_lut_requested": lut_name or "", "preview_lut_applied": lut_name if lf else ""})
        assets_mod.set_fields(asset_id, thumb_path=f"{asset_id}.jpg",
                              thumb_lut=(lut_name if lf else ""))
        inheritance.recompute(asset_id)
    return {"ok": True, "thumb": f"{asset_id}.jpg", "kind": kind, "colors": colors}


# ── 自动 LUT 识别（只使用可双向确认的信号：
#    R3D=容器即证据；索尼=机内 capturegammaequation 字段；
#    DJI=同名遥测 SRT 的 color_md。没有可信 SRT 时仍不按文件名/机型猜。）──
_SONY_GAMMA_RE = re.compile(rb'capturegammaequation"\s*value="([^"]{2,40})"')
_AUTOLUT_SCAN = 16 * 1024 * 1024


def detect_auto_lut(src: Path, kind: str) -> str:
    """容器级 log 识别。返回 LUT 名，或 ""=明确无/无法判定（都不套）。"""
    if kind == "red" or src.suffix.lower() == ".r3d":
        return "RED Log3G10"
    if src.suffix.lower() not in (".mp4", ".mov", ".mxf"):
        return ""
    try:
        size = src.stat().st_size
        windows = [(0, min(_AUTOLUT_SCAN, size))]
        if size > _AUTOLUT_SCAN:
            windows.append((max(_AUTOLUT_SCAN, size - _AUTOLUT_SCAN), min(_AUTOLUT_SCAN, size - _AUTOLUT_SCAN)))
        with src.open("rb") as f:
            for offset, remaining in windows:
                f.seek(offset)
                carry = b""
                while remaining > 0:
                    cancellation.checkpoint()
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    # Metadata is normally near a container edge. Streaming with
                    # overlap avoids 32 MiB joins/lowercase copies per visible card
                    # and stops immediately once the camera's exact marker is found.
                    sample = carry + chunk.lower()
                    m = _SONY_GAMMA_RE.search(sample)
                    if m and b"s-log3" in m.group(1):
                        return "S-Log3"
                    carry = sample[-160:]
    except OSError:
        return ""
    return ""   # rec709/s-cinetone 等＝明确直出；没字段＝不判，一律不套


def auto_lut(asset: dict) -> str | None:
    """Online originals share revision-aware detection with browsing and export."""
    if not getattr(get_cfg(), "auto_lut", True):
        return None
    facts = asset.get("facts") or {}
    src = volumes.abspath(asset)
    if src is not None and src.is_file():
        from app.media.previews import auto_lut as detect_current
        result = detect_current(asset, src)
    else:
        profile = metadata.capture_lut_profile(facts.get("capture_metadata"))
        result = profile if profile is not None else facts.get("auto_lut")
    if facts.get("auto_lut") != (result or ""):
        assets_mod.set_facts(asset["asset_id"], {"auto_lut": result or ""})
    return result or None


def effective_lut(asset: dict) -> str | None:
    """这条素材当前生效的 LUT。优先级：单素材手动（含「直出」__none__）＞文件夹＞自动识别。
    手动设置永远压过自动——想要灰片缩略图，点「直出」即可。"""
    eff = inheritance.effective(asset)
    lut = eff.get("lut")
    if lut:
        return lut
    return auto_lut(asset)


def regenerate_effective(asset_id: str) -> dict:
    """按当前生效 LUT 重生成（文件夹设了 LUT、或单张例外后调用）。"""
    a = assets_mod.get(asset_id)
    if not a:
        return {"ok": False}
    return generate(asset_id, effective_lut(a))


def set_rep_frame(asset_id: str, ts: float) -> dict:
    """Save a tagging frame choice only; browsing/export time and AI are independent."""
    a = assets_mod.get(asset_id)
    if not a:
        return {"ok": False, "error": "素材不存在"}
    if a.get("kind") not in ("video", "film", "red"):
        return {"ok": False, "error": "只有视频可以选择打标画面"}
    try:
        ts = round(float(ts), 3)
        if not math.isfinite(ts) or ts < 0:
            raise ValueError()
        duration = (a.get("facts") or {}).get("duration")
        if duration and ts >= float(duration):
            raise ValueError()
    except (TypeError, ValueError):
        return {"ok": False, "error": "时间点无效或超过视频范围"}
    with db._WRITE_LOCK:
        current = assets_mod.get(asset_id)
        if not current:
            return {"ok": False, "error": "素材不存在"}
        facts = current.get("facts") or {}
        changed = facts.get("rep_ts") != ts
        stale = bool(facts.get("tagging_stale") or (changed and current.get("status") == "tagged"))
        assets_mod.set_facts(asset_id, {"rep_ts": ts, "tagging_stale": stale})
        if stale:
            assets_mod.set_fields(asset_id, status="pending")
    return {"ok": True, "rep_ts": ts, "tagging_stale": stale, "ai_called": False,
            "message": "打标画面已保存，重新打标后更新标签；普通浏览和导出选帧不变"}


def remove_lut_preset(name: str) -> dict:
    """移除一个 LUT 预设：正在用它的文件夹回落"原片"、素材例外清掉（影响范围由调用方重生成缩略图）。"""
    cfg = get_cfg()
    cfg.remove_user_lut(name)
    from app import db
    affected_assets: list[str] = []

    def _w(c):
        nonlocal affected_assets
        for r in c.execute("SELECT folder_id FROM folders WHERE lut=?", (name,)).fetchall():
            c.execute("UPDATE folders SET lut=NULL, updated_at=? WHERE folder_id=?", (db.now(), r["folder_id"]))
            affected_assets += [x[0] for x in c.execute(
                "SELECT asset_id FROM assets WHERE folder_id=?", (r["folder_id"],)).fetchall()]
        for r in c.execute("SELECT asset_id FROM assets WHERE lut=?", (name,)).fetchall():
            c.execute("UPDATE assets SET lut=NULL, updated_at=? WHERE asset_id=?", (db.now(), r["asset_id"]))
            affected_assets.append(r["asset_id"])

    db.write(_w)
    return {"ok": True, "affected": sorted(set(affected_assets))}
