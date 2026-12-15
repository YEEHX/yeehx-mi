"""No-overwrite publication for locally generated, caller-owned image copies."""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

from app.export.exporter import _publish_file

_LOCK = threading.Lock()
_RESERVED: set[str] = set()


def publish_copy(source: Path, destination: Path, producer, prepared, checkpoint=lambda: None):
    """Encode once, reserve a name, journal before publication, never replace a file.

    _publish_file is the existing cross-filesystem, no-replace primitive. It also
    handles exFAT and intentionally fails on filesystems without this guarantee.
    """
    fd, name = tempfile.mkstemp(prefix='.miying-reference-', suffix=destination.suffix, dir=destination.parent)
    os.close(fd)
    staging = Path(name)
    try:
        result = producer(staging)
        with staging.open('r+b') as handle:
            os.fsync(handle.fileno())
        for i in range(100_000):
            checkpoint()
            candidate = destination if i == 0 else destination.with_name(f'{destination.stem}_{i}{destination.suffix}')
            key = str(candidate.resolve(strict=False))
            with _LOCK:
                if key in _RESERVED or os.path.lexists(candidate) or key == str(source.resolve()):
                    continue
                _RESERVED.add(key)
            try:
                prepared(candidate, staging, result)
                checkpoint()
                try:
                    _publish_file(staging, candidate)
                except FileExistsError:
                    continue
                return candidate, result
            finally:
                with _LOCK:
                    _RESERVED.discard(key)
        raise RuntimeError('无法取得未占用的输出文件名')
    finally:
        staging.unlink(missing_ok=True)
