"""Real-file manifest and mouse-release races; actual destination drop is UI QA."""
from pathlib import Path
from types import SimpleNamespace
import shutil
import subprocess

import pytest

from app import desktop_bridge


@pytest.fixture
def prepared_api(tmp_path, monkeypatch):
    paths = [tmp_path / '甲.mov', tmp_path / '乙.mov']
    for i, path in enumerate(paths):
        path.write_bytes(f'original-{i}'.encode())
    monkeypatch.setattr(desktop_bridge.osplat, 'IS_MAC', True)
    monkeypatch.setattr(desktop_bridge, '_asset_file_paths', lambda ids: [str(paths[int(i)]) for i in dict.fromkeys(ids)])
    host = SimpleNamespace(base_url='http://127.0.0.1:8788')
    api = desktop_bridge.WindowAPI(host)
    api._window = SimpleNamespace(get_current_url=lambda: host.base_url + '/web/')
    calls = []
    monkeypatch.setattr(desktop_bridge, '_begin_native_file_drag', lambda window, values: calls.append(values) or {'started': True, 'count': len(values)})
    return api, paths, calls


def test_preparation_resolves_before_drag_and_token_is_single_use(prepared_api, monkeypatch):
    api, paths, calls = prepared_api
    result = api.prepare_asset_drag(['0', '1', '0'])
    assert result['count'] == 2 and calls == []
    monkeypatch.setattr(desktop_bridge, '_asset_file_paths', lambda ids: pytest.fail('No source/volume discovery while pointer held'))
    assert api.drag_prepared_files(result['token']) == {'started': True, 'count': 2}
    assert calls == [[str(p) for p in paths]]
    assert [p.read_bytes() for p in paths] == [b'original-0', b'original-1']
    with pytest.raises(ValueError, match='过期'):
        api.drag_prepared_files(result['token'])


def test_prepared_manifest_refuses_changed_file_and_missing_volume(prepared_api):
    api, paths, calls = prepared_api
    token = api.prepare_asset_drag(['0'])['token']
    paths[0].write_bytes(b'replacement file')
    with pytest.raises(ValueError, match='已变化'):
        api.drag_prepared_files(token)
    token = api.prepare_asset_drag(['1'])['token']
    paths[1].unlink()
    with pytest.raises(ValueError, match='离线'):
        api.drag_prepared_files(token)
    assert calls == []


def test_preparation_expires_and_is_bound_to_window(prepared_api, monkeypatch):
    api, _, calls = prepared_api
    now = desktop_bridge.time.monotonic()
    token = api.prepare_asset_drag(['0'])['token']
    monkeypatch.setattr(desktop_bridge.time, 'monotonic', lambda: now + 100)
    with pytest.raises(ValueError, match='过期'):
        api.drag_prepared_files(token)
    api._window.get_current_url = lambda: 'https://elsewhere.invalid/'
    with pytest.raises(RuntimeError, match='本机'):
        api.prepare_asset_drag(['0'])
    assert calls == []


