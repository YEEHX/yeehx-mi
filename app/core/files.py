"""文件分类与指纹（纯逻辑，从 phase0 assets.py 移植精简）。

把一个文件夹里的文件归并成"素材(asset)"：
- Final Cut/Photos/Lightroom 资料库包完全忽略，不递归、不登记。
- RAW+JPG 同名 → 只登记 JPG，RAW 不入库、不随导出复制。
- 同前缀连号图 ≥ timelapse_min_frames → 只登记中间主代表帧，不登记整组。
- 视频每条 1 素材；"成片/交付"类文件夹标 film。
- .r3d(RED) 登记为素材；准备封面时先尝试 ffmpeg，失败时跳过不阻塞。
"""
from __future__ import annotations
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

RAW_EXT = {".arw", ".nef", ".dng", ".cr2", ".cr3", ".raf", ".orf", ".rw2", ".raw", ".pef", ".srw"}
JPG_EXT = {".jpg", ".jpeg"}
IMG_OTHER = {".png", ".tif", ".tiff", ".heic", ".heif", ".webp", ".gif", ".bmp"}
VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mxf", ".mkv"}
RED_EXT = {".r3d"}
CAPTURE_SIDECAR_EXT = {".srt"}
CAPTURE_SIDECAR_FINGERPRINT_VERSION = "srt-v1"
IGNORED_LIBRARY_EXT = {".fcpbundle", ".aplibrary", ".photoslibrary", ".lrlibrary", ".lrdata"}
SKIP_EXT = {".docx", ".pdf", ".txt", ".xml", ".fcpxml", ".aae", ".lrcat", ".plist", ".ds_store",
            ".json", ".md", ".csv", ".cube", ".srt", ".log", ".ini", ".lnk"}
MEDIA_EXT = RAW_EXT | JPG_EXT | IMG_OTHER | VIDEO_EXT | RED_EXT
THUMBABLE_KINDS = {"photo", "video", "film", "timelapse", "raw", "red"}
MISSING_THUMB_BLOCKING_KINDS = {"photo", "video", "film", "timelapse", "raw"}
IMAGE_KINDS = frozenset({"photo", "raw", "timelapse"})
VIDEO_KINDS = frozenset({"video", "film", "red"})

_DATE_RE = re.compile(r"^[\s\-_]*(?:\d{8}|\d{6}|\d{4}[-._]\d{1,2}[-._]\d{1,2})[\s\-_]*")
_PREFIX_RE = re.compile(r"^(.*?)(\d+)$")
_CJK_RE = re.compile(r"[一-鿿]+")
_FN_DATE_RE = re.compile(r"(?:^|[^0-9])(\d{8}|\d{6})(?:[^0-9]|$)")


def is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXT


@dataclass
class DirectorySnapshot:
    folder: Path
    files: list[Path]
    directories: list[Path]
    stats: dict[Path, os.stat_result]
    companions: dict[tuple[str, str], list[Path]]


def directory_snapshot(folder: Path) -> DirectorySnapshot:
    """One short-lived scan. Never cache directory mtime: file edits need not change it."""
    folder = Path(folder)
    snapshot = DirectorySnapshot(folder, [], [], {}, {})
    with os.scandir(folder) as entries:
        for entry in entries:
            path = folder / entry.name
            try:
                if entry.is_symlink():
                    # Browsing has always shown directory links. Media links
                    # remain excluded from registration, as in the scanner.
                    if entry.is_dir():
                        snapshot.directories.append(path)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    snapshot.directories.append(path)
                elif entry.is_file(follow_symlinks=False):
                    snapshot.files.append(path)
                    if is_media(path) or path.suffix.lower() in CAPTURE_SIDECAR_EXT:
                        snapshot.stats[path] = entry.stat(follow_symlinks=False)
                    if path.suffix.lower() in CAPTURE_SIDECAR_EXT:
                        snapshot.companions.setdefault(
                            (path.stem.casefold(), path.suffix.lower()), [],
                        ).append(path)
            except OSError:
                continue
    return snapshot


