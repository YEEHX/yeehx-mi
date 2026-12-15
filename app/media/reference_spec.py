"""Local reference-image preparation. No model, LUT, crop or source-file writes."""
from __future__ import annotations

import hashlib
import io
import math
import re
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

RAW_EXT = {'.arw', '.cr3', '.cr2', '.nef', '.dng', '.raf'}
IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.tif', '.tiff', '.webp'} | RAW_EXT
GENERATED = re.compile(r'_AI规格(?:_\d+)?\.(?:jpe?g|png)$', re.I)
MAX_PIXELS = 180_000_000


def readable_error(exc: Exception) -> str:
    if isinstance(exc, UnidentifiedImageError):
        return '无法识别这张图片，文件可能已损坏，或扩展名与实际格式不符'
    if isinstance(exc, PermissionError):
        return '无法读取图片或写入输出位置，请检查文件与文件夹权限'
    if isinstance(exc, OSError) and any(word in str(exc).lower() for word in ('broken data stream', 'truncated', 'cannot decode')):
        return '图片数据不完整或解码失败，请检查原文件是否可以正常打开'
    if type(exc).__name__.startswith('LibRaw'):
        return '无法解码这张 RAW，文件可能损坏，或相机型号暂不受当前解码器支持'
    return str(exc)


@dataclass(frozen=True)
class SpecConfig:
    max_long_edge: int = 4096
    min_short_edge: int = 300
    max_bytes: int = 30_000_000
    min_ratio: float = .4
    max_ratio: float = 2.5
    pad_min_ratio: float = .42
    pad_max_ratio: float = 2.4
    format: str = 'JPEG'
    jpeg_quality: int = 92
    padding: str = 'edge'
    strip_private_metadata: bool = True

    @classmethod
    def from_dict(cls, value=None):
        value = dict(value or {})
        unknown = set(value) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError('未知规格参数：' + ', '.join(sorted(unknown)))
        cfg = cls(**value)
        if type(cfg.max_long_edge) is not int or not 16 <= cfg.max_long_edge <= 16384:
            raise ValueError('最长边应为 16–16384 像素')
        if type(cfg.min_short_edge) is not int or not 1 <= cfg.min_short_edge <= cfg.max_long_edge:
            raise ValueError('最短边至少 1 像素，并且不能超过最长边；小图通过补边满足，不放大主体')
        if type(cfg.max_bytes) is not int or not 1024 <= cfg.max_bytes <= 200_000_000:
            raise ValueError('体积上限应为 1024–200000000 字节')
        ratios = [cfg.min_ratio, cfg.pad_min_ratio, cfg.pad_max_ratio, cfg.max_ratio]
        if not all(isinstance(x, (int, float)) and math.isfinite(x) and .01 <= x <= 100 for x in ratios):
            raise ValueError('比例必须是有效正数')
        if not cfg.min_ratio < cfg.pad_min_ratio <= cfg.pad_max_ratio < cfg.max_ratio:
            raise ValueError('补边目标必须留在允许比例内部，并且最小值不大于最大值')
        if cfg.format not in {'JPEG', 'PNG'}:
            raise ValueError('输出格式仅支持 JPEG / PNG')
        if type(cfg.jpeg_quality) is not int or not 92 <= cfg.jpeg_quality <= 100:
            raise ValueError('JPG 质量必须为 92–100')
        if cfg.padding not in {'edge', 'white', 'black'}:
            raise ValueError('补边颜色仅支持边缘平均色、白色、黑色')
        if type(cfg.strip_private_metadata) is not bool:
            raise ValueError('隐私元数据开关必须为布尔值')
        return cfg

    def to_dict(self):
        return asdict(self)


def capabilities():
    import importlib.util
    return {'raw': importlib.util.find_spec('rawpy') is not None,
            'heic': importlib.util.find_spec('pillow_heif') is not None,
            'formats': sorted(IMAGE_EXT), 'local_only': True}


def _heif():
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass


def signature(path: Path) -> dict:
    s = path.stat()
    return {'device': s.st_dev, 'inode': s.st_ino, 'size': s.st_size, 'mtime_ns': s.st_mtime_ns}


def sha256(path: Path, checkpoint=lambda: None) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(1024 * 1024):
            checkpoint()
            digest.update(chunk)
    return digest.hexdigest()


