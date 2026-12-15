"""AppKit URL/pasteboard and native protocol checks, without starting a GUI.

These exercise real NSURL and a private NSPasteboard; they do not substitute
for acceptance of an actual Finder mouse drag into the desktop window.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from app.core import osplat
from app.desktop_bridge import DesktopHost, reference_url

pytestmark = pytest.mark.skipif(not osplat.IS_MAC, reason='AppKit only')


@pytest.fixture
def native_drag(tmp_path):
    import AppKit
    from Foundation import NSURL
    paths = [tmp_path / folder / '同名%20 #参考.png' for folder in ('甲', '乙')]
    for path in paths:
        path.parent.mkdir()
        path.write_bytes(b'private pasteboard path fixture')
    board = AppKit.NSPasteboard.pasteboardWithUniqueName()
    assert board.writeObjects_([NSURL.fileURLWithPath_(str(path)) for path in paths])
    sender = SimpleNamespace(draggingSource=lambda: None, draggingPasteboard=lambda: board,
        draggingSourceOperationMask=lambda: AppKit.NSDragOperationCopy)
    try:
        yield sender, list(map(str, paths))
    finally:
        board.releaseGlobally()


def test_actual_native_urls_preserve_unicode_percent_and_same_basename(native_drag):
    sender, paths = native_drag
    assert osplat._native_file_drop_paths(sender) == paths
    sender.draggingSource = lambda: object()
    assert osplat._native_file_drop_paths(sender) == []


def test_native_pasteboard_to_desktop_event_preserves_exact_paths(native_drag, tmp_path, monkeypatch):
    import AppKit
    sender, paths = native_drag
    host = DesktopHost('http://127.0.0.1:8792', tmp_path)
    messages, done = [], threading.Event()
    def evaluate(script):
        messages.append(script)
        done.set()
    window = SimpleNamespace(get_current_url=lambda: reference_url(host.base_url), evaluate_js=evaluate)
    host._tool_window = window
    monkeypatch.setattr(osplat, '_NATIVE_DROP_ACCEPTS', host.accepts_native_drop)
    received = osplat._native_drop_candidate(window, sender, AppKit.NSDragOperationCopy)
    assert received == paths
    assert host.native_drop(window, received)
    assert done.wait(2)
    payload = messages[0].split('{detail:', 1)[1].removesuffix('}))')
    assert json.loads(payload)['paths'] == paths
    assert not osplat._native_drop_candidate(object(), sender, AppKit.NSDragOperationCopy)
    sender.draggingSourceOperationMask = lambda: AppKit.NSDragOperationMove
    assert not osplat._native_drop_candidate(window, sender, AppKit.NSDragOperationCopy)


def test_objc_method_install_negotiates_copy_and_preserves_superclass_fallback(native_drag, monkeypatch):
    """Use a real Objective-C runtime object, without importing Cocoa's NSApp."""
    import AppKit
    import objc
    from Foundation import NSObject
    import webview.platforms

    sender, paths = native_drag
    trace, callbacks = [], []
    class MiReferenceDropProtocolBase(NSObject):
        @objc.typedSelector(b'Q@:@')
        def draggingEntered_(self, event):
            trace.append('base.enter')
            return 0
        @objc.typedSelector(b'Q@:@')
        def draggingUpdated_(self, event):
            trace.append('base.update')
            return 0
        @objc.typedSelector(b'B@:@')
        def prepareForDragOperation_(self, event):
            trace.append('base.prepare')
            return False
    class MiReferenceDropProtocolHost(MiReferenceDropProtocolBase):
        @objc.typedSelector(b'B@:@')
        def performDragOperation_(self, event):
            trace.append('original.perform')
            return False

    view = MiReferenceDropProtocolHost.alloc().init()
    window = object()
    instance = SimpleNamespace(pywebview_window=window)
    cocoa = SimpleNamespace(AppKit=AppKit, logger=SimpleNamespace(exception=lambda *args: pytest.fail(str(args))),
        BrowserView=SimpleNamespace(WebKitHost=MiReferenceDropProtocolHost, get_instance=lambda *args: instance))
    monkeypatch.setattr(webview.platforms, 'cocoa', cocoa, raising=False)
    monkeypatch.setattr(osplat, '_NATIVE_DROP_INSTALLED', False)
    monkeypatch.setattr(osplat, '_NATIVE_DROP_CALLBACK', None)
    monkeypatch.setattr(osplat, '_NATIVE_DROP_ACCEPTS', None)
    assert osplat.install_native_drop_handler(lambda target, values: callbacks.append((target, values)) or True,
        accepts_window=lambda target: target is window)
    assert view.draggingEntered_(sender) == AppKit.NSDragOperationCopy
    assert view.draggingUpdated_(sender) == AppKit.NSDragOperationCopy
    assert view.prepareForDragOperation_(sender)
    assert view.performDragOperation_(sender)
    assert callbacks == [(window, paths)] and trace == []

    # Other windows must use the original implementation, without recursively
    # redispatching the patched native selector.
    monkeypatch.setattr(osplat, '_NATIVE_DROP_ACCEPTS', lambda target: False)
    assert view.draggingEntered_(sender) == 0
    assert view.draggingUpdated_(sender) == 0
    assert not view.prepareForDragOperation_(sender)
    assert not view.performDragOperation_(sender)
    assert trace == ['base.enter', 'base.update', 'base.prepare', 'original.perform']
