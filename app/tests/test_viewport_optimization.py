"""Behavior contracts for viewport media, color filters, and shared theme ordering.

All DOM/network objects are isolated doubles: no real settings or material files.
"""
from __future__ import annotations
import json
import shutil
import subprocess
from pathlib import Path
import pytest

WEB = Path(__file__).resolve().parents[1] / 'web'
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node required')


def run_js(script):
    result = subprocess.run([NODE, '-'], input="const assert=require('node:assert/strict'),vm=require('node:vm');\n(async()=>{\n"+script+"\n})().catch(e=>{console.error(e);process.exitCode=1})", capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stderr or result.stdout


def function_source(start, end):
    html = (WEB/'index.html').read_text()
    return html[html.index(start):html.index(end, html.index(start))]


def test_gold_click_highlights_immediately_and_second_click_cancels_in_same_scope():
    run_js("""
      let FACETS={tag:['landscape']},SEARCH_SCOPE=null,queries=[];
      const row={dataset:{facetKey:'color',facetValue:'金黄'},on:false,pressed:'false',classList:{toggle(k,v){row.on=v}},setAttribute(k,v){row.pressed=v}};
      const document={querySelectorAll:()=>[row]},searchScopePayload=()=>({volume_id:'diskA',rel_path:'folderA'});
      const doSearch=()=>queries.push(JSON.parse(JSON.stringify({facets:FACETS,scope:SEARCH_SCOPE})));
    """+function_source('function paintFacetSelection()', 'function clearFacets()')+"""
      toggleFacet('color','金黄');assert.equal(row.on,true);assert.equal(row.pressed,'true');assert.deepEqual(queries[0],{facets:{tag:['landscape'],color:['金黄']},scope:{volume_id:'diskA',rel_path:'folderA'}});
      toggleFacet('color','金黄');assert.equal(row.on,false);assert.equal(row.pressed,'false');assert.deepEqual(queries[1].facets,{tag:['landscape']});
    """)


def test_zero_results_keep_selected_gold_and_sidebar_scroll_and_disclosure():
    run_js("""
      let FACETS={color:['金黄']},CATS=[],SIDE_QUERY='',SIDE_MEMORY=new Map(),SIDE_VALUES=new Map();
      const existing={dataset:{facetGroup:'color',expanded:'true'},open:false};
      const side={scrollTop:480,html:'',querySelectorAll:()=>[existing],get innerHTML(){return this.html},set innerHTML(v){this.html=v;this.scrollTop=0}};
      const $=()=>side,attr=String,esc=String,statusText=String,filterSide=()=>{},emptyBox=()=>'';
    """+function_source('function rememberSideState()', 'function filterSide(')+"""
      renderSide({color:[{value:'金黄',name:'金黄',count:20},{value:'蓝色',name:'蓝色',count:3}]});
      renderSide({color:[]});assert.equal(side.scrollTop,480);assert.ok(side.html.includes('data-facet-value="金黄"'));assert.ok(side.html.includes('aria-pressed="true"'));assert.ok(side.html.includes('<span class="count">0</span>'));assert.ok(side.html.includes('data-expanded="true"'));assert.ok(!side.html.includes('data-expanded="true" open'));
    """)


def test_theme_writes_are_ordered_and_late_server_snapshot_cannot_revert_choice():
    run_js("""
      let UI_LAYOUT='desk',UI_THEME='noir',APP_SETTINGS={},SETTINGS_VIEW_SEQ=0,calls=[],responses=[];
      const window={MiyingTheme:{version:1,beginSave(){return 'pending'},finishSave(){}}},toast=()=>{};
      const applyUiPreferences=(layout,theme)=>{UI_LAYOUT=layout;UI_THEME=theme;window.MiyingTheme.version++};
      const fetch=(url,options)=>{calls.push(JSON.parse(options.body));return new Promise(resolve=>responses.push(data=>resolve({ok:true,json:async()=>data})))};
      const flush=async()=>{for(let n=0;n<20;n++)await Promise.resolve()};
    """+function_source('let UI_SAVE_QUEUE=', 'function renderNav()')+"""
      const first=saveUiTheme('cloud');await flush();const second=saveUiTheme('forest');await flush();assert.equal(UI_THEME,'forest');assert.equal(calls.length,1);
      responses.shift()({app:{ui_theme:'cloud',ui_layout:'desk'}});await first;await flush();assert.equal(UI_THEME,'forest');assert.equal(calls.length,2);assert.equal(calls[1].ui_theme,'forest');
      responses.shift()({app:{ui_theme:'forest',ui_layout:'desk'}});await second;assert.equal(APP_SETTINGS.ui_theme,'forest');
      applyServerUiPreferences({ui_theme:'noir',ui_layout:'desk'},1);assert.equal(UI_THEME,'forest');
    """)


def test_shared_theme_bootstrap_updates_another_window_and_ignores_old_health():
    run_js("""
      const make=()=>{const events={},storage=new Map(),root={dataset:{},style:{setProperty(){}}};const window={addEventListener:(k,f)=>events[k]=f};const sandbox={window,document:{documentElement:root},localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}};vm.runInNewContext(SOURCE,sandbox);return {window,events,root,storage}};
      const main=make(),tool=make(),version=tool.window.MiyingTheme.version;
      main.window.applyMiyingTheme('cloud',true);tool.events.storage({key:'miying_ui_theme',newValue:main.storage.get('miying_ui_theme')});assert.equal(tool.root.dataset.uiTheme,'cloud');
      tool.window.MiyingTheme.applyServer('noir',version);assert.equal(tool.root.dataset.uiTheme,'cloud');
      main.window.applyMiyingTheme('forest',true);tool.events.storage({key:'miying_ui_theme',newValue:'forest'});assert.equal(tool.root.dataset.uiTheme,'forest');
    """.replace('SOURCE', json.dumps((WEB/'theme-bootstrap.js').read_text())))


def preview_harness():
    return """
      const events={},images=[],frames=[],requests=[],released=[],elements=[];let io;
      const flush=()=>{let guard=0;while(frames.length&&guard++<1000)frames.shift()();assert.ok(guard<1000)};
      class IO{constructor(fn){io=fn}observe(){}unobserve(){}}
      class MO{constructor(){}observe(){}}
      const document={hidden:false,body:{},addEventListener:(k,f)=>events[k]=f,querySelectorAll:sel=>sel==='.saved-preview'?elements.flatMap(e=>e.saved?[e.saved]:[]):elements.filter(e=>e.isConnected),createElement(tag){
        if(tag==='canvas')return {tagName:'CANVAS',width:0,height:0,getContext:()=>({drawImage(){}}),remove(){this.removed=true}};
        const el={tagName:tag.toUpperCase(),naturalWidth:1600,naturalHeight:900,pause(){},load(){},removeAttribute(k){delete this[k]}};images.push(el);return el;
      }};
      const fetch=(url,options)=>{requests.push({url,options});if(url==='/api/previews/release'){released.push(JSON.parse(options.body));return Promise.resolve({ok:true})}return new Promise(resolve=>requests.at(-1).resolve=resolve)};
      const window={crypto:{randomUUID:()=> 'isolated'},IntersectionObserver:IO,requestAnimationFrame:f=>frames.push(f),addEventListener:(k,f)=>events[k]=f};
      const sandbox={window,document,IntersectionObserver:IO,MutationObserver:MO,fetch,AbortController,URL,Blob,Date,Math,setTimeout,clearTimeout};
      const asset=(id,kind='photo',name='test.jpg')=>{const el={isConnected:true,dataset:{previewId:id,previewKind:kind,previewName:name,previewState:'online'},children:[],querySelector(sel){return sel==='.saved-preview'?(this.saved||null):({textContent:''})},appendChild(c){this.children.push(c)}};elements.push(el);return el};
    """+'\nvm.runInNewContext('+json.dumps((WEB/'workspace-previews.js').read_text())+',sandbox);\n'


def test_viewport_preview_caps_requests_all_visible_cards_and_reuses_short_cache():
    run_js(preview_harness()+"""
      const settle=async()=>{for(let i=0;i<8;i++)await Promise.resolve();flush()};
      for(let i=0;i<90;i++)asset('A'+i);events.DOMContentLoaded();io(elements.map(target=>({target,isIntersecting:true})));flush();
      assert.equal(window.MiyingPreviews.getStats().readers,3);assert.equal(requests.length,3);assert.equal(images.length,0);
      let done=0;while(done<90){const req=requests[done++];assert.ok(req.url.includes('apply_lut=true'));req.resolve({ok:true,headers:{get:()=>''},blob:async()=>new Blob(['jpeg'])});await settle();images.at(-1).onload();flush();assert.ok(window.MiyingPreviews.getStats().readers<=3);assert.ok(window.MiyingPreviews.getStats().pixels<=window.MiyingPreviews.getStats().maxPixels)}
      assert.equal(window.MiyingPreviews.getStats().canvases,90);assert.equal(window.MiyingPreviews.getStats().readers,0);
      io(elements.map(target=>({target,isIntersecting:false})));flush();assert.equal(window.MiyingPreviews.getStats().pixels,0);assert.equal(window.MiyingPreviews.getStats().canvases,0);assert.ok(images.every(img=>!img.src));assert.equal(released.at(-1).purge,false);
      io([{target:elements[0],isIntersecting:true}]);flush();requests.at(-1).resolve({ok:true,headers:{get:key=>key==='X-Preview-Cache'?'hit':''},blob:async()=>new Blob(['same jpeg'])});await settle();images.at(-1).onload();flush();assert.equal(window.MiyingPreviews.getStats().cacheHits,1);
      events.pagehide();assert.equal(window.MiyingPreviews.getStats().readers,0);assert.equal(released.at(-1).session_id,'isolated');assert.deepEqual(released.at(-1).asset_ids,[]);assert.equal(released.at(-1).purge,true);
    """)


def test_special_format_preview_is_cancelled_and_released_when_leaving_viewport():
    run_js(preview_harness()+"""
      const target=asset('RED','red','shoot.r3d');events.DOMContentLoaded();io([{target,isIntersecting:true}]);flush();assert.equal(images.length,0);assert.ok(requests[0].url.includes('/RED/preview?px=640'));
      const signal=requests[0].options.signal;assert.equal(signal.aborted,false);io([{target,isIntersecting:false}]);flush();assert.equal(signal.aborted,true);assert.equal(window.MiyingPreviews.getStats().readers,0);assert.deepEqual(released.at(-1).asset_ids,['RED']);assert.equal(released.at(-1).purge,false);
    """)


def test_video_and_folder_previews_use_restored_frame_and_cancel_late_responses():
    run_js(preview_harness()+"""
      const target=asset('V','video','clip.mp4');target.dataset.previewTs='4.2';const folder=asset('path:/new');folder.dataset.previewUrl='/api/previews/folder?path=%2Fnew';
      events.DOMContentLoaded();io(elements.map(target=>({target,isIntersecting:true})));flush();
      assert.ok(requests[0].url.includes('px=640&apply_lut=true'));assert.ok(requests[1].url.includes('folder?path=%2Fnew&px=320&apply_lut=true'));assert.equal(images.length,0);
      io(elements.map(target=>({target,isIntersecting:false})));flush();requests[0].resolve({ok:true,headers:{get:()=>''},blob:async()=>new Blob(['late jpeg'])});for(let i=0;i<8;i++)await Promise.resolve();flush();assert.equal(images.length,0);assert.equal(window.MiyingPreviews.getStats().canvases,0);
    """)


def test_folder_empty_result_finishes_and_survives_scroll_until_explicit_retry():
    run_js(preview_harness()+"""
      const target=asset('path:/empty');target.dataset.previewUrl='/api/previews/folder?path=%2Fempty';
      events.DOMContentLoaded();window.MiyingPreviews.releaseAll();io([{target,isIntersecting:true}]);flush();
      assert.equal(requests.filter(r=>r.url.includes('/folder?')).length,0);
      window.MiyingPreviews.resume();flush();const request=requests.at(-1);
      assert.ok(request.url.includes('preview_id=path%3A%2Fempty'));
      request.resolve({ok:true,status:204,headers:{get:key=>key==='X-Preview-State'?'empty':encodeURIComponent('暂无可用画面')},blob(){throw Error('empty result is not an image')}});
      for(let i=0;i<8;i++)await Promise.resolve();flush();
      assert.equal(target.dataset.previewStatus,'unavailable');assert.equal(target.dataset.previewReason,'empty');assert.equal(window.MiyingPreviews.getStats().readers,0);
      io([{target,isIntersecting:false}]);flush();io([{target,isIntersecting:true}]);flush();
      assert.equal(requests.filter(r=>r.url.includes('/folder?')).length,1);assert.equal(images.length,0);
      window.MiyingPreviews.retry(target);flush();assert.equal(requests.filter(r=>r.url.includes('/folder?')).length,2);events.pagehide();
    """)


@pytest.mark.parametrize('response_received', [True, False])
def test_preview_watchdog_finishes_stalled_fetch_or_image_decode_and_ignores_late_result(response_received):
    harness = preview_harness().replace('const sandbox=', 'const timers=new Map();let tid=0;const sandbox=').replace(
        'Date,Math,setTimeout,clearTimeout',
        'Date,Math,setTimeout(fn){timers.set(++tid,fn);return tid},clearTimeout(id){timers.delete(id)}')
    run_js(harness+f"""
      const target=asset('path:/slow');target.dataset.previewUrl='/api/previews/folder?path=%2Fslow';
      events.DOMContentLoaded();io([{{target,isIntersecting:true}}]);flush();const request=requests[0];
      const response={{ok:true,headers:{{get:()=>''}},blob:async()=>new Blob(['jpeg'])}};
      if({str(response_received).lower()}){{request.resolve(response);for(let i=0;i<8;i++)await Promise.resolve();assert.equal(images.length,1)}}
      [...timers.values()][0]();flush();
      assert.equal(request.options.signal.aborted,true);assert.equal(window.MiyingPreviews.getStats().readers,0);
      assert.equal(target.dataset.previewStatus,'unavailable');assert.equal(target.dataset.previewReason,'timeout');assert.equal(timers.size,0);
      if({str(response_received).lower()}){{assert.equal(images[0].onload,null);assert.equal(images[0].src,undefined)}}else{{request.resolve(response);for(let i=0;i<8;i++)await Promise.resolve();assert.equal(images.length,0)}}
      assert.equal(window.MiyingPreviews.getStats().canvases,0);events.pagehide();
    """)


def test_zero_dimension_image_finishes_reader_instead_of_blocking_preview_queue():
    run_js(preview_harness()+"""
      const target=asset('invalid');events.DOMContentLoaded();io([{target,isIntersecting:true}]);flush();
      requests[0].resolve({ok:true,headers:{get:()=>''},blob:async()=>new Blob(['jpeg'])});for(let i=0;i<8;i++)await Promise.resolve();
      images[0].naturalWidth=images[0].naturalHeight=0;images[0].onload();flush();
      assert.equal(window.MiyingPreviews.getStats().readers,0);assert.equal(window.MiyingPreviews.getStats().canvases,0);assert.equal(target.dataset.previewStatus,'unavailable');events.pagehide();
    """)


def test_offline_asset_uses_existing_optional_small_image_only():
    run_js(preview_harness()+"""
      const target=asset('V','video','clip.mp4');target.dataset.previewState='offline';target.dataset.previewOffline='/thumbs/user-requested.jpg';events.DOMContentLoaded();io([{target,isIntersecting:true}]);flush();assert.equal(images.length,1);assert.equal(images[0].src,'/thumbs/user-requested.jpg');images[0].onload();flush();assert.equal(target.dataset.previewStatus,'offline');assert.equal(requests.length,0);events.pagehide();
    """)


def test_saved_preview_is_immediate_without_source_identity_probe_or_decoder():
    run_js(preview_harness()+"""
      for(const sourceState of ['online','unknown','offline','missing']){
        const target=asset(sourceState,'red','clip.r3d');target.dataset.previewState=sourceState;
        target.saved={src:'/thumbs/saved.jpg'};target.dataset.previewOffline=target.saved.src;
      }
      events.DOMContentLoaded();io(elements.map(target=>({target,isIntersecting:true})));flush();
      assert.equal(requests.length,0);assert.equal(images.length,0);assert.equal(window.MiyingPreviews.getStats().readers,0);
      assert.equal(window.MiyingPreviews.getStats().savedImages,4);
      for(const target of elements)assert.equal(target.dataset.previewStatus,'saved');
      io(elements.map(target=>({target,isIntersecting:false})));flush();
      io(elements.map(target=>({target,isIntersecting:true})));flush();assert.equal(requests.length,0);
      events.pagehide();assert.ok(elements.every(e=>e.saved.src==='/thumbs/saved.jpg'));
    """)


@pytest.mark.parametrize('status', [403, 422])
def test_hidden_and_decode_errors_do_not_fall_back_to_stale_cover(status):
    run_js(preview_harness()+f"""
      const target=asset('V');target.dataset.previewState='unknown';target.dataset.previewOffline='/thumbs/saved.jpg';
      events.DOMContentLoaded();io([{{target,isIntersecting:true}}]);flush();
      requests[0].resolve({{ok:false,status:{status},json:async()=>({{detail:'禁止或解码失败'}})}});
      for(let i=0;i<8;i++)await Promise.resolve();flush();
      assert.equal(images.length,0);assert.equal(target.dataset.previewStatus,'unavailable');assert.equal(target.dataset.previewState,'unknown');
      assert.equal(window.MiyingPreviews.getStats().readers,0);events.pagehide();
    """)


def test_unknown_source_without_offline_image_retains_reason_and_stale_response_is_ignored():
    run_js(preview_harness()+"""
      const target=asset('V');target.dataset.previewState='unknown';events.DOMContentLoaded();io([{target,isIntersecting:true}]);flush();
      requests[0].resolve({ok:false,status:409,json:async()=>({detail:'无法确认硬盘'})});for(let i=0;i<8;i++)await Promise.resolve();flush();
      assert.equal(images.length,0);assert.equal(target.dataset.previewState,'unknown');assert.equal(target.dataset.previewStatus,'unavailable');assert.equal(target.title,'无法确认硬盘');
      io([{target,isIntersecting:false}]);flush();io([{target,isIntersecting:true}]);flush();const retry=requests.at(-1);
      io([{target,isIntersecting:false}]);flush();retry.resolve({ok:false,status:409,json:async()=>({detail:'旧错误'})});for(let i=0;i<8;i++)await Promise.resolve();flush();
      assert.notEqual(target.title,'旧错误');assert.equal(images.length,0);assert.equal(window.MiyingPreviews.getStats().readers,0);events.pagehide();
    """)


def test_tagging_status_does_not_infer_success_from_covers_tags_or_lock():
    run_js("""
      const pending={status:'pending',thumb:'old.jpg',tags:[{name:'继承'}],locked:true};
    """+function_source('function assetTaggingState(', 'function browseVolumeName(')+"""
      assert.equal(assetTaggingState(pending),'pending');assert.equal(assetTaggingState({...pending,tagging_state:'processing'}),'processing');assert.equal(assetTaggingState({status:'tagged',facts:{tagging_stale:true}}),'stale');
    """)


def test_restoring_project_also_restores_url_without_adding_history_entry():
    source=(WEB/'workspace-navigation.js').read_text()
    restore=source[source.index('async function restoreWorkspaceRoute('):source.index("window.addEventListener('popstate'")]
    run_js("""
      let NAV_HISTORY_REPLAY=false,NAV_HISTORY_LAST='',opened='',historyRows=[];
      const closeDrawer=()=>true,LB={open:false},projectOpen=async id=>{opened=id},workspaceRoute=()=>({view:'projects',project:opened});
      const localStorage={setItem(){}},location={pathname:'/',search:''},history={replaceState:(state,_,url)=>historyRows.push({state,url})};
    """+restore+"""
      assert.equal(await restoreWorkspaceRoute({view:'projects',project:'P1'}),true);assert.equal(opened,'P1');assert.equal(historyRows.length,1);assert.equal(historyRows[0].url,'/#projects');assert.equal(NAV_HISTORY_REPLAY,false);
    """)


def test_folder_progress_distinguishes_unregistered_empty_and_partial_scopes():
    run_js("const attr=String,MiyingActions={icon:()=>''};"+function_source('function folderProgressHTML(', 'function showIncompleteFolder(')+"""
      const unregistered=folderProgressHTML({tagging_progress:{total:0,tagged:0,registration_complete:false}});
      assert.ok(unregistered.includes('已找到 0 条素材'));assert.ok(unregistered.includes('浏览后更新统计'));
      assert.ok(folderProgressHTML({tagging_progress:{total:0,tagged:0,registration_complete:true}}).includes('已找到 0 条素材'));
      const partial=folderProgressHTML({tagging_progress:{total:12,tagged:4,registration_complete:false,scope:'本层已登记素材'}});
      assert.ok(partial.includes('4 / 12'));assert.ok(partial.includes('浏览后更新统计'));assert.ok(partial.includes('不含子文件夹'));assert.ok(!partial.includes('登记未完整'));
    """)
