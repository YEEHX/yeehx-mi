"""Settings must remain usable when optional hidden-folder data is delayed."""
import ast
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

APP = Path(__file__).parents[1]


def hidden_function(connection):
    tree = ast.parse((APP / 'main.py').read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'api_hidden')
    function.decorator_list = []
    namespace = {'db': SimpleNamespace(connect=lambda: connection),
                 'folders': SimpleNamespace(_row=dict), 'Path': Path,
                 'volumes': SimpleNamespace(resolve_mount=lambda *_: pytest.fail('settings must not probe disks'))}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(APP / 'main.py'), 'exec'), namespace)
    return namespace['api_hidden']


def test_hidden_records_use_one_database_query_without_disk_checks(monkeypatch):
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript('''
      CREATE TABLE folders(folder_id TEXT, volume_id TEXT, rel_path TEXT, name TEXT, hidden INT, updated_at INT);
      CREATE TABLE volumes(volume_id TEXT, last_mount TEXT);
      INSERT INTO volumes VALUES('offline', '/Volumes/Recorded'), ('unknown', NULL);
      INSERT INTO folders VALUES('one', 'offline', 'a', 'A', 1, 3), ('two', 'offline', 'b', 'B', 1, 2),
         ('three', 'unknown', 'c', 'C', 1, 1), ('visible', 'offline', 'd', 'D', 0, 4);
    ''')
    read = hidden_function(connection)
    queries = []
    connection.set_trace_callback(queries.append)
    connection.execute('PRAGMA query_only=ON')
    with monkeypatch.context() as guard:
        guard.setattr(Path, 'exists', lambda *_: pytest.fail('must not test filesystem existence'))
        result = read()['folders']
    assert [x['folder_id'] for x in result] == ['one', 'two', 'three']
    assert result[0]['path'] == str(Path('/Volumes/Recorded') / 'a')
    assert result[2]['path'] is None
    assert all(x['online'] is None and x['path_state'] == 'recorded' for x in result)
    assert len([q for q in queries if q.startswith('SELECT')]) == 1


@pytest.mark.skipif(not shutil.which('node'), reason='Node needed for real JS behavior checks')
def test_settings_paints_before_hidden_records_and_ignores_old_or_failed_responses():
    source = (APP / 'web/index.html').read_text()
    actual = source[source.index('async function renderSettings('):source.index('async function inspectPreviewStorage(')]
    script = r'''
const assert=require('node:assert/strict');
(async()=>{
 let NAVSEQ=1,SETTINGS_VIEW_SEQ=0,VIEW='settings',MODEL_SETTINGS,PROVIDER,APP_SETTINGS,SEARCH_HYBRID,mounted=0;
 const CATS=[],gates=[],timers=[],noop=()=>{},attr=v=>String(v??'').replaceAll('<','&lt;');
 const makeBox=()=>({isConnected:true,innerHTML:'',retry:{},querySelector:()=>null,querySelectorAll:()=>[]});
 const box=makeBox();box.querySelector=()=>box.retry;
 const nodes={'#main':{innerHTML:''},'#hiddenFolders':box,'#side':{},'#bar':{},'#crumbs':{},'#semanticIndexBtn':{disabled:true}};
 const $=id=>nodes[id],document={getElementById:()=>({})},window={MiyingAISettings:{mount:()=>mounted++}},location={origin:'http://127.0.0.1:19001'};
 const loadTags=async()=>{},rememberCategoryDrafts=noop,restoreCategoryDrafts=noop,applyServerUiPreferences=noop;
 const paintSemanticStatus=noop,waitSemanticReady=noop;
 const themePreferencesHTML=()=>'',semanticStatusText=()=>'',settingsNavHTML=()=>'',aboutBodyHTML=()=>'',lutChip=()=>'';
 const settingsPanelHTML=(id,title,intro,note,html)=>html,BackupTools={pendingHTML:()=>''};
 const jget=async(url,p,quiet,options)=>{
   if(url==='/api/hidden')return new Promise((resolve,reject)=>gates.push({resolve,reject,signal:options.signal}));
   if(url==='/api/settings')return {model:{},app:{}};
   return {};
 };
 const setTimeout=fn=>(timers.push(fn),timers.length),clearTimeout=noop,restoreHidden=noop;
 const flush=async()=>{await Promise.resolve();await Promise.resolve();await Promise.resolve()};
 ACTUAL
 await renderSettings();
 assert.equal(gates.length,1);assert.equal(mounted,1,'AI settings mounts without waiting for hidden folders');
 assert.ok(nodes['#main'].innerHTML.includes('settings-page'));
 assert.ok(box.innerHTML.includes('正在读取'));
 const loading=box.innerHTML;VIEW='search';NAVSEQ++;gates[0].resolve({folders:[{folder_id:'stale',name:'旧页',rel_path:'stale'}]});await flush();
 assert.equal(box.innerHTML,loading,'a response after navigation cannot repaint');
 VIEW='settings';let pending=loadHiddenFolders();gates.at(-1).reject(Error('unavailable'));await pending;
 assert.ok(box.innerHTML.includes('读取失败'));assert.ok(!box.innerHTML.includes('没有隐藏文件夹'));assert.equal(typeof box.retry.onclick,'function');
 pending=loadHiddenFolders();timers.at(-1)();assert.equal(gates.at(-1).signal.aborted,true);gates.at(-1).reject(Error('aborted'));await pending;
 assert.ok(box.innerHTML.includes('读取超时'));
 const older=loadHiddenFolders(),oldGate=gates.at(-1);pending=loadHiddenFolders();assert.equal(oldGate.signal.aborted,true);
 gates.at(-1).resolve({folders:[]});await pending;assert.ok(box.innerHTML.includes('没有隐藏文件夹'));
 oldGate.resolve({folders:[{folder_id:'late',name:'迟到',rel_path:'late'}]});await older;
 assert.ok(!box.innerHTML.includes('迟到'),'older response cannot replace a later request');
 pending=loadHiddenFolders();gates.at(-1).resolve({});await pending;
 assert.ok(box.innerHTML.includes('读取失败'),'malformed results are not presented as an empty list');
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('ACTUAL', actual)
    result = subprocess.run([shutil.which('node'), '-'], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


@pytest.mark.skipif(not shutil.which('node'), reason='Node needed for async UI behavior')
def test_semantic_poll_updates_in_place_and_discarded_response_cannot_reenable():
    source = (APP / 'web/index.html').read_text()
    actual = source[source.index('function semanticStatusText('):source.index('let MODEL_LIST_SEQ=')]
    script = r'''
