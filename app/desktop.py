"""觅影桌面窗口壳：pywebview 装现有 Web UI（macOS 用系统 WKWebView；Windows 用
系统 WebView2/Edge 内核——Win11 自带，Win10 绝大多数也有）。

行为（2026-06-10 拍板的「原生窗口壳」形态）：
- 已有觅影服务在跑 → 直接开窗口连它；没有 → 自己拉起 uvicorn 子进程
- 关窗只停止本窗口亲自拉起的服务；若连接的是已有服务（例如 MCP 正在用），保持后台运行
- 界面代码零改动，仍可同时用浏览器访问 http://127.0.0.1:8788
- pywebview 装不上/不可用时自动回落浏览器模式（mac 见 启动觅影.command；
  Windows 见 启动觅影.bat + winlaunch.py）

跑法：.venv 里 `python -m app.desktop`（启动脚本会自动选择）。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from app.core import osplat

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
PORT = int(os.environ.get("YEEHX_PORT", "8788"))
URL = f"http://127.0.0.1:{PORT}"
OUT_DIR = Path(os.environ.get("YEEHX_OUT", str(APP_DIR / "out")))
PIDF = OUT_DIR / "server.pid"

_OWN_PROC: subprocess.Popen | None = None
DESKTOP_PROTOCOL = 2


class DesktopCompatibilityError(RuntimeError):
    pass


_BOOT_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{height:100%;margin:0;background:#0c0b09;color:#eee9df;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}
body{display:grid;place-items:center}.boot{text-align:center}.brand{font-size:20px;font-weight:750;letter-spacing:.08em}
.hint{margin-top:10px;color:#9e988d;font-size:13px}.dot{display:inline-block;animation:pulse 1s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:.25}50%{opacity:1}}</style></head>
<body><div class="boot"><div class="brand">YEEHX · 觅影</div>
<div class="hint">正在准备素材库<span class="dot">…</span></div></div></body></html>"""


def _alive() -> bool:
    try:
        import requests
        health = requests.get(URL + "/api/health", timeout=2).json()
    except Exception:
        return False
    if not isinstance(health, dict) or not health.get('ok'):
        return False
    if health.get('desktop_protocol') != DESKTOP_PROTOCOL:
        raise DesktopCompatibilityError(
            '本机正在运行的觅影服务与此桌面入口版本不兼容。请先从旧窗口正常退出旧版觅影，'
            '确认旧服务已关闭，再打开新入口。已有服务会保持运行，本入口不会停止它。')
    return True


def _spawn() -> subprocess.Popen:
    host = "127.0.0.1"
    try:
        st = json.loads((OUT_DIR / "app_settings.json").read_text(encoding="utf-8"))
        if st.get("lan_access"):
            host = "0.0.0.0"
    except Exception:
        pass
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log = open(OUT_DIR / "app.log", "ab")
    kw = {"creationflags": 0x08000000} if osplat.IS_WIN else {}   # CREATE_NO_WINDOW：不闪黑窗
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", host, "--port", str(PORT)],
        cwd=str(ROOT), stdout=log, stderr=log, **kw,
    )
    PIDF.write_text(str(p.pid), encoding="utf-8")
    return p


def _stop_service():
    """只停当前桌面壳拥有的子进程，绝不打断已存在的 MCP/浏览器服务。"""
    global _OWN_PROC
    if _OWN_PROC is not None and _OWN_PROC.poll() is None:
        owned_pid = _OWN_PROC.pid
        _OWN_PROC.terminate()
        try:
            _OWN_PROC.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _OWN_PROC.kill()
            _OWN_PROC.wait(timeout=5)
        _OWN_PROC = None
        try:
            if PIDF.read_text().strip() == str(owned_pid):
                PIDF.unlink(missing_ok=True)
        except OSError:
            pass
        return
    # _OWN_PROC is None 表示窗口复用了启动前就存在的觅影服务。这个服务可能正被
    # 浏览器或 MCP/Agent 使用；关闭窗口不代表用户授权停止后台服务。
    return


def _load_app_when_window_ready(window) -> None:
    """等原生窗口真正显示后再导航。

    不再从 Python 线程反复 ``evaluate_js`` 探测前端，也绝不在用户已经看到页面后
    强制重载。WKWebView 首次冷启动时同步 JS 调用可能占住原生事件循环，旧逻辑还会
    在 20 秒后把正在使用的页面重新导航，正是“首次打开点击没反应”的主要竞态。
    页面自身负责显示初始化状态和错误；窗口壳只做一次可靠导航。
    """
    try:
        window.events.shown.wait(10)
    except Exception:
        pass
    time.sleep(0.12)
    try:
        # WKWebView can reuse a still-fresh HTML response across app restarts.
        # A unique entry URL bypasses that old response without clearing user data.
        window.load_url(f"{URL}/?ui={time.time_ns()}")
    except Exception:
        return


def main(argv=None) -> int:
    global _OWN_PROC
    import argparse
    from app.desktop_bridge import (DesktopHost, DesktopLaunchLock, TOOL_PAGES,
        install_reopen_handler, send_to_existing_desktop)
    parser = argparse.ArgumentParser(description='觅影桌面窗口')
    parser.add_argument('--tool', choices=['ai-reference', *TOOL_PAGES])
    args = parser.parse_args(argv)
    target = 'reference-spec' if args.tool == 'ai-reference' else args.tool or 'library'
    launch_lock = DesktopLaunchLock(OUT_DIR)
    spawned_here = False
    try:
        launch_lock.__enter__()
        alive = _alive()  # Validate the HTTP service before waking any existing GUI.
        if alive and send_to_existing_desktop(URL, OUT_DIR, target=target):
            launch_lock.__exit__()
            return 0
        if not alive:
            _OWN_PROC = _spawn()
            spawned_here = True
            for _ in range(120):
                if _alive():
                    break
                if _OWN_PROC.poll() is not None:
                    raise RuntimeError('觅影服务启动失败，请看 app/out/app.log 最后几行。')
                time.sleep(0.5)
            else:
                _stop_service()
                raise RuntimeError('60 秒内服务未就绪，请看 app/out/app.log。')
    except Exception as exc:
        launch_lock.__exit__()
        if spawned_here:
            _stop_service()
        print(str(exc))
        if isinstance(exc, DesktopCompatibilityError):
            try:
                osplat.show_error_message('觅影服务版本需要更新', str(exc))
            except Exception:
                pass
        return 1

    # 被 kill（如 停止觅影.command）时尽力带走子进程；孤儿 uvicorn 也能被停止脚本按端口收掉
    signal.signal(signal.SIGTERM, lambda *_: (_stop_service(), os._exit(0)))

    try:
        import webview
    except ImportError:
        print("未安装 pywebview，改用浏览器打开（功能完全一致）。")
        launch_lock.__exit__()
        osplat.open_url(URL if target == 'library' else URL + '/web/' + TOOL_PAGES[target][0])
        return 0

    try:
        # WKWebView 默认不接管下载：不开这个开关，点「下载」会被当成处理不了的导航，
        # 窗口直接关闭 → 连带退出服务（用户实测踩坑 2026-07-04）
        webview.settings["ALLOW_DOWNLOADS"] = True
    except Exception:
        pass

    host = DesktopHost(URL, OUT_DIR)
    try:
        osplat.install_native_drop_handler(host.native_drop)
        if target != 'library':
            host.open_tool(target)
        else:
            host.open_library()
        # Native Command-Q can terminate Cocoa without returning from start().
        # The callback still only stops a subprocess created by this shell.
        install_reopen_handler(host, target, _stop_service)
        host.start_coordinator()
        launch_lock.__exit__()
        # 使用固定 storage_path 保留主题和开关。所有页面只导航一次；GUI 主线程
        # 由 webview.start 独占，后续窗口复用走认证 IPC。
        webview.start(
            private_mode=False,
            storage_path=str(OUT_DIR / "webview"),
        )      # 阻塞到窗口关闭
    except Exception as e:
        # pywebview 装上了但渲染器起不来（典型：Windows 缺 WebView2 Runtime / pythonnet 坏）
        # → 回落浏览器，服务保留，不能让用户面对一个"双击了没反应"的死局
        print(f"窗口创建失败（{e}），改用浏览器打开（功能完全一致）。")
        osplat.open_url(URL if target == 'library' else URL + '/web/' + TOOL_PAGES[target][0])
        return 0
    finally:
        launch_lock.__exit__()
        host.close()
    _stop_service()          # 关窗即退服务
    return 0


if __name__ == "__main__":
    sys.exit(main())