def geometry(width: int, height: int, cfg: SpecConfig, limit: int | None = None, _retry: int = 0) -> dict:
    """Plan padding first, then fit the complete canvas; never enlarge the subject."""
    if min(width, height) <= 0:
        raise ValueError('图片尺寸无效')
    limit = limit or cfg.max_long_edge
    ratio = width / height
    target = cfg.pad_min_ratio if ratio < cfg.min_ratio else cfg.pad_max_ratio if ratio > cfg.max_ratio else None
    initial_w = max(cfg.min_short_edge, math.ceil(height * target) if target and ratio < target else width)
    initial_h = max(cfg.min_short_edge, math.ceil(width / target) if target and ratio > target else height)
    scale = min(1., limit / max(initial_w, initial_h))
    sw, sh = max(1, int(width * scale)), max(1, int(height * scale))
    cw, ch = max(sw, cfg.min_short_edge), max(sh, cfg.min_short_edge)
    if target:
        if ratio < target:
            cw = max(cw, math.ceil(ch * target))
        else:
            ch = max(ch, math.ceil(cw / target))
    # Integer rounding must never take a narrow valid image outside the hard range.
    if cw / ch < cfg.min_ratio:
        cw = math.ceil(ch * cfg.pad_min_ratio)
    elif cw / ch > cfg.max_ratio:
        ch = math.ceil(cw / cfg.pad_max_ratio)
    if max(cw, ch) > limit:
        if limit <= cfg.min_short_edge or _retry >= 3:
            raise ValueError('最短边、最长边与比例配置无法同时满足，请调整配置')
        return geometry(width, height, cfg, limit - 1, _retry + 1)
    left, top = (cw - sw) // 2, (ch - sh) // 2
    return {'original_size': [width, height], 'subject_size': [sw, sh], 'new_size': [cw, ch],
            'padding': {'left': left, 'top': top, 'right': cw - sw - left, 'bottom': ch - sh - top},
            'subject_box': [left, top, left + sw, top + sh], 'ratio': cw / ch}


def _thumbnail_bundle(im):
    """Some camera JPEGs are MPO containers with a tagged auxiliary thumbnail.

    Accept only explicit MP Primary + Large Thumbnail roles. Stereo, bursts,
    undefined auxiliary images and HDR gain maps are not treated as thumbnails.
    """
    if im.format != 'MPO':
        return False
    entries = (getattr(im, 'mpinfo', None) or {}).get(45058, [])
    if len(entries) < 2 or entries[0].get('Attribute', {}).get('MPType') != 'Baseline MP Primary Image':
        return False
    return all(str(entry.get('Attribute', {}).get('MPType', '')).startswith('Large Thumbnail')
               and entry.get('Attribute', {}).get('DependentChildImageFlag') for entry in entries[1:])


def _check_pil(im, cfg):
    if getattr(im, 'n_frames', 1) != 1 and not _thumbnail_bundle(im):
        raise ValueError('多页或动态图不自动取第一帧；请先导出所需单张图片')
    if im.width * im.height > MAX_PIXELS:
        raise ValueError('图片超过 1.8 亿像素，请分步处理')
    depth = im.info.get('bit_depth', 8)
    tiff_depth = getattr(im, 'tag_v2', {}).get(258, (8,))
    if isinstance(tiff_depth, int):
        tiff_depth = (tiff_depth,)
    raw_modes = ' '.join(str(tile.args) for tile in getattr(im, 'tile', []))
    if (im.mode in {'I', 'F', 'CMYK'} or im.mode.startswith('I;16') or depth > 8
            or any(n > 8 for n in tiff_depth) or ';16' in raw_modes):
        raise ValueError('高位深 / HDR / CMYK 图片需要明确的色彩转换；本工具不自动调色或截位')
    if cfg.format == 'JPEG' and ('A' in im.getbands() or 'transparency' in im.info):
        # Even a currently opaque alpha channel stays intact through PNG.
        raise ValueError('这张图片包含透明通道；请选择 PNG 以完整保留，避免自动合成背景')


