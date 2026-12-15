"""桌面壳冷启动：原生窗口显示后只导航一次，不轮询或强制重载。"""
import inspect
from types import SimpleNamespace
import pytest

from app import desktop


@pytest.mark.parametrize('protocol', [None, 1, 3])
def test_existing_incompatible_service_is_not_reused_or_stopped(monkeypatch, tmp_path, protocol):
    import requests
    from app import desktop_bridge
    health = {'ok': True}
    if protocol is not None:
        health['desktop_protocol'] = protocol
    monkeypatch.setattr(requests, 'get', lambda *a, **kw:SimpleNamespace(json=lambda:health))
    monkeypatch.setattr(desktop, 'OUT_DIR', tmp_path)
    monkeypatch.setattr(desktop, '_spawn', lambda:pytest.fail('must not spawn over existing old service'))
    monkeypatch.setattr(desktop, '_stop_service', lambda:pytest.fail('must not stop existing service'))
    monkeypatch.setattr(desktop_bridge, 'send_to_existing_desktop', lambda *a,**kw:pytest.fail('must not reuse incompatible GUI'))
    messages = []
    monkeypatch.setattr(desktop.osplat, 'show_error_message', lambda title,message:messages.append((title,message)))
    assert desktop.main([]) == 1
    assert messages and '版本不兼容' in messages[0][1]


def test_compatible_existing_service_can_reuse_desktop(monkeypatch, tmp_path):
    import requests
    from app import desktop_bridge
    monkeypatch.setattr(requests, 'get', lambda *a, **kw:SimpleNamespace(json=lambda:{'ok':True,'desktop_protocol':2}))
    monkeypatch.setattr(desktop, 'OUT_DIR', tmp_path)
    calls = []
    monkeypatch.setattr(desktop_bridge, 'send_to_existing_desktop', lambda *a,**kw:calls.append(kw) or True)
    monkeypatch.setattr(desktop, '_spawn', lambda:pytest.fail('must reuse healthy existing service'))
    assert desktop.main(['--tool', 'reference-spec']) == 0
    assert calls == [{'target':'reference-spec'}]


def test_window_shell_waits_for_shown_and_only_navigates_once(monkeypatch):
    calls = []

    class Shown:
        def wait(self, timeout):
            calls.append(("shown", timeout))
            return True

    class Window:
        events = SimpleNamespace(shown=Shown())

        def load_url(self, url):
            calls.append(("load", url))

    monkeypatch.setattr(desktop.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(desktop.time, "time_ns", lambda: 123456)
    desktop._load_app_when_window_ready(Window())

    assert calls[0] == ("shown", 10)
    assert calls == [("shown", 10), ("load", desktop.URL + "/?ui=123456")]


def test_window_shell_never_reloads_when_navigation_is_slow(monkeypatch):
    calls = []

    class Shown:
        def wait(self, timeout):
            calls.append(("shown", timeout))
            return False

    class Window:
        events = SimpleNamespace(shown=Shown())

        def load_url(self, url):
            calls.append(("load", url))

    monkeypatch.setattr(desktop.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(desktop.time, "time_ns", lambda: 987654)
    desktop._load_app_when_window_ready(Window())

    assert calls == [("shown", 10), ("load", desktop.URL + "/?ui=987654")]


def test_each_window_bypasses_previous_html_without_clearing_user_data(monkeypatch):
    urls = []
    ticks = iter([100, 200])
    window = SimpleNamespace(events=SimpleNamespace(shown=SimpleNamespace(wait=lambda _: True)), load_url=urls.append)
    monkeypatch.setattr(desktop.time, "sleep", lambda _: None)
    monkeypatch.setattr(desktop.time, "time_ns", lambda: next(ticks))
    desktop._load_app_when_window_ready(window)
    desktop._load_app_when_window_ready(window)
    assert urls == [desktop.URL + "/?ui=100", desktop.URL + "/?ui=200"]


def test_entry_page_is_not_cached_and_contains_both_buffer_buttons():
    from starlette.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        for url in ("/", "/?ui=123456"):
            response = client.get(url)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert 'id="lbCache"' in response.text
            assert 'id="dpCache"' in response.text
            assert '/web/video-cache.js' in response.text
        assert client.get('/web/video-cache.js').status_code == 200


def test_large_library_cover_backfill_does_not_block_server_startup():
    from app import main

    assert "_backfill_covers()" not in inspect.getsource(main._startup)
    assert "_backfill_covers()" not in inspect.getsource(main._startup_maintenance)
    assert "recover_stale()" in inspect.getsource(main._startup_maintenance)


def test_truncated_gui_reuse_reply_opens_new_window_on_existing_service(monkeypatch, tmp_path):
    import json
    import os
    import sys
    from http.client import IncompleteRead
    from app import desktop_bridge
    calls = []
    (tmp_path / 'desktop-session.json').write_text(json.dumps({
        'base_url':desktop.URL, 'pid':os.getpid(), 'port':1, 'token':'test-local-only', 'protocol':2}))

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): raise IncompleteRead(b'', 32)

    class Host:
        def __init__(self, *_): pass
        def native_drop(self, *_): pass
        def open_library(self): calls.append('new-window')
        def start_coordinator(self): calls.append('new-coordinator')
        def close(self): calls.append('close-own-coordinator')

    monkeypatch.setattr(desktop_bridge, 'urlopen', lambda *_a, **_k:Response())
    monkeypatch.setattr(desktop_bridge, 'DesktopHost', Host)
    monkeypatch.setattr(desktop_bridge, 'install_reopen_handler', lambda *_:None)
    monkeypatch.setattr(desktop, '_alive', lambda:True)
    monkeypatch.setattr(desktop, '_OWN_PROC', None)
    monkeypatch.setattr(desktop, 'OUT_DIR', tmp_path)
    monkeypatch.setattr(desktop, '_spawn', lambda:pytest.fail('must not replace healthy existing service'))
    monkeypatch.setattr(desktop.osplat, 'install_native_drop_handler', lambda *_:None)
    monkeypatch.setattr(desktop.signal, 'signal', lambda *_:None)
    monkeypatch.setattr(desktop.os, 'kill', lambda _pid, sig:None if sig == 0 else pytest.fail('must not signal existing process'))
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(settings={}, start=lambda **_:calls.append('gui-loop')))
    assert desktop.main([]) == 0
    assert calls == ['new-window','new-coordinator','gui-loop','close-own-coordinator']
    assert desktop._OWN_PROC is None


