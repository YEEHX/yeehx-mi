"""Bounded, ephemeral original-file previews shared by UI, AI and MCP.

Browsing never reads or changes the tagging frame. Files exist only while decoding;
JPEG bytes have a short, byte-limited in-memory lifetime and explicit view owners.
"""
from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.media import cancellation, frames, metadata, storage

MAX_BYTES = 24 * 1024 * 1024
MAX_ENTRIES = 128
TTL = 180.0
SLOTS = threading.BoundedSemaphore(2)
_LOCK = threading.RLock()
_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_ACTIVE: dict[threading.Event, tuple[str, str]] = {}
_KEY_LOCKS: dict[tuple, list] = {}
_ASSET_SCOPES: OrderedDict[str, tuple[str, str]] = OrderedDict()
_SWEEP_TIMER: threading.Timer | None = None
_AUTO_LUT: OrderedDict[tuple, str | None] = OrderedDict()


@dataclass(frozen=True)
class Preview:
    data: bytes
    asset_id: str
    source: str
    ts: float | None
    width: int
    height: int
    cached: bool = False
    applied_lut: str = ""
    duration: float | None = None


def _remember_video_info(asset: dict, src: Path, revision: tuple, info: dict):
    """Persist facts learned by an active preview, never by list hydration."""
    from app import db
    from app.core import assets
    from app.core.annotations import source_version
    fields = {name: info[name] for name in ('duration', 'fps', 'width', 'height')
              if isinstance(info.get(name), (int, float)) and math.isfinite(info[name]) and info[name] > 0}
    if not fields:
        return
    with db._WRITE_LOCK:
        cancellation.checkpoint()
        current = assets.get(asset['asset_id'])
        if (current and source_version(current) == source_version(asset)
                and metadata.source_revision(src) == revision):
            missing = {name: value for name, value in fields.items() if not (current.get('facts') or {}).get(name)}
            if missing:
                assets.set_facts(asset['asset_id'], missing)


def _prune():
    now = time.monotonic()
    for key in [k for k, v in _CACHE.items() if now - v["time"] > TTL]:
        _CACHE.pop(key, None)
    total = sum(len(v["preview"].data) for v in _CACHE.values())
    while _CACHE and (len(_CACHE) > MAX_ENTRIES or total > MAX_BYTES):
        _, old = _CACHE.popitem(last=False)
        total -= len(old["preview"].data)



def _schedule_sweep():
    global _SWEEP_TIMER
    if _SWEEP_TIMER is None and _CACHE:
        delay = max(.01, min(entry['time'] + TTL for entry in _CACHE.values()) - time.monotonic() + .01)
        _SWEEP_TIMER = threading.Timer(delay, _sweep)
        _SWEEP_TIMER.daemon = True
        _SWEEP_TIMER.start()


def _sweep():
    global _SWEEP_TIMER
    with _LOCK:
        _SWEEP_TIMER = None
        _prune()
        _schedule_sweep()


def clear():
    """Application shutdown releases all request owners and ephemeral memory."""
    global _SWEEP_TIMER
    with _LOCK:
        for event in _ACTIVE:
            event.set()
        _CACHE.clear()
        _AUTO_LUT.clear()
        _ASSET_SCOPES.clear()
        if _SWEEP_TIMER is not None:
            _SWEEP_TIMER.cancel()
            _SWEEP_TIMER = None

def cache_info() -> dict:
    with _LOCK:
        _prune()
        return {"bytes": sum(len(v["preview"].data) for v in _CACHE.values()),
                "entries": len(_CACHE), "max_bytes": MAX_BYTES, "max_entries": MAX_ENTRIES,
                "ttl_seconds": TTL, "active_reads": len(_ACTIVE), "max_decoders": 2}


@contextmanager
def tracked_read(event, session_id: str, asset_id: str):
    """Include slow path resolution in the owner's cancellable read lifetime."""
    with _LOCK:
        _ACTIVE[event] = (session_id, asset_id)
    try:
        yield
    finally:
        with _LOCK:
            _ACTIVE.pop(event, None)


def release(session_id: str, asset_ids: list[str] | None = None, *, purge: bool = False) -> dict:
    """Stop owned reads now; retain bounded JPEGs for back navigation.

    Closing a window explicitly purges its ownership. An entry shared with another
    window remains available to that window. Regular viewport release never extends TTL.
    """
    wanted = set(asset_ids or [])
    with _LOCK:
        for event, (sid, aid) in list(_ACTIVE.items()):
            if sid == session_id and (not wanted or aid in wanted):
                event.set()
        if purge:
            for key, entry in list(_CACHE.items()):
                if not wanted or entry["preview"].asset_id in wanted:
                    entry["owners"].discard(session_id)
                    if not entry["owners"]:
                        _CACHE.pop(key, None)
    return {"ok": True, **cache_info()}


