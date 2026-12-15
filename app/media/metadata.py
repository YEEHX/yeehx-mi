# 来源：phase0/yeehx_phase0/metadata.py  用途：exiftool 读元数据（机型/镜头/GPS/时间/log探测）
"""exiftool 读元数据(机型/镜头/GPS/时间),并尽量探测 log 类型。

需要系统装了 exiftool:  brew install exiftool
若环境没有 exiftool,read_metadata 返回空 dict,不致命(管线退化为纯画面)。
"""
from __future__ import annotations
import json
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from pathlib import Path

from app.core import files as fmod, osplat

HAS_EXIFTOOL = shutil.which("exiftool") is not None

# 可能标示 log/flat 画质的字段值关键词(不同厂家放的位置不一样,统一扫一遍值)
_LOG_HINTS = ["log", "s-log", "slog", "n-log", "nlog", "d-log", "dlog", "flat", "hlg", "cine"]
_SRT_WINDOW = 64 * 1024
_SRT_TOKEN_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*)\s*:\s*([^\s<>\],]+)")
_SRT_DATETIME_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)")


_METADATA_CACHE: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
_METADATA_PENDING: dict[tuple, Future] = {}
_METADATA_LOCK = threading.Lock()
_METADATA_CACHE_MAX = 512


def source_revision(path: Path) -> tuple:
    """Physical identity, including replacements and edits with preserved mtime."""
    st = path.stat()
    return (str(path.absolute()), st.st_dev, st.st_ino, st.st_size,
            st.st_mtime_ns, osplat.source_change_ns(path, st))


def clear_metadata_cache() -> None:
    with _METADATA_LOCK:
        _METADATA_CACHE.clear()


def read_metadata(path: Path) -> dict:
    """Bounded source-version cache; simultaneous readers share one ExifTool process."""
    path = Path(path)
    try:
        revision = source_revision(path)
    except OSError:
        # Keep the old best-effort behavior for missing/unreadable sources.
        return _read_metadata_uncached(path)
    key = ("exif-v1", HAS_EXIFTOOL, revision)
    with _METADATA_LOCK:
        hit = _METADATA_CACHE.get(key)
        if hit and hit[0] > time.monotonic():
            _METADATA_CACHE.move_to_end(key)
            return deepcopy(hit[1])
        _METADATA_CACHE.pop(key, None)
        future = _METADATA_PENDING.get(key)
        leader = future is None
        if leader:
            future = _METADATA_PENDING[key] = Future()
    if not leader:
        return deepcopy(future.result())
    try:
        result = _read_metadata_uncached(path)
        try:
            unchanged = source_revision(path) == revision
        except OSError:
            unchanged = False
        if not unchanged:
            result = {}
        with _METADATA_LOCK:
            if unchanged:
                _METADATA_CACHE[key] = (time.monotonic() + (300 if result else 15), deepcopy(result))
                while len(_METADATA_CACHE) > _METADATA_CACHE_MAX:
                    _METADATA_CACHE.popitem(last=False)
            _METADATA_PENDING.pop(key, None)
            future.set_result(result)
        return deepcopy(result)
    except BaseException as exc:
        with _METADATA_LOCK:
            _METADATA_PENDING.pop(key, None)
            future.set_exception(exc)
        raise