def test_health_probe_already_tolerates_truncated_requests_response(monkeypatch):
    import requests
    def interrupted(*_args, **_kwargs):
        raise requests.exceptions.ChunkedEncodingError('IncompleteRead(0 bytes read, 32 more expected)')
    monkeypatch.setattr(requests, 'get', interrupted)
    assert desktop._alive() is False


@pytest.mark.parametrize('owns_service', [False, True])
@pytest.mark.parametrize('close_fails', [False, True])
def test_native_quit_cleans_owned_service_without_gui_loop_return(monkeypatch, tmp_path, owns_service, close_fails):
    """Invoke the actual Cocoa selector with inert native/process substitutes."""
    import sys
    from app import desktop_bridge
    callbacks, calls = {}, []

    def selector(function, *, selector, signature):
        callbacks[selector] = function
        return function

    class Delegate:
        # Quit confirmation remains pywebview's responsibility.
        applicationShouldTerminate_ = object()

    should_terminate = Delegate.applicationShouldTerminate_
    objc = SimpleNamespace(_C_NSBOOL=b'Z', selector=selector,
        classAddMethods=lambda cls, methods:calls.append('install'))
    monkeypatch.setitem(sys.modules, 'objc', objc)
    monkeypatch.setitem(sys.modules, 'webview.platforms.cocoa',
        SimpleNamespace(BrowserView=SimpleNamespace(AppDelegate=Delegate)))
    monkeypatch.setattr(desktop_bridge.osplat, 'IS_MAC', True)
    monkeypatch.setattr(desktop_bridge, '_REOPEN_INSTALLED', False)
    monkeypatch.setattr(desktop_bridge, '_REOPEN_CALLBACK', None)
    monkeypatch.setattr(desktop_bridge, '_TERMINATE_CALLBACK', None)

    def close():
        calls.append('close-coordinator')
        if close_fails:
            raise OSError('test coordinator failure')

    host = SimpleNamespace(open_library=lambda:calls.append('reopen'), close=close)
    owned = SimpleNamespace(pid=42, poll=lambda:None,
        terminate=lambda:calls.append('terminate-owned'),
        wait=lambda timeout:calls.append(('wait-owned', timeout)),
        kill=lambda:pytest.fail('graceful owned shutdown should succeed'))
    marker = tmp_path / 'server.pid'
    marker.write_text('9898')  # Never remove another service's PID record.
    monkeypatch.setattr(desktop, 'PIDF', marker)
    monkeypatch.setattr(desktop, '_OWN_PROC', owned if owns_service else None)
    desktop_bridge.install_reopen_handler(host, 'library', desktop._stop_service)
    assert set(callbacks) == {b'applicationShouldHandleReopen:hasVisibleWindows:', b'applicationWillTerminate:'}
    assert Delegate.applicationShouldTerminate_ is should_terminate
    assert calls == ['install']

    # No webview.start return or desktop.main finally occurs in this path.
    callbacks[b'applicationWillTerminate:'](None, None)
    expected = ['install', 'close-coordinator']
    if owns_service:
        expected += ['terminate-owned', ('wait-owned', 5)]
    assert calls == expected
    assert desktop._OWN_PROC is None
    assert marker.read_text() == '9898'
    callbacks[b'applicationWillTerminate:'](None, None)
    assert calls == expected, 'duplicate termination must not repeat cleanup'