def find_companion(path: Path, suffixes: set[str] | None = None,
                   *, snapshot: DirectorySnapshot | None = None) -> Path | None:
    """Find a same-stem capture sidecar without assuming filesystem case rules."""
    path = Path(path)
    wanted = {s.lower() for s in (suffixes or CAPTURE_SIDECAR_EXT)}
    if snapshot is not None and path.parent == snapshot.folder:
        for suffix in sorted(wanted):
            candidates = snapshot.companions.get((path.stem.casefold(), suffix), [])
            for spelling in (suffix, suffix.upper()):
                exact = path.with_suffix(spelling)
                if exact in candidates:
                    return exact
            if candidates:
                return sorted(candidates)[0]
        return None
    for suffix in wanted:
        for spelling in (suffix, suffix.upper()):
            candidate = path.with_suffix(spelling)
            if candidate.is_file():
                return candidate
    try:
        stem = path.stem.casefold()
        for candidate in path.parent.iterdir():
            if (candidate.is_file() and candidate.stem.casefold() == stem
                    and candidate.suffix.lower() in wanted):
                return candidate
    except OSError:
        pass
    return None


def is_ignored_library(path: Path | str) -> bool:
    """Final Cut/Photos/Lightroom libraries are containers, not media assets."""
    return Path(path).suffix.lower() in IGNORED_LIBRARY_EXT


def filename_desc(stem: str) -> str | None:
    runs = _CJK_RE.findall(stem or "")
    if not runs:
        return None
    desc = "".join(runs)
    return desc if len(desc) >= 2 else None


def filename_date(stem: str) -> str | None:
    m = _FN_DATE_RE.search(stem or "")
    return m.group(1) if m else None


def clean_folder_name(name: str) -> str:
    s = _DATE_RE.sub("", name).strip(" -_")
    s = re.sub(r"^20\d{2}[\-_]?", "", s).strip(" -_")
    return s


