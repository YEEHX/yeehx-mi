"""Build the local macOS app entry without bundling duplicate dependencies.

Run: app/.venv/bin/python -m app.build_reference_app --mode library --destination ~/Desktop
The generated app stores this checkout's path and can itself be moved freely.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile

from app import __version__ as APP_VERSION

APP_VARIANTS = {
    'library': ('觅影', 'com.yeehx.mi'),
    'reference': ('参考图导出', 'com.yeehx.mi.reference-spec'),
}
APP_NAME = APP_VARIANTS['reference'][0]
ROOT = Path(__file__).resolve().parent.parent


def _python_link_flags(python: Path) -> list[str]:
    """Use the selected environment's headers and exact shared interpreter."""
    result = subprocess.run(
        [str(python), "-I", "-c",
         "import json,sysconfig; print(json.dumps({k:sysconfig.get_config_var(k) "
         "for k in ('INCLUDEPY','LIBDIR','LDLIBRARY','PYTHONFRAMEWORKPREFIX')}))"],
        check=True, capture_output=True, text=True,
    )
    config = json.loads(result.stdout)
    include = Path(config["INCLUDEPY"])
    library = Path(config["LDLIBRARY"])
    if not library.is_absolute():
        prefix = config.get("PYTHONFRAMEWORKPREFIX") if ".framework/" in str(library) else config["LIBDIR"]
        library = Path(prefix) / library
    if not (include / "Python.h").is_file() or not library.is_file():
        raise RuntimeError("当前 Python 缺少原生入口所需的头文件或共享运行库。")
    return ["-I", str(include), str(library)]


def build(destination: Path, project_root: Path = ROOT, *, mode: str = 'reference') -> Path:
    if sys.platform != "darwin":
        raise RuntimeError("APP 入口只能在 macOS 上生成。")
    if mode not in APP_VARIANTS:
        raise ValueError('未知 APP 启动模式。')
    app_name, bundle_id = APP_VARIANTS[mode]
    project_root = project_root.resolve(strict=True)
    if not (project_root / "app/desktop.py").is_file():
        raise ValueError("请选择有效的觅影项目目录。")
    python = project_root / "app/.venv/bin/python"
    if not os.access(python, os.X_OK):
        raise ValueError("项目的 Python 运行环境不可用。")
    destination = destination.expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / f"{app_name}.app"
    if target.exists():
        raise FileExistsError(f"已有同名 APP，未覆盖：{target}")
    python_flags = _python_link_flags(python)
    with tempfile.TemporaryDirectory(prefix=".miying-app-", dir=destination) as tmp:
        bundle = Path(tmp) / target.name
        contents = bundle / "Contents"
        executable = contents / "MacOS/ReferenceTool"
        resources = contents / "Resources"
        executable.parent.mkdir(parents=True)
        resources.mkdir()
        subprocess.run(["/usr/bin/clang", "-Os", "-fobjc-arc", "-framework", "AppKit",
                        *python_flags, str(ROOT / "app/macos_reference_launcher.m"),
                        "-o", str(executable)], check=True)
        plist = {
            "CFBundleIdentifier": bundle_id,
            "CFBundleName": app_name, "CFBundleDisplayName": app_name,
            "CFBundleDevelopmentRegion": "zh-Hans", "CFBundleLocalizations": ["zh-Hans", "en"],
            "CFBundleExecutable": "ReferenceTool", "CFBundlePackageType": "APPL",
            "CFBundleVersion": APP_VERSION, "CFBundleShortVersionString": APP_VERSION,
            "CFBundleIconFile": "ReferenceTool.icns", "LSMinimumSystemVersion": "11.0",
            "NSHighResolutionCapable": True, "YEEHXProjectRoot": str(project_root),
            "YEEHXLaunchMode": mode,
            "NSHumanReadableCopyright": "YEEHX · 觅影",
        }
        (contents / "Info.plist").write_bytes(plistlib.dumps(plist))
        iconset = Path(tmp) / "ReferenceTool.iconset"
        iconset.mkdir()
        logo = ROOT / "app/web/觅影-logo.png"
        for size in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                suffix = "@2x" if scale == 2 else ""
                icon = iconset / f"icon_{size}x{size}{suffix}.png"
                subprocess.run(["/usr/bin/sips", "-z", str(size * scale), str(size * scale),
                                str(logo), "--out", str(icon)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["/usr/bin/iconutil", "-c", "icns", str(iconset), "-o",
                        str(resources / "ReferenceTool.icns")], check=True)
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)], check=True,
                       stdout=subprocess.DEVNULL)
        os.rename(bundle, target)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="生成觅影桌面 APP")
    parser.add_argument('--mode', choices=APP_VARIANTS, default='reference')
    parser.add_argument("--destination", type=Path, default=Path.home() / "Desktop")
    args = parser.parse_args()
    print(build(args.destination, mode=args.mode))


if __name__ == "__main__":
    main()
