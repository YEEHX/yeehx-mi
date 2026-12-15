# 来源：phase0/yeehx_phase0/frames.py  用途：抽帧 + 套 LUT + 缩到派生图（视频/照片均支持）
"""抽帧 + 套 LUT + 缩到派生图。解码只在这里发生一次,AI 之后只用派生图。

ffmpeg 解析顺序:系统 ffmpeg(brew) → 没有则用 pip 装的 imageio-ffmpeg 自带的二进制。
所以用户**不用单独装 ffmpeg**,pip install -r requirements.txt 就够。
时长用 ffmpeg 自己解析(不依赖 ffprobe)。
"""
from __future__ import annotations
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from contextlib import ExitStack
from pathlib import Path

import cv2
import numpy as np

from app.media import redline, cancellation, storage

_FFMPEG: str | None = None


# ── cv2 中文路径安全 I/O ──────────────────────────────────────────────────
# Windows 上 cv2.imread/imwrite 走 C 层 ANSI fopen：中文/生僻字/emoji 路径直接读写失败
# （用户解压到 D:\觅影\、素材盘全中文目录是常态）。统一改为 Python 读写字节 +
# imdecode/imencode——两平台同一条代码路径，mac 行为不变。业务代码禁止直接调 cv2.imread/imwrite。
def imread_u(path: Path | str, flags: int = cv2.IMREAD_COLOR):
    """cv2.imread 的跨平台安全版。失败返回 None（与 cv2.imread 一致）。"""
    try:
        data = np.frombuffer(Path(path).read_bytes(), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, flags)


def imwrite_u(path: Path | str, img, params: list | None = None) -> bool:
    """cv2.imwrite 的跨平台安全版。按扩展名编码后用 Python 写字节。"""
    ext = Path(path).suffix.lower() or ".jpg"
    try:
        ok, buf = cv2.imencode(ext, img, params or [])
    except cv2.error:
        return False
    if not ok:
        return False
    try:
        Path(path).write_bytes(buf.tobytes())
        return True
    except OSError:
        return False


def ffmpeg_exe() -> str:
    """返回可用的 ffmpeg 路径:系统优先,否则 imageio-ffmpeg 自带。"""
    global _FFMPEG
    if _FFMPEG:
        return _FFMPEG
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        _FFMPEG = sys_ff
        return _FFMPEG
    try:
        import imageio_ffmpeg
        _FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        _FFMPEG = "ffmpeg"   # 兜底:寄望于 PATH
    return _FFMPEG


def _avfoundation_backend() -> int | None:
    """macOS 原生视频后端；其他平台明确不启用，避免改变既有解码路径。"""
    if sys.platform != "darwin":
        return None
    return getattr(cv2, "CAP_AVFOUNDATION", None)