def kind_of(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in IGNORED_LIBRARY_EXT:
        return "ignored_library"
    if ext in RED_EXT:
        return "red"
    if ext in VIDEO_EXT:
        return "video"
    if ext in RAW_EXT:
        return "raw"
    if ext in JPG_EXT or ext in IMG_OTHER:
        return "photo"
    return "other"


def content_id_ex(path: Path, chunk: int = 8 * 1024 * 1024) -> tuple[str, str]:
    """抽样候选指纹，不证明两个文件完全相同。自动接管必须另行核验完整摘要。
    返回 (指纹, 错误原因)——2-2：权限/占用算不出时不再静默，错误原因交给调用方留痕。"""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return "", f"无法读取文件信息: {exc.strerror or exc}"
    try:
        import blake3
        h = blake3.blake3()
    except ImportError:
        h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            h.update(f.read(chunk))
            if size > chunk:
                # 8–16 MB files used to ignore their entire remaining tail.
                f.seek(max(chunk, size - chunk))
                h.update(f.read(chunk))
        h.update(str(size).encode())
    except OSError as exc:
        return "", f"读取失败: {exc.strerror or exc}"
    return h.hexdigest()[:24], ""


def full_content_id_ex(path: Path, chunk: int = 1024 * 1024) -> tuple[str, str]:
    """Versioned full-file SHA-256, rejecting files modified while being read."""
    try:
        before = path.stat()
        h = hashlib.sha256()
        with path.open("rb") as source:
            while block := source.read(chunk):
                h.update(block)
        after = path.stat()
        version = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if version(before) != version(after):
            return "", "计算完整摘要时原文件发生变化"
        return "sha256:" + h.hexdigest(), ""
    except OSError as exc:
        return "", f"完整摘要读取失败: {exc.strerror or exc}"


def _alpha_prefix(stem: str) -> str | None:
    m = _PREFIX_RE.match(stem)
    return m.group(1) if m else None


def classify(folder: Path, files: list[Path], cfg) -> list[dict]:
    """把一个文件夹的文件列表归并成素材描述符列表。
    每个描述符：{primary: Path, kind, files: [Path], extra: {}}。
    ``files`` 只包含实际入库/导出的主文件，不暗示会复制配对 RAW 或延时整组。
    不读画面、不算内容指纹（轻），那些留给后续封面准备与打标阶段。
    """
    images_raw: dict[str, Path] = {}
    images_jpg: dict[str, Path] = {}
    images_other: list[Path] = []
    videos: list[Path] = []
    out: list[dict] = []

    is_film_folder = any(
        k.lower() in str(folder).lower() for k in (cfg.film_folder_keywords or [])
    )

    for f in files:
        ext = f.suffix.lower()
        if ext in IGNORED_LIBRARY_EXT:
            continue
        elif ext in RED_EXT:
            out.append({"primary": f, "kind": "red", "files": [f],
                        "extra": {"note": "RED .r3d 需 RED SDK 解码"}})
        elif ext in VIDEO_EXT:
            videos.append(f)
        elif ext in RAW_EXT:
            images_raw[f.stem] = f
        elif ext in JPG_EXT:
            images_jpg[f.stem] = f
        elif ext in IMG_OTHER:
            images_other.append(f)
        # SKIP_EXT 及未知：忽略

    for v in videos:
        out.append({"primary": v, "kind": "film" if is_film_folder else "video",
                    "files": [v], "extra": {}})

    paired_jpg: set[str] = set()
    photo_files: list[Path] = []
    for stem, raw in images_raw.items():
        if stem in images_jpg:
            # 配对 RAW 只说明 JPG 的来源；入库和“复制原素材”都只指向 JPG。
            photo_files.append(images_jpg[stem])
            paired_jpg.add(stem)
        else:
            photo_files.append(raw)
    for stem, jpg in images_jpg.items():
        if stem not in paired_jpg:
            photo_files.append(jpg)
    for other in images_other:
        photo_files.append(other)

    groups: dict[str, list[Path]] = {}
    singles: list[Path] = []
    for primary in photo_files:
        pref = _alpha_prefix(primary.stem)
        if pref is not None:
            groups.setdefault(pref, []).append(primary)
        else:
            singles.append(primary)

    for pref, items in groups.items():
        if len(items) >= cfg.timelapse_min_frames:
            items_sorted = sorted(items, key=lambda x: x.name)
            mid = items_sorted[len(items_sorted) // 2]
            out.append({"primary": mid, "kind": "timelapse",
                        "files": [mid],
                        "extra": {"frame_count": len(items_sorted),
                                  "first": items_sorted[0].name,
                                  "last": items_sorted[-1].name,
                                  "representation": "middle_frame_only"}})
        else:
            singles.extend(items)

    for primary in singles:
        kind = "raw" if primary.suffix.lower() in RAW_EXT else "photo"
        out.append({"primary": primary, "kind": kind, "files": [primary], "extra": {}})
    return out


def folder_fingerprint(files: list[Path], *, snapshot: DirectorySnapshot | None = None) -> str:
    """文件夹指纹：主素材及同名拍摄 sidecar 的大小/时间聚合。"""
    fingerprint_files = list(files)
    seen = {str(path) for path in fingerprint_files}
    sidecar_paths: set[str] = set()
    snapshots = {snapshot.folder: snapshot} if snapshot is not None else {}
    for path in files:
        if path.suffix.lower() not in VIDEO_EXT:
            continue
        if path.parent not in snapshots:
            try:
                snapshots[path.parent] = directory_snapshot(path.parent)
            except OSError:
                snapshots[path.parent] = DirectorySnapshot(path.parent, [], [], {}, {})
        sidecar = find_companion(path, snapshot=snapshots[path.parent])
        if sidecar is not None and str(sidecar) not in seen:
            fingerprint_files.append(sidecar)
            seen.add(str(sidecar))
            sidecar_paths.add(str(sidecar))
    h = hashlib.sha1()
    h.update(str(len(fingerprint_files)).encode())
    if len(fingerprint_files) > len(files):
        h.update(CAPTURE_SIDECAR_FINGERPRINT_VERSION.encode())
    h.update(b"per-file-mtime-ns-v2")
    for f in sorted(fingerprint_files, key=lambda p: p.name):
        try:
            snap = snapshots.get(f.parent)
            st = snap.stats.get(f) if snap else None
            if st is None:
                st = f.stat()
            h.update(f"{f.name}|{st.st_size}|{st.st_mtime_ns}".encode())
        except OSError:
            continue
    return h.hexdigest()[:16]
