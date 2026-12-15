"""Local desktop capabilities shared by the library and reference-image window.

The HTTP application never owns desktop windows. A private loopback coordinator
lets the shortcut reuse the same GUI process, so closing either window cannot
stop a service still used by the other one.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from app.core import osplat

TOOL_PAGES = {
    'reference-spec': ('reference-spec.html', '参考图导出 · 觅影'),
    'reference-search': ('reference-search.html', '参考图找素材 · 觅影'),
    'dji-cleanup': ('dji-cleanup.html', 'DJI 辅助文件清理 · 觅影'),
}

_REOPEN_CALLBACK = None
_TERMINATE_CALLBACK = None
_REOPEN_INSTALLED = False


def install_reopen_handler(host, target, on_terminate=None):
    """Handle native reopen and Quit, which can bypass Python's GUI-loop finally."""
    if not osplat.IS_MAC:
        return
    global _REOPEN_CALLBACK, _TERMINATE_CALLBACK, _REOPEN_INSTALLED
    _REOPEN_CALLBACK = (host.open_library if target == 'library' else
                        lambda: host.open_tool(target))
    def cleanup():
        try:
            host.close()
        finally:
            if on_terminate is not None:
                on_terminate()
    _TERMINATE_CALLBACK = cleanup
    if _REOPEN_INSTALLED:
        return
    import objc
    from webview.platforms.cocoa import BrowserView
    def applicationShouldHandleReopen_hasVisibleWindows_(self, app, visible):
        def reopen():
            try:
                if _REOPEN_CALLBACK:
                    _REOPEN_CALLBACK()
            except Exception:
                pass
        threading.Thread(target=reopen, name='miying-reopen', daemon=True).start()
        return True
    def applicationWillTerminate_(self, notification):
        # Cocoa's terminate: may exit the interpreter without returning from
        # webview.start(). Run synchronously before that exit, only once. This
        # notification follows accepted application termination, not one window
        # closing or a cancelled Quit confirmation.
        global _TERMINATE_CALLBACK
        callback, _TERMINATE_CALLBACK = _TERMINATE_CALLBACK, None
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                print(f'桌面退出清理未完成：{exc}')
    objc.classAddMethods(BrowserView.AppDelegate, [
        objc.selector(applicationShouldHandleReopen_hasVisibleWindows_,
            selector=b'applicationShouldHandleReopen:hasVisibleWindows:',
            signature=objc._C_NSBOOL + b'@:@' + objc._C_NSBOOL),
        objc.selector(applicationWillTerminate_, selector=b'applicationWillTerminate:',
            signature=b'v@:@'),
    ])
    _REOPEN_INSTALLED = True


class DesktopLaunchLock:
    """Serialize cooperative desktop starts without terminating any process."""
    def __init__(self, out_dir, timeout=70):
        self.path = Path(out_dir) / 'desktop-launch.lock'
        self.timeout = timeout
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, 'a+b')
        # Reading a byte locked by another instance fails on Windows.
        # Both flock and msvcrt.locking can lock past the end of an empty file.
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if osplat.IS_WIN:
                    import msvcrt
                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    self.handle.close(); self.handle = None
                    raise TimeoutError('另一个觅影窗口仍在启动，请稍后重试')
                time.sleep(0.05)

    def __exit__(self, *_):
        if self.handle is not None:
            if osplat.IS_WIN:
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close(); self.handle = None


class _LoopbackHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer asks DNS for a display name, even for 127.0.0.1. This IPC
        # listener starts on the GUI thread; a slow resolver must not delay it.
        TCPServer.server_bind(self)
        self.server_name = '127.0.0.1'
        self.server_port = self.server_address[1]