def invalidate_assets(asset_ids):
    wanted = set(asset_ids)
    with _LOCK:
        for event, (_, aid) in list(_ACTIVE.items()):
            if aid in wanted:
                event.set()
        for key, entry in list(_CACHE.items()):
            if entry['preview'].asset_id in wanted:
                _CACHE.pop(key, None)


def invalidate_scope(volume_id: str, rel_path: str):
    with _LOCK:
        ids = [aid for aid, (vid, rel) in _ASSET_SCOPES.items()
               if vid == volume_id and (not rel_path or rel == rel_path or rel.startswith(rel_path + '/'))]
        invalidate_assets(ids)
        for aid in ids: _ASSET_SCOPES.pop(aid, None)


def effective_lut(asset: dict, src: Path) -> str | None:
    """Resolve manual/ancestor choices before auto detection, without registering.

    Container sniffing is cached by physical source revision, never by asset ID
    alone. This also works for a folder sample that has no database asset yet.
    """
    from app.config import get_cfg
    from app.core import folders
    from app.media import thumbnails
    manual = asset.get('lut')
    if manual is None:
        rel = asset.get('rel_path', '').rsplit('/', 1)[0] if '/' in asset.get('rel_path', '') else ''
        for folder in folders.ancestors(asset['volume_id'], rel):
            if folder.get('lut'):
                manual = folder['lut']
                break
    if manual:
        return manual
    return auto_lut(asset, src)


def auto_lut(asset: dict, src: Path) -> str | None:
    """Trusted automatic profile shared by browser, labeling and formal exports."""
    from app.config import get_cfg
    from app.media import thumbnails
    if not get_cfg().auto_lut:
        return None
    # Only exact same-stem SRT spellings are tested: no extra directory walk.
    sidecar = next((src.with_suffix(ext) for ext in ('.srt', '.SRT') if src.with_suffix(ext).is_file()), None)
    capture = (asset.get('facts') or {}).get('capture_metadata')
    capture_profile = metadata.capture_lut_profile(capture)
    key = (metadata.source_revision(src), metadata.source_revision(sidecar) if sidecar else None,
           capture_profile if sidecar is None else None)
    with _LOCK:
        if key in _AUTO_LUT:
            _AUTO_LUT.move_to_end(key)
            return _AUTO_LUT[key]
    capture = metadata.read_srt_metadata(sidecar) if sidecar else capture
    profile = metadata.capture_lut_profile(capture)
    result = profile if profile is not None else thumbnails.detect_auto_lut(src, asset.get('kind') or '')
    cancellation.checkpoint()
    with _LOCK:
        _AUTO_LUT[key] = result or None
        while len(_AUTO_LUT) > 512:
            _AUTO_LUT.popitem(last=False)
    return result or None


def timestamp(asset: dict, ts: float | None, *, tagging: bool = False) -> float | None:
    if asset.get("kind") not in {"video", "film", "red"}:
        return None
    facts = asset.get("facts") or {}
    if ts is None:
        ts = facts.get("rep_ts") if tagging else facts.get("preview_ts")
    if ts is None:
        dur = facts.get("duration") or 0
        ts = float(dur) * 0.5
    value = float(ts)
    if not math.isfinite(value):
        raise ValueError("时间点必须是有限秒数")
    value = max(0.0, value)
    duration = facts.get("duration")
    if duration and float(duration) > 0:
        value = min(value, max(0.0, float(duration) - 0.05))
    return round(value, 3)


def render_to(asset: dict, src: Path, dest: Path, *, ts: float | None = None,
              px: int = 640, lut_filter: str | None = None) -> float | None:
    """Decode one requested frame, bounded output dimensions, no durable side effects."""
    cancellation.checkpoint()
    actual = timestamp(asset, ts)
    if lut_filter:
        # A browsing JPEG is small evidence. Scale before the color transform so
        # a 4K Log frame does not allocate a full-size floating-point RGB buffer.
        # Formal exports retain frames.export_jpg_capped's original LUT ordering.
        lut_filter = frames._vf(px, None) + ',' + lut_filter
    if asset.get("kind") in {"video", "film", "red"}:
        ok, error = frames._grab_detailed(src, actual, dest, px, lut_filter)
    elif asset.get("kind") in {"photo", "image", "raw", "timelapse"}:
        ok = frames.export_jpg_capped(src, asset.get("kind"), lut_filter, dest, max_px=px)
        error = "RAW / 图片无法解码；需要该格式可用的系统解码器、内嵌预览或 RAW 解码支持"
    else:
        raise ValueError("该素材类型没有可见画面")
    cancellation.checkpoint()
    if not ok or not dest.is_file():
        raise RuntimeError(error or "当前格式无法读取画面")
    return actual


