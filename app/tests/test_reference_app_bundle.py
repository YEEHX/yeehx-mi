"""Exercise the native interpreter entry using a harmless temporary project."""
from __future__ import annotations

import json
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

from app.build_reference_app import build
from app import __version__


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native launcher")
@pytest.mark.parametrize('mode,bundle_id,arguments', [
    ('reference', 'com.yeehx.mi.reference-spec', ['--tool', 'ai-reference']),
    ('library', 'com.yeehx.mi', []),
])
def test_bundle_preserves_project_path_and_existing_app(tmp_path, mode, bundle_id, arguments):
    project = tmp_path / "觅影 项目 %20"
    (project / "app/.venv/bin").mkdir(parents=True)
    (project / "app/__init__.py").touch()
    (project / "app/.venv/pyvenv.cfg").write_text(
        f"home = {Path(sys.base_prefix) / 'bin'}\ninclude-system-site-packages = false\n"
    )
    (project / "app/desktop.py").write_text('''
import ctypes, json, os, subprocess, sys
cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
cf.CFBundleGetMainBundle.restype = ctypes.c_void_p
cf.CFBundleGetIdentifier.argtypes = [ctypes.c_void_p]
cf.CFBundleGetIdentifier.restype = ctypes.c_void_p
cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long, ctypes.c_uint32]
buf = ctypes.create_string_buffer(1024)
cf.CFStringGetCString(cf.CFBundleGetIdentifier(cf.CFBundleGetMainBundle()), buf, len(buf), 0x08000100)
child = json.loads(subprocess.check_output([sys.executable, '-c',
    'import json,sys; print(json.dumps([sys.executable,sys.prefix]))'], text=True))
print(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv, 'executable': sys.executable,
                  'prefix': sys.prefix, 'child': child,
                  'bundle': os.environ['YEEHX_APP_BUNDLE'], 'bundle_id': buf.value.decode()}))
''')
    python = project / "app/.venv/bin/python"
    python.symlink_to(sys.executable)
    bundle = build(tmp_path / "桌面", project, mode=mode)
    info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    assert info["CFBundlePackageType"] == "APPL"
    assert info["CFBundleVersion"] == info["CFBundleShortVersionString"] == __version__
    with pytest.raises(FileExistsError):
        build(tmp_path / "桌面", project, mode=mode)
    # Moving the APP must not make it resolve Python relative to the new location.
    moved = tmp_path / "已移动 APP.app"
    bundle.rename(moved)
    launcher = moved / "Contents/MacOS/ReferenceTool"
    diagnostic = subprocess.run([str(launcher), "--diagnose"], check=True, capture_output=True, text=True)
    assert json.loads(diagnostic.stdout)["project_root"] == str(project)
    launched = subprocess.run([str(launcher)], check=True, capture_output=True, text=True)
    state = json.loads(launched.stdout)
    assert Path(state['cwd']).samefile(project)
    assert state['argv'] == [str(project / 'app/desktop.py'), *arguments]
    assert state['executable'] == str(python)
    assert state['prefix'] == str(project / 'app/.venv')
    assert state['child'] == [str(python), str(project / 'app/.venv')]
    assert state['bundle'] == str(moved)
    assert state['bundle_id'] == bundle_id
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(moved)], check=True, capture_output=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="real Cocoa lifecycle")
def test_native_cocoa_window_closes_without_post_finalize_callbacks(tmp_path):
    project = tmp_path / '真实 Cocoa 退出'
    (project / 'app').mkdir(parents=True)
    (project / 'app/__init__.py').touch()
    (project / 'app/.venv').symlink_to(Path(sys.prefix), target_is_directory=True)
    (project / 'app/desktop.py').write_text('''
import json, webview
class API:
    def ping(self):
        return 'ok'
window = webview.create_window('觅影退出验证', html='<html><body>isolated lifecycle</body></html>',
                              js_api=API(), hidden=True, width=400, height=300)
state = {}
def finish():
    try:
        state['loaded'] = window.events.loaded.wait(15)
        if state['loaded']:
            state['javascript'] = window.evaluate_js('1 + 1')
    finally:
        window.destroy()
webview.start(finish, private_mode=True)
print(json.dumps(state), flush=True)
''')
    bundle = build(tmp_path / 'apps', project, mode='library')
    launcher = bundle / 'Contents/MacOS/ReferenceTool'
    # Each child owns its hidden WKWebView. No production app or service is used.
    for _ in range(3):
        result = subprocess.run([str(launcher)], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        state = json.loads(result.stdout.strip().splitlines()[-1])
        assert state == {'loaded': True, 'javascript': 2}


@pytest.mark.skipif(sys.platform != 'darwin', reason='real Cocoa multiwindow lifecycle')
def test_native_host_reuses_windows_and_reopens_closed_library(tmp_path):
    project = tmp_path / '真实 Cocoa 多窗口'
    (project / 'app').mkdir(parents=True)
    (project / 'app/__init__.py').touch()
    (project / 'app/.venv').symlink_to(Path(sys.prefix), target_is_directory=True)
    bridge_source = Path(__file__).resolve().parents[1]
    (project / 'app/desktop.py').write_text('''
import app, json, threading, time, webview
from pathlib import Path
app.__path__.append(BRIDGE_SOURCE)
from app.desktop_bridge import DesktopHost, _LoopbackHTTPServer, install_reopen_handler
from http.server import BaseHTTPRequestHandler
class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        data = b'<html><body><script>window.lastAsset=null;addEventListener("miying-open-asset",e=>window.lastAsset=e.detail.asset_id)</script>isolated</body></html>'
        self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def log_message(self,*args): pass
server = _LoopbackHTTPServer(('127.0.0.1',0),Page)
thread = threading.Thread(target=server.serve_forever,daemon=True);thread.start()
original = webview.create_window
def hidden_window(*args,**kwargs):
    kwargs['hidden']=True
    return original(*args,**kwargs)
webview.create_window = hidden_window
host = DesktopHost('http://127.0.0.1:'+str(server.server_port),Path('out'))
host.open_reference()
install_reopen_handler(host,'library')
state = {}
def run():
    try:
        reference=host._tool_window
        assert reference.events.loaded.wait(15)
        assert host.open_asset('first')['reused'] is False
        library=host._library_window
        assert library.events.loaded.wait(15)
        assert host.open_reference()['reused'] is True
        assert host.open_asset('second')['reused'] is True
        deadline=time.monotonic()+5
        while library.evaluate_js('window.lastAsset') != 'second':
            assert time.monotonic()<deadline
            time.sleep(.02)
        library.destroy(); assert library.events.closed.wait(5)
        assert reference in webview.windows
        from PyObjCTools import AppHelper
        from webview.platforms.cocoa import BrowserView
        AppHelper.callAfter(BrowserView.app.delegate().applicationShouldHandleReopen_hasVisibleWindows_,BrowserView.app,True)
        deadline=time.monotonic()+5
        while host._library_window is library:
            assert time.monotonic()<deadline
            time.sleep(.02)
        assert host._library_window.events.loaded.wait(15)
        assert len(webview.windows)==2
        reference.destroy();assert reference.events.closed.wait(5)
        assert host._library_window in webview.windows
        assert host._library_window.evaluate_js('2+2')==4
        state['passed']=True
    except Exception as exc:
        state['error']=repr(exc)
    finally:
        for window in list(webview.windows):window.destroy()
webview.start(run,private_mode=True)
host.close();server.shutdown();server.server_close();thread.join(2)
print(json.dumps(state),flush=True)
'''.replace('BRIDGE_SOURCE', repr(str(bridge_source))))
    bundle = build(tmp_path / 'apps', project, mode='reference')
    result = subprocess.run([str(bundle / 'Contents/MacOS/ReferenceTool')],
        capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {'passed': True}, result.stderr