def reference_url(base: str, asset_ids=None, job_id=None) -> str:
    ids = [str(a) for a in (asset_ids or []) if isinstance(a, str) and len(a) < 128]
    query = {'asset_ids': ','.join(ids)} if ids else {}
    if isinstance(job_id, str) and 0 < len(job_id) < 128:
        query['job_id'] = job_id
    return base.rstrip('/') + '/web/reference-spec.html' + ('?' + urlencode(query) if query else '')


class WindowAPI:
    def __init__(self, host, *, tool=False):
        self._host = host
        self._window = None
        self._tool = tool
        self._drag_manifests = {}
        self._drag_lock = threading.Lock()

    def _trusted(self):
        if self._window is None:
            raise RuntimeError('桌面窗口尚未就绪')
        current = urlsplit(self._window.get_current_url() or '')
        expected = urlsplit(self._host.base_url)
        if (current.scheme, current.netloc) != (expected.scheme, expected.netloc):
            raise RuntimeError('此桌面功能仅供本机觅影页面使用')

    def open_reference_spec(self, asset_ids=None, job_id=None):
        self._trusted()
        return self._host.open_reference(asset_ids, job_id)

    def open_library(self):
        self._trusted()
        return self._host.open_library()

    def open_asset(self, asset_id):
        self._trusted()
        return self._host.open_asset(asset_id)

    def open_tool(self, tool, asset_ids=None, job_id=None, folder=None):
        self._trusted()
        return self._host.open_tool(tool, asset_ids, job_id, folder)

    def copy_asset_files(self, asset_ids):
        self._trusted()
        paths = _asset_file_paths(asset_ids)
        if not osplat.IS_MAC:
            raise RuntimeError('复制真实文件目前仅支持 macOS 桌面窗口')
        from AppKit import NSPasteboard
        from Foundation import NSURL
        board = NSPasteboard.generalPasteboard()
        board.clearContents()
        if not board.writeObjects_([NSURL.fileURLWithPath_(p) for p in paths]):
            raise RuntimeError('无法把文件引用放入系统剪贴板')
        return {'copied': True, 'count': len(paths), 'operation': 'copy', 'paths': paths}

    def drag_asset_files(self, asset_ids):
        self._trusted()
        paths = _asset_file_paths(asset_ids)
        if not osplat.IS_MAC:
            raise RuntimeError('拖出真实文件目前仅支持 macOS 桌面窗口')
        return _begin_native_file_drag(self._window, paths)

    def prepare_asset_drag(self, asset_ids):
        """Resolve volume identities and file URLs before the mouse gesture."""
        self._trusted()
        if not osplat.IS_MAC:
            raise RuntimeError('拖出真实文件目前仅支持 macOS 桌面窗口')
        paths = _asset_file_paths(asset_ids)
        files = [_drag_file_identity(path) for path in paths]
        token, now = secrets.token_urlsafe(24), time.monotonic()
        with self._drag_lock:
            self._drag_manifests = {k: v for k, v in self._drag_manifests.items()
                                    if now - v['created'] < 90}
            # Keep room for visible-card prewarming plus selection manifests.
            # This bounded per-window cache contains metadata only, never media.
            while len(self._drag_manifests) >= 128:
                self._drag_manifests.pop(next(iter(self._drag_manifests)))
            self._drag_manifests[token] = {'created': now, 'files': files}
        return {'token': token, 'count': len(paths), 'expires_in': 90,
                'filenames': [Path(path).name for path in paths], 'operation': 'copy'}

    def drag_prepared_files(self, token):
        self._trusted()
        if not isinstance(token, str):
            raise ValueError('拖出清单无效，请重新选择素材')
        with self._drag_lock:
            prepared = self._drag_manifests.pop(token, None)
        if not prepared or time.monotonic() - prepared['created'] >= 90:
            raise ValueError('拖出清单已过期，请再次拖动画面')
        # A remount/replacement after preparation must never redirect the drag
        # to a same-named file on another volume. No database/disk discovery here.
        for item in prepared['files']:
            if _drag_file_identity(item['path']) != item:
                raise ValueError('原文件或硬盘已变化，请重新选择后再拖出')
        return _begin_native_file_drag(self._window, [item['path'] for item in prepared['files']])

    def choose_files(self):
        self._trusted()
        import webview
        paths = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True)
        return {'paths': list(paths or [])}

    def choose_folder(self):
        self._trusted()
        import webview
        paths = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        return {'path': str(paths[0]) if paths else None}


