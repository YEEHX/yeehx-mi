from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from app.desktop_bridge import DesktopHost, DesktopLaunchLock, WindowAPI, reference_url, send_to_existing_desktop


def test_native_drop_preserves_same_names_percent_and_unicode(tmp_path):
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    calls, done = [], threading.Event()
    def evaluate(js):
        calls.append(js); done.set()
    window = SimpleNamespace(get_current_url=lambda: reference_url(host.base_url), evaluate_js=evaluate)
    host._tool_window = window
    paths = [str(tmp_path / part / '同名%20.jpg') for part in ('A', 'B')]
    assert host.native_drop(window, paths + [paths[0]])
    assert done.wait(2)
    payload = calls[0].split('{detail:', 1)[1].removesuffix('}))')
    assert json.loads(payload)['paths'] == paths
    assert not host.native_drop(object(), paths)


def test_native_drop_does_not_deliver_to_navigated_page(tmp_path):
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    calls, checked = [], threading.Event()
    def current():
        checked.set(); return 'https://external.invalid/'
    window = SimpleNamespace(get_current_url=current, evaluate_js=calls.append)
    host._tool_window = window
    host.native_drop(window, [str(tmp_path / 'a.jpg')])
    assert checked.wait(2)
    assert calls == []


def test_bridge_refuses_foreign_window_origin(tmp_path):
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    api = WindowAPI(host)
    api._window = SimpleNamespace(get_current_url=lambda: 'http://127.0.0.1:9999/')
    with pytest.raises(RuntimeError, match='本机'):
        api.choose_files()


def test_shortcut_uses_authenticated_existing_gui_and_preserves_other_registry(tmp_path):
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    calls = []
    host.open_reference = lambda ids, job_id=None: calls.append(ids) or {'opened': True}
    host.start_coordinator()
    try:
        assert send_to_existing_desktop(host.base_url, tmp_path, ['a123'])
        assert calls == [['a123']]
        assert not send_to_existing_desktop('http://127.0.0.1:9999', tmp_path)
        req = Request(f'http://127.0.0.1:{host._server.server_port}/open-reference', data=b'{}', method='POST')
        with pytest.raises(HTTPError) as error:
            urlopen(req, timeout=2)
        assert error.value.code == 403
        assert calls == [['a123']]
        host._registry.write_text(json.dumps({'token': 'another-owner'}))
    finally:
        host.close()
    assert host._registry.exists()


def test_coordinator_needs_no_dns_and_closes_listener_and_thread(monkeypatch, tmp_path):
    def forbidden_dns(*args, **kwargs):
        raise AssertionError('local desktop IPC must not query DNS')
    monkeypatch.setattr(socket, 'getfqdn', forbidden_dns)
    monkeypatch.setattr(socket, 'gethostbyaddr', forbidden_dns)
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    calls = []
    host.open_reference = lambda ids, job_id=None: calls.append(ids) or {'opened': True}
    try:
        host.start_coordinator()
        listener, thread = host._server, host._server_thread
        address = listener.server_address
        assert address[0] == '127.0.0.1'
        assert listener.server_name == '127.0.0.1'
        assert send_to_existing_desktop(host.base_url, tmp_path, ['asset-dns-independent'])
        request = Request(f'http://127.0.0.1:{address[1]}/open-reference', data=b'{}',
                          headers={'Authorization': 'Bearer invalid-token'}, method='POST')
        with pytest.raises(HTTPError) as error:
            urlopen(request, timeout=2)
        assert error.value.code == 403
        error.value.close()
        assert calls == [['asset-dns-independent']]
    finally:
        host.close()
    assert listener.socket.fileno() == -1
    assert not thread.is_alive()
    assert host._server is None
    assert not host._registry.exists()
    with socket.socket() as probe:
        probe.settimeout(0.2)
        assert probe.connect_ex(address) != 0
    host.close()  # Closing an already closed window remains safe.


def test_reopening_tool_delivers_selection_without_reloading_batch(monkeypatch, tmp_path):
    calls = []
    delivered = threading.Event()
    def evaluate(js):
        calls.append(('event', js)); delivered.set()
    window = SimpleNamespace(evaluate_js=evaluate,
        events=SimpleNamespace(loaded=SimpleNamespace(wait=lambda _:True)),
        restore=lambda:calls.append(('restore',)),show=lambda:calls.append(('show',)))
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=[window]))
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    host._tool_window = window
    assert host.open_reference(['a123']) == {'opened': True, 'reused': True}
    assert delivered.wait(2)
    assert 'miying-assets' in next(c[1] for c in calls if c[0] == 'event')
    assert [c for c in calls if c[0] != 'event'] == [('restore',), ('show',)]


