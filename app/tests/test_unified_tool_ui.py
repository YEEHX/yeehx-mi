"""Exercise real tool/page controllers with inert UI and network boundaries."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / 'web'
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node is needed for browser controller tests')


def run_js(script):
    prefix = "const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');\n"
    result = subprocess.run([NODE, '-'], input=prefix+'(async()=>{\n'+script+'\n})().catch(e=>{console.error(e);process.exitCode=1});', text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def source(name):
    return json.dumps((WEB / name).read_text())


def test_tool_shell_routes_context_and_does_not_process_files():
    run_js("""
      const calls=[],events={},button={handlers:[],removed:false,remove(){this.removed=true},addEventListener(t,f){this.handlers.push(f)}};
      const sandbox={URLSearchParams,fetch:async()=>({ok:true,json:async()=>({ui_theme:'cloud'})}),document:{getElementById:()=>button,documentElement:{dataset:{uiTheme:'cloud'}}},window:{addEventListener:(k,f)=>events[k]=f,open:(...a)=>{calls.push(a);return {}},applyMiyingTheme:(...a)=>calls.push(a)}};
      vm.runInNewContext(SOURCE,sandbox);const shell=sandbox.window.MiyingToolShell;
      shell.init();assert.equal(button.removed,true);assert.equal(button.handlers.length,0);
      await shell.openTool('dji-cleanup',{folder:'/tmp/图 像'});assert.equal(calls.pop()[0],'/web/dji-cleanup.html?folder=%2Ftmp%2F%E5%9B%BE+%E5%83%8F');
      await shell.openTool('reference-search',{job_id:'rs_A'});assert.equal(calls.pop()[0],'/web/reference-search.html?job_id=rs_A');
      sandbox.window.pywebview={api:{open_tool:async(...a)=>calls.push(a),open_asset:async id=>calls.push(id)}};
      await shell.openTool('reference-spec',{asset_ids:['A','A','B'],job_id:'rj_A'});assert.deepEqual(JSON.parse(JSON.stringify(calls.pop())),['reference-spec',['A','B'],'rj_A',null]);
      await shell.openAsset('A');assert.equal(calls.pop(),'A');
      assert.equal(events.storage,undefined); // theme-bootstrap is the single cross-window owner
      await assert.rejects(shell.openTool('invalid'),/未知工具/);
    """.replace('SOURCE', source('tool-shell.js')))


def controller_harness(extra=''):
    return """
      const elements=new Map(),events={},timers=new Map(),storage=new Map(),calls=[],opened=[];let timer=0;
      const element=id=>{if(!elements.has(id))elements.set(id,{id,hidden:false,disabled:false,value:'',textContent:'',innerHTML:'',files:[],handlers:{},classList:{add(){},remove(){},toggle(){}},addEventListener(k,f){this.handlers[k]=f},removeAttribute(){},click(){},querySelectorAll(){return this.cards||[]}});return elements.get(id)};
      const root={addEventListener:(k,f)=>events[k]=f},sandbox={window:root,document:{getElementById:element,addEventListener(){}},URLSearchParams,location:{search:''},crypto:require('node:crypto').webcrypto,File,URL:{createObjectURL:()=> 'blob:preview',revokeObjectURL(){}},setTimeout:f=>{timers.set(++timer,f);return timer},clearTimeout:id=>timers.delete(id),MiyingToolShell:{init(){},openAsset:async id=>opened.push(id)},sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}};
      const flush=async()=>{for(let n=0;n<30;n++)await Promise.resolve()},respond=(body,status=200)=>({ok:status===200,status,json:async()=>body});
      let onfetch; sandbox.fetch=async(url,options={})=>{calls.push({url,options});return onfetch(url,options)};
    """ + extra + '\nvm.runInNewContext('+source('reference-search.js')+',sandbox);\n'


def test_reference_search_sends_once_then_keeps_result_while_opening_assets_and_editing_query():
    run_js(controller_harness("""
      let jobStatus='calling';onfetch=async(url,options)=>url.endsWith('/query')?respond({query:'新关键词',assets:[{asset_id:'A',name:'素材A'}]}):url.includes('request_id=')?respond({job_id:'rs_once'}):respond({job_id:'rs_once',status:jobStatus,result:jobStatus==='done'?{query:'夜景',assets:[{asset_id:'A',name:'素材A'}]}:null});
    """)+"""
      assert.equal(calls.length,0);const file=new File(['pixels'],'原图.jpg',{type:'image/jpeg'});element('imageFile').files=[file];element('imageFile').handlers.change();assert.equal(calls.length,0);
      await element('runSearch').handlers.click();assert.equal(calls.filter(c=>c.options.body===file).length,1);assert.equal(element('newSearch').disabled,true);assert.equal(element('runSearch').disabled,true);assert.ok(element('fileInfo').textContent.includes('正在识图'));
      // A second submit while the provider is calling cannot duplicate the request.
      await element('runSearch').handlers.click();assert.equal(calls.filter(c=>c.options.body===file).length,1);
      const card={dataset:{open:'0'},addEventListener(k,f){this.click=f}};element('resultGrid').cards=[card];jobStatus='done';await [...timers.values()].pop()();
      assert.equal(element('newSearch').disabled,false);assert.equal(element('searchResults').hidden,false);const resultHTML=element('resultGrid').innerHTML;
      await card.click();assert.deepEqual(opened,['A']);assert.equal(element('resultGrid').innerHTML,resultHTML);
      element('query').value='新关键词';await element('queryForm').handlers.submit({preventDefault(){}});assert.equal(calls.at(-1).url,'/api/media-tools/reference/jobs/rs_once/query');assert.equal(JSON.parse(calls.at(-1).options.body).query,'新关键词');assert.equal(calls.filter(c=>c.options.body===file).length,1);
      assert.deepEqual([...storage.values()],['rs_once']);assert.ok(![...storage.values()].some(v=>v.includes('pixels')||v.includes('原图')));
    """)


def test_reference_search_recovers_without_resending_image_and_retains_result_on_query_error():
    run_js(controller_harness("""
      storage.set('miying_reference_search_job','rs_saved');let failQuery=false;
      onfetch=async(url,options)=>url.endsWith('/query')?respond({detail:'服务暂不可用'},503):respond({job_id:'rs_saved',status:'done',result:{query:'旧关键词',assets:[{asset_id:'A',name:'保留结果'}]}});
    """)+"""
      await flush();assert.equal(calls.length,1);assert.equal(calls[0].options.method,undefined);assert.equal(element('searchResults').hidden,false);
      const html=element('resultGrid').innerHTML;element('query').value='尝试新搜索';await element('queryForm').handlers.submit({preventDefault(){}});
      assert.equal(element('resultGrid').innerHTML,html);assert.equal(element('searchResults').hidden,false);assert.ok(element('status').textContent.includes('服务暂不可用'));assert.equal(element('newSearch').disabled,false);
    """)


def test_reference_search_expired_job_and_stale_source_do_not_lock_or_reopen_ui():
    run_js(controller_harness("""
      storage.set('miying_reference_search_job','rs_missing');let resolveSource;
      onfetch=(url,options)=>url.endsWith('/source')?new Promise(r=>resolveSource=r):respond({detail:'找不到任务'},404);
    """)+"""
      await flush();assert.equal(element('newSearch').disabled,false);assert.equal(timers.size,0);assert.equal(storage.size,0);
      events['miying-assets']({detail:{asset_ids:['A']}});await flush();element('newSearch').handlers.click();resolveSource({ok:true,blob:async()=>new Blob(['late'],{type:'image/jpeg'})});await flush();assert.equal(element('previewWrap').hidden,true);assert.equal(element('runSearch').disabled,true);
    """)


def test_reference_results_without_covers_bound_reads_and_release_offscreen_and_late_frames():
    run_js(controller_harness("""
      const pending=[],revoked=[],made=[];let observer;
      sandbox.AbortController=AbortController;
      sandbox.URL.createObjectURL=()=>{const url='blob:frame-'+made.length;made.push(url);return url};sandbox.URL.revokeObjectURL=url=>revoked.push(url);
      root.IntersectionObserver=class{constructor(callback){this.callback=callback;observer=this}observe(){}disconnect(){this.disconnected=true}};
      const cards=[0,1,2].map(index=>{const img={hidden:true,removeAttribute(){delete this.src}},label={hidden:false,textContent:''};return {dataset:{previewIndex:String(index)},img,label,querySelector:selector=>selector==='img'?img:label}});
      element('resultGrid').querySelectorAll=selector=>selector==='[data-preview-index]'?cards:[];
      onfetch=async(url,options)=>{
       if(url==='/api/previews/release')return respond({ok:true});
       if(url.includes('/preview?'))return new Promise(resolve=>pending.push({url,options,resolve}));
       return respond({job_id:'rs_preview',status:'done',result:{assets:[{asset_id:'A'},{asset_id:'B'},{asset_id:'C'}]}});
      };
    """)+"""
      events['miying-reference-job']({detail:{job_id:'rs_preview'}});await flush();
      assert.ok(!element('resultGrid').innerHTML.includes('暂无封面'));
      observer.callback(cards.map(target=>({target,isIntersecting:true})));await flush();
      assert.equal(pending.length,2);assert.ok(pending.every(p=>p.url.includes('px=640')));
      observer.callback([{target:cards[0],isIntersecting:false}]);assert.equal(pending[0].options.signal.aborted,true);
      pending[0].resolve({ok:true,blob:async()=>new Blob(['late A'])});await flush();
      assert.equal(cards[0].img.src,undefined);assert.equal(pending.length,3);assert.equal(made.length,0);
      pending[1].resolve({ok:true,blob:async()=>new Blob(['B'])});await flush();assert.equal(cards[1].img.hidden,false);assert.equal(made.length,1);
      observer.callback([{target:cards[1],isIntersecting:false}]);assert.equal(cards[1].img.src,undefined);assert.deepEqual(revoked,['blob:frame-0']);
      element('newSearch').handlers.click();assert.equal(observer.disconnected,true);assert.equal(pending[2].options.signal.aborted,true);
      pending[2].resolve({ok:true,blob:async()=>new Blob(['late C'])});await flush();assert.equal(cards[2].img.src,undefined);assert.equal(made.length,1);
      assert.ok(calls.filter(c=>c.url==='/api/previews/release').length>=3);
      assert.ok(calls.every(c=>!c.url.startsWith('/thumbs/')));
    """)


def test_view_chrome_clears_old_page_and_ignores_late_navigation_errors():
    html=(WEB/'index.html').read_text();a=html.index('async function go(k)');go=html[a:html.index("$('#q').addEventListener",a)]
    run_js("""
      let VIEW='fs',NAVSEQ=0,shownA=['old'],shownF=['old'],CURSOR=4;const DIR='';
      const nodes=new Map(),$=id=>{if(!nodes.has(id))nodes.set(id,{hidden:false,innerHTML:'old',setAttribute(k,v){this[k]=v},removeAttribute(k){delete this[k]}});return nodes.get(id)};
      const document={body:{dataset:{},classList:{remove(){}}}},window={addEventListener(){}},attr=String,clearSel=()=>{},renderNav=()=>applyWorkspaceChrome(),can=()=>true,closeDrawer=()=>true,cancelViewRequests=()=>{},rememberWorkspaceRoute=()=>{},toast=()=>{},openFS=()=>{};
      let rejectSettings;const renderPending=()=>{},renderTags=()=>{},renderFeatured=()=>{},renderSettings=()=>new Promise((_,reject)=>rejectSettings=reject),renderProjects=async()=>{$('#main').innerHTML='projects';$('#bar').innerHTML='project-actions'};
    """+(WEB/'workspace-navigation.js').read_text().split('/* Browser history')[0]+go+"""
      const pending=go('settings');assert.equal($('#side').hidden,true);assert.equal($('#bar').innerHTML,'');assert.equal($('#crumbs').innerHTML,'');assert.equal(shownA.length,0);assert.ok($('#main').innerHTML.includes('正在打开设置'));
      await go('projects');rejectSettings(new Error('late failure'));await pending;assert.equal($('#main').innerHTML,'projects');assert.equal($('#bar').innerHTML,'project-actions');assert.equal($('#main')['aria-busy'],undefined);
      for(const view of ['pending','tags','featured','projects','settings']){VIEW=view;applyWorkspaceChrome();assert.equal(document.body.dataset.hasFacets,'false');assert.equal($('#side').hidden,true)}
      for(const view of ['fs','search']){VIEW=view;applyWorkspaceChrome();assert.equal($('#side').hidden,false);assert.equal(document.body.dataset.hasFacets,'true')}
    """)


def test_storage_inspection_is_explicit_and_late_response_cannot_repaint_new_settings():
    html=(WEB/'index.html').read_text();a=html.index('async function inspectStorageUsage()');actual=html[a:html.index('async function backfillFingerprints',a)]
    run_js("""
      let VIEW='settings',NAVSEQ=1,SETTINGS_VIEW_SEQ=1,calls=0,resolve;
      let button={disabled:false},box={textContent:'',innerHTML:''};const $=id=>id==='#storageInspectBtn'?button:box,attr=String;
      const jget=url=>{assert.equal(url,'/api/maintenance/storage');calls++;return new Promise(r=>resolve=r)};
    """+actual+"""
      assert.equal(calls,0);const first=inspectStorageUsage();assert.equal(calls,1);assert.equal(button.disabled,true);
      await inspectStorageUsage();assert.equal(calls,1);NAVSEQ++;SETTINGS_VIEW_SEQ++;button={disabled:false};box={innerHTML:'new settings'};
      resolve({total_bytes:100,categories:[]});await first;assert.equal(box.innerHTML,'new settings');assert.equal(button.disabled,false);
      const second=inspectStorageUsage();resolve({total_bytes:2048,categories:[{label:'备份',bytes:2048,files:2,note:'保留'}],cleanup_preview:[{path:'/tmp/old',bytes:0,reason:'仅检查'}]});await second;
      assert.ok(box.innerHTML.includes('2.0KB'));assert.ok(box.innerHTML.includes('本次只读检查'));assert.ok(box.innerHTML.includes('0 B'));assert.ok(!box.innerHTML.includes('onclick'));assert.equal(button.disabled,false);
    """)


def test_project_remove_cannot_return_after_the_user_navigates_away():
    js=(WEB/'projects.js').read_text();a=js.index('async function projectRemove(');actual=js[a:js.index('async function projectUndoRemove',a)]
    run_js("""
      let PROJECT_CURRENT='P',PROJECT_ITEMS=[{asset_id:'A',name:'素材'}],PROJECT_TOTAL=1,PROJECT_UNDO=null,VIEW='projects',NAVSEQ=1,resolve,opened=0;
      const PROJECT_PICKED=new Set(),projectKey=x=>x.selection_id||'asset:'+x.asset_id;
      const jpost=()=>new Promise(r=>resolve=r),toast=()=>{},projectOpen=()=>opened++;
    """+actual+"""
      const pending=projectRemove('A');NAVSEQ++;VIEW='settings';resolve({});await pending;assert.equal(opened,0);assert.equal(PROJECT_UNDO.projectId,'P');assert.equal(PROJECT_UNDO.item.asset_id,'A');
    """)


def test_layout_save_does_not_restore_an_old_theme_from_the_server():
    html=(WEB/'index.html').read_text();a=html.index('async function saveUiLayout(');actual=html[a:html.index('function toggleBrowseMode()',a)]
    run_js("""
      let UI_LAYOUT='desk',UI_THEME='cloud',SETTINGS_VIEW_SEQ=1,APP_SETTINGS={},UI_LAYOUT_SAVE_SEQ=0;const toast=()=>{};
      const applyUiPreferences=(layout,theme)=>{UI_LAYOUT=layout;UI_THEME=theme};
      const queueUiSave=async(body)=>({app:{ui_layout:body.ui_layout,ui_theme:'noir'}});
    """+actual+"""
      await saveUiLayout('cinema');assert.equal(UI_LAYOUT,'cinema');assert.equal(UI_THEME,'cloud');
    """)