class DesktopHost:
    def __init__(self, base_url: str, out_dir: Path):
        self.base_url = base_url.rstrip('/')
        self.out_dir = Path(out_dir)
        self._tool_window = None
        self._tool_windows = {}
        self._library_window = None
        self._closing = False
        self._lock = threading.RLock()
        self._server = None
        self._server_thread = None
        self._token = secrets.token_urlsafe(32)
        self._registry = self.out_dir / 'desktop-session.json'

    def bind(self, window, api):
        api._window = window

    @staticmethod
    def _send_event(window, event, detail):
        """Never synchronously evaluate JS from a Cocoa event callback."""
        def send():
            try:
                import webview
                if not window.events.loaded.wait(10) or window not in webview.windows:
                    return
                window.evaluate_js('window.dispatchEvent(new CustomEvent(' + json.dumps(event)
                                   + ',{detail:' + json.dumps(detail) + '}))')
            except Exception:
                pass  # Closing a window invalidates pending delivery.
        threading.Thread(target=send, name='miying-window-event', daemon=True).start()

    def open_library(self, asset_id=None):
        if asset_id is not None and (not isinstance(asset_id, str) or not 0 < len(asset_id) < 128):
            raise ValueError('无效素材标识')
        return self._open_window('library', [asset_id] if asset_id else None)

    def open_asset(self, asset_id):
        if not asset_id:
            raise ValueError('无效素材标识')
        return self.open_library(asset_id)

    def open_reference(self, asset_ids=None, job_id=None):
        return self.open_tool('reference-spec', asset_ids, job_id)

    def open_tool(self, tool, asset_ids=None, job_id=None, folder=None):
        if not isinstance(tool, str) or tool not in TOOL_PAGES:
            raise ValueError('未知工具窗口')
        if folder is not None and (tool != 'dji-cleanup' or not isinstance(folder, str)
                or not folder or '\x00' in folder or not Path(folder).is_absolute()):
            raise ValueError('无效文件夹路径')
        return self._open_window(tool, asset_ids, job_id, folder)

    def _open_window(self, target, asset_ids=None, job_id=None, folder=None):
        import webview
        if asset_ids is not None and (not isinstance(asset_ids, list) or
                any(not isinstance(i, str) or not 0 < len(i) < 128 for i in asset_ids)):
            raise ValueError('无效素材列表')
        if job_id is not None and (not isinstance(job_id, str) or not 0 < len(job_id) < 128):
            raise ValueError('无效任务标识')
        with self._lock:
            if self._closing:
                raise RuntimeError('桌面窗口正在退出，请稍后重新打开')
            window = (self._library_window if target == 'library' else
                      self._tool_window if target == 'reference-spec' else self._tool_windows.get(target))
            if window in webview.windows:
                # Deliver selection without replacing an in-progress batch.
                if asset_ids:
                    event = 'miying-open-asset' if target == 'library' else 'miying-assets'
                    detail = {'asset_id': asset_ids[0]} if target == 'library' else {'asset_ids': asset_ids}
                    self._send_event(window, event, detail)
                if job_id:
                    self._send_event(window, 'miying-reference-job', {'job_id': job_id})
                if folder:
                    self._send_event(window, 'miying-folder', {'folder': folder})
                window.restore()
                window.show()
                return {'opened': True, 'reused': True}
            query = {'ui': str(time.time_ns())}
            if target == 'library':
                title, path = 'YEEHX · 觅影', '/'
                if asset_ids:
                    query['asset_id'] = asset_ids[0]
                size = {'width': 1440, 'height': 900, 'min_size': (1080, 680)}
            else:
                page, title = TOOL_PAGES[target]
                path = '/web/' + page
                if asset_ids:
                    query['asset_ids'] = ','.join(asset_ids)
                if job_id:
                    query['job_id'] = job_id
                if folder:
                    query['folder'] = folder
                size = {'width': 1040, 'height': 780, 'min_size': (760, 580)}
            api = WindowAPI(self, tool=target != 'library')
            window = webview.create_window(title, url=self.base_url + path + '?' + urlencode(query),
                js_api=api, background_color='#0c0b09', **size)
            self.bind(window, api)
            if target == 'library':
                self._library_window = window
            else:
                self._tool_windows[target] = window
                if target == 'reference-spec':
                    self._tool_window = window
            return {'opened': True, 'reused': False}

    def accepts_native_drop(self, window):
        """UI-thread-safe eligibility check; never evaluate JavaScript here."""
        return window is self._library_window or window is self._tool_window or any(window is w for w in self._tool_windows.values())

    def native_drop(self, window, paths):
        if not self.accepts_native_drop(window):
            return False
        # NSURL.path() already decodes file URLs. Never unquote or match basenames.
        paths = list(dict.fromkeys(str(Path(p)) for p in paths if Path(p).is_absolute()))
        if not paths:
            return False
        payload = json.dumps({'paths': paths}, ensure_ascii=True)
        def send():
            try:
                current = urlsplit(window.get_current_url() or '')
                expected = urlsplit(self.base_url)
                if ((current.scheme, current.netloc) == (expected.scheme, expected.netloc)
                        and current.path in {'/', '/web/index.html', *{'/web/' + page for page, _ in TOOL_PAGES.values()}}):
                    window.evaluate_js("window.dispatchEvent(new CustomEvent('miying-native-drop',{detail:" + payload + '}))')
            except Exception:
                pass  # A closed window cannot receive a late drop.
        threading.Thread(target=send, name='miying-native-drop', daemon=True).start()
        return True

    def start_coordinator(self):
        host = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path not in ('/open-reference', '/open-window') or not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + host._token):
                    self.send_error(403); return
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 <= size <= 65536:
                        raise ValueError('request size')
                    body = json.loads(self.rfile.read(size) or b'{}')
                    if not isinstance(body, dict):
                        raise ValueError('request body')
                    ids = body.get('asset_ids', [])
                    if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
                        raise ValueError('asset_ids')
                    job_id = body.get('job_id')
                    if job_id is not None and (not isinstance(job_id, str) or not 0 < len(job_id) < 128):
                        raise ValueError('job_id')
                    target = 'reference-spec' if self.path == '/open-reference' else body.get('target')
                    if target == 'library':
                        result = host.open_library(ids[0] if ids else None)
                    elif target == 'reference-spec':
                        result = host.open_reference(ids, job_id)
                    else:
                        result = host.open_tool(target, ids, job_id, body.get('folder'))
                except Exception as exc:
                    self.send_error(400, str(exc)); return
                data = json.dumps(result).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
            def log_message(self, *_args):
                pass
        self._server = _LoopbackHTTPServer(('127.0.0.1', 0), Handler)
        self._server.daemon_threads = True
        self.out_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._registry.with_suffix(f'.{os.getpid()}.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump({'pid': os.getpid(), 'port': self._server.server_port, 'token': self._token,
                       'base_url': self.base_url, 'protocol': 2}, f)
        os.replace(tmp, self._registry)
        self._server_thread = threading.Thread(target=self._server.serve_forever, name='miying-desktop-ipc', daemon=True)
        self._server_thread.start()

    def close(self):
        with self._lock:
            self._closing = True
        if self._server:
            # shutdown() waits for serve_forever(): calling it before the
            # thread started (e.g. registry write failure) would hang forever.
            if self._server_thread is not None and self._server_thread.is_alive():
                self._server.shutdown()
                self._server_thread.join(timeout=2)
            self._server.server_close()
            self._server = None
        try:
            record = json.loads(self._registry.read_text())
            if isinstance(record, dict) and record.get('token') == self._token:
                self._registry.unlink()
        except (OSError, ValueError):
            pass