def render(asset: dict, src: Path, *, ts: float | None = None, px: int = 640,
           session_id: str = "", event: threading.Event | None = None,
           apply_lut: bool = False, ratio: float | None = None) -> Preview:
    if not src.is_file():
        raise FileNotFoundError("原文件离线或已移动")
    event = event or threading.Event()
    aid = asset["asset_id"]
    px = max(160, min(int(px), 1920))
    requested_ts = ts
    revision = metadata.source_revision(src)
    with _LOCK:
        _ACTIVE[event] = (session_id, aid)
        if asset.get('volume_id'):
            _ASSET_SCOPES[aid] = (asset['volume_id'], asset.get('rel_path', ''))
            while len(_ASSET_SCOPES) > 4096: _ASSET_SCOPES.popitem(last=False)
    key_acquired, lock_state, key = False, None, None
    try:
        with cancellation.scope(event):
            while not SLOTS.acquire(timeout=0.08):
                cancellation.checkpoint()
            try:
                cancellation.checkpoint()
                duration = (asset.get('facts') or {}).get('duration')
                if asset.get('kind') in {'video', 'film', 'red'} and not duration:
                    info = frames.video_info(src)
                    cancellation.checkpoint()
                    duration = info.get('duration')
                    _remember_video_info(asset, src, revision, info)
                    if duration:
                        asset = {**asset, 'facts': {**(asset.get('facts') or {}), 'duration': duration}}
                # Resolve the automatic midpoint only after learning duration.
                # Explicit playhead times (including zero) and hover ratios win.
                ts = timestamp(asset, requested_ts)
                if ratio is not None:
                    if not math.isfinite(ratio) or not 0 <= ratio <= 1:
                        raise ValueError('扫视位置必须在 0 与 1 之间')
                    duration = duration or frames.video_duration(src)
                    if not duration:
                        raise ValueError('无法读取视频时长，请在详情中选择明确时间点')
                    ts = timestamp(asset, min(max(0, float(duration) - .05), ratio * float(duration)))
                lf, lut, lut_key = None, None, None
                if apply_lut:
                    from app.media import thumbnails
                    from app.config import get_cfg
                    lut = effective_lut(asset, src)
                    lf = thumbnails.lut_filter_for(lut)
                    path = get_cfg().lut_path(lut) if lut else None
                    lut_key = (lut, metadata.source_revision(path) if path and path.is_file() else None)
                key = (aid, revision, ts, px, lut_key)
                with _LOCK:
                    lock_state = _KEY_LOCKS.setdefault(key, [threading.Lock(), 0])
                    lock_state[1] += 1
                while not lock_state[0].acquire(timeout=0.08):
                    cancellation.checkpoint()
                key_acquired = True
                cancellation.checkpoint()
                with _LOCK:
                    _prune()
                    entry = _CACHE.get(key)
                    if entry is not None:
                        # Session IDs are untrusted and bounded independently of bytes.
                        if len(entry["owners"]) < 64:
                            entry["owners"].add(session_id)
                        entry["time"] = time.monotonic()
                        _CACHE.move_to_end(key)
                        old = entry["preview"]
                        return Preview(old.data, aid, str(src), ts, old.width, old.height, True, old.applied_lut, duration or old.duration)
                with storage.workspace("preview") as work:
                    dest = work / "frame.jpg"
                    render_to(asset, src, dest, ts=ts, px=px, lut_filter=lf)
                    from PIL import Image
                    with Image.open(dest) as img:
                        width, height = img.size
                    data = dest.read_bytes()
                cancellation.checkpoint()
                if metadata.source_revision(src) != revision:
                    raise RuntimeError("原文件已变化，请重新预览")
                result = Preview(data, aid, str(src), ts, width, height, False, lut if lf else '', duration)
                with _LOCK:
                    # release(purge=True) and publication must be atomic relative to
                    # one another; otherwise a closing request could repopulate cache.
                    cancellation.checkpoint()
                    from app.core import folders
                    if asset.get('volume_id') and folders.is_hidden_path(asset['volume_id'], asset.get('rel_path', '')):
                        raise cancellation.PreviewCancelled('文件夹已隐藏')
                    _CACHE[key] = {"preview": result, "time": time.monotonic(), "owners": {session_id}}
                    _prune()
                    _schedule_sweep()
                return result
            finally:
                SLOTS.release()
    finally:
        with _LOCK:
            _ACTIVE.pop(event, None)
            if key_acquired:
                lock_state[0].release()
            if lock_state is not None:
                lock_state[1] -= 1
                if lock_state[1] == 0:
                    _KEY_LOCKS.pop(key, None)
