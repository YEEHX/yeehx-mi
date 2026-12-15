#!/usr/bin/env python3
"""用 uv 统一重建运行、可选和开发依赖的跨平台哈希锁。"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
LOCKS = (
    ("requirements-runtime.txt", "requirements.lock.txt", ("requirements-runtime.txt",)),
    (
        "requirements-dev.txt",
        "requirements-dev.lock.txt",
        ("requirements-runtime.txt", "requirements-dev.txt"),
    ),
    ("requirements-optional.txt", "requirements-optional.lock.txt", ("requirements-optional.txt",)),
)
COMPILE_COMMAND = "python3 release/lock_requirements.py"


def _source_digest(names: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    for name in names:
        digest.update((APP / name).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def main() -> int:
    uv = shutil.which("uv")
    if not uv:
        print("缺少 uv：请先按 https://docs.astral.sh/uv/ 安装，再重建依赖锁。", file=sys.stderr)
        return 1
    for source, output, digest_sources in LOCKS:
        subprocess.run(
            [
                uv,
                "pip",
                "compile",
                str(APP / source),
                "--universal",
                "--python-version",
                "3.10",
                "--generate-hashes",
                "--quiet",
                "--custom-compile-command",
                COMPILE_COMMAND,
                "-o",
                str(APP / output),
            ],
            cwd=ROOT,
            check=True,
        )
        path = APP / output
        lines = path.read_text(encoding="utf-8").splitlines()
        marker = f"# source-sha256: {_source_digest(digest_sources)}"
        insert_at = 2 if len(lines) >= 2 else len(lines)
        lines.insert(insert_at, marker)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"✓ {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