def send_to_existing_desktop(base_url: str, out_dir: Path, asset_ids=None, *, target='reference-spec', job_id=None, folder=None) -> bool:
    if target not in {'library', *TOOL_PAGES}:
        raise ValueError('未知桌面窗口')
    try:
        record = json.loads((Path(out_dir) / 'desktop-session.json').read_text())
        if not isinstance(record, dict):
            return False
        if record.get('base_url') != base_url.rstrip('/'):
            return False
        pid, port = int(record['pid']), int(record['port'])
        if pid <= 0 or not 1 <= port <= 65535 or not isinstance(record.get('token'), str):
            return False
        if not osplat.process_alive(pid):
            return False
        route = '/open-window' if record.get('protocol') == 2 else '/open-reference'
        if route == '/open-reference' and target != 'reference-spec':
            raise RuntimeError('已有较早版本的觅影窗口，请先正常关闭后再打开新入口')
        req = Request(f"http://127.0.0.1:{port}{route}",
            data=json.dumps({'target': target, 'asset_ids': asset_ids or [], 'job_id': job_id, 'folder': folder}).encode(),
            headers={'Authorization': 'Bearer ' + str(record['token']), 'Content-Type': 'application/json'}, method='POST')
        with urlopen(req, timeout=5) as response:
            payload = json.load(response)
            return isinstance(payload, dict) and bool(payload.get('opened'))
    except (OSError, HTTPException, ValueError, KeyError, TypeError, OverflowError):
        # A coordinator may close while a second launch is reading its reply.
        # Truncated/malformed HTTP only means GUI reuse failed: the caller can
        # open a new window against the still-running application service.
        return False