def probe_image(path: Path) -> dict:
    """Read source facts once, independently of changing output settings."""
    if path.suffix.lower() not in IMAGE_EXT:
        raise ValueError('不支持的图片格式')
    warnings = []
    has_alpha = False
    if path.suffix.lower() in RAW_EXT:
        import rawpy
        with path.open('rb') as handle, rawpy.imread(handle) as raw:
            w, h = raw.sizes.width, raw.sizes.height
            if raw.sizes.flip in (5, 6):
                w, h = h, w
            if not any(raw.camera_whitebalance or []):
                raise ValueError('RAW 缺少相机白平衡，未自动替换为日光或自动白平衡')
        warnings.append('完整 RAW 解码：相机白平衡＋默认曲线；不等同于相机内置 JPG 风格。RAW MakerNotes 不复制。')
    else:
        _heif()
        with Image.open(path) as im:
            _check_pil(im, SpecConfig(format='PNG'))
            has_alpha = 'A' in im.getbands() or 'transparency' in im.info
            if _thumbnail_bundle(im):
                warnings.append('该相机 JPG 带有明确标注的附属缩略图；处理完整主图，不使用缩略图。')
            w, h = im.size
            if im.getexif().get(274) in (5, 6, 7, 8):
                w, h = h, w
    if w * h > MAX_PIXELS:
        raise ValueError('图片超过 1.8 亿像素，请分步处理')
    return {'original_size': [w, h], 'has_alpha': has_alpha, 'warnings': warnings}


def inspect_info(info: dict, cfg: SpecConfig) -> dict:
    if cfg.format == 'JPEG' and info.get('has_alpha'):
        raise ValueError('这张图片包含透明通道；请选择 PNG 以完整保留，避免自动合成背景')
    warnings = list(info.get('warnings') or [])
    if cfg.format == 'JPEG':
        warnings.append('JPG 是有损编码；主体逐像素自检发生在编码之前。')
    return {**geometry(*info['original_size'], cfg), 'warnings': warnings}


def inspect_image(path: Path, cfg: SpecConfig) -> dict:
    return inspect_info(probe_image(path), cfg)


def decode(path: Path, cfg: SpecConfig):
    if path.suffix.lower() in RAW_EXT:
        import rawpy
        with path.open('rb') as handle, rawpy.imread(handle) as raw:
            if not any(raw.camera_whitebalance or []):
                raise ValueError('RAW 缺少相机白平衡')
            rgb = raw.postprocess(use_camera_wb=True, use_auto_wb=False, output_bps=8)
        return Image.fromarray(rgb, 'RGB'), {}
    _heif()
    with Image.open(path) as im:
        _check_pil(im, cfg)
        oriented = ImageOps.exif_transpose(im)
        has_alpha = 'A' in oriented.getbands() or 'transparency' in oriented.info
        image = oriented.convert('RGBA' if has_alpha else 'RGB')
        metadata = {}
        if im.info.get('icc_profile'):
            metadata['icc_profile'] = im.info['icc_profile']
        if not cfg.strip_private_metadata:
            exif = oriented.getexif()
            if exif:
                exif[274] = 1
                metadata['exif_object'] = exif
        return image, metadata


def _border_color(subject: Image.Image, mode: str):
    if mode == 'white':
        return (255, 255, 255)
    if mode == 'black':
        return (0, 0, 0)
    width, height = subject.size
    channels = len(subject.getbands())
    boxes = [(0,0,width,1),(0,height-1,width,height)]
    if height>2:
        boxes.extend([(0,1,1,height-1),(width-1,1,width,height-1)])
    edges = []
    for box in boxes:
        with subject.crop(box) as strip:
            edges.append(np.asarray(strip).reshape(-1,channels))
    edge = np.concatenate(edges,axis=0)
    rgb = edge[:, :3].astype(np.float64)
    if channels == 4:
        weights = edge[:, 3].astype(np.float64)
        return tuple(np.rint(np.average(rgb, axis=0, weights=weights)).astype(int)) if weights.sum() else (255, 255, 255)
    return tuple(np.rint(rgb.mean(axis=0)).astype(int))