def run_node(script):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required')
    result = subprocess.run([node, '-e', script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_pending_preparation_never_starts_after_mouse_release():
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={};let finish,calls=0;
global.window=global;global.document={addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>[]};global.addEventListener=()=>{};
global.pywebview={api:{prepare_asset_drag:()=>new Promise(r=>finish=r),drag_prepared_files:async()=>{calls++;return {started:true}}}};
global.toast=()=>{};
require(PATH);
const el={dataset:{},querySelectorAll:()=>[],classList:{add(){},remove(){}}};
MiyingNativeDrag.pointerdown({button:0,clientX:0,clientY:0,currentTarget:el},['A']);
listeners.pointermove({clientX:20,clientY:0,buttons:1});listeners.pointerup({});
finish({token:'ready-after-up',count:1});
setImmediate(()=>{assert.equal(calls,0);MiyingNativeDrag.pointerdown({button:0,clientX:0,clientY:0,currentTarget:el},['A']);listeners.pointermove({clientX:20,clientY:0,buttons:1});setImmediate(()=>assert.equal(calls,1));});
""".replace('PATH', repr(str(path))))


def test_group_reorder_preserves_original_group_order():
    source = (Path(__file__).parents[1] / 'web/projects.js').read_text()
    start = source.index('function projectReorderGroup(')
    end = source.index('async function projectDrop', start)
    run_node("const assert=require('node:assert/strict');const projectKey=x=>x.id;" + source[start:end] + """
const rows='ABCDE'.split('').map(id=>({id}));
assert.deepEqual(projectReorderGroup(rows,['D','B'],'E',true).map(x=>x.id),['A','C','E','B','D']);
assert.deepEqual(projectReorderGroup(rows,['D','B'],'A',false).map(x=>x.id),['B','D','A','C','E']);
assert.deepEqual(projectReorderGroup(rows,['D','B'],'B',false),rows);
assert.deepEqual(rows.map(x=>x.id),['A','B','C','D','E']);
""")


def test_native_mouse_release_during_item_preparation_cancels_before_session(monkeypatch):
    """No GUI: verify the final native gate even when preparation outlives a press."""
    import sys
    state = {'buttons': 1}
    icon_types, urls, sessions = [], [], []
    class Source:
        @classmethod
        def alloc(cls): return cls()
        def init(self): return self
    class Item:
        @classmethod
        def alloc(cls): return cls()
        def initWithPasteboardWriter_(self, url): urls.append(url); return self
        def setDraggingFrame_contents_(self, frame, icon):
            if len(urls) == 2: state['buttons'] = 0
    point = SimpleNamespace(x=20, y=30)
    view = SimpleNamespace(convertPoint_fromView_=lambda *_: point,
        beginDraggingSessionWithItems_event_source_=lambda *args: sessions.append(args))
    workspace = SimpleNamespace(iconForFileType_=lambda kind: icon_types.append(kind) or 'icon')
    appkit = SimpleNamespace(NSDraggingItem=Item, NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
        NSEvent=SimpleNamespace(pressedMouseButtons=lambda: state['buttons']),
        NSApp=SimpleNamespace(currentEvent=lambda: SimpleNamespace(type=lambda: 1, locationInWindow=lambda: point)),
        NSEventTypeLeftMouseDown=1, NSEventTypeLeftMouseDragged=2)
    monkeypatch.setitem(sys.modules, 'AppKit', appkit)
    monkeypatch.setitem(sys.modules, 'objc', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'Foundation', SimpleNamespace(NSObject=object, NSPoint=point,
        NSURL=SimpleNamespace(fileURLWithPath_=lambda path: path), NSMakeRect=lambda *values: values))
    monkeypatch.setitem(sys.modules, 'webview.platforms.cocoa', SimpleNamespace(BrowserView=SimpleNamespace(
        instances={'window': SimpleNamespace(webview=view)})))
    monkeypatch.setitem(sys.modules, 'PyObjCTools', SimpleNamespace(AppHelper=SimpleNamespace(callAfter=lambda fn: fn())))
    monkeypatch.setattr(desktop_bridge, '_DRAG_SOURCE_CLASS', Source)
    active = []
    monkeypatch.setattr(desktop_bridge, '_ACTIVE_DRAG_SOURCES', active)
    with pytest.raises(RuntimeError, match='鼠标已松开'):
        desktop_bridge._begin_native_file_drag(SimpleNamespace(uid='window'), ['/first.mov', '/second.mov'])
    assert urls == ['/first.mov', '/second.mov']
    assert icon_types == ['mov']  # No original-file icon reads, and only one lookup per type.
    assert sessions == [] and active == []


def test_visible_card_manifests_do_not_evict_a_prepared_group(prepared_api):
    api, paths, calls = prepared_api
    group = api.prepare_asset_drag(['0', '1'])
    for _ in range(64):
        api.prepare_asset_drag(['0'])
    assert api.drag_prepared_files(group['token'])['count'] == 2
    assert calls == [[str(path) for path in paths]]


def test_first_fast_drag_continues_while_button_is_still_held():
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={},windowListeners={},messages=[];
let finish,calls=0,stops=0;
global.window=global;global.document={addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>[]};
global.addEventListener=(name,fn)=>windowListeners[name]=fn;
global.pywebview={api:{prepare_asset_drag:()=>new Promise(r=>finish=r),drag_prepared_files:async token=>{assert.equal(token,'first');calls++;return {started:true}}}};
global.toast=message=>messages.push(message);global.cardScrubStop=()=>stops++;
require(PATH);
const el={dataset:{},querySelectorAll:()=>[],classList:{add(){},remove(){}},setPointerCapture(){},releasePointerCapture(){}};
MiyingNativeDrag.pointerdown({button:0,clientX:0,clientY:0,pointerId:5,currentTarget:el},['A']);
assert.equal(MiyingNativeDrag.isPointerHeld(),true);assert.equal(el.dataset.nativeDragHeld,'1');assert.equal(stops,1);
listeners.pointermove({clientX:20,clientY:0,buttons:1});assert.equal(calls,0);
finish({token:'first',count:1});
setImmediate(()=>{
 assert.equal(calls,1);assert.equal(messages.some(text=>text.includes('再拖')),false);
 windowListeners['miying-native-drag-ended']({detail:{accepted:true,count:1}});
 assert.equal(MiyingNativeDrag.isPointerHeld(),false);assert.equal(el.dataset.nativeDragHeld,undefined);
});
""".replace('PATH', repr(str(path))))


def test_cancelled_gesture_never_borrows_a_later_mouse_press():
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={};let finish,calls=0;
global.window=global;global.document={addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>[]};global.addEventListener=()=>{};
global.pywebview={api:{prepare_asset_drag:()=>new Promise(r=>finish=r),drag_prepared_files:async()=>{calls++;return {started:true}}}};
require(PATH);
const el={dataset:{},querySelectorAll:()=>[],classList:{add(){},remove(){}}};
const press=()=>MiyingNativeDrag.pointerdown({button:0,clientX:0,clientY:0,currentTarget:el},['A']);
press();listeners.pointermove({clientX:20,clientY:0,buttons:1});listeners.pointerup({});
press(); // A new stationary press must not revive the previous drag.
finish({token:'new',count:1});
setImmediate(()=>{assert.equal(calls,0);listeners.pointermove({clientX:20,clientY:0,buttons:1});setImmediate(()=>assert.equal(calls,1));});
""".replace('PATH', repr(str(path))))


def test_dragging_unselected_picture_uses_one_file_and_selected_picture_uses_group():
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={},prepared=[];
global.window=global;global.document={addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>[]};global.addEventListener=()=>{};
global.selA=new Set(['B','C']);
global.pywebview={api:{prepare_asset_drag:async ids=>{prepared.push(ids);return {token:ids.join(','),count:ids.length}},drag_prepared_files:async()=>({started:true})}};
require(PATH);
function picture(id){const el={dataset:{nativeAssetId:id},querySelectorAll:()=>[],classList:{add(){},remove(){}},closest:selector=>selector==='[data-native-asset-id]'?el:null};return el}
listeners.pointerdown({button:0,clientX:0,clientY:0,target:picture('A')});listeners.pointerup({});
listeners.pointerdown({button:0,clientX:0,clientY:0,target:picture('B')});listeners.pointerup({});
assert.deepEqual(prepared,[['A'],['B','C']]);assert.deepEqual([...selA],['B','C']);
""".replace('PATH', repr(str(path))))


