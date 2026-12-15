"""Bounded folder sampling with stable source references; never register a tree."""
from __future__ import annotations
import os
from itertools import islice
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from app import db
from app.core import assets, files, folders, ids, osplat
from app.media import cancellation, metadata, previews

MAX_ENTRIES, MAX_DIRECTORIES, MAX_DEPTH = 512, 64, 32
MAX_CANDIDATES = 12
SAMPLERS = threading.BoundedSemaphore(2)
_LOCK = threading.Lock()


@dataclass
class SampleResult:
    paths: list[Path]
    limited: bool = False
    unreadable: bool = False


class FolderPreviewUnavailable(ValueError):
    def __init__(self, state: str, message: str):
        self.state = state
        super().__init__(message)


_SAMPLES: OrderedDict[tuple, tuple[float, SampleResult]] = OrderedDict()


def _choice_key(folder: Path, info: dict) -> str:
    rel = folder.relative_to(Path(info['mount'])).as_posix()
    return 'folder_preview_source:' + ids.folder_id(info['volume_id'], '' if rel == '.' else rel)


def _chosen_source(folder: Path, info: dict) -> Path | None:
    row = db.connect().execute('SELECT value FROM app_state WHERE key=?', (_choice_key(folder, info),)).fetchone()
    if not row or not row['value']:
        return None
    relative = Path(row['value'])
    if relative.is_absolute() or '..' in relative.parts:
        return None
    src = Path(info['mount']) / relative
    if src.is_relative_to(folder) and src.is_file() and not src.is_symlink() and _visible(src, info):
        return src
    return None


def _remember_source(folder: Path, info: dict, src: Path):
    key = _choice_key(folder, info)
    relative = src.relative_to(Path(info['mount'])).as_posix()
    db.write(lambda conn: conn.execute(
        'INSERT INTO app_state(key,value,updated_at) VALUES(?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at '
        'WHERE app_state.value<>excluded.value', (key, relative, db.now())))


def _visible(path: Path, info: dict) -> bool:
    rel = path.relative_to(Path(info['mount'])).as_posix()
    return not folders.is_hidden_path(info['volume_id'], '' if rel == '.' else rel)


def _known_samples(folder: Path, info: dict) -> list[Path]:
    """Read a few existing descendant references without registering a tree."""
    from app.core.path_scope import descendant_pattern
    rel = folder.relative_to(Path(info['mount'])).as_posix()
    rel = '' if rel == '.' else rel
    rows = db.connect().execute(
        "SELECT rel_path FROM assets WHERE volume_id=? AND rel_path LIKE ? ESCAPE '\\' "
        "AND kind IN ('photo','timelapse','video','film','raw','red') LIMIT 12",
        (info['volume_id'], descendant_pattern(rel) if rel else '%'),
    ).fetchall()
    result = []
    for row in rows:
        cancellation.checkpoint()
        p = Path(info['mount']) / row[0]
        if p.is_file() and not p.is_symlink() and _visible(p, info):
            result.append(p)
    return result