def test_library_and_tools_reuse_one_host_and_open_asset_keeps_tool(monkeypatch, tmp_path):
    windows, events = [], []
    def create(title, **kwargs):
        w = SimpleNamespace(title=title, url=kwargs['url'], api=kwargs['js_api'],
            events=SimpleNamespace(loaded=SimpleNamespace(wait=lambda _:True)),
            evaluate_js=lambda js:events.append(js), restore=lambda:None, show=lambda:None)
        windows.append(w)
        return w
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=windows, create_window=create))
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    assert host.open_reference()['reused'] is False
    tool = windows[0]
    assert host.open_asset('a123')['reused'] is False
    library = windows[1]
    assert 'asset_id=a123' in library.url
    assert host.open_library()['reused'] is True
    assert host.open_reference()['reused'] is True
    assert windows == [tool, library]
    # Closing only the library lets the existing tool create a replacement.
    windows.remove(library)
    assert host.open_asset('a456')['reused'] is False
    assert windows[0] is tool
    assert 'asset_id=a456' in windows[1].url
    assert host.open_tool('reference-search')['reused'] is False
    assert host.open_tool('dji-cleanup')['reused'] is False
    with pytest.raises(ValueError, match='未知'):
        host.open_tool('../untrusted')


def test_authenticated_coordinator_dispatches_library_and_allowed_tools(tmp_path):
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    calls = []
    host.open_library = lambda asset_id=None:calls.append(('library',asset_id)) or {'opened':True}
    host.open_tool = lambda tool, ids=None, job_id=None, folder=None:calls.append((tool,ids,job_id,folder)) or {'opened':True}
    host.start_coordinator()
    try:
        assert send_to_existing_desktop(host.base_url,tmp_path,['a123'],target='library')
        assert send_to_existing_desktop(host.base_url,tmp_path,target='reference-search')
        folder = '/Volumes/素材 库/同名%20'
        assert send_to_existing_desktop(host.base_url,tmp_path,target='dji-cleanup',folder=folder)
        assert calls == [('library','a123'),('reference-search',[],None,None),('dji-cleanup',[],None,folder)]
    finally:
        host.close()


def test_launch_lock_serializes_processes_and_releases_after_timeout(tmp_path):
    script = '''
import sys
from app.desktop_bridge import DesktopLaunchLock
try:
    with DesktopLaunchLock(sys.argv[1], timeout=.1):
        print('acquired')
except TimeoutError:
    print('busy')
'''
    with DesktopLaunchLock(tmp_path):
        blocked = subprocess.run([sys.executable, '-c', script, str(tmp_path)],
            check=True, capture_output=True, text=True, timeout=5)
        assert blocked.stdout.strip() == 'busy'
    acquired = subprocess.run([sys.executable, '-c', script, str(tmp_path)],
        check=True, capture_output=True, text=True, timeout=5)
    assert acquired.stdout.strip() == 'acquired'


def test_dji_folder_link_and_reuse_preserve_exact_path(monkeypatch, tmp_path):
    from urllib.parse import parse_qs, urlsplit
    windows, delivered = [], threading.Event()
    received = []
    def create(title, **kwargs):
        def evaluate(js):
            received.append(js); delivered.set()
        window = SimpleNamespace(url=kwargs['url'], api=kwargs['js_api'],
            events=SimpleNamespace(loaded=SimpleNamespace(wait=lambda _:True)),
            evaluate_js=evaluate, restore=lambda:None, show=lambda:None)
        windows.append(window)
        return window
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=windows, create_window=create))
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    folder = str(tmp_path / '中文 文件夹%20')
    assert host.open_tool('dji-cleanup', folder=folder)['reused'] is False
    assert parse_qs(urlsplit(windows[0].url).query)['folder'] == [folder]
    assert host.open_tool('dji-cleanup', folder=folder)['reused'] is True
    assert delivered.wait(2)
    assert json.dumps({'folder': folder}) in received[0]
    assert 'miying-folder' in received[0]
    with pytest.raises(ValueError, match='文件夹'):
        host.open_tool('dji-cleanup', folder='relative/path')
    with pytest.raises(ValueError, match='文件夹'):
        host.open_tool('reference-spec', folder=folder)


@pytest.mark.skipif(sys.platform != 'darwin', reason='native Finder folder pasteboard')
def test_native_directory_pasteboard_reaches_dji_window(tmp_path):
    import AppKit
    from Foundation import NSURL
    from app.core.osplat import _native_file_drop_paths
    folder = tmp_path / '目录 %20 同名'
    folder.mkdir()
    board = AppKit.NSPasteboard.pasteboardWithUniqueName()
    done, calls = threading.Event(), []
    def evaluate(js):
        calls.append(js); done.set()
    host = DesktopHost('http://127.0.0.1:8788', tmp_path / 'ipc')
    window = SimpleNamespace(get_current_url=lambda:host.base_url + '/web/dji-cleanup.html', evaluate_js=evaluate)
    host._tool_windows['dji-cleanup'] = window
    try:
        assert board.writeObjects_([NSURL.fileURLWithPath_isDirectory_(str(folder), True)])
        sender = SimpleNamespace(draggingSource=lambda:None, draggingPasteboard=lambda:board)
        paths = _native_file_drop_paths(sender)
        assert paths == [str(folder)]
        assert host.native_drop(window, paths)
        assert done.wait(2)
        payload = calls[0].split('{detail:', 1)[1].removesuffix('}))')
        assert json.loads(payload) == {'paths':[str(folder)]}
    finally:
        board.releaseGlobally()