def test_visible_cards_warm_before_any_pointer_event_and_limit_parallel_reads():
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={},pending=[],calls=[];let visibilityCallback,active=0,maxActive=0;
global.window=global;global.addEventListener=()=>{};
function picture(id){return {dataset:{nativeAssetId:id},isConnected:true,querySelectorAll:()=>[],closest:()=>null}}
const cards=['A','B','C','D','E'].map(picture);
global.document={readyState:'complete',documentElement:{},addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>cards};
global.IntersectionObserver=class{constructor(callback){visibilityCallback=callback}observe(){}unobserve(){}};
global.MutationObserver=class{observe(){}};
global.pywebview={api:{prepare_asset_drag:ids=>{calls.push(ids);active++;maxActive=Math.max(maxActive,active);return new Promise(resolve=>pending.push(()=>{active--;resolve({token:ids[0],count:1})}))},drag_prepared_files:async()=>({started:true})}};
require(PATH);
visibilityCallback(cards.map(target=>({target,isIntersecting:true})));
assert.equal(calls.length,3);assert.equal(maxActive,3);
pending.shift()();pending.shift()();pending.shift()();
setImmediate(()=>{
 assert.equal(calls.length,5);assert.equal(maxActive,3);assert.deepEqual(calls.map(ids=>ids[0]),['A','B','C','D','E']);
 while(pending.length)pending.shift()();
});
""".replace('PATH', repr(str(path))))


def test_releasing_a_long_pending_drag_does_not_open_picture():
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={};let finish,now=1000,prevented=0,stopped=0;
Date.now=()=>now;
global.window=global;global.document={addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>[]};global.addEventListener=()=>{};
global.pywebview={api:{prepare_asset_drag:()=>new Promise(r=>finish=r),drag_prepared_files:async()=>{throw Error('Should not start')}}};
require(PATH);
const el={dataset:{},querySelectorAll:()=>[],classList:{add(){},remove(){}}};
MiyingNativeDrag.pointerdown({button:0,clientX:0,clientY:0,currentTarget:el},['A']);
listeners.pointermove({clientX:20,clientY:0,buttons:1});now+=2500;listeners.pointerup({});
listeners.click({target:{closest:()=>el},preventDefault:()=>prevented++,stopImmediatePropagation:()=>stopped++});
assert.equal(prevented,1);assert.equal(stopped,1);finish({token:'too-late',count:1});
""".replace('PATH', repr(str(path))))


