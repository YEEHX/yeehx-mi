"""SQLite 在线备份。

不要在应用运行时直接复制 ``miying.sqlite``：WAL 模式下，最近提交的数据可能仍在
``-wal`` 文件里。这里使用 SQLite 自带 backup API 取得同一时点的一致快照，且写入
临时文件、完整性检查通过后才原子替换目标文件。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


@dataclass(frozen=True)
class BackupResult:
    path: Path
    size: int
    created_at: float
    quick_check: str


def _readonly_uri(path: Path) -> str:
    # quote 保留路径分隔符和 Windows 盘符；空格、#、? 等必须编码。
    return f"file:{quote(path.resolve().as_posix(), safe='/:')}?mode=ro"


def verify_backup(path: str | Path) -> str:
    """运行 SQLite quick_check；正常返回 ``"ok"``，异常直接抛出。"""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(target)
    with closing(sqlite3.connect(_readonly_uri(target), uri=True, timeout=30)) as conn, conn:
        row = conn.execute("PRAGMA quick_check").fetchone()
    result = str(row[0] if row else "")
    if result.lower() != "ok":
        raise sqlite3.DatabaseError(f"备份完整性检查失败：{result or '无结果'}")
    return result


def online_backup(
    source: str | Path,
    destination: str | Path,
    *,
    overwrite: bool = False,
) -> BackupResult:
    """把运行中的 SQLite（包括 WAL 已提交内容）安全快照到 ``destination``。

    目标默认不得存在，避免误覆盖用户备份。指定 ``overwrite=True`` 时也只会在新快照
    完整性检查通过后原子替换旧目标。
    """
    source_path = Path(source).resolve()
    destination_path = Path(destination).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    if source_path == destination_path:
        raise ValueError("备份目标不能与源数据库相同")
    if destination_path.exists() and not overwrite:
        raise FileExistsError(destination_path)

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination_path.with_name(
        f".{destination_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    try:
        # SQLite 创建文件前先用 0600 占位，避免受宽松 umask 影响。
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(_readonly_uri(source_path), uri=True, timeout=60)) as src, src:
            src.execute("PRAGMA busy_timeout=60000")
            with closing(sqlite3.connect(str(tmp), timeout=60)) as dst, dst:
                src.backup(dst, pages=1024, sleep=0.05)
                dst.commit()
        check = verify_backup(tmp)
        os.replace(tmp, destination_path)
        try:
            destination_path.chmod(0o600)
        except OSError:
            pass
        return BackupResult(
            path=destination_path,
            size=destination_path.stat().st_size,
            created_at=time.time(),
            quick_check=check,
        )
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def timestamped_backup(
    source: str | Path,
    backup_dir: str | Path,
    *,
    prefix: str = "miying-metadata",
) -> BackupResult:
    """在指定目录创建带 UTC 时间戳的、不覆盖旧文件的数据库快照。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(backup_dir)
    target = directory / f"{prefix}-{stamp}.sqlite"
    if target.exists():
        target = directory / f"{prefix}-{stamp}-{time.time_ns()}.sqlite"
    return online_backup(source, target)