def subject_pixels_match(canvas: Image.Image, subject: Image.Image, box) -> bool:
    """Exact bytes, checked in bounded strips instead of full-frame arrays."""
    if canvas.mode != subject.mode:
        return False
    left, top, right, bottom = box
    if (right-left,bottom-top) != subject.size:
        return False
    width,height=subject.size
    stripe=max(1,min(128,1048576//max(1,width*len(subject.getbands()))))
    for y in range(0,height,stripe):
        end=min(y+stripe,height)
        with canvas.crop((left,top+y,right,top+end)) as actual, subject.crop((0,y,width,end)) as expected:
            if actual.tobytes()!=expected.tobytes():
                return False
    return True


def prepare_canvas(image: Image.Image, cfg: SpecConfig, limit=None):
    plan = geometry(*image.size, cfg, limit)
    subject = image.resize(tuple(plan['subject_size']), Image.Resampling.LANCZOS) if list(image.size) != plan['subject_size'] else image.copy()
    color = _border_color(subject, cfg.padding)
    canvas = Image.new(image.mode, tuple(plan['new_size']), color + (255,) if image.mode == 'RGBA' else color)
    # No mask: copying RGBA pixels must not blend the subject against the padding.
    canvas.paste(subject, tuple(plan['subject_box'][:2]))
    exact = subject_pixels_match(canvas, subject, plan['subject_box'])
    if not exact:
        raise RuntimeError('补边主体像素自检失败，未导出')
    return canvas, subject, {**plan, 'padding_color': '#%02x%02x%02x' % color, 'pixel_check': True}


class ImageWorkGate:
    """Bound full decode work and let exports precede queued size estimates."""
    def __init__(self):
        self._condition = threading.Condition()
        self._active = False
        self._exports = 0

    @property
    def export_waiting(self):
        with self._condition:
            return self._exports > 0

    @contextmanager
    def claim(self, *, export=False, checkpoint=lambda: None):
        acquired = False
        with self._condition:
            if export:
                self._exports += 1
            try:
                while self._active or (not export and self._exports):
                    checkpoint()
                    self._condition.wait(.05)
                checkpoint()
                self._active = acquired = True
            finally:
                if export:
                    self._exports -= 1
        try:
            yield
        finally:
            if acquired:
                with self._condition:
                    self._active = False
                    self._condition.notify_all()


WORK_GATE = ImageWorkGate()


def encoding_options(metadata: dict, cfg: SpecConfig, size):
    save = {k: v for k, v in metadata.items() if k != 'exif_object'}
    if not cfg.strip_private_metadata and 'exif_object' in metadata:
        # The cached source EXIF is immutable across concurrent configurations.
        exif = Image.Exif()
        exif.load(metadata['exif_object'].tobytes())
        exif[40962], exif[40963] = size
        save['exif'] = exif.tobytes()
    if cfg.format == 'JPEG':
        # Keep the verified 4:4:4 path. optimize=True overflowed on noisy images.
        save.update(quality=cfg.jpeg_quality, subsampling=0, optimize=False)
    else:
        save.update(compress_level=6)
    return save


def next_size_limit(canvas_size, encoded_size, cfg, limit):
    new_limit = max(16, cfg.min_short_edge, int(max(canvas_size) * min(.90, math.sqrt(cfg.max_bytes / encoded_size) * .94)))
    if new_limit >= limit:
        raise ValueError('在保持当前画质与最短边的条件下无法满足体积限制；请提高体积上限')
    return new_limit


def convert(path: Path, destination: Path, cfg: SpecConfig, checkpoint=lambda: None) -> dict:
    """Write only a caller-owned staging file. Caller publishes with no-replace."""
    checkpoint()
    image, metadata = decode(path, cfg)
    checkpoint()
    limit = cfg.max_long_edge
    try:
        for attempt in range(24):
            canvas, subject, record = prepare_canvas(image, cfg, limit)
            try:
                checkpoint()
                save = encoding_options(metadata, cfg, canvas.size)
                canvas.save(destination, format=cfg.format, **save)
                size = destination.stat().st_size
                checkpoint()
                if size < cfg.max_bytes:
                    png_check = None
                    with Image.open(destination) as reread:
                        reread.load()
                        if list(reread.size) != record['new_size']:
                            raise RuntimeError('保存后尺寸检查失败')
                        if cfg.format == 'PNG':
                            png_check = subject_pixels_match(reread, subject, record['subject_box'])
                            if not png_check:
                                raise RuntimeError('PNG 保存后回读像素自检失败，未导出')
                    return {**record, 'file_size': size, 'format': cfg.format,
                            'jpeg_quality': cfg.jpeg_quality if cfg.format == 'JPEG' else None,
                            'png_readback_check': png_check, 'privacy_removed': cfg.strip_private_metadata,
                            'size_reduction_passes': attempt}
                limit = next_size_limit(canvas.size, size, cfg, limit)
            finally:
                canvas.close()
                subject.close()
        raise ValueError('无法满足体积限制，请调整配置')
    finally:
        image.close()