def _asset_file_paths(asset_ids):
    from app.core import assets, folders, volumes, projects
    if not isinstance(asset_ids, list) or not 1 <= len(asset_ids) <= 500:
        raise ValueError('请选择 1 到 500 条素材')
    paths = []
    for aid in dict.fromkeys(asset_ids):
        if not isinstance(aid, str):
            raise ValueError('素材标识无效')
        asset = assets.get(aid)
        if not asset or folders.is_hidden_path(asset['volume_id'], asset['rel_path']):
            raise ValueError('素材不存在或已隐藏')
        source = volumes.abspath(asset)
        if source is None or not source.is_file():
            raise ValueError('素材离线或原文件缺失，请先挂载对应硬盘')
        source = projects._allowed_path(source)
        paths.append(str(source))
    return list(dict.fromkeys(paths))


_DRAG_SOURCE_CLASS = None
_ACTIVE_DRAG_SOURCES = []


def _drag_file_identity(path):
    try:
        stat = Path(path).stat()
        if not Path(path).is_file():
            raise OSError('not a file')
    except OSError as exc:
        raise ValueError('素材离线或原文件缺失，请重新挂载对应硬盘') from exc
    return {'path': str(path), 'device': stat.st_dev, 'inode': stat.st_ino,
            'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}


def _begin_native_file_drag(window, paths):
    """Use AppKit NSURL pasteboard writers, never an HTML card-sort payload."""
    from PyObjCTools import AppHelper
    done, expired, result = threading.Event(), threading.Event(), {}
    def begin():
        global _DRAG_SOURCE_CLASS
        try:
            if expired.is_set():
                return
            import AppKit
            import objc
            from Foundation import NSObject, NSURL, NSMakeRect, NSPoint
            from webview.platforms.cocoa import BrowserView
            instance = BrowserView.instances.get(window.uid)
            if not instance or not instance.webview:
                raise RuntimeError('桌面窗口已关闭')
            if _DRAG_SOURCE_CLASS is None:
                class MiyingFileDragSource(NSObject, protocols=[objc.protocolNamed('NSDraggingSource')]):
                    @objc.typedSelector(b'Q@:@q')
                    def draggingSession_sourceOperationMaskForDraggingContext_(self, session, context):
                        return AppKit.NSDragOperationCopy
                    @objc.typedSelector(b'v@:@' + NSPoint.__typestr__ + b'Q')
                    def draggingSession_endedAtPoint_operation_(self, session, point, operation):
                        DesktopHost._send_event(self.miying_window, 'miying-native-drag-ended',
                            {'accepted': bool(operation), 'cancelled': not bool(operation),
                             'count': self.miying_count, 'operation': 'copy' if operation else 'none'})
                        if self in _ACTIVE_DRAG_SOURCES:
                            _ACTIVE_DRAG_SOURCES.remove(self)
                _DRAG_SOURCE_CLASS = MiyingFileDragSource
            source = _DRAG_SOURCE_CLASS.alloc().init()
            source.miying_window = window
            source.miying_count = len(paths)
            _ACTIVE_DRAG_SOURCES.append(source)
            view = instance.webview
            if not (AppKit.NSEvent.pressedMouseButtons() & 1):
                raise RuntimeError('鼠标已松开，拖出已取消；请按住画面拖到访达或 Final Cut')
            event = AppKit.NSApp.currentEvent()
            if event is None or event.type() not in (AppKit.NSEventTypeLeftMouseDown, AppKit.NSEventTypeLeftMouseDragged):
                # The JS bridge runs off the main thread; currentEvent can be the
                # latest move. It still carries the real mouse location/time.
                if not (AppKit.NSEvent.pressedMouseButtons() & 1):
                    raise RuntimeError('鼠标已松开，拖出已取消；请按住画面拖到访达或 Final Cut')
                location = instance.window.mouseLocationOutsideOfEventStream()
                event = AppKit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                    AppKit.NSEventTypeLeftMouseDragged, location, 0, time.monotonic(), instance.window.windowNumber(), None, 0, 1, 1.0)
            point = view.convertPoint_fromView_(event.locationInWindow(), None)
            items, icons = [], {}
            for index, path in enumerate(paths):
                item = AppKit.NSDraggingItem.alloc().initWithPasteboardWriter_(NSURL.fileURLWithPath_(path))
                extension = Path(path).suffix.lower().removeprefix('.') or 'public.data'
                if extension not in icons:
                    # A file-specific icon can read remote media and take longer
                    # than the gesture. Generic type icons need no original I/O.
                    icons[extension] = AppKit.NSWorkspace.sharedWorkspace().iconForFileType_(extension)
                icon = icons[extension]
                item.setDraggingFrame_contents_(NSMakeRect(point.x + index * 3, point.y + index * 3, 48, 48), icon)
                items.append(item)
            if expired.is_set() or not (AppKit.NSEvent.pressedMouseButtons() & 1):
                raise RuntimeError('鼠标已松开或拖出已超时，已取消；请再次拖动画面')
            session = view.beginDraggingSessionWithItems_event_source_(items, event, source)
            session.setAnimatesToStartingPositionsOnCancelOrFail_(True)
            session.setDraggingFormation_(AppKit.NSDraggingFormationStack)
            session.setDraggingLeaderIndex_(0)
            result.update(started=True, count=len(paths), operation='copy')
        except Exception as exc:
            if 'source' in locals() and source in _ACTIVE_DRAG_SOURCES:
                _ACTIVE_DRAG_SOURCES.remove(source)
            result['error'] = str(exc)
        finally:
            done.set()
    AppHelper.callAfter(begin)
    if not done.wait(5):
        expired.set()
        raise RuntimeError('桌面拖放未响应，请重试')
    if result.get('error'):
        raise RuntimeError(result['error'])
    return result
