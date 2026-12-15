"""Owned scratch space and a conservative inventory of removable derivatives.

Only known temporary outputs and explicitly requested old thumbnails are removable.
Originals, the database, project records, and export destinations are never targets.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from app.config import get_cfg

_LOCK = threading.RLock()
_ACTIVE: set[Path] = set()


def scratch_root() -> Path:
    return get_cfg().out_dir / "temporary"


@contextmanager
def workspace(purpose: str = "decode"):
    """A task owns its directory until exit; crashes leave a recoverable PID receipt."""
    root = scratch_root()
    root.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=f"miying-{purpose}-", dir=root))
    with _LOCK:
        _ACTIVE.add(path)
    (path / ".owner.json").write_text(json.dumps({"pid": os.getpid(), "created": time.time()}))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        with _LOCK:
            _ACTIVE.discard(path)


def _alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True


def _owned_active(path: Path) -> bool:
    with _LOCK:
        if path in _ACTIVE:
            return True
    try:
        receipt = json.loads((path / ".owner.json").read_text())
        return _alive(receipt.get("pid", -1))
    except (OSError, ValueError, TypeError):
        # A just-created directory may not yet have its receipt.
        try:
            return time.time() - path.stat().st_mtime < 3600
        except OSError:
            return True


def _files(root: Path):
    if not root.is_dir() or root.is_symlink():
        return
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(current) / d).is_symlink()]
        for name in names:
            p = Path(current) / name
            if not p.is_symlink():
                try:
                    yield p, p.stat()
                except OSError:
                    pass


def usage(root: Path) -> dict:
    entries = list(_files(root))
    return {"bytes": sum(st.st_size for _, st in entries), "files": len(entries)}



def _proxy_in_use(path: Path) -> bool:
    match = re.match(r"^\.?([a-f0-9]{32})(?:_|-)", path.name)
    if not match:
        return False
    lock = path.parent / f".{match[1]}.lock"
    if not lock.is_file():
        return False
    if os.name == "nt":
        # Windows locks are checked by its MCP worker; preserve uncertain files.
        return True
    import fcntl
    try:
        with lock.open("r+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    except (BlockingIOError, OSError):
        return True

def recover_stale(*, max_age: float = 86400) -> dict:
    """Recover only our scratch dirs, and expired legacy candidate/MCP caches.

    This is safe on startup while another application process is alive: PID-owned
    active scratch directories are skipped. Downloads are deliberately excluded.
    """
    removed, size = 0, 0
    root = scratch_root()
    if root.is_dir() and not root.is_symlink():
        for p in root.iterdir():
            if p.is_dir() and not p.is_symlink() and p.name.startswith("miying-") and not _owned_active(p):
                info = usage(p)
                shutil.rmtree(p, ignore_errors=True)
                if not p.exists():
                    removed += info["files"]; size += info["bytes"]
    for relative in ("cand", "skim", "mcp/preview", "mcp/proxy"):
        for p, st in _files(get_cfg().out_dir / relative):
            # Old skim caches contain frame/sprite images and their metadata.
            # Preserve unrelated files even if someone placed them in this cache.
            if relative == "skim" and p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".json"}:
                continue
            if relative == "skim" and p.suffix.lower() == ".json":
                if p.name.startswith(".") or time.time() - st.st_mtime < max_age:
                    continue
                try:
                    p.unlink(); removed += 1; size += st.st_size
                except OSError:
                    pass
                continue
            if p.suffix in {".lock", ".json"}:
                continue
            if p.name.startswith(".") and not re.match(r"^\.[a-f0-9]{32}-.+\.part\.mp4$", p.name):
                continue
            if time.time() - st.st_mtime < max_age:
                continue
            # The MCP process uses a per-proxy advisory lock while transcoding.
            if relative == "mcp/proxy" and _proxy_in_use(p):
                continue
            try:
                p.unlink(); removed += 1; size += st.st_size
                sidecar = p.with_suffix(p.suffix + '.json')
                if sidecar.is_file() and not sidecar.is_symlink():
                    sidecar_size = sidecar.stat().st_size
                    sidecar.unlink(); removed += 1; size += sidecar_size
            except OSError:
                pass
    # Legacy cover-generation staging dirs were created before owned scratch.
    for p in get_cfg().thumbs_dir.glob(".miying-thumb-*"):
        if p.is_dir() and not p.is_symlink() and time.time() - p.stat().st_mtime > 86400:
            info = usage(p)
            shutil.rmtree(p, ignore_errors=True)
            if not p.exists():
                removed += info["files"]; size += info["bytes"]
    return {"removed_files": removed, "freed_bytes": size}


def _preview_partition() -> dict[str, list[tuple[Path, os.stat_result]]]:
    """Only unreferenced, recognizable generated filenames are old-cache targets."""
    from app import db
    protected = set()
    for row in db.connect().execute('SELECT asset_id,thumb_path FROM assets'):
        protected.update((row['asset_id'] + '.jpg', row['asset_id'] + '.jpeg'))
        if row['thumb_path']:
            protected.add(Path(row['thumb_path']).name)
    for row in db.connect().execute('SELECT cover_thumb FROM folders WHERE cover_thumb IS NOT NULL'):
        if row[0]:
            protected.add(Path(row[0]).name)
    for table in ('tags', 'suggestions'):
        for row in db.connect().execute(f'SELECT ref_images_json FROM {table}'):
            for item in db.jloads(row[0], []) or []:
                if isinstance(item, str):
                    protected.add(Path(item.removeprefix('file:')).name)
                elif isinstance(item, dict):
                    for field in ('file', 'path', 'name'):
                        if item.get(field):
                            protected.add(Path(str(item[field])).name)
                    if item.get('asset_id'):
                        protected.add(str(item['asset_id']) + '.jpg')
                    if item.get('type') == 'asset' and item.get('id'):
                        protected.add(str(item['id']) + '.jpg')
    result = {'saved_previews': [], 'legacy_covers': [], 'preview_other': []}
    root = get_cfg().thumbs_dir
    for path, state in _files(root):
        if path.name in protected:
            category = 'saved_previews'
        elif (path.parent == root and re.fullmatch(r'a[a-f0-9]{16}\.jpe?g', path.name)
                and time.time() - state.st_mtime >= 86400):
            category = 'legacy_covers'
        else:
            category = 'preview_other'
        result[category].append((path, state))
    return result


def _temporary_removable() -> list[tuple[Path, os.stat_result]]:
    """Read-only estimate for the same explicitly requested cleanup scope."""
    found = []
    root = scratch_root()
    if root.is_dir() and not root.is_symlink():
        for path in root.iterdir():
            if path.is_dir() and not path.is_symlink() and path.name.startswith('miying-') and not _owned_active(path):
                found.extend(_files(path))
    for relative in ('cand', 'skim', 'mcp/preview', 'mcp/proxy'):
        for path, state in _files(get_cfg().out_dir / relative):
            if relative == 'skim':
                if path.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp', '.json'}:
                    continue
                if path.suffix.lower() == '.json' and not path.name.startswith('.'):
                    found.append((path, state)); continue
            if path.suffix in {'.lock', '.json'}:
                continue
            if path.name.startswith('.') and not re.match(r'^\.[a-f0-9]{32}-.+\.part\.mp4$', path.name):
                continue
            if relative == 'mcp/proxy' and _proxy_in_use(path):
                continue
            found.append((path, state))
            sidecar = path.with_suffix(path.suffix + '.json')
            if sidecar.is_file() and not sidecar.is_symlink():
                try:
                    found.append((sidecar, sidecar.stat()))
                except OSError:
                    pass
    for path in get_cfg().thumbs_dir.glob('.miying-thumb-*'):
        try:
            if path.is_dir() and not path.is_symlink() and time.time() - path.stat().st_mtime > 86400:
                found.extend(_files(path))
        except OSError:
            pass
    return list({path: (path, state) for path, state in found}.values())


def _totals(entries) -> dict:
    return {'files': len(entries), 'bytes': sum(state.st_size for _, state in entries)}


def inventory() -> dict:
    cfg = get_cfg()
    partition = _preview_partition()
    items = [{
        'id': key, 'label': label, 'path': str(cfg.thumbs_dir), 'note': note,
        **_totals(partition[key]), 'removable_files': len(partition[key]) if key == 'legacy_covers' else 0,
        'protected': key != 'legacy_covers',
    } for key, label, note in (
        ('saved_previews', '已保存预览图', '素材、文件夹和参考图仍在使用；清理旧缓存不会删除'),
        ('legacy_covers', '可清理旧预览缓存', '超过一天、名称可确认为生成图片且没有任何资料库引用'),
        ('preview_other', '其他预览文件', '新近生成或用途尚不能确认的文件，保留'),
    )]
    groups = [
        ('temporary', '任务临时文件', scratch_root(), '任务结束自动回收；进行中的任务保留'),
        ('candidates', '旧候选画面', cfg.out_dir / 'cand', '旧版候选图；可清理过期残留'),
        ('legacy_skim', '旧扫视缓存', cfg.out_dir / 'skim', '旧版扫视小图与索引；临时扫视不再持久保存'),
        ('mcp_preview', 'AI 客户端旧预览', cfg.out_dir / 'mcp/preview', '旧版临时预览；新预览直接返回画面'),
        ('mcp_proxy', '明确请求的代理文件', cfg.out_dir / 'mcp/proxy', '只在明确请求后生成；使用中的代理保留'),
    ]
    items.extend({'id': key, 'label': label, 'path': str(path), 'note': note, **usage(path)}
                 for key, label, path, note in groups)
    from app.media.previews import cache_info
    return {'categories': items, 'total_bytes': sum(x['bytes'] for x in items),
            'cleanup': {'legacy_covers': _totals(partition['legacy_covers']), 'temporary': _totals(_temporary_removable())},
            'preview_memory': cache_info(), 'browse_thumbnails_saved': '手动保存或明确启用保存的目录',
            'offline_thumbnails_optional': True, 'automatic_proxy': False}


def cleanup_legacy_covers() -> dict:
    """Remove only verified orphan cache images; saved pictures and references stay."""
    from app import db
    removed = size = 0
    with db._WRITE_LOCK:
        active = db.connect().execute(
            "SELECT 1 FROM tasks WHERE kind IN ('thumb_gen','preview_compress','preview_tree') "
            "AND status IN ('pending','running','paused','cancelling') LIMIT 1").fetchone()
        if active:
            raise RuntimeError('预览图任务尚未结束，请先完成或取消，再清理旧缓存')
        for path, state in _preview_partition()['legacy_covers']:
            try:
                current = path.stat()
                if (current.st_ino, current.st_size, current.st_mtime_ns) != (state.st_ino, state.st_size, state.st_mtime_ns):
                    continue
                path.unlink(); removed += 1; size += state.st_size
            except OSError:
                continue
    return {'removed_files': removed, 'freed_bytes': size, 'saved_previews_preserved': True}
