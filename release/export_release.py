#!/usr/bin/env python3
"""觅影发布导出：从开发仓生成干净的公开副本 + 安检 + zip。

原则（2026-07-03 拍板）：
- 开发仓 = 唯一真相源，永不动它；公开版是每次一键导出的**产物**，不是长期分叉
- 公开仓从零历史开始（不做 git 历史手术，规避一切历史泄漏）
- 你的数据（app/out/ 5.8G）任何情况都不进发布包

用法（在仓库根目录）：
    python3 release/export_release.py              # 导出 + 安检 + zip
    python3 release/export_release.py --init-repo  # 额外在导出目录 git init + 首次提交

产物：release/dist/MiYing-v<版本>/ 目录 + 觅影-MiYing-v<版本>.zip
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import __version__ as VERSION  # noqa: E402

DIST = ROOT / "release" / "dist"
OUT_DIR = DIST / f"MiYing-v{VERSION}"

# 发布源采用“Git 已跟踪 + 明确目录”双重 allowlist。这样临时截图、测试原片、未跟踪
# 密钥即使忘记补进 EXCLUDES，也不会被 rglob 顺手打进发布包。
PUBLIC_ROOT_FILES = {".gitattributes", ".gitignore", "LICENSE", "NOTICE", "README.md", "pyproject.toml"}
PUBLIC_PREFIXES = ("app/", "docs/", ".github/workflows/")
PUBLIC_RELEASE_FILES = {
    "release/export_release.py",
    "release/lock_requirements.py",
    "release/version.json",
    "release/导出发布包.command",
}
LOCK_SOURCES = {
    "app/requirements.lock.txt": ("app/requirements-runtime.txt",),
    "app/requirements-dev.lock.txt": (
        "app/requirements-runtime.txt",
        "app/requirements-dev.txt",
    ),
    "app/requirements-optional.lock.txt": ("app/requirements-optional.txt",),
}
REQUIRED_RUNTIME_FILES = {
    # 独立工具与桌面桥必须成套发布；存在于开发机但未跟踪时也应阻断打包。
    "app/desktop.py",
    "app/desktop_bridge.py",
    "app/build_reference_app.py",
    "app/macos_reference_launcher.m",
    "app/AI参考图规格化.command",
    "app/core/osplat.py",
    "app/core/safe_output.py",
    "app/core/dji_cleanup.py",
    "app/ai/reference_jobs.py",
    "app/export/reference_spec.py",
    "app/media/cancellation.py",
    "app/media/reference_spec.py",
    "app/media/reference_spec_estimate.py",
    "app/maintenance/__init__.py",
    "app/maintenance/dji_cleanup.py",
    "app/routers/reference_spec.py",
    "app/routers/dji_cleanup.py",
    "app/routers/maintenance.py",
    "app/web/reference-spec.html",
    "app/web/reference-spec.js",
    "app/web/reference-spec.css",
    "app/web/reference-search.html",
    "app/web/reference-search.js",
    "app/web/reference-search.css",
    "app/web/dji-cleanup.html",
    "app/web/dji-cleanup.js",
    "app/web/dji-cleanup.css",
    "app/web/tool-shell.js",
    "app/web/tool-shell.css",
    "app/web/workspace-actions.js",
    "app/web/workspace-ui.css",
    "app/web/觅影-logo.png",
    "app/ai/capabilities.py",
    "app/ai/media_tools.py",
    "app/core/annotations.py",
    "app/core/backup_bundle.py",
    "app/core/clips.py",
    "app/core/path_scope.py",
    "app/routers/clips.py",
    "app/routers/media_tools.py",
    "app/web/clip-tools.js",
    "app/web/backup-tools.js",
    "app/web/media-tools.js",
    "app/web/workspace-state.js",
    "app/web/workspace-navigation.js",
    # 预览、原片扫视、保存连接和原生拖出不能只存在于开发工作区。
    "app/ai/connections.py",
    "app/core/tagging_state.py",
    "app/core/hidden_records.py",
    "app/routers/hidden.py",
    "app/media/previews.py",
    "app/media/folder_previews.py",
    "app/media/saved_previews.py",
    "app/media/storage.py",
    "app/routers/ai_connections.py",
    "app/routers/previews.py",
    "app/routers/storage.py",
    "app/web/ai-connections.js",
    "app/web/native-drag.js",
    "app/web/workspace-refinement.js",
    "app/web/hidden-folders.js",
    "app/web/ai-connections.css",
    "app/web/preview-picker.js",
    "app/web/video-cache.js",
    "app/web/workspace-previews.js",
    "pyproject.toml",
    "app/__init__.py",
    "app/main.py",
    "app/ai/embeddings.py",
    "app/ai/provenance.py",
    "app/core/backup.py",
    "app/core/projects.py",
    "app/core/semantic.py",
    "app/core/semantic_service.py",
    "app/routers/__init__.py",
    "app/routers/backup.py",
    "app/routers/projects.py",
    "app/routers/semantic.py",
    "app/web/index.html",
    "app/web/guide.html",
    "app/web/projects.js",
    "app/web/theme-bootstrap.js",
}
REQUIRED_SOURCE_FILES = REQUIRED_RUNTIME_FILES | {
    "LICENSE", "NOTICE", "README.md",
    "app/requirements-runtime.txt", "app/requirements.lock.txt",
    "app/requirements-dev.txt", "app/requirements-dev.lock.txt",
    "app/requirements-optional.txt", "app/requirements-optional.lock.txt",
    "app/runtime-checksums.sha256",
    "release/export_release.py", "release/lock_requirements.py", "release/version.json",
}

# ── 排除表（相对仓库根；目录以 / 结尾） ──
EXCLUDES = [
    ".git/", ".pytest_cache/", ".DS_Store",
    "app/out/", "app/.venv/", "app/pip_err.log",
    "app/runtime/",                     # 用户机器上自动下载的便携 Python，不随包分发
    "release/dist/",
    "觅影-一期优化执行方案.md",          # 内部执行文档，不随发布
    "AGENTS.md",                        # Cowork 项目内部说明，对外无意义
    "demo_export/",                     # 个人导出测试成果，无任何引用，不随发布
    "release/觅影-核心文案库.md",        # 内部运营文案，不进用户包/公开仓
    "release/官网下载页文案.md",         # 内部运营文案
    "release/GitHub发布指南.md",         # 内部操作手册
    "docs/assets/这里放三张图.md",       # 占位说明
]

# docs/ 进公开仓（README 配图、图文使用说明），但不进用户下载的 zip（省 ~12MB）。
# zip 里的 README 会把 docs/ 相对链接重写成 GitHub 绝对链接，离线包里也不裂。
ZIP_EXCLUDE_PREFIXES = ["docs/"]
REPO_RAW_BASE = "https://raw.githubusercontent.com/YEEHX/yeehx-mi/main"
REPO_BLOB_BASE = "https://github.com/YEEHX/yeehx-mi/blob/main"
EXCLUDE_PATTERNS = ["__pycache__", ".pyc", ".DS_Store", ".log"]
# 厂商 LUT 不可再分发（版权）：只带 luts/README.md 引导用户自行下载
CUBE_DIR = "app/luts"
# 杂图（uuid 命名的截图等）
UUID_PNG = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png$")

# ── 文本清洗：个人路径 → 占位（用户名用拼接写，避免本脚本被自己的安检误伤） ──
_USER = "hi" + "yeehx"
PATH_REWRITE = ("/Users/" + _USER, "/Users/你的用户名")
# ⚠ .bat 故意不在重写名单里：read_text/write_text 会把 CRLF 吃成 LF，批处理可能坏；
#   Windows 三件套（启动/停止/mcp_run.bat）走 copy2 原样复制，安检里单独验 CRLF。
REWRITE_SUFFIX = {".md", ".yaml", ".yml", ".json", ".py", ".sh", ".command"}

# ── 安检规则 ──
SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "OpenAI 风格 key"),
    (re.compile(r"ghp_[A-Za-z0-9]{30,}"), "GitHub token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS key"),
    (re.compile(r"\"(api_key|remote_api_key|token)\"\s*:\s*\"[A-Za-z0-9_\-]{16,}\""), "json 里的实值 key"),
    (re.compile(_USER), "个人用户名"),
]


def _excluded(rel: str) -> bool:
    for e in EXCLUDES:
        if e.endswith("/") and (rel + "/").startswith(e):
            return True
        if rel == e:
            return True
    if any(p in rel for p in EXCLUDE_PATTERNS):
        return True
    if UUID_PNG.match(Path(rel).name):
        return True
    if rel.startswith(CUBE_DIR) and rel.endswith(".cube"):
        return True
    return False


def _git_tracked_files() -> list[str]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("发布导出必须从 Git 工作树运行") from exc
    return sorted(x.decode("utf-8") for x in result.stdout.split(b"\0") if x)


def _allowlisted(rel: str) -> bool:
    return (
        rel in PUBLIC_ROOT_FILES
        or rel in PUBLIC_RELEASE_FILES
        or any(rel.startswith(prefix) for prefix in PUBLIC_PREFIXES)
    )


def _dirty_entries() -> list[str]:
    result = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def source_audit(*, allow_dirty: bool = False) -> list[str]:
    """发布前检查源工作树、版本和 allowlist；不创建任何产物。"""
    problems: list[str] = []
    try:
        tracked = _git_tracked_files()
    except RuntimeError as exc:
        return [str(exc)]
    tracked_set = set(tracked)
    dirty = _dirty_entries()

    if not allow_dirty:
        if dirty:
            preview = "；".join(dirty[:8])
            suffix = f"（另有 {len(dirty) - 8} 项）" if len(dirty) > 8 else ""
            problems.append(f"Git 工作树不干净，拒绝打包：{preview}{suffix}")

    for rel in tracked:
        path = ROOT / rel
        if path.is_symlink():
            problems.append(f"发布源不允许符号链接：{rel}")
        if not _allowlisted(rel) and not _excluded(rel):
            problems.append(f"未归类的已跟踪文件（请明确加入 allowlist 或排除表）：{rel}")

    # --allow-dirty 只放宽“本地调试中有改动”，绝不能放宽“发布文件没有纳入 Git”。
    # 否则文件明明存在于开发机，git ls-files 导出时却会静默漏包。
    untracked_publishable = sorted(
        line[3:]
        for line in dirty
        if line.startswith("?? ")
        and _allowlisted(line[3:])
        and not _excluded(line[3:])
    )
    if untracked_publishable:
        preview = "、".join(untracked_publishable[:12])
        suffix = (
            f"（另有 {len(untracked_publishable) - 12} 项）"
            if len(untracked_publishable) > 12 else ""
        )
        problems.append(f"发布文件尚未纳入 Git，正式包会漏文件：{preview}{suffix}")

    for rel in sorted(REQUIRED_SOURCE_FILES):
        if not (ROOT / rel).is_file():
            problems.append(f"发布源缺必要文件：{rel}")
        elif rel not in tracked_set:
            problems.append(f"必要发布文件未被 Git 追踪：{rel}")

    for lock_rel, source_rels in LOCK_SOURCES.items():
        try:
            digest = hashlib.sha256()
            for source_rel in source_rels:
                digest.update((ROOT / source_rel).read_bytes())
                digest.update(b"\0")
            header = (ROOT / lock_rel).read_text(encoding="utf-8")[:1000]
            marker = re.search(r"^# source-sha256:\s*([0-9a-f]{64})$", header, re.MULTILINE)
            if not marker or marker.group(1) != digest.hexdigest():
                problems.append(f"依赖锁已过期，请按文件头命令重新生成：{lock_rel}")
        except OSError as exc:
            problems.append(f"依赖锁无法读取：{lock_rel}（{exc}）")

    try:
        release_info = json.loads((ROOT / "release" / "version.json").read_text(encoding="utf-8"))
        manifest_version = str(release_info.get("version", ""))
        if manifest_version != VERSION:
            problems.append(
                f"版本不一致：app/__init__.py={VERSION}，release/version.json={manifest_version or '空'}"
            )
    except (OSError, json.JSONDecodeError) as exc:
        problems.append(f"release/version.json 无法读取：{exc}")

    try:
        changelog = (ROOT / "app" / "CHANGELOG.md").read_text(encoding="utf-8")
        if not re.search(rf"^##\s+v{re.escape(VERSION)}(?:\s|·)", changelog, re.MULTILINE):
            problems.append(f"app/CHANGELOG.md 缺少 v{VERSION} 顶级条目")
    except OSError as exc:
        problems.append(f"app/CHANGELOG.md 无法读取：{exc}")
    return problems


def export() -> list[str]:
    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True)
    copied = []
    for rel in _git_tracked_files():
        if _excluded(rel) or not _allowlisted(rel):
            continue
        p = ROOT / rel
        if not p.is_file() or p.is_symlink():
            continue
        dst = OUT_DIR / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if p.suffix in REWRITE_SUFFIX:
            try:
                txt = p.read_text(encoding="utf-8")
                dst.write_text(txt.replace(*PATH_REWRITE), encoding="utf-8")
            except UnicodeDecodeError:
                shutil.copy2(p, dst)
        else:
            shutil.copy2(p, dst)
        copied.append(rel)
    return copied


def audit() -> list[str]:
    """导出目录安检：返回问题列表（空=通过）。"""
    problems = []
    if (OUT_DIR / "app" / "out").exists():
        problems.append("app/out/ 混进了发布包！")
    if not (OUT_DIR / "LICENSE").exists() or not (OUT_DIR / "NOTICE").exists():
        problems.append("缺 LICENSE / NOTICE")
    for rel in sorted(REQUIRED_RUNTIME_FILES):
        if not (OUT_DIR / rel).is_file():
            problems.append(f"发布包缺核心运行文件：{rel}")
    # 双平台启动器必须齐全（少一个就是断胳膊的发布包）
    for launcher in ("app/启动觅影.command", "app/停止觅影.command", "app/mcp_run.sh",
                     "app/启动觅影.bat", "app/停止觅影.bat", "app/mcp_run.bat", "app/winlaunch.py"):
        if not (OUT_DIR / launcher).exists():
            problems.append(f"缺启动器：{launcher}")
    for bat in (OUT_DIR / "app").glob("*.bat"):
        if b"\r\n" not in bat.read_bytes():
            problems.append(f"{bat.name} 丢了 CRLF 行尾（批处理在部分 Windows 上会坏）")
    for cube in (OUT_DIR / "app" / "luts").glob("*.cube"):
        problems.append(f"厂商 LUT 混入：{cube.name}（版权风险）")
    for p in OUT_DIR.rglob("*"):
        if not p.is_file() or p.stat().st_size > 2_000_000:
            continue
        try:
            txt = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for pat, label in SECRET_PATTERNS:
            m = pat.search(txt)
            if m:
                problems.append(f"{p.relative_to(OUT_DIR)} 疑似{label}（内容已隐藏）")
    # README 本地引用完整性（防裂图/死链：公开仓首页是门面）
    readme = OUT_DIR / "README.md"
    if readme.exists():
        txt = readme.read_text(encoding="utf-8")
        for m in re.finditer(r'(?:src="|\]\()(?!https?://)([^")]+)', txt):
            ref = m.group(1).split("#")[0].strip()
            if ref and not (OUT_DIR / ref).exists():
                problems.append(f"README 引用缺失（会裂图/死链）：{ref}")
    return problems


def make_zip() -> Path:
    zpath = DIST / f"觅影-MiYing-v{VERSION}.zip"
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(OUT_DIR.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(OUT_DIR).as_posix()
            # docs/ 只留在公开仓，不进用户 zip（README 链接下面重写成绝对链）
            if any(rel.startswith(x) for x in ZIP_EXCLUDE_PREFIXES):
                continue
            arc = str(p.relative_to(OUT_DIR.parent))
            zi = zipfile.ZipInfo.from_file(p, arc)
            zi.compress_type = zipfile.ZIP_DEFLATED
            # ⚠ zipfile 默认丢执行位：.command/.sh 不给 755 的话，用户解压后双击直接报"无法执行"
            mode = 0o755 if p.suffix in (".command", ".sh") else 0o644
            zi.external_attr = (mode | 0o100000) << 16
            if rel == "README.md":
                txt = p.read_text(encoding="utf-8")
                txt = txt.replace('src="docs/', f'src="{REPO_RAW_BASE}/docs/')
                txt = txt.replace("](docs/", f"]({REPO_BLOB_BASE}/docs/")
                z.writestr(zi, txt.encode("utf-8"))
            else:
                z.writestr(zi, p.read_bytes())
    return zpath


def init_repo():
    subprocess.run(["git", "init", "-q"], cwd=OUT_DIR, check=True)
    subprocess.run(["git", "add", "-A"], cwd=OUT_DIR, check=True)
    subprocess.run(["git", "commit", "-q", "-m", f"觅影 MiYing v{VERSION} 首次公开发布"],
                   cwd=OUT_DIR, check=True)
    print(f"✓ 公开仓已初始化（零历史）：{OUT_DIR}")
    print("  推 GitHub：git remote add origin <仓库地址> && git push -u origin main")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-repo", action="store_true", help="导出后在产物目录 git init + 首次提交")
    ap.add_argument("--no-zip", action="store_true")
    ap.add_argument("--check", action="store_true", help="只做源工作树/版本/allowlist 审计，不导出")
    ap.add_argument(
        "--allow-dirty",
        action="store_true",
        help="仅可与 --check 同用，供本地调试审计；任何打包仍强制干净工作树",
    )
    args = ap.parse_args()
    if args.allow_dirty and not args.check:
        ap.error("--allow-dirty 只能与 --check 同用；脏工作树禁止生成发布包")

    source_problems = source_audit(allow_dirty=args.allow_dirty)
    if source_problems:
        print("✗ 发布源审计不通过：")
        for x in source_problems:
            print("   -", x)
        sys.exit(1)
    tree_state = "脏树已显式允许（仅调试）" if args.allow_dirty else "工作树干净"
    print(f"✓ 发布源审计通过（版本一致 / {tree_state} / 仅 Git 跟踪 allowlist）")
    if args.check:
        return

    print(f"=== 觅影发布导出 v{VERSION} ===")
    copied = export()
    print(f"✓ 导出 {len(copied)} 个文件 → {OUT_DIR}")
    problems = audit()
    if problems:
        print("✗ 安检不通过：")
        for x in problems:
            print("   -", x)
        sys.exit(1)
    print("✓ 安检通过（无个人路径 / 无密钥 / 无厂商 LUT / 无数据目录）")
    if not args.no_zip:
        z = make_zip()
        print(f"✓ 发布包：{z}（{z.stat().st_size/1048576:.1f} MB）")
    if args.init_repo:
        init_repo()
    print("完成。上传 zip 到官网 + 更新 release/version.json 即完成发版。")


if __name__ == "__main__":
    main()
