"""Read-only, conservative DJI sidecar discovery. No deletion in this module."""
from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path

from app.core import osplat

PACKAGES = {'.fcpbundle', '.photoslibrary', '.photolibrary', '.lrlibrary', '.lrdata', '.app', '.bundle'}
MAX_CANDIDATES = 10000


def signature(path: Path) -> list[int]:
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise ValueError('不是普通文件，已保留')
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def directory_identity(path: Path) -> list[int]:
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode):
        raise ValueError('文件夹已变化或不可访问')
    return [s.st_dev, s.st_ino]


def parent_chain(root: Path, parent: Path) -> list[dict]:
    """Remember intermediate folders too, including a moved-back leaf folder."""
    paths = [parent, *parent.parents]
    return [{'path': str(p), 'identity': directory_identity(p)}
            for p in paths[:paths.index(root) + 1]]


def validate_parent_chain(doc: dict, row: dict) -> Path:
    root, path = checked_path(doc['folder']), checked_path(row['path'])
    if root not in path.parents or directory_identity(root) != doc['root_identity']:
        raise ValueError('扫描根目录已变化，已保留')
    if directory_identity(path.parent) != row['parent_identity']:
        raise ValueError('扫描后父目录已变化，已保留，请重新扫描')
    if row.get('parent_chain') and parent_chain(root, path.parent) != row['parent_chain']:
        raise ValueError('扫描后上级文件夹已变化，已保留，请重新扫描')
    return path


def checked_path(value: str | Path) -> Path:
    path = Path(os.path.abspath(Path(value).expanduser()))
    # lstat before resolving: a selected link, or a replaced parent, is never followed.
    for part in [*reversed(path.parents), path]:
        if part.is_symlink():
            raise ValueError('不跟随文件或文件夹符号链接')
        if part.suffix.lower() in PACKAGES:
            raise ValueError('不进入应用或照片、剪辑资料库包')
    allowed = [p.resolve() for p in osplat.allowed_browse_roots()]
    denied = [p.resolve() for p in osplat.denied_browse_roots()]
    if any(path == p or p in path.parents for p in denied) or not any(path == p or p in path.parents for p in allowed):
        raise ValueError('路径不在允许的素材目录内')
    return path


def is_movie(path: Path) -> bool:
    try:
        signature(path)
        with path.open('rb') as stream:
            head = stream.read(32)
        return head[4:8] in {b'ftyp', b'wide', b'mdat', b'moov'}
    except (ValueError, OSError):
        return False


def inspect_folder(folder: str, recursive: bool = False) -> dict:
    root = checked_path(folder)
    root_identity = directory_identity(root)
    rows, errors = [], []
    def failed(exc):
        errors.append({'path': str(exc.filename), 'error': str(exc.strerror)})
    for current, dirs, files in os.walk(root, followlinks=False, onerror=failed):
        base = Path(current)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not (base / d).is_symlink()
                         and Path(d).suffix.lower() not in PACKAGES) if recursive else []
        video_names: dict[str, list[Path]] = {}
        for name in files:
            if Path(name).suffix.lower() in {'.mp4', '.mov'}:
                video_names.setdefault(Path(name).stem.casefold(), []).append(base / name)
        for name in sorted(files):
            path = base / name
            if name.startswith('.') or path.suffix.lower() not in {'.lrf', '.m4a'}:
                continue
            row = {'item_key': uuid.uuid4().hex, 'path': str(path), 'name': name,
                   'kind': path.suffix[1:].upper(), 'selected': False, 'eligible': False,
                   'status': 'retained', 'size': 0, 'original_video': '', 'reason': ''}
            try:
                checked_path(path)
                row.update(signature=signature(path), parent_identity=directory_identity(base),
                           parent_chain=parent_chain(root, base))
                row['size'] = row['signature'][2]
                if path.suffix.lower() == '.m4a':
                    row.update(eligible=True, reason='可能是独立录音，默认保留；试听并确认后才勾选')
                else:
                    matches = video_names.get(path.stem.casefold(), [])
                    if len(matches) == 1 and name.upper().startswith('DJI_') and is_movie(path) and is_movie(matches[0]):
                        original = checked_path(matches[0])
                        row.update(eligible=True, selected=True, status='ready', original_video=str(original),
                                   original_signature=signature(original), reason='同目录存在唯一同名DJI原视频；请核对后清理')
                    else:
                        row['reason'] = '缺少可核对的唯一DJI原视频，默认保留'
            except (ValueError, OSError) as exc:
                row['reason'] = str(exc)
            rows.append(row)
            if len(rows) >= MAX_CANDIDATES:
                errors.append({'path': str(root), 'error': '已达到10000项上限，请分文件夹扫描'})
                return {'folder': str(root), 'root_identity': root_identity, 'rows': rows, 'errors': errors, 'truncated': True}
    return {'folder': str(root), 'root_identity': root_identity, 'rows': rows, 'errors': errors, 'truncated': False}


def validate_row(doc: dict, row: dict) -> Path:
    path = validate_parent_chain(doc, row)
    if signature(path) != row['signature']:
        raise ValueError('扫描后文件或父目录已变化，已保留，请重新扫描')
    if not row.get('eligible') or path.suffix.lower() not in {'.lrf', '.m4a'}:
        raise ValueError('该文件不在可清理清单中')
    if row.get('original_video'):
        original = checked_path(row['original_video'])
        if signature(original) != row['original_signature']:
            raise ValueError('关联原视频已变化或离线，辅助文件已保留')
    return path