def run_gesture_case(body):
    path = Path(__file__).parents[1] / 'web/native-drag.js'
    run_node(r"""
const assert=require('node:assert/strict'),listeners={},windowListeners={},messages=[],calls=[],prepared=[];
let captures=0,prevented=0,stopped=0;
global.window=global;
global.document={addEventListener:(name,fn)=>listeners[name]=fn,querySelectorAll:()=>[]};
global.addEventListener=(name,fn)=>windowListeners[name]=fn;
global.toast=message=>messages.push(message);
global.selA=new Set(['B','C']);
const el={dataset:{nativeAssetId:'A'},querySelectorAll:()=>[],classList:{add(){},remove(){}},
  setPointerCapture(){captures++},releasePointerCapture(){},
  closest:selector=>selector==='[data-native-asset-id]'?el:null};
const title={closest:()=>null};
const event=(extra={})=>({button:0,buttons:1,pointerId:7,clientX:10,clientY:10,target:el,
  preventDefault(){prevented++},stopImmediatePropagation(){stopped++},...extra});
const click=(target=el,extra={})=>listeners.click(event({buttons:0,detail:1,target,...extra}));
function connect(prepare){global.pywebview={api:{
  prepare_asset_drag:prepare||(async ids=>{prepared.push(ids);return {token:ids.join(','),count:ids.length}}),
  drag_prepared_files:async token=>{calls.push(token);return {started:true}}
}}}
require(PATH);
BODY
""".replace('PATH', repr(str(path))).replace('BODY', body))


def test_browser_drag_suppresses_retargeted_click_and_next_title_click_works():
    run_gesture_case(r"""
listeners.pointerdown(event());assert.equal(captures,0);
listeners.pointermove(event({clientX:45}));assert.equal(captures,1);
listeners.pointerup(event({buttons:0,clientX:45}));
click(title);assert.equal(prevented,1);assert.equal(stopped,1);
assert.equal(MiyingNativeDrag.isPointerHeld(),false);assert.equal(calls.length,0);
assert.equal(messages.filter(text=>text.includes('桌面窗口')).length,1);
listeners.pointerdown(event({target:title}));click(title);
assert.equal(prevented,1); // A new user click opens details immediately.
assert.deepEqual([...selA],['B','C']);
""")


def test_stationary_press_does_not_capture_or_suppress_picture_click():
    run_gesture_case(r"""
connect();listeners.pointerdown(event());
listeners.pointermove(event({clientX:12}));
listeners.pointerup(event({buttons:0,clientX:12}));click();
assert.equal(captures,0);assert.equal(prevented,0);assert.equal(calls.length,0);
""")


def test_bridge_ready_during_first_held_drag_continues_without_second_press():
    run_gesture_case(r"""
listeners.pointerdown(event());listeners.pointermove(event({clientX:40}));
connect();windowListeners.pywebviewready();
setImmediate(()=>{assert.deepEqual(calls,['A']);assert.deepEqual(prepared[0],['A']);
  assert.deepEqual([...selA],['B','C']);MiyingNativeDrag.cancel();});
""")


def test_bridge_ready_after_release_never_starts_drag():
    run_gesture_case(r"""
listeners.pointerdown(event());listeners.pointermove(event({clientX:40}));
listeners.pointerup(event({buttons:0,clientX:40}));
connect();windowListeners.pywebviewready();
setImmediate(()=>assert.equal(calls.length,0));
""")


def test_release_only_movement_suppresses_click_without_late_native_drag():
    run_gesture_case(r"""
connect();listeners.pointerdown(event());
listeners.pointerup(event({buttons:0,clientX:60}));click(title);
assert.equal(prevented,1);assert.equal(captures,0);
setImmediate(()=>assert.equal(calls.length,0));
""")


def test_other_pointer_and_zero_buttons_cannot_start_drag():
    run_gesture_case(r"""
connect();listeners.pointerdown(event());
listeners.pointermove(event({clientX:50,pointerId:8}));
listeners.pointerup(event({buttons:0,pointerId:8}));
assert.equal(MiyingNativeDrag.isPointerHeld(),true);assert.equal(captures,0);
listeners.pointermove(event({buttons:0,clientX:50}));
assert.equal(MiyingNativeDrag.isPointerHeld(),false);
setImmediate(()=>assert.equal(calls.length,0));
""")