def _video_info_avfoundation(path: Path) -> dict:
    """FFmpeg 连容器头都读不了时，用 macOS AVFoundation 补齐基础视频信息。"""
    backend = _avfoundation_backend()
    if backend is None:
        return {}
    cap = None
    try:
        cap = cv2.VideoCapture(str(path), backend)
        if not cap.isOpened():
            return {}
        orient_auto = getattr(cv2, "CAP_PROP_ORIENTATION_AUTO", None)
        if orient_auto is not None:
            cap.set(orient_auto, 1)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
        count = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = float(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = float(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        # 自动旋转后的真实帧尺寸比容器宽高更可靠（手机竖拍常靠方向标签）。
        frame_ok, frame = cap.read()
        if frame_ok and frame is not None and getattr(frame, "size", 0):
            height, width = frame.shape[:2]
        out: dict = {}
        if 0 < fps <= 1000:
            out["fps"] = fps
        if 0 < width <= 100000 and 0 < height <= 100000:
            out["width"], out["height"] = int(round(width)), int(round(height))
        if 0 < count < 1_000_000_000 and 0 < fps <= 1000:
            out["duration"] = count / fps
        return out
    except (cv2.error, OSError, ValueError):
        return {}
    finally:
        if cap is not None:
            cap.release()


@lru_cache(maxsize=4096)
def _video_info_cached(path_str: str, stamp: tuple) -> dict:
    """一次探测拿时长/fps/尺寸；FFmpeg 失败时 macOS 用 AVFoundation 兜底。"""
    path = Path(path_str)
    if path.suffix.lower() == ".r3d":
        meta = redline.probe(str(path))
        return {k: meta.get(k) for k in ("duration", "fps", "width", "height", "timecode") if meta.get(k) is not None}
    try:
        proc = cancellation.run([ffmpeg_exe(), "-i", str(path)],
                              capture_output=True, text=True, timeout=60)
    except (subprocess.SubprocessError, OSError):
        return _video_info_avfoundation(path)
    text = proc.stderr or ""
    out: dict = {}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", text)
    if m:
        h, mi, s = m.groups()
        out["duration"] = int(h) * 3600 + int(mi) * 60 + float(s)
    stream = next((line for line in text.splitlines() if "Video:" in line), "")
    audio_streams = [line for line in text.splitlines()
                     if re.match(r"\s*Stream #", line) and "Audio:" in line]
    if stream or audio_streams:
        # Reuse the container-header probe. An unreadable header is unknown,
        # never evidence that the media is silent.
        out["has_audio"] = bool(audio_streams)
        out["audio_sources"] = len(audio_streams)
    if audio_streams:
        rates = [re.search(r"\b(\d+)\s+Hz\b", line) for line in audio_streams]
        if all(rates) and len({int(m.group(1)) for m in rates}) == 1:
            out["audio_rate"] = int(rates[0].group(1))
        if len(audio_streams) == 1:
            line = audio_streams[0]
            channels = re.search(r"(?:,|\s)(\d+) channels\b", line)
            if channels:
                out["audio_channels"] = int(channels.group(1))
            else:
                layouts = {"mono": 1, "stereo": 2, "2.1": 3, "3.0": 3,
                           "quad": 4, "4.0": 4, "5.0": 5, "5.1": 6,
                           "6.0": 6, "hexagonal": 6, "6.1": 7, "7.0": 7, "7.1": 8}
                for part in line.split(","):
                    layout = part.strip().split("(", 1)[0]
                    if layout in layouts:
                        out["audio_channels"] = layouts[layout]
                        break
    timecode = re.search(r"\btimecode\s*:\s*(\d{2}:\d{2}:\d{2}[:;]\d{2})\b", text, re.I)
    if timecode:
        out["timecode"] = timecode.group(1)
    elif stream:
        out["timecode"] = ""  # Readable stream with explicitly absent timecode.
    if stream:
        # Sony rtmd may contain a shooting timecode that Final Cut does not use
        # as the media's origin. Only a real QuickTime tmcd track establishes it.
        out["fcpxml_timecode"] = ""
        for block in re.split(r"(?m)(?=^[ \t]*Stream #)", text):
            header = block.splitlines()[0] if block else ""
            if "Data:" not in header or not re.search(r"\btmcd\b", header, re.I):
                continue
            track_timecode = re.search(r"\btimecode\s*:\s*(\d{2}:\d{2}:\d{2}[:;]\d{2})\b", block, re.I)
            if track_timecode:
                out["fcpxml_timecode"] = track_timecode.group(1)
                break
    fps = re.search(r"(?:,|\s)(\d+(?:\.\d+)?)\s+fps(?:,|\s)", stream)
    if fps:
        value = float(fps.group(1))
        if 0 < value <= 1000:
            out["fps"] = value
    dims = re.search(r"(?:^|\D)(\d{2,5})x(\d{2,5})(?:\D|$)", stream)
    if dims:
        out["width"], out["height"] = int(dims.group(1)), int(dims.group(2))
    # `ffmpeg -i` 只探测、不指定输出时即便媒体正常也常返回 1；不能拿返回码
    # 判断解码失败，否则每个正常视频都会多开一次 AVFoundation，拖慢扫描。
    if not all(out.get(k) for k in ("duration", "width", "height")):
        native = _video_info_avfoundation(path)
        for key, value in native.items():
            if not out.get(key):
                out[key] = value
    return out


def video_info(path: Path) -> dict:
    try:
        st = path.stat()
        stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        stamp = ()
    return dict(_video_info_cached(str(path), stamp))


def video_duration(path: Path) -> float | None:
    """用 ffmpeg/REDline 解析时长(秒)。不依赖 ffprobe。"""
    value = video_info(path).get("duration")
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def _vf(max_px: int | None, lut_filter: str | None) -> str | None:
    chain = []
    if lut_filter:
        chain.append(lut_filter)
    if max_px:
        chain.append(f"scale='if(gt(iw,ih),min({max_px},iw),-2)':'if(gt(iw,ih),-2,min({max_px},ih))'")
    return ",".join(chain) if chain else None


def _ffmpeg_error_summary(stderr: str) -> str:
    """把 FFmpeg 的长日志压成任务面板能看懂的一行。"""
    text = str(stderr or "")
    known = (
        ("Unsupported 'chnl' box with version 1", "FFmpeg 不兼容该 MP4 的 chnl v1 音轨元数据"),
        ("moov atom not found", "MP4 缺少 moov 索引，文件可能未完整写入"),
        ("Permission denied", "没有权限读取原文件或写入缩略图"),
        ("No such file or directory", "原文件已离线、移动或删除"),
        ("Invalid data found when processing input", "FFmpeg 无法解析该媒体容器"),
    )
    for needle, message in known:
        if needle.lower() in text.lower():
            return message
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    detail = lines[-1] if lines else "未知解码错误"
    return f"FFmpeg 抽帧失败：{detail[:220]}"


def _grab_ffmpeg_detailed(path: Path, ts: float | None, dest: Path, max_px: int | None,
                           lut_filter: str | None) -> tuple[bool, str]:
    # High-resolution input decoders otherwise spawn one worker per CPU and
    # retain many full frames. Two input threads and one scaler bound peak RAM.
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-threads", "2", "-filter_threads", "1"]
    if ts is not None and ts > 0:
        cmd += ["-ss", f"{ts:.3f}"]
    cmd += ["-i", str(path), "-frames:v", "1"]
    vf = _vf(max_px, lut_filter)
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-threads", "1", "-q:v", "3", str(dest)]
    try:
        proc = cancellation.run(cmd, capture_output=True, text=True, errors="replace", timeout=120)
        ok = proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0
        return (True, "") if ok else (False, _ffmpeg_error_summary(proc.stderr or ""))
    except subprocess.TimeoutExpired:
        return False, "FFmpeg 抽帧超时（120 秒）"
    except OSError as exc:
        return False, f"无法启动 FFmpeg：{exc.strerror or exc}"


def _grab_ffmpeg(path: Path, ts: float | None, dest: Path, max_px: int | None, lut_filter: str | None) -> bool:
    return _grab_ffmpeg_detailed(path, ts, dest, max_px, lut_filter)[0]


def _grab_avfoundation(path: Path, ts: float | None, dest: Path, max_px: int | None,
                       lut_filter: str | None) -> tuple[bool, str]:
    """macOS 原生只读抽帧。LUT 仍交给 FFmpeg 处理临时 PNG，不改写原视频。"""
    cancellation.checkpoint()
    backend = _avfoundation_backend()
    if backend is None:
        return False, "当前系统没有 AVFoundation 备用解码通道"
    cap = None
    try:
        cap = cv2.VideoCapture(str(path), backend)
        if not cap.isOpened():
            return False, "macOS AVFoundation 无法打开这个视频"
        orient_auto = getattr(cv2, "CAP_PROP_ORIENTATION_AUTO", None)
        if orient_auto is not None:
            cap.set(orient_auto, 1)
        if ts is not None and ts > 0:
            if not cap.set(cv2.CAP_PROP_POS_MSEC, float(ts) * 1000.0):
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
                if fps <= 0 or not cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, round(float(ts) * fps))):
                    return False, "macOS AVFoundation 无法定位到指定时间点"
        ok, img = cap.read()
        cancellation.checkpoint()
        if not ok or img is None or not getattr(img, "size", 0):
            return False, "macOS AVFoundation 打开成功，但指定时间点无法读取画面"
        if lut_filter:
            with storage.workspace("decode") as td:
                native_frame = Path(td) / "avfoundation-frame.png"
                if not imwrite_u(native_frame, img, [cv2.IMWRITE_PNG_COMPRESSION, 3]):
                    return False, "macOS AVFoundation 已读到画面，但临时帧写入失败"
                return _grab_ffmpeg_detailed(native_frame, None, dest, max_px, lut_filter)
        if max_px:
            h, w = img.shape[:2]
            scale = float(max_px) / max(h, w)
            if scale < 1:
                img = cv2.resize(
                    img,
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    interpolation=cv2.INTER_AREA,
                )
        if not imwrite_u(dest, img, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            return False, "macOS AVFoundation 已读到画面，但缩略图写入失败"
        return True, ""
    except (cv2.error, OSError, ValueError) as exc:
        return False, f"macOS AVFoundation 解码失败：{str(exc)[:180]}"
    finally:
        if cap is not None:
            cap.release()


def _grab_redline_detailed(path: Path, ts: float | None, dest: Path, max_px: int | None,
                          lut_filter: str | None) -> tuple[bool, str]:
    with storage.workspace("decode") as td:
        tmp = Path(td) / "redline_log.tif"
        ok, diagnostic = redline.extract_log_tiff(path, tmp, ts=ts, max_px=max_px, fullres=(max_px is None))
        if not ok:
            return False, diagnostic.get("error") or "RED 解码器未能读取所选画面"
        return _grab_ffmpeg_detailed(tmp, None, dest, max_px, lut_filter)


def _grab_redline(path: Path, ts: float | None, dest: Path, max_px: int | None, lut_filter: str | None) -> bool:
    return _grab_redline_detailed(path, ts, dest, max_px, lut_filter)[0]


def _grab_detailed(path: Path, ts: float | None, dest: Path, max_px: int | None,
                   lut_filter: str | None) -> tuple[bool, str]:
    cancellation.checkpoint()
    if path.suffix.lower() == ".r3d":
        return _grab_redline_detailed(path, ts, dest, max_px, lut_filter)
    ok, ffmpeg_error = _grab_ffmpeg_detailed(path, ts, dest, max_px, lut_filter)
    if ok:
        return True, ""
    try:
        from app.core.files import VIDEO_EXT
        is_video = path.suffix.lower() in VIDEO_EXT
    except ImportError:
        is_video = False
    if _avfoundation_backend() is None or not is_video:
        return False, ffmpeg_error
    ok, native_error = _grab_avfoundation(path, ts, dest, max_px, lut_filter)
    if ok:
        return True, ""
    return False, f"{ffmpeg_error}；{native_error}"


def _grab(path: Path, ts: float | None, dest: Path, max_px: int | None, lut_filter: str | None) -> bool:
    return _grab_detailed(path, ts, dest, max_px, lut_filter)[0]


def _sharpness(img_path: Path) -> float:
    img = imread_u(img_path, cv2.IMREAD_GRAYSCALE)
    if img is None:
        return -1.0
    return float(cv2.Laplacian(img, cv2.CV_64F).var())


def video_derivative(path: Path, out_dir: Path, asset_id: str, cfg,
                     lut_filter: str | None) -> tuple[list[Path], dict]:
    """单条视频 → 1 张最清晰派生图。返回 ([派生图], info)。"""
    info = video_info(path)
    dur = info.get("duration")
    out_dir.mkdir(parents=True, exist_ok=True)
    cands = []
    errors = []
    with storage.workspace("decode") as td:
        positions = cfg.sharp_samples if dur else [None]
        for i, p in enumerate(positions):
            ts = (dur * p) if (dur and p is not None) else None
            tmp = Path(td) / f"c{i}.jpg"
            ok, error = _grab_detailed(path, ts, tmp, cfg.max_px, lut_filter)
            if ok:
                cands.append((tmp, _sharpness(tmp), ts))
            elif error and error not in errors:
                errors.append(error)
        if not cands:
            err = ("抽帧失败(REDline 无法解码或未安装)" if path.suffix.lower() == ".r3d"
                   else (errors[-1] if errors else "视频抽帧失败"))
            return ([], {"error": err, "duration": dur})
        best = max(cands, key=lambda c: c[1])
        final = out_dir / f"{asset_id}.jpg"
        final.write_bytes(best[0].read_bytes())
    return ([final], {"duration": dur, "fps": info.get("fps"),
                      "width": info.get("width"), "height": info.get("height"),
                      "sharpness": round(best[1], 1),
                      "frame_position": f"{(best[2]/dur*100):.0f}%" if (dur and best[2]) else "auto",
                      "n_candidates": len(cands)})


def pil_imread(path: Path):
    """PIL 读图 → BGR ndarray；支持 HEIC（装了 pillow-heif 时）。失败返回 None。"""
    try:
        import numpy as np
        from PIL import Image
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        with Image.open(path) as im:
            return cv2.cvtColor(np.array(im.convert("RGB")), cv2.COLOR_RGB2BGR)
    except Exception:
        return None


def pil_to_jpeg(path: Path, dest: Path, max_px: int | None = None) -> bool:
    """PIL 解码后写 JPEG（HEIC → ffmpeg 可用中转）。"""
    img = pil_imread(path)
    if img is None:
        return False
    if max_px:
        h, w = img.shape[:2]
        scale = max_px / max(h, w)
        if scale < 1:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    return imwrite_u(dest, img, [cv2.IMWRITE_JPEG_QUALITY, 92])


def raw_to_jpeg(src: Path, dest: Path) -> bool:
    """Isolate RAW SDK work so closing a preview can terminate its decoder."""
    program = """import sys
from pathlib import Path
import rawpy
from PIL import Image
with open(sys.argv[1], 'rb') as handle:
    with rawpy.imread(handle) as raw:
        rgb = raw.postprocess(use_camera_wb=True, output_bps=8)
Image.fromarray(rgb).save(sys.argv[2], format='JPEG', quality=92)
"""
    try:
        result = cancellation.run([sys.executable, "-c", program, str(src), str(dest)],
                                  capture_output=True, timeout=120)
        return result.returncode == 0 and dest.is_file() and dest.stat().st_size > 0
    except (OSError, subprocess.SubprocessError):
        return False


def photo_derivative(src_img: Path, out_dir: Path, asset_id: str, cfg) -> tuple[list[Path], dict]:
    """照片/已抽预览 → 缩放成派生图。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{asset_id}.jpg"
    img = imread_u(src_img, cv2.IMREAD_COLOR)
    if img is None:
        img = pil_imread(src_img)   # HEIC/iPhone 照片 cv2 解不了 → PIL(+pillow-heif) 兜底
    if img is None:
        if _grab(src_img, None, dest, cfg.max_px, None):
            return ([dest], {})
        return ([], {"error": "图片无法解码"})
    h, w = img.shape[:2]
    scale = cfg.max_px / max(h, w)
    if scale < 1:
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    imwrite_u(dest, img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return ([dest], {"src_px": f"{w}x{h}"})


def _cap_jpeg(src_img: Path, dest: Path, max_px: int) -> bool:
    """把一张可解码图片写成长边 ≤max_px 的 JPG（小图不放大，只转格式）。cv2 → PIL 兜底。"""
    img = imread_u(src_img, cv2.IMREAD_COLOR)
    if img is None:
        img = pil_imread(src_img)   # HEIC/iPhone 照片
    if img is None:
        return False
    h, w = img.shape[:2]
    scale = max_px / max(h, w)
    if scale < 1:
        img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    return imwrite_u(dest, img, [cv2.IMWRITE_JPEG_QUALITY, 92])


def export_jpg_capped(path: Path, kind: str, lut_filter: str | None, dest: Path,
                      ts: float | None = None, max_px: int = 3840) -> bool:
    """「4K JPG」导出：不管来源是什么，统一产出长边 ≤max_px 的 JPG（喂 AI 直接用）。
    - 视频/成片/RED：抽代表帧（rep_ts），ffmpeg 一步完成 抽帧+LUT+缩放
    - RAW：内嵌预览满足所需尺寸才使用；大图按需完整解码，不放大小预览
    - HEIC/TIFF/PNG 等：解码转 JPG；小图不放大
    """
    from app.core.files import RAW_EXT
    if kind == "red" or path.suffix.lower() == ".r3d":
        if ts is None:
            dur = video_duration(path)
            ts = dur * 0.5 if dur else None
        return _grab_redline(path, ts, dest, max_px, lut_filter)
    if kind in ("video", "film"):
        if ts is None:
            dur = video_duration(path)
            ts = dur * 0.5 if dur else None
        return _grab(path, ts, dest, max_px, lut_filter)
    # 照片 / 延时 / RAW
    real_src, tmp = path, None
    cleanup = ExitStack()
    try:
        if kind == "raw" or path.suffix.lower() in RAW_EXT:
            from app.media import metadata
            work = cleanup.enter_context(storage.workspace("raw-decode"))
            tmp = work / "embedded.jpg"
            embedded_ok = metadata.extract_embedded_preview(path, tmp)
            if embedded_ok:
                try:
                    from PIL import Image
                    with Image.open(tmp) as embedded:
                        embedded_ok = max(embedded.size) >= max_px
                except (OSError, ValueError):
                    embedded_ok = False
            if embedded_ok:
                real_src = tmp
            else:
                # A thumbnail is suitable for browsing, but must not silently
                # become a "4K" export. Decode the original only when needed;
                # _cap_jpeg still keeps genuinely smaller originals unscaled.
                full = work / "decoded.jpg"
                if raw_to_jpeg(path, full):
                    real_src = full
        if lut_filter:
            ok = _grab(real_src, None, dest, max_px, lut_filter)
            if not ok:
                # HEIC 等 ffmpeg 不认的格式：PIL 先转 JPG 再套 LUT（与缩略图同策略）
                work = cleanup.enter_context(storage.workspace("photo-convert"))
                tmp2 = work / "converted.jpg"
                if pil_to_jpeg(real_src, tmp2):
                    ok = _grab(tmp2, None, dest, max_px, lut_filter)
                tmp2.unlink(missing_ok=True)
            return bool(ok) and dest.exists()
        if _cap_jpeg(real_src, dest, max_px):
            return True
        return _grab(real_src, None, dest, max_px, None) and dest.exists()
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        cleanup.close()


def extract_fullres(path: Path, kind: str, lut_filter: str | None, dest: Path, ts: float | None = None) -> bool:
    """抽**原分辨率**代表帧(视频中点)或原图(照片),套 LUT 还原灰片,写到 dest(JPEG高质量)。
    供"下载底图"按需生成。返回成功与否。"""
    if kind == "red" or path.suffix.lower() == ".r3d":
        if ts is None:
            dur = video_duration(path)
            ts = dur * 0.5 if dur else None
        return _grab_redline(path, ts, dest, None, lut_filter)

    if kind in ("video", "film"):
        if ts is None:
            dur = video_duration(path)
            ts = dur * 0.5 if dur else None
        return _grab(path, ts, dest, None, lut_filter)

    cmd = [ffmpeg_exe(), "-y", "-v", "error"]
    cmd += ["-i", str(path), "-frames:v", "1"]
    if lut_filter:
        cmd += ["-vf", lut_filter]
    cmd += ["-q:v", "2", str(dest)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
        return proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0
    except (subprocess.SubprocessError, OSError):
        return False