def test_coordinator_registry_failure_closes_unstarted_server_without_hanging(monkeypatch, tmp_path):
    import app.desktop_bridge as bridge
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    def fail_open(*args, **kwargs):
        raise OSError('registry unavailable')
    monkeypatch.setattr(bridge.os, 'open', fail_open)
    with pytest.raises(OSError, match='registry unavailable'):
        host.start_coordinator()
    listener = host._server
    finished = threading.Event()
    def close():
        host.close()
        finished.set()
    thread = threading.Thread(target=close, daemon=True)
    thread.start()
    assert finished.wait(2), 'unstarted server shutdown must not hang'
    assert listener.socket.fileno() == -1


@pytest.mark.parametrize('record', [[], None, {'base_url':'http://127.0.0.1:8788','pid':None,'port':1},
    {'base_url':'http://127.0.0.1:8788','pid':1,'port':70000,'token':'x'}])
def test_invalid_desktop_registry_falls_back_without_crashing(tmp_path, record):
    (tmp_path / 'desktop-session.json').write_text(json.dumps(record))
    assert not send_to_existing_desktop('http://127.0.0.1:8788', tmp_path)


def test_native_drop_rejects_different_scheme_on_same_host(tmp_path):
    host = DesktopHost('http://127.0.0.1:8788', tmp_path)
    calls, checked = [], threading.Event()
    def current():
        checked.set()
        return 'https://127.0.0.1:8788/web/reference-spec.html'
    window = SimpleNamespace(get_current_url=current, evaluate_js=calls.append)
    host._tool_window = window
    host.native_drop(window, [str(tmp_path / 'a.jpg')])
    assert checked.wait(2)
    assert calls == []


def test_closing_reused_desktop_preserves_existing_server_process(monkeypatch, tmp_path):
    from app import desktop
    existing = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(20)'])
    marker = tmp_path / 'server.pid'
    marker.write_text(str(existing.pid))
    monkeypatch.setattr(desktop, '_OWN_PROC', None)
    monkeypatch.setattr(desktop, 'PIDF', marker)
    try:
        desktop._stop_service()
        assert existing.poll() is None
        assert marker.read_text() == str(existing.pid)
    finally:
        existing.terminate()
        existing.wait(timeout=3)


def test_closing_owner_stops_only_owned_process_and_preserves_foreign_pidfile(monkeypatch, tmp_path):
    from app import desktop
    owned = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(20)'])
    existing = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(20)'])
    marker = tmp_path / 'server.pid'
    marker.write_text(str(existing.pid))
    monkeypatch.setattr(desktop, '_OWN_PROC', owned)
    monkeypatch.setattr(desktop, 'PIDF', marker)
    try:
        desktop._stop_service()
        assert owned.poll() is not None
        assert existing.poll() is None
        assert marker.read_text() == str(existing.pid)
        assert desktop._OWN_PROC is None
    finally:
        for process in (owned, existing):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=3)


def test_truncated_coordinator_reply_falls_back_without_stopping_anything(tmp_path):
    """A real socket sends the same short Content-Length reply seen on reopen."""
    import os
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    received = []

    class TruncatedReply(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.send_header('Content-Length', '32')
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True  # closes with 0 of the promised 32 bytes

    server = ThreadingHTTPServer(('127.0.0.1', 0), TruncatedReply)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    registry = tmp_path / 'desktop-session.json'
    saved = json.dumps({'base_url':'http://127.0.0.1:8788','pid':os.getpid(),
                        'port':server.server_port,'token':'test-local-only','protocol':2})
    registry.write_text(saved)
    try:
        assert not send_to_existing_desktop('http://127.0.0.1:8788', tmp_path, target='library')
        assert received == [{'target':'library','asset_ids':[],'job_id':None,'folder':None}]
        assert registry.read_text() == saved
        assert thread.is_alive() and server.socket.fileno() != -1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize('payload', [[], None, 'not-a-coordinator-reply'])
def test_non_object_coordinator_reply_falls_back(monkeypatch, tmp_path, payload):
    import io
    import os
    from app import desktop_bridge
    (tmp_path / 'desktop-session.json').write_text(json.dumps({
        'base_url':'http://127.0.0.1:8788', 'pid':os.getpid(), 'port':1,
        'token':'test-local-only', 'protocol':2}))
    monkeypatch.setattr(desktop_bridge, 'urlopen', lambda *_a, **_k:io.BytesIO(json.dumps(payload).encode()))
    assert not send_to_existing_desktop('http://127.0.0.1:8788', tmp_path, target='library')