def _read_metadata_uncached(path: Path) -> dict:
    """返回归一化后的元数据 dict。失败返回 {}。"""
    if not HAS_EXIFTOOL:
        return {}
    try:
        # -j JSON, -n 数值化(GPS 给小数), -G0 分组前缀, -api largefilesupport 给大视频
        proc = subprocess.run(
            ["exiftool", "-j", "-n", "-api", "largefilesupport=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0 and not proc.stdout:
            return {}
        arr = json.loads(proc.stdout or "[]")
        raw = arr[0] if arr else {}
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return {}

    def g(*keys):
        for k in keys:
            if k in raw and raw[k] not in (None, ""):
                return raw[k]
        return None

    make = g("Make") or ""
    model = g("Model") or g("CameraModelName") or ""
    lens = g("LensModel", "LensID", "Lens") or ""
    lat = g("GPSLatitude")
    lng = g("GPSLongitude")
    altitude = g("GPSAltitude")
    # exiftool -n 下 GPS 已是带符号小数;个别老文件给 Ref,这里只取已签名值
    dt = g("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate")
    exposure_time = g("ExposureTime", "ShutterSpeed")
    white_balance = g("WhiteBalance")

    # log 探测:扫所有字符串值找关键词(PictureProfile / ColorMode / PictureControl 等都覆盖)
    log_signal = None
    for k, v in raw.items():
        if isinstance(v, str):
            low = v.lower()
            for h in _LOG_HINTS:
                if h in low:
                    log_signal = f"{k}={v}"
                    break
        if log_signal:
            break

    return {
        "make": str(make).strip(),
        "model": str(model).strip(),
        "lens": str(lens).strip(),
        "lat": _to_float(lat),
        "lng": _to_float(lng),
        "altitude": _to_float(altitude),
        "datetime": str(dt).strip() if dt else None,
        "iso": _to_float(g("ISO", "ISOSetting", "PhotographicSensitivity")),
        "aperture": _to_float(g("FNumber", "Aperture")),
        "exposure_time": _to_float(exposure_time),
        "shutter": _shutter_text(exposure_time),
        # 优先展示 35mm 等效焦距；没有时退回镜头实际焦距。
        "focal_length_mm": _to_float(g("FocalLengthIn35mmFormat", "FocalLength")),
        "white_balance_mode": _white_balance_text(white_balance),
        "white_balance_k": _to_float(g("ColorTemperature", "WhiteBalanceTemperature")),
        "color_mode": _short_text(g(
            "ColorMode", "PictureProfile", "Gamma", "CaptureGammaEquation",
        )),
        "log_signal": log_signal,            # 元数据里直接出现的 log 线索(可能为 None)
        "duration": _to_float(g("Duration", "MediaDuration", "TrackDuration")),
        "is_drone": _is_drone(make, model),
        "_raw_keys": len(raw),
    }


def read_capture_sidecar(media_path: Path, *, snapshot: fmod.DirectorySnapshot | None = None) -> dict:
    """Read supported same-stem capture telemetry. Ordinary subtitle SRT returns {}."""
    sidecar = fmod.find_companion(Path(media_path), {".srt"}, snapshot=snapshot)
    return read_srt_metadata(sidecar) if sidecar is not None else {}


def read_srt_metadata(path: Path) -> dict:
    """Parse a bounded head/tail sample of DJI-style per-frame SRT telemetry."""
    path = Path(path)
    try:
        stat = path.stat()
        with path.open("rb") as fh:
            head = fh.read(_SRT_WINDOW)
            if stat.st_size > _SRT_WINDOW * 2:
                fh.seek(-_SRT_WINDOW, 2)
                tail = fh.read(_SRT_WINDOW)
                sampled = True
            else:
                tail = fh.read()
                sampled = False
        text = (head + (b"\n" if tail else b"") + tail).decode("utf-8-sig", "replace")
    except OSError:
        return {}

    numbers: dict[str, list[float]] = {
        key: [] for key in (
            "latitude", "longitude", "rel_alt", "abs_alt", "altitude",
            "iso", "fnum", "focal_len", "ct", "tint", "framecnt", "srtcnt",
        )
    }
    strings: dict[str, list[str]] = {"shutter": [], "color_md": []}
    points: list[tuple[float, float]] = []
    datetimes: list[str] = []
    recognized_tokens = 0
    for line in text.splitlines():
        match = _SRT_DATETIME_RE.search(line)
        if match:
            datetimes.append(match.group(1).replace("T", " "))
        row: dict[str, str] = {}
        for key, value in _SRT_TOKEN_RE.findall(line):
            normalized = key.lower()
            if normalized in numbers or normalized in strings:
                row[normalized] = value
                recognized_tokens += 1
        for key, value in row.items():
            if key in strings:
                if value not in strings[key] and len(strings[key]) < 8:
                    strings[key].append(value)
                continue
            number = _to_float(value)
            if number is not None:
                numbers[key].append(number)
        if "latitude" in row and "longitude" in row:
            lat, lng = _to_float(row["latitude"]), _to_float(row["longitude"])
            if (lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180
                    and not (lat == 0 and lng == 0)):
                points.append((lat, lng))

    # Do not confuse normal subtitle files with camera telemetry.
    telemetry_keys = sum(bool(numbers[key]) for key in (
        "latitude", "longitude", "rel_alt", "abs_alt", "iso", "fnum", "focal_len", "ct",
    ))
    if recognized_tokens < 3 or telemetry_keys < 2:
        return {}

    frame_values = numbers["framecnt"] + numbers["srtcnt"]
    result = {
        "format": "dji_telemetry_srt",
        "filename": path.name,
        "size": stat.st_size,
        "mtime": int(stat.st_mtime),
        "sampled": sampled,
    }
    if frame_values:
        result["frame_count"] = int(max(frame_values))
    if datetimes:
        result["start_time"] = datetimes[0]
        result["end_time"] = datetimes[-1]
    if points:
        result["gps"] = {
            "start": {"lat": round(points[0][0], 6), "lng": round(points[0][1], 6)},
            "end": {"lat": round(points[-1][0], 6), "lng": round(points[-1][1], 6)},
            "sampled_bounds": {
                "south": round(min(p[0] for p in points), 6),
                "north": round(max(p[0] for p in points), 6),
                "west": round(min(p[1] for p in points), 6),
                "east": round(max(p[1] for p in points), 6),
            },
        }
    for source, target in (("rel_alt", "relative_altitude_m"),
                           ("abs_alt", "absolute_altitude_m"),
                           ("altitude", "altitude_m")):
        value = _number_range(numbers[source], 3)
        if value:
            result[target] = value
    camera = {}
    for source, target, digits in (("iso", "iso", 0), ("fnum", "aperture", 2),
                                   ("focal_len", "focal_length_mm", 2),
                                   ("ct", "white_balance_k", 0), ("tint", "tint", 1)):
        value = _number_range(numbers[source], digits)
        if value:
            camera[target] = value
    if strings["shutter"]:
        camera["shutter"] = strings["shutter"]
    if strings["color_md"]:
        camera["color_mode"] = strings["color_md"]
    if camera:
        result["camera"] = camera
    return result


def merge_capture_metadata(meta: dict | None, capture: dict | None) -> dict:
    """Use trusted SRT fields to fill gaps in embedded metadata without overwriting it."""
    merged = dict(meta or {})
    capture = capture if isinstance(capture, dict) else {}
    if not capture:
        return merged
    merged["capture_sidecar"] = capture
    gps = capture.get("gps") or {}
    start = gps.get("start") or {}
    if merged.get("lat") is None and start.get("lat") is not None:
        merged["lat"] = start["lat"]
    if merged.get("lng") is None and start.get("lng") is not None:
        merged["lng"] = start["lng"]
    if not merged.get("datetime") and capture.get("start_time"):
        merged["datetime"] = capture["start_time"]
    if indicates_aerial(capture):
        merged["is_drone"] = True
        if not merged.get("make"):
            merged["make"] = "DJI"
    return merged


def capture_prompt_context(meta: dict | None, capture: dict | None) -> dict:
    """Return a compact, JSON-safe context block for vision tagging."""
    meta = meta or {}
    capture = capture if isinstance(capture, dict) else {}
    out = {}
    if meta.get("datetime"):
        out["capture_time"] = meta["datetime"]
    if meta.get("lat") is not None and meta.get("lng") is not None:
        # 百米级坐标足够辅助区域/地标判断，避免把精确起飞点发送给云端模型。
        out["gps"] = {"lat": round(float(meta["lat"]), 3), "lng": round(float(meta["lng"]), 3)}
    if capture:
        out["sidecar"] = {
            key: capture[key] for key in (
                "format", "start_time", "end_time", "relative_altitude_m",
                "absolute_altitude_m", "altitude_m", "camera",
            ) if capture.get(key) not in (None, {}, [])
        }
    return out


def indicates_aerial(capture: dict | None) -> bool:
    capture = capture if isinstance(capture, dict) else {}
    return capture.get("format") == "dji_telemetry_srt" and any(
        capture.get(key) for key in ("relative_altitude_m", "absolute_altitude_m", "altitude_m")
    )


def capture_lut_profile(capture: dict | None) -> str | None:
    """Return the exact preview LUT implied by trusted DJI SRT telemetry.

    ``None`` means the sidecar does not provide one unambiguous, supported
    answer.  An empty string is different: the SRT explicitly says that the
    clip is Normal/default or HLG, which this app intentionally leaves
    untouched.  Mixed or unknown values fail closed instead of guessing.
    """
    capture = capture if isinstance(capture, dict) else {}
    if capture.get("format") != "dji_telemetry_srt":
        return None
    camera = capture.get("camera") if isinstance(capture.get("camera"), dict) else {}
    raw_modes = camera.get("color_mode") or []
    if not isinstance(raw_modes, (list, tuple, set)):
        raw_modes = [raw_modes]
    mapped: set[str] = set()
    for raw in raw_modes:
        key = re.sub(r"[\s-]+", "_", str(raw or "").strip().lower())
        if key in ("d_log", "dlog"):
            mapped.add("D-Log")
        elif key in ("d_log_m", "dlog_m", "dlogm"):
            mapped.add("D-Log M")
        elif key in ("default", "normal", "hlg"):
            mapped.add("")
        elif key:
            return None
    return next(iter(mapped)) if len(mapped) == 1 else None


def capture_semantic_summary(capture: dict | None) -> dict:
    """Fields whose change can affect tagging; excludes file bookkeeping and parser sampling."""
    capture = capture if isinstance(capture, dict) else {}
    return {key: capture[key] for key in (
        "format", "start_time", "end_time", "gps", "relative_altitude_m",
        "absolute_altitude_m", "altitude_m", "camera",
    ) if capture.get(key) not in (None, {}, [])}


def embedded_capture_metadata(meta: dict | None) -> dict:
    """Turn normalized in-file EXIF/QuickTime fields into the UI capture schema.

    Unlike DJI SRT telemetry this is normally one value for the whole asset.  It
    intentionally contains only camera facts that are useful to a person; the
    raw ExifTool dump never enters the database or the browser.
    """
    meta = meta if isinstance(meta, dict) else {}
    if not meta:
        return {}
    result: dict = {"format": "embedded_metadata"}
    if meta.get("datetime"):
        result["start_time"] = str(meta["datetime"])
    lat, lng = _to_float(meta.get("lat")), _to_float(meta.get("lng"))
    if (lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180
            and not (lat == 0 and lng == 0)):
        result["gps"] = {"start": {"lat": round(lat, 6), "lng": round(lng, 6)}}
    altitude = _to_float(meta.get("altitude"))
    if altitude is not None:
        result["altitude_m"] = {"min": round(altitude, 3), "max": round(altitude, 3)}

    camera: dict = {}
    for key in ("make", "model", "lens"):
        value = _short_text(meta.get(key))
        if value:
            camera[key] = value
    for source, target, digits in (
        ("iso", "iso", 0),
        ("aperture", "aperture", 2),
        ("focal_length_mm", "focal_length_mm", 2),
        ("white_balance_k", "white_balance_k", 0),
    ):
        value = _to_float(meta.get(source))
        if value is not None:
            camera[target] = {"min": round(value, digits), "max": round(value, digits)}
    shutter = _short_text(meta.get("shutter"))
    if shutter:
        camera["shutter"] = [shutter]
    white_balance_mode = _short_text(meta.get("white_balance_mode"))
    if white_balance_mode:
        camera["white_balance_mode"] = white_balance_mode
    color_mode = _short_text(meta.get("color_mode"))
    if color_mode:
        camera["color_mode"] = [color_mode]
    if camera:
        result["camera"] = camera

    # A timestamp alone is still useful, but an empty shell is not.
    return result if len(result) > 1 else {}


def _number_range(values: list[float], digits: int) -> dict:
    if not values:
        return {}
    low, high = round(min(values), digits), round(max(values), digits)
    return {"min": low, "max": high}


def _short_text(value, limit: int = 120) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _shutter_text(value) -> str | None:
    number = _to_float(value)
    if number is None or number <= 0:
        return _short_text(value)
    if number < 1:
        denominator = round(1 / number)
        if denominator > 0:
            return f"1/{denominator}"
    return f"{number:g}s"


def _white_balance_text(value) -> str | None:
    # EXIF WhiteBalance: 0=Auto, 1=Manual.  Other/vendor values stay readable.
    number = _to_float(value)
    if number == 0:
        return "自动"
    if number == 1:
        return "手动"
    return _short_text(value)


def extract_embedded_preview(path: Path, dest: Path) -> bool:
    """用 exiftool 从 RAW 里抽内嵌大预览 JPG(免 rawpy)。成功写到 dest 返回 True。"""
    from app.media import cancellation
    if not HAS_EXIFTOOL:
        return False
    for tag in ("-JpgFromRaw", "-PreviewImage", "-OtherImage", "-ThumbnailImage"):
        try:
            proc = cancellation.run(["exiftool", "-b", tag, str(path)],
                                  capture_output=True, timeout=60)
            if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 2000:
                dest.write_bytes(proc.stdout)
                return True
        except (subprocess.SubprocessError, OSError):
            continue
    return False


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _is_drone(make: str, model: str) -> bool:
    hay = f"{make} {model}".lower()
    return any(k in hay for k in ["dji", "mavic", "phantom", "inspire", "air ", "mini", "fc"])


def camera_hint(meta: dict) -> str | None:
    """给模型的机位线索文本(只做提示,不强制)。"""
    if not meta:
        return None
    bits = []
    if meta.get("is_drone"):
        bits.append("可能是无人机航拍")
    if meta.get("model"):
        bits.append(f"机型 {meta['model']}")
    if meta.get("lens"):
        bits.append(f"镜头 {meta['lens']}")
    sidecar = meta.get("capture_sidecar") or {}
    if sidecar:
        bits.append("已读取同名 SRT 拍摄遥测")
        altitude = sidecar.get("relative_altitude_m") or sidecar.get("altitude_m")
        if altitude:
            bits.append(f"相对高度约 {altitude.get('min')}–{altitude.get('max')} 米")
    return "；".join(bits) if bits else None