def _sample_tree(folder: Path, info: dict) -> SampleResult:
    """Follow deep narrow trees, but bound total work even at a disk root.

    Depth-first traversal reaches deeply nested pictures without exhausting a
    shallow breadth-first directory budget. It never follows links or libraries.
    A budget stop is not evidence that the whole folder is empty.
    """
    rel = folder.relative_to(Path(info['mount'])).as_posix()
    root_entry = rel == '.' or folder == Path.home()
    entry_limit, directory_limit = (64, 8) if root_entry else (MAX_ENTRIES, MAX_DIRECTORIES)
    deadline = time.monotonic() + 2.0
    key = (info['volume_id'], metadata.source_revision(folder))
    with _LOCK:
        hit = _SAMPLES.get(key)
        if hit and time.monotonic() - hit[0] < (previews.TTL if hit[1].paths else 5):
            if all(p.is_file() and _visible(p, info) for p in hit[1].paths):
                _SAMPLES.move_to_end(key)
                return hit[1]
    stack, found = [(folder, 0)], []
    inspected = walked = 0
    limited = unreadable = False
    while stack and walked < directory_limit and inspected < entry_limit and time.monotonic() < deadline:
        current, depth = stack.pop()
        cancellation.checkpoint()
        if not _visible(current, info):
            continue
        walked += 1
        children = []
        try:
            with os.scandir(current) as rows:
                for entry in islice(rows, entry_limit - inspected):
                    inspected += 1
                    cancellation.checkpoint()
                    if time.monotonic() >= deadline:
                        limited = True
                        break
                    try:
                        if osplat.should_skip_name(entry.name) or entry.is_symlink():
                            continue
                        path = current / entry.name
                        if entry.is_file(follow_symlinks=False) and files.is_media(path):
                            if _visible(path, info):
                                found.append(path)
                        elif entry.is_dir(follow_symlinks=False) and not files.is_ignored_library(entry.name):
                            if depth < MAX_DEPTH:
                                children.append(path)
                            else:
                                limited = True
                    except OSError:
                        unreadable = True
        except OSError:
            unreadable = True
        # Avoid breadth-first starvation in common date/project/shot hierarchies.
        stack.extend((p, depth + 1) for p in sorted(children, reverse=True))
    limited = limited or bool(stack) or inspected >= entry_limit or time.monotonic() >= deadline
    # Try ordinary pictures first; corrupt/unsupported early files must not hide
    # a usable descendant. A successful source is persisted separately below.
    found.sort(key=lambda p: (0 if files.kind_of(p) == 'photo' else
                             2 if files.kind_of(p) in {'raw', 'red'} else 1,
                             p.relative_to(folder).as_posix().casefold()))
    result = SampleResult(found[:MAX_CANDIDATES], limited or len(found) > MAX_CANDIDATES, unreadable)
    with _LOCK:
        _SAMPLES[key] = (time.monotonic(), result)
        while len(_SAMPLES) > 128:
            _SAMPLES.popitem(last=False)
    return result


def samples(folder: Path, info: dict) -> list[Path]:
    return _known_samples(folder, info) or _sample_tree(folder, info).paths


def render(folder: Path, info: dict, *, px: int, session_id: str, event: threading.Event):
    from app.media import saved_previews
    rel = folder.relative_to(Path(info['mount'])).as_posix()
    rel = '' if rel == '.' else rel
    registered = folders.get_by_path(info['volume_id'], rel)
    if registered:
        name, aid = saved_previews.select(registered)
        if name:
            candidate = assets.get(aid) if aid else None
            saved = saved_previews.read(candidate or {'asset_id': '', 'thumb_path': name})
            if saved: return saved
    errors = []
    sampled = None
    with cancellation.scope(event):
        chosen = _chosen_source(folder, info)
        seen = set()
        def candidates():
            nonlocal sampled
            if chosen:
                yield chosen
            yield from _known_samples(folder, info)
            # Only walk if remembered/registered sources failed to display.
            sampled = _sample_tree(folder, info)
            yield from sampled.paths
        for src in candidates():
            cancellation.checkpoint()
            if src in seen:
                continue
            seen.add(src)
            rel = src.relative_to(Path(info['mount'])).as_posix()
            row = db.connect().execute('SELECT asset_id FROM assets WHERE volume_id=? AND rel_path=? LIMIT 1',
                                       (info['volume_id'], rel)).fetchone()
            asset = assets.get(row[0]) if row else None
            if not asset:
                asset = {'asset_id': ids.asset_id(info['volume_id'], rel), 'volume_id': info['volume_id'],
                         'rel_path': rel, 'kind': files.kind_of(src), 'facts': {}, 'lut': None}
            try:
                result = previews.render(asset, src, px=px, session_id=session_id, event=event, apply_lut=True)
                _remember_source(folder, info, src)
                return result
            except (ValueError, OSError, RuntimeError) as exc:
                cancellation.checkpoint()
                errors.append(str(exc))
    if errors:
        raise FolderPreviewUnavailable('unavailable', '找到的画面暂时无法显示；可打开文件夹查看')
    if sampled and sampled.limited:
        raise FolderPreviewUnavailable('limited', '暂未找到预览；可打开子文件夹继续浏览')
    if sampled and sampled.unreadable:
        raise FolderPreviewUnavailable('unavailable', '暂时无法读取此文件夹；请检查访问权限或硬盘连接')
    raise FolderPreviewUnavailable('empty', '此文件夹及已检查的子文件夹中暂无可用画面')