const assert=require('node:assert/strict');
(async()=>{
 const nodes={'#semanticIndexHint':{textContent:''},'#semanticEnabled':{checked:true,disabled:false,isConnected:true}};
 const $=id=>nodes[id],gates=[],timers=[],window={};let APP_SETTINGS={semantic_search_enabled:true},SEARCH_HYBRID=false;
 const jget=()=>new Promise(resolve=>gates.push(resolve));
 const jpost=async()=>({app:{semantic_search_enabled:false}}),toast=()=>{};
 const setTimeout=(fn,ms)=>(timers.push({fn,ms}),timers.length),clearTimeout=()=>{};
 const renderSettings=()=>assert.fail('polling must not rebuild settings or repeat hidden-folder probes');
 ACTUAL
 const old=waitSemanticReady();const current=waitSemanticReady();
 gates[1]({enabled:true,state:'indexing',indexed:20,eligible_total:100});await current;
 assert.equal(SEARCH_HYBRID,true);assert.ok(nodes['#semanticIndexHint'].textContent.includes('20/100'));
 gates[0]({enabled:false,state:'off',indexed:0});await old;
 assert.equal(SEARCH_HYBRID,true,'older status cannot replace current status');
 const stale=waitSemanticReady();const toggle=nodes['#semanticEnabled'];toggle.checked=false;
 const disabling=setSemanticSearchEnabled(toggle);await Promise.resolve();await Promise.resolve();
 gates.at(-1)({enabled:false,state:'off',indexed:20});await disabling;
 gates[2]({enabled:true,state:'indexing',indexed:25,eligible_total:100});await stale;
 assert.equal(SEARCH_HYBRID,false);assert.equal(APP_SETTINGS.semantic_search_enabled,false);assert.equal(toggle.checked,false);
 assert.ok(nodes['#semanticIndexHint'].textContent.includes('已关闭'));
 paintSemanticStatus({enabled:true,state:'configured',auto_index:{state:'remote_blocked',note:'请选择本机模型'}});
 assert.equal(nodes['#semanticIndexHint'].textContent,'请选择本机模型');
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('ACTUAL',actual)
    result = subprocess.run([shutil.which('node'), '-'], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout
