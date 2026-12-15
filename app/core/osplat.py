"""平台差异集中营：mac / Windows 的系统级差异只允许写在这一个文件里。

觅影核心承诺（原素材只读、卷身份不认盘符/挂载点、数据只落 out/）在两个平台
必须一模一样；本文件只解决"同一件事在两个系统上怎么做"：
- 卷身份：mac 用 diskutil 卷UUID；Windows 用卷 GUID（GetVolumeNameForVolumeMountPoint，
  盘符 E:→F: 变了 GUID 不变，库不丢）
- 根目录页：mac 列 /Volumes + 桌面；Windows 列所有盘符（带卷标）+ 桌面
- 系统对话框：mac osascript；Windows PowerShell（FolderBrowserDialog / OpenFileDialog）
- 文件管理器定位：mac `open -R`；Windows `explorer /select,`
- 后台进程拉起 / 验明正身：mac ps + setsid；Windows CIM 查询 + CREATE_NO_WINDOW

除测试外，业务代码禁止直接写 sys.platform / os.uname 分支——都走这里。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
PLATFORM = "windows" if IS_WIN else ("mac" if IS_MAC else "linux")

# UI 用：文件管理器叫什么
FILE_MANAGER = "资源管理器" if IS_WIN else "Finder"

# 扫描/浏览要跳过的系统垃圾（小写比较）。mac 的 .DS_Store/._* 由「. 开头即跳过」
# 规则覆盖；这里补 Windows（以及 mac 盘插到 Windows 上会看到的）系统目录/文件。
_SKIP_LOWER = {
    "$recycle.bin", "system volume information", "found.000",
    "thumbs.db", "desktop.ini", "pagefile.sys", "hiberfil.sys", "swapfile.sys",
    "$windows.~bt", "recovery", "msocache",
}


def should_skip_name(name: str) -> bool:
    """扫描/浏览时该不该跳过这个目录项（两平台统一入口）。"""
    return name.startswith(".") or name.lower() in _SKIP_LOWER


# ═══════════════ Windows：盘符 / 卷标 / 卷 GUID ═══════════════

def win_drives() -> list[Path]:
    """当前所有盘符根（C:\\、D:\\ …），排除光驱。仅 Windows 有效。"""
    if not IS_WIN:
        return []
    import ctypes
    drives: list[Path] = []
    buf = ctypes.create_unicode_buffer(256)
    n = ctypes.windll.kernel32.GetLogicalDriveStringsW(255, buf)  # type: ignore[attr-defined]
    if not n:
        return []
    for root in buf[:n].split("\x00"):
        if not root:
            continue
        dtype = ctypes.windll.kernel32.GetDriveTypeW(root)  # type: ignore[attr-defined]
        # 2=可移动 3=本地盘 4=网络盘；跳过 5=光驱 / 1=无效 / 0=未知
        if dtype in (2, 3, 4, 6):
            drives.append(Path(root))
    return drives


_WIN_GUID_RE = re.compile(r"\{([0-9a-fA-F-]{36})\}")
_WIN_GUID_CACHE: dict[str, str] = {}


def win_volume_guid(mount: Path) -> str | None:
    """卷 GUID（盘符变了它不变）——Windows 版的"卷身份"。失败返回 None。"""
    if not IS_WIN:
        return None
    key = str(mount)
    hit = _WIN_GUID_CACHE.get(key)
    if hit is not None:
        return hit
    import ctypes
    root = str(mount)
    if not root.endswith("\\"):
        root += "\\"
    buf = ctypes.create_unicode_buffer(64)
    ok = ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(root, buf, 64)  # type: ignore[attr-defined]
    if not ok:
        return None
    m = _WIN_GUID_RE.search(buf.value or "")
    if not m:
        return None
    guid = m.group(1).lower()
    _WIN_GUID_CACHE[key] = guid   # 只缓存成功结果
    return guid


def win_volume_label(mount: Path) -> str:
    """卷标（如"拍摄素材2023"）；没有卷标 → "磁盘 E:"。仅 Windows 有效。"""
    if not IS_WIN:
        return mount.name or str(mount)
    import ctypes
    root = str(mount)
    if not root.endswith("\\"):
        root += "\\"
    name_buf = ctypes.create_unicode_buffer(261)
    fs_buf = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
        root, name_buf, 261, None, None, None, fs_buf, 261)
    label = (name_buf.value or "").strip() if ok else ""
    letter = str(mount).rstrip("\\/")
    return label or f"磁盘 {letter}"


def candidate_mounts() -> list[Path]:
    """当前在线的候选卷根（用于离线卷的按身份重发现）。"""
    if IS_WIN:
        return win_drives()
    vroot = Path("/Volumes")
    if vroot.exists():
        out = []
        for p in sorted(vroot.iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                out.append(p)
        return out
    return []


def desktop_dir() -> Path:
    """用户桌面目录（下载/导出的默认落点）。
    Windows 桌面可能被 OneDrive/域策略重定向 → 查注册表 User Shell Folders；
    查不到回落 ~/Desktop；连 Desktop 都没有（个别 Linux）回落主目录。
    YEEHX_DESKTOP 环境变量可强制覆盖（测试隔离用，绝不让测试写真桌面）。"""
    env = os.environ.get("YEEHX_DESKTOP")
    if env:
        return Path(env)
    if IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                v = winreg.QueryValueEx(k, "Desktop")[0]
            p = Path(os.path.expandvars(v))
            if p.exists():
                return p
        except OSError:
            pass
    p = Path.home() / "Desktop"
    return p if p.exists() else Path.home()


# ═══════════════ 系统对话框 / 文件管理器定位 ═══════════════

class DialogUnsupported(RuntimeError):
    """当前系统没有可用的系统选择对话框。"""


class DialogCancelled(RuntimeError):
    """用户取消了选择。"""


_PS_PREFIX = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "


def _ps_run(script: str, timeout: int = 300) -> str:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", _PS_PREFIX + script],
        capture_output=True, timeout=timeout)
    return r.stdout.decode("utf-8", errors="replace").strip()


def choose_folder(prompt: str) -> str:
    """系统"选文件夹"对话框，返回绝对路径。取消→DialogCancelled，不支持→DialogUnsupported。"""
    if IS_MAC:
        try:
            r = subprocess.run(
                ["osascript", "-e", f'POSIX path of (choose folder with prompt "{prompt}")'],
                capture_output=True, text=True, timeout=300)
        except subprocess.SubprocessError as e:
            raise DialogUnsupported(str(e))
        path = r.stdout.strip()
        if r.returncode != 0 or not path:
            raise DialogCancelled("未选择文件夹")
        return path.rstrip("/")
    if IS_WIN:
        desc = prompt.replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$d.Description = '{desc}'; $d.ShowNewFolderButton = $true; "
            "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }")
        try:
            path = _ps_run(script)
        except (subprocess.SubprocessError, OSError) as e:
            raise DialogUnsupported(str(e))
        if not path:
            raise DialogCancelled("未选择文件夹")
        return path.rstrip("\\/") or path
    raise DialogUnsupported("当前系统不支持系统选择对话框")


def choose_file(prompt: str, ext: str = ".cube", filter_name: str = "LUT") -> str:
    """系统"选文件"对话框，返回绝对路径。"""
    if IS_MAC:
        try:
            r = subprocess.run(
                ["osascript", "-e", f'POSIX path of (choose file with prompt "{prompt}")'],
                capture_output=True, text=True, timeout=300)
        except subprocess.SubprocessError as e:
            raise DialogUnsupported(str(e))
        path = r.stdout.strip()
        if r.returncode != 0 or not path:
            raise DialogCancelled("未选择文件")
        return path.rstrip("/")
    if IS_WIN:
        star = "*" + ext
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            f"$d.Filter = '{filter_name} ({star})|{star}|所有文件 (*.*)|*.*'; "
            f"$d.Title = '{prompt.replace(chr(39), chr(39) * 2)}'; "
            "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.FileName }")
        try:
            path = _ps_run(script)
        except (subprocess.SubprocessError, OSError) as e:
            raise DialogUnsupported(str(e))
        if not path:
            raise DialogCancelled("未选择文件")
        return path
    raise DialogUnsupported("当前系统不支持系统选择对话框")


def choose_files(prompt: str = "选择要规格化的图片") -> list[str]:
    """Multiple native paths, separated without relying on filenames or URL decoding."""
    import json
    if IS_MAC:
        # JXA emits JSON, preserving newlines, quotes and percent signs in paths.
        script = ('var app=Application.currentApplication();app.includeStandardAdditions=true;'
                  'JSON.stringify(app.chooseFile({withPrompt:' + json.dumps(prompt) +
                  ',multipleSelectionsAllowed:true}).map(x=>x.toString()))')
        try:
            result = subprocess.run(['osascript', '-l', 'JavaScript', '-e', script],
                                    capture_output=True, text=True, timeout=300)
            if result.returncode:
                raise DialogCancelled('未选择图片')
            return json.loads(result.stdout.strip() or '[]')
        except (subprocess.SubprocessError, ValueError) as exc:
            raise DialogUnsupported(str(exc)) from exc
    if IS_WIN:
        script = ('Add-Type -AssemblyName System.Windows.Forms; '
                  '$d=New-Object System.Windows.Forms.OpenFileDialog; $d.Multiselect=$true; '
                  f"$d.Title='{prompt.replace(chr(39), chr(39)*2)}'; "
                  "if ($d.ShowDialog() -eq 'OK') { ConvertTo-Json -Compress -InputObject @($d.FileNames) }")
        result = _ps_run(script)
        if not result:
            raise DialogCancelled('未选择图片')
        return json.loads(result)
    raise DialogUnsupported('当前系统不支持系统选择对话框')


_NATIVE_DROP_INSTALLED = False
_NATIVE_DROP_CALLBACK = None
_NATIVE_DROP_ACCEPTS = None


def _native_file_drop_paths(sender) -> list[str]:
    """Decode actual AppKit file URLs once, without basename matching.

    This helper does not instantiate NSApplication or a window. Its pasteboard
    comes from this dragging session, never the user's general clipboard.
    """
    if sender.draggingSource() is not None:
        return []
    from AppKit import NSPasteboardURLReadingFileURLsOnlyKey
    from Foundation import NSURL
    urls = sender.draggingPasteboard().readObjectsForClasses_options_(
        [NSURL], {NSPasteboardURLReadingFileURLsOnlyKey: True}) or []
    return [str(url.path()) for url in urls if url.isFileURL() and url.path()]


def _native_drop_candidate(window, sender, copy_operation: int) -> list[str]:
    """Only an explicitly designated tool may accept a file-copy drag."""
    if not _NATIVE_DROP_ACCEPTS or not _NATIVE_DROP_ACCEPTS(window):
        return []
    if not int(sender.draggingSourceOperationMask()) & int(copy_operation):
        return []
    return _native_file_drop_paths(sender)


def install_native_drop_handler(callback, accepts_window=None) -> bool:
    """Read macOS file URLs at the actual drop, before pywebview's basename mapping.

    Kept in the platform adapter; no modifications to installed pywebview files.
    All other windows retain pywebview's original drag behavior.
    """
    global _NATIVE_DROP_INSTALLED, _NATIVE_DROP_CALLBACK, _NATIVE_DROP_ACCEPTS
    _NATIVE_DROP_CALLBACK = callback
    _NATIVE_DROP_ACCEPTS = accepts_window or getattr(getattr(callback, '__self__', None), 'accepts_native_drop', None)
    if not IS_MAC:
        return False
    if _NATIVE_DROP_INSTALLED:
        return True
    import objc
    from webview.platforms import cocoa
    host = cocoa.BrowserView.WebKitHost
    original = host.performDragOperation_.callable
    # WKWebView registers URL pasteboard types itself. However draggingUpdated:
    # returns the web process's current DOM drop operation, which can be None.
    # AppKit then never reaches performDragOperation:. Negotiate our native-only
    # tool's file drops independently; unrelated windows still use WebKit.
    original_enter = host.draggingEntered_
    original_update = host.draggingUpdated_
    original_prepare = host.prepareForDragOperation_

    def candidate(view, sender):
        instance = cocoa.BrowserView.get_instance('webview', view)
        if instance:
            try:
                return _native_drop_candidate(instance.pywebview_window, sender, cocoa.AppKit.NSDragOperationCopy)
            except Exception:
                cocoa.logger.exception('Native reference-image drag negotiation failed')
        return []

    def draggingEntered_(view, sender):
        if candidate(view, sender):
            return cocoa.AppKit.NSDragOperationCopy
        # Calling the captured native selector would dispatch back to this new
        # method after classAddMethods. Explicit superclass dispatch preserves
        # WKWebView's behavior without recursively re-entering our replacement.
        return objc.super(host, view).draggingEntered_(sender)

    def draggingUpdated_(view, sender):
        if candidate(view, sender):
            return cocoa.AppKit.NSDragOperationCopy
        return objc.super(host, view).draggingUpdated_(sender)

    def prepareForDragOperation_(view, sender):
        if candidate(view, sender):
            return True
        return objc.super(host, view).prepareForDragOperation_(sender)

    def performDragOperation_(view, sender):
        instance = cocoa.BrowserView.get_instance('webview', view)
        if instance:
            try:
                paths = _native_drop_candidate(instance.pywebview_window, sender, cocoa.AppKit.NSDragOperationCopy)
                if paths and _NATIVE_DROP_CALLBACK(instance.pywebview_window, paths):
                    return True
            except Exception:
                cocoa.logger.exception('Native reference-image drop failed')
        return original(view, sender)

    methods = [(draggingEntered_, b'draggingEntered:', original_enter.signature),
               (draggingUpdated_, b'draggingUpdated:', original_update.signature),
               (prepareForDragOperation_, b'prepareForDragOperation:', original_prepare.signature),
               (performDragOperation_, b'performDragOperation:', host.performDragOperation_.signature)]
    objc.classAddMethods(host, [objc.selector(fn, selector=selector, signature=signature)
                                for fn, selector, signature in methods])
    _NATIVE_DROP_INSTALLED = True
    return True


def reveal(path: Path) -> None:
    """在文件管理器中定位该文件（mac: Finder / win: 资源管理器）。"""
    if IS_MAC:
        subprocess.run(["open", "-R", str(path)], timeout=10)
        return
    if IS_WIN:
        # explorer 成功也常返回退出码 1，不看返回码。
        # /select, 和路径必须拼成一个参数串传（list 形式在部分环境不生效）；
        # Windows 文件名不允许双引号，直接包引号安全。
        subprocess.run(f'explorer /select,"{path}"', timeout=10)
        return
    raise DialogUnsupported("当前系统不支持文件管理器定位")


def open_url(url: str) -> None:
    """默认浏览器打开（跨平台）。"""
    import webbrowser
    webbrowser.open(url)


def show_error_message(title: str, message: str) -> None:
    """A double-clicked app has no terminal in which to show startup errors."""
    if IS_MAC:
        from AppKit import NSAlert, NSApplication, NSApplicationActivationPolicyRegular
        from objc import autorelease_pool
        with autorelease_pool():
            app = NSApplication.sharedApplication()
            app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
            app.activateIgnoringOtherApps_(True)
            alert = NSAlert.alloc().init()
            alert.setMessageText_(title)
            alert.setInformativeText_(message)
            alert.addButtonWithTitle_('知道了')
            alert.runModal()
    elif IS_WIN:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
    else:
        print(title + ': ' + message)


def move_to_trash(path: Path) -> None:
    """把目录/文件移进系统废纸篓（可恢复，符合"绝不永久删除"哲学）。

    mac: 原生 NSFileManager（进废纸篓）；win: VB FileSystem 的 SendToRecycleBin。
    失败抛 RuntimeError，调用方自行兜底（比如提示用户手动删）。
    """
    p = str(Path(path).absolute())
    if IS_MAC:
        trash_with_receipt(Path(p))
        return
    if IS_WIN:
        script = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            f"[Microsoft.VisualBasic.FileIO.FileSystem]::{'DeleteDirectory' if Path(p).is_dir() else 'DeleteFile'}('{p.replace(chr(39), chr(39)*2)}',"
            "'OnlyErrorDialogs','SendToRecycleBin')")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                           capture_output=True, timeout=60,
                           **detached_popen_kwargs())
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[:200] or "回收站移动失败")
        return
    raise RuntimeError("当前系统不支持移入废纸篓，请手动删除")


def _file_reference(path, validate=None):
    """Pin the file identity before the final application-level validation."""
    from Foundation import NSURL
    path = Path(path).absolute()
    original = path.lstat()
    url = NSURL.fileURLWithPath_(str(path)).fileReferenceURL()
    if url is None:
        raise ValueError('文件已变化，无法取得安全的原生文件引用')
    if validate:
        validate()
    pinned = Path(str(url.path())).lstat()
    current = path.lstat()
    identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns)
    if identity(original) != identity(pinned) or identity(original) != identity(current):
        raise ValueError('文件已变化，未执行移动')
    if validate:
        validate()
    return url


def trash_with_receipt(path: Path, *, validate=None) -> Path:
    """Native trash, returning the actual collision-safe destination. Never unlink."""
    if not IS_MAC:
        raise RuntimeError('此清理工具目前需要macOS安全废纸篓支持')
    from Foundation import NSFileManager
    from objc import autorelease_pool
    with autorelease_pool():
        source = _file_reference(path, validate)
        ok, destination, error = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
            source, None, None)
        if not ok or destination is None:
            raise RuntimeError(str(error.localizedDescription()) if error else '系统未能移到废纸篓，原文件已保留')
        return Path(str(destination.path()))


def restore_from_trash(source: Path, destination: Path, *, validate=None) -> None:
    """Native move refuses an existing destination; no overwrite fallback."""
    if not IS_MAC:
        raise RuntimeError('当前系统不支持此恢复方式')
    if destination.exists() or destination.is_symlink():
        raise ValueError('原位置已存在同名文件，未覆盖，请先处理冲突')
    from Foundation import NSFileManager, NSURL
    from objc import autorelease_pool
    with autorelease_pool():
        pinned_source = _file_reference(source, validate)
        ok, error = NSFileManager.defaultManager().moveItemAtURL_toURL_error_(
            pinned_source, NSURL.fileURLWithPath_(str(destination)), None)
        if not ok:
            raise RuntimeError(str(error.localizedDescription()) if error else '无法恢复，废纸篓文件保持原位')


# ═══════════════ 后台进程 ═══════════════

def detached_popen_kwargs() -> dict:
    """让子进程不随父进程/终端退出、不闪黑窗的平台参数。"""
    if IS_WIN:
        # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        return {"creationflags": 0x08000000 | 0x00000200}
    return {"start_new_session": True}


def process_alive(pid: int) -> bool:
    """Probe without sending signals. Treat inaccessible processes as active."""
    try:
        pid = int(pid)
        if pid <= 0:
            return True
        if IS_WIN:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER (no PID)
            try:
                return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0 = exited
            finally:
                kernel.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError, OverflowError):
        return True


def source_change_ns(path: Path, st: os.stat_result) -> int:
    """Windows st_ctime reports creation, so read the file change timestamp."""
    if not IS_WIN:
        return st.st_ctime_ns
    import ctypes
    import msvcrt
    from ctypes import wintypes
    info = (ctypes.c_longlong * 5)()  # FILE_BASIC_INFO, ChangeTime is fourth
    query = ctypes.WinDLL("kernel32").GetFileInformationByHandleEx
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    query.restype = wintypes.BOOL
    try:
        with path.open('rb') as stream:
            handle = msvcrt.get_osfhandle(stream.fileno())
            if query(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
                return (info[3] - 116444736000000000) * 100
    except OSError:
        pass
    return st.st_ctime_ns


def pid_command(pid: int) -> str:
    """查进程命令行（验明正身用）；查不到返回空串。"""
    try:
        if IS_WIN:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", _PS_PREFIX +
                 f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine"],
                capture_output=True, timeout=10).stdout
            return out.decode("utf-8", errors="replace").strip()
        out = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="],
                             capture_output=True, text=True, timeout=5).stdout
        return out.strip()
    except (subprocess.SubprocessError, OSError, ValueError):
        return ""


# ═══════════════ 浏览白名单 ═══════════════

def allowed_browse_roots() -> list[Path]:
    """允许浏览/导出的根：mac=/Volumes+主目录；Windows=所有盘符+主目录。
    额外白名单走 YEEHX_FS_ROOTS（os.pathsep 分隔：mac 冒号 / Windows 分号）。"""
    if IS_WIN:
        roots = [*win_drives(), Path.home()]
    else:
        roots = [Path("/Volumes"), Path.home()]
    for part in (os.environ.get("YEEHX_FS_ROOTS") or "").split(os.pathsep):
        if part.strip():
            roots.append(Path(part.strip()))
    return roots


def denied_browse_roots() -> list[Path]:
    """白名单内仍要拒绝的系统目录（Windows 盘符全放行后，系统区必须挡回去）。"""
    if not IS_WIN:
        return []
    out: list[Path] = []
    for env in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        v = os.environ.get(env)
        if v:
            out.append(Path(v))
    out.append(Path.home() / "AppData")
    return out
