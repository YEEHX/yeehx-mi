"""Run the actual browser functions with inert API/DOM stubs; never touch the library."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "web"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="Node is needed for browser JavaScript behavior checks")


def run_js(body: str):
    helper = (WEB / "workspace-state.js").read_text()
    script = "const assert=require('node:assert/strict');\n" + helper + "\n(async()=>{\n" + body + "\n})().catch(e=>{console.error(e);process.exitCode=1});"
    result = subprocess.run([NODE, "-"], input=script, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def function_source(start: str, end: str) -> str:
    source = (WEB / "index.html").read_text()
    offset = source.index(start)
    return source[offset:source.index(end, offset)]


def test_all_browser_scripts_parse_before_serving():
    run_js("""
      const fs=require('node:fs'),path=require('node:path'),web=WEB_PATH;
      for(const name of fs.readdirSync(web).filter(n=>n.endsWith('.js'))){new Function(fs.readFileSync(path.join(web,name),'utf8'));}
      const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
      for(const block of html.matchAll(/<script(?:\\s[^>]*)?>([\\s\\S]*?)<\\/script>/g)){new Function(block[1]);}
    """.replace("WEB_PATH", json.dumps(str(WEB))))


def test_confirmed_action_keeps_ids_even_if_current_selection_and_objects_change():
    run_js("""
      let selected=[{type:'asset',id:'A'}], sent;
      const action=MiyingWorkspace.confirmedAction(async targets=>{sent=targets},selected);
      selected[0].id='B';selected.push({type:'asset',id:'C'});
      await action();assert.deepEqual(sent,[{type:'asset',id:'A'}]);
      sent[0].id='mutated';await action();assert.equal(sent[0].id,'A');
    """)


def test_real_delete_confirmation_posts_the_reviewed_ids():
    actual = function_source("async function actDelete()", "async function actSync()")
    run_js("""
      let selected=[{type:'asset',id:'A'}], pending, sent;
      const targets=()=>selected,objectSummary=()=>selected.map(x=>x.id).join(',');
      const toast=()=>{},clearSel=()=>{},refresh=()=>{};
      const jpost=async(url,body)=>{sent=body};
      const confirmAction=(title,lines,label,fn)=>{assert.ok(lines[0].includes('A'));pending=MiyingWorkspace.confirmedAction(fn,targets())};
    """ + actual + """
      await actDelete();selected=[{type:'asset',id:'B'}];await pending();
      assert.deepEqual(sent.targets,[{type:'asset',id:'A'}]);
    """)


def test_rating_keeps_the_current_video_and_playhead():
    actual = function_source("const RATING_WRITES=", "let PREVIEW_TARGETS=") + function_source("async function lbRate(score)", "function lbKey(")
    run_js("""
      const asset={asset_id:'A',score:0},video={currentTime:47,paused:false};
      const LB={open:true,idx:0,ts:47,vid:video};let reopened=0;
      const lbList=()=>[asset],lbA=()=>asset,can=()=>true,jpost=async()=>({ok:true});
      const openLightbox=()=>{reopened++},clearRatingPreview=()=>{},toast=()=>{},$=()=>null;
      const document={querySelectorAll:()=>[],querySelector:()=>null},shownA=[asset],CSS={escape:String};
      const window={dispatchEvent(){}},CustomEvent=function(type,args){this.detail=args.detail};
    """ + actual + """
      await lbRate(4);assert.equal(asset.score,4);assert.equal(reopened,0);
      assert.equal(LB.vid,video);assert.equal(LB.ts,47);assert.equal(video.currentTime,47);
    """)


def test_clear_facets_keeps_query_and_search_view():
    actual = function_source("function clearFacets()", "function fsMediaHeader()")
    run_js("""
      let FACETS={tag:['T']},VIEW='search',Q='长江',searched=0;
      const doSearch=async()=>{searched++},loadFacets=()=>{};
    """ + actual + """
      await clearFacets();assert.equal(Q,'长江');assert.equal(VIEW,'search');
      assert.deepEqual(FACETS,{});assert.equal(searched,1);
    """)


def test_draft_guard_preserves_unsaved_text_when_discard_is_declined():
    run_js("""
      let value='已保存';const input={id:'projectItemNote',get value(){return value},hasAttribute:()=>false};
      const drawer={classList:{contains:()=>true},querySelectorAll:()=>[input]};
      let prompts=0;globalThis.confirm=()=>{prompts++;return false};
      MiyingWorkspace.markClean(drawer);assert.equal(MiyingWorkspace.isDirty(drawer),false);
      value='草稿';assert.equal(MiyingWorkspace.confirmDiscard(drawer),false);
      assert.equal(value,'草稿');assert.equal(MiyingWorkspace.isDirty(drawer),true);assert.equal(prompts,1);
      MiyingWorkspace.markClean(drawer);assert.equal(MiyingWorkspace.isDirty(drawer),false);
    """)


def test_saved_searches_are_local_bounded_and_replace_same_name():
    run_js("""
      const data=new Map();globalThis.localStorage={getItem:key=>data.get(key),setItem:(key,value)=>data.set(key,value)};
      for(let n=0;n<35;n++)MiyingWorkspace.saveSearch({name:'搜索'+n,route:{q:String(n)}});
      assert.equal(MiyingWorkspace.readSavedSearches().length,30);
      MiyingWorkspace.saveSearch({name:'搜索34',route:{q:'updated'}});
      assert.equal(MiyingWorkspace.readSavedSearches()[0].route.q,'updated');
      assert.equal(MiyingWorkspace.readSavedSearches().length,30);
      MiyingWorkspace.removeSearch('搜索34');assert.equal(MiyingWorkspace.readSavedSearches().length,29);
    """)


def test_asset_drafts_are_keyed_by_asset_and_field_and_survive_reload():
    run_js("""
      const storage=new Map();globalThis.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
      MiyingWorkspace.setAssetDraft('A','note','备注草稿','旧备注');
      MiyingWorkspace.setAssetDraft('A','desc_ai','描述草稿','旧描述');
      MiyingWorkspace.setAssetDraft('B','note','另一个草稿','');
      MiyingWorkspace.commitAssetDraft('A','note','备注草稿');
      assert.equal(MiyingWorkspace.readAssetDraft('A').note,undefined);
      assert.equal(MiyingWorkspace.readAssetDraft('A').desc_ai.value,'描述草稿');
      assert.equal(MiyingWorkspace.readAssetDraft('B').note.value,'另一个草稿');
      const vm=require('node:vm'),sandbox={localStorage:globalThis.localStorage};
      vm.runInNewContext(require('node:fs').readFileSync(WORKSPACE_PATH,'utf8'),sandbox);
      assert.equal(sandbox.MiyingWorkspace.readAssetDraft('A').desc_ai.value,'描述草稿');
      assert.equal(sandbox.MiyingWorkspace.readAssetDraft('B').note.value,'另一个草稿');
    """.replace("WORKSPACE_PATH", json.dumps(str(WEB / "workspace-state.js"))))


def test_saving_old_value_does_not_erase_newer_typing_or_another_field():
    run_js("""
      const storage=new Map();globalThis.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
      MiyingWorkspace.setAssetDraft('A','note','先提交的文字','原文');
      MiyingWorkspace.setAssetDraft('A','note','请求期间继续输入','原文');
      MiyingWorkspace.setAssetDraft('A','desc_ai','未保存描述','');
      MiyingWorkspace.commitAssetDraft('A','note','先提交的文字');
      assert.equal(MiyingWorkspace.readAssetDraft('A').note.value,'请求期间继续输入');
      assert.equal(MiyingWorkspace.readAssetDraft('A').note.base,'先提交的文字');
      assert.equal(MiyingWorkspace.readAssetDraft('A').desc_ai.value,'未保存描述');
      globalThis.localStorage.setItem=()=>{throw new Error('QuotaExceededError')};
      assert.equal(MiyingWorkspace.setAssetDraft('A','note','存储已满时的新文字','原文'),false);
      assert.equal(MiyingWorkspace.draftStorageOK(),false);
      assert.equal(MiyingWorkspace.readAssetDraft('A').note.value,'存储已满时的新文字');
    """)


def test_nonmodal_detail_keeps_main_page_interactive_and_does_not_steal_focus():
    run_js("""
      const main={inert:false},search={isConnected:true,closest:()=>null,focus(){focused++}};let focused=0;
      const panel={attrs:{},dataset:{panelKind:'detail'},setAttribute(k,v){this.attrs[k]=v},contains:()=>false};
      globalThis.document={activeElement:search,querySelectorAll:()=>[main]};globalThis.requestAnimationFrame=f=>f();
      MiyingWorkspace.openDialog(panel,{modal:false});
      assert.equal(main.inert,false);assert.equal(panel.attrs['aria-modal'],'false');assert.equal(focused,0);
      assert.equal(MiyingWorkspace.confirmDiscard(panel),true);
      const modal={attrs:{},setAttribute(k,v){this.attrs[k]=v},contains:()=>false,querySelector:()=>search};
      MiyingWorkspace.openDialog(modal);assert.equal(main.inert,true);assert.equal(panel.inert,true);
      MiyingWorkspace.closeDialog(modal,{restoreFocus:false});assert.equal(main.inert,false);assert.equal(panel.inert,false);
      MiyingWorkspace.closeDialog(panel,{restoreFocus:false});assert.equal(focused,1);assert.equal(main.inert,false);
    """)


def test_delayed_asset_save_cannot_reopen_or_clean_another_assets_draft():
    actual = function_source("async function saveDetailField(id,field)", "async function saveAssetDesc(id)")
    run_js("""
      const storage=new Map();globalThis.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
      const UI_STATE=MiyingWorkspace,recordA={asset_id:'A',note:'原备注'},recordB={asset_id:'B',note:'B 已保存'};
      const window={_DETAIL:recordA},input={value:'A 的新备注'},button={disabled:false,isConnected:true};
      let DETAIL_SEQ=1,active='A',saved,resolve,toasts=0,statusUpdates=0;
      const detailAlive=(id,seq=DETAIL_SEQ)=>id===active&&seq===DETAIL_SEQ;
      const $=id=>id==='#assetNote'?input:id==='#save-note'?button:null;
      const persistAssetDrafts=()=>UI_STATE.setAssetDraft('A','note',input.value,recordA.note);
      const jpost=(url,body)=>{saved=body;return new Promise(r=>resolve=r)},toast=()=>toasts++,updateDraftStatus=()=>statusUpdates++;
      const shownA=[recordA,recordB];
    """ + actual + """
      const pending=saveDetailField('A','note');
      active='B';DETAIL_SEQ++;window._DETAIL=recordB;button.isConnected=false;
      UI_STATE.setAssetDraft('B','note','B 还没有保存的草稿','B 已保存');
      resolve({ok:true});await pending;
      assert.equal(active,'B');assert.equal(DETAIL_SEQ,2);assert.equal(recordB.note,'B 已保存');
      assert.equal(UI_STATE.readAssetDraft('B').note.value,'B 还没有保存的草稿');
      assert.equal(UI_STATE.readAssetDraft('A').note,undefined);assert.equal(recordA.note,'A 的新备注');
      assert.equal(toasts,0);assert.equal(statusUpdates,0);assert.deepEqual(saved,{note:'A 的新备注'});
    """)


def test_search_paints_results_before_facets_and_ignores_cancelled_facet_response():
    actual = function_source("async function doSearch(reset=true)", "function searchMediaSwitch()")
    run_js("""
      let SEARCH_BUSY=false,SEARCH_CTRL=null,SEARCH_SEQ=0,NAVSEQ=4,SEARCH_OFFSET=0,SEARCH_PAGE=120;
      const Q='雪山',FACETS={},SEARCH_SCOPE=null,SEARCH_MEDIA='all',SEARCH_SORT='default',SEARCH_HYBRID=false;
      const stopCardOriginalPreview=()=>{},invalidateAIRequest=()=>{},syncSearchMore=()=>{};let painted=0,facets=0,resolveFacets;
      const side={setAttribute(){},removeAttribute(){}},$=()=>side,toast=()=>{};
      const applySearchResponse=()=>{painted++;NAVSEQ++},renderSide=()=>{facets++};
      const calls=[];globalThis.fetch=async(url,options)=>{const body=JSON.parse(options.body);calls.push(body);
        if(body.facets_only)return new Promise(resolve=>resolveFacets=()=>resolve({ok:true,json:async()=>({facets:{tags:['stale']}})}));
        return {ok:true,json:async()=>({assets:[{asset_id:'A'}],total:1})};};
    """ + actual + """
      const pending=doSearch();for(let n=0;n<12;n++)await Promise.resolve();
      assert.equal(painted,1);assert.equal(facets,0);assert.equal(calls[0].with_facets,false);assert.equal(calls[1].facets_only,true);
      SEARCH_CTRL.abort();SEARCH_SEQ++;NAVSEQ++;resolveFacets();await pending;
      assert.equal(facets,0);
    """)


def test_reference_task_result_link_recovers_the_exact_job_from_both_param_shapes():
    actual = function_source("function toolTaskJobId(task,kind)", "/* ── 关于觅影")
    run_js("""
      let DETAIL_SEQ=0,task,paints=[];const attr=String,esc=String;
      const openDrawer=(title,html)=>{DETAIL_SEQ++;paints.push(html);return true};
      const jget=async()=>task;
    """ + actual + """
      for(const params of [{params:{job_id:'rj_first'}},{params_json:'{"job_id":"rj_second"}'}]){
        task={kind:'reference_spec_export',title:'参考图',status:'done',done:1,total:1,...params};
        await openTaskDetail('T');const expected=params.params?.job_id||'rj_second';
        assert.ok(paints.at(-1).includes("ReferenceSpec.openJob('"+expected+"')"));
      }
      assert.equal(referenceSpecJobId({kind:'reference_spec_export',params_json:'invalid'}),'');
      assert.equal(referenceSpecJobId({kind:'other',params:{job_id:'not-a-reference-job'}}),'');
      for(const [kind,tool] of [['reference_image_search','reference-search'],['dji_aux_cleanup','dji-cleanup']]){
        task={kind,title:tool,status:'done',done:1,total:1,params_json:'{"job_id":"saved_job"}'};await openTaskDetail('T');
        assert.ok(paints.at(-1).includes("MiyingActions.openTool('"+tool+"',{job_id:'saved_job'})"));
      }
    """)


def test_reference_recovery_uses_desktop_bridge_and_browser_job_url():
    run_js("""
      const vm=require('node:vm'),calls=[],document={addEventListener(){},querySelectorAll:()=>[]};
      const sandbox={document,window:{document,open:(...args)=>{calls.push(args);return {}}}};
      vm.runInNewContext(require('node:fs').readFileSync(ACTIONS_PATH,'utf8'),sandbox);
      await sandbox.window.ReferenceSpec.openJob('rj_saved');
      assert.equal(calls[0][0],'/web/reference-spec.html?job_id=rj_saved');
      sandbox.window.pywebview={api:{open_reference_spec:async(...args)=>calls.push(args)}};
      await sandbox.window.ReferenceSpec.openJob('rj_native');
      assert.deepEqual(JSON.parse(JSON.stringify(calls[1])),[[],'rj_native']);
      await sandbox.window.ReferenceSpec.open(['A','B','A']);
      assert.deepEqual(JSON.parse(JSON.stringify(calls[2])),[['A','B'],null]);
    """.replace("ACTIONS_PATH", json.dumps(str(WEB / "workspace-actions.js"))))


def test_light_theme_category_colors_have_readable_contrast_without_changing_saved_colors():
    run_js("""
      const vm=require('node:vm'),document={addEventListener(){},querySelectorAll:()=>[],documentElement:{dataset:{uiTheme:'cloud',uiLayout:'desk'}}};
      const sandbox={document,window:{document}};
      vm.runInNewContext(require('node:fs').readFileSync(ACTIONS_PATH,'utf8'),sandbox);
      const actions=sandbox.window.MiyingActions;
      // Check against all light surfaces, including the selected facet background.
      const l=rgb=>rgb.map(v=>v/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
      for(const source of ['#00ffff','#e8c96d','#abcdef','#fff','#ff0000','#00ff00','#0000ff','#663399','rgba(240, 200, 10, 0.2)']){
        const color=actions.readableTagColor(source),rgb=color.match(/[\\d.]+/g).map(Number);
        for(const bg of [[255,255,255],[245,247,250],[232,237,243],[223,232,246]])assert.ok((l(bg)+.05)/(l(rgb)+.05)>=4.5,source+' on '+bg);
      }
      const tag={style:{color:'#0ff'},dataset:{},closest:()=>null};
      const preview={style:{color:'#ffee00'},dataset:{},closest:selector=>selector==='#lightbox'?{}:null};
      const cinematic={style:{color:'#00ff00'},dataset:{},closest:selector=>selector==='.cell .info'?{}:null};
      const scope={querySelectorAll:()=>[tag,preview,cinematic]};
      actions.applyTagContrast(scope);const adjusted=tag.style.color;
      assert.notEqual(adjusted,'#0ff');assert.equal(tag.dataset.sourceTagColor,'#0ff');assert.equal(preview.style.color,'#ffee00');
      actions.applyTagContrast(scope);assert.equal(tag.style.color,adjusted);
      document.documentElement.dataset.uiLayout='cinema';actions.applyTagContrast(scope);assert.equal(cinematic.style.color,'#00ff00');
      for(const theme of ['noir','ocean','violet','forest']){document.documentElement.dataset.uiTheme=theme;actions.applyTagContrast(scope);assert.equal(tag.style.color,'#0ff');}
      tag.style.color='#ffaa00';document.documentElement.dataset.uiTheme='cloud';actions.applyTagContrast(scope);assert.equal(tag.dataset.sourceTagColor,'#ffaa00');
    """.replace("ACTIONS_PATH", json.dumps(str(WEB / "workspace-actions.js"))))


def test_common_asset_actions_follow_selection_and_show_explicit_scope():
    actual = function_source("function renderBar()", "async function selectAllSearchResults()")
    run_js(r"""
      let selA=new Set(),selF=new Set(),shownA=[{asset_id:'photo-A',kind:'photo'},{asset_id:'video-B',kind:'video'}],shownF=[],VIEW='fs',SEARCH_TOTAL=0;
      const workspaceViewLayout=()=>({assets:['fs','search','featured'].includes(VIEW)});let writable=true;const can=()=>writable,attr=String,MiyingActions={icon:name=>'<svg data-icon="'+name+'"></svg>'};
      const nodes={'#bar':{},'#selectedToolsActions':{}},$=id=>nodes[id];
      const buttons=html=>[...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)].map(m=>({attrs:m[1],label:m[2].replace(/<[^>]*>/g,'')}));
      const getAction=label=>buttons(nodes['#bar'].innerHTML).find(b=>b.label===label);
    """ + actual + r"""
      renderBar();
      for(const label of ['标签','LUT','评分','加入项目','4K 帧','导出','参考图'])assert.equal(getAction(label),undefined);
      assert.ok(getAction('全选'));assert.ok(nodes['#bar'].innerHTML.includes('全选范围：已加载 2 条'));
      selA.add('photo-A');renderBar();assert.ok(getAction('参考图'));assert.ok(getAction('加入项目'));
      assert.ok(nodes['#bar'].innerHTML.includes('<summary class="btn workspace-action">'));
      selA=new Set(['video-B','outside']);renderBar();assert.ok(nodes['#bar'].innerHTML.includes('筛选外或未加载 1 条'));
      selA=new Set(['video-B']);renderBar();assert.equal(getAction('参考图'),undefined);
      selA.clear();selF.add('folder-A');renderBar();
      const sync=buttons(nodes['#selectedToolsActions'].innerHTML).find(b=>b.label==='同步文件夹');assert.ok(sync);
      assert.equal(getAction('加入项目'),undefined);assert.ok(getAction('标签'));
      writable=false;renderBar();assert.equal(nodes['#selectedToolsActions'].hidden,true);assert.equal(getAction('标签'),undefined);
      for(const view of ['projects','pending','tags','settings']){VIEW=view;nodes['#bar'].innerHTML='page-owned';renderBar();assert.equal(nodes['#bar'].innerHTML,'page-owned');}
    """)


def test_project_selection_preserves_preview_nodes_and_filtered_selection_scope():
    actual = (WEB / "projects.js").read_text()
    run_js(r"""
      const localStorage={getItem:()=>null},window={addEventListener(){}},attr=String,esc=String;
      const MiyingActions={icon:name=>'<svg data-icon="'+name+'"></svg>'};
      const assetQuickActions=()=>'<span class="card-quick-actions"></span>';
      const kindLabel=String,assetTaggingState=()=> 'pending',statusText=()=> '未打标',starButtons=()=>'<div>stars</div>',assetStatesHTML=()=>'<span class="status" data-tagging-state="pending">未打标</span>';
      const cardPreviewHTML=x=>'<div class="thumbwrap"><canvas data-preview="'+x.asset_id+'"></canvas></div>';
      const emptyBox=()=>'<p>没有结果</p>';let VIEW='projects',shownA=[],shownF=[],renders=0,cards=[];
      const count={textContent:''},nodes={'#side':{scrollTop:37},'#crumbs':{},'#projectPickedCount':count,'#projectBatchActions':{hidden:true}};
      let mainHTML='',barHTML='';
      nodes['#main']={get innerHTML(){return mainHTML},set innerHTML(value){
        renders++;mainHTML=value;
        cards=[...value.matchAll(/data-project-asset="([^"]+)"/g)].map(m=>({
          dataset:{projectAsset:m[1]},classList:{toggle(){}},checkbox:{checked:false},preview:{frame:'already decoded'},
          querySelector(selector){assert.equal(selector,'.project-card-drag input[type="checkbox"]');return this.checkbox}
        }));
      }};
      nodes['#bar']={get innerHTML(){return barHTML},set innerHTML(value){
        barHTML=value;count.textContent=value.match(/id="projectPickedCount"[^>]*>([^<]*)</)[1];
      }};
      const $=id=>nodes[id],document={body:{dataset:{}},addEventListener(){},querySelectorAll(selector){
        assert.equal(selector,'.project-grid [data-project-asset]');return cards;
      }};
    """ + actual + r"""
      PROJECT_META={name:'项目'};PROJECT_CURRENT='P';PROJECT_TOTAL=4;
      PROJECT_ITEMS=[{asset_id:'A',kind:'video'},{asset_id:'B',kind:'video'},
        {asset_id:'A',selection_id:'clip:range-A',selection_type:'clip',clip_id:'range-A',kind:'video',in_seconds:1,out_seconds:3},
        {asset_id:'C',kind:'photo'}];
      PROJECT_KIND_FILTER.add('video');PROJECT_PICKED.add('asset:C');projectRender();
      assert.equal(renders,1);assert.equal(cards.length,3);assert.equal(count.textContent,'全选范围：当前筛选已载入 3 项 · 已选 1 项 · 筛选外已选 1 项（仍参与操作）');
      const originalCards=cards.slice(),originalPreviews=cards.map(c=>c.preview),originalToolbar=barHTML;
      const assertPreserved=()=>{
        assert.equal(renders,1);assert.equal(barHTML,originalToolbar);
        cards.forEach((c,i)=>{assert.equal(c,originalCards[i]);assert.equal(c.preview,originalPreviews[i]);});
        assert.equal(nodes['#side'].scrollTop,37);
      };
      projectToggle('asset:A',true);assertPreserved();assert.equal(nodes['#projectBatchActions'].hidden,false);
      assert.deepEqual(cards.map(c=>c.checkbox.checked),[true,false,false]);assert.equal(count.textContent,'全选范围：当前筛选已载入 3 项 · 已选 2 项 · 筛选外已选 1 项（仍参与操作）');
      projectToggle('clip:range-A',true);projectToggle('asset:A',false);assertPreserved();
      assert.deepEqual(cards.map(c=>c.checkbox.checked),[false,false,true]);assert.equal(count.textContent,'全选范围：当前筛选已载入 3 项 · 已选 2 项 · 筛选外已选 1 项（仍参与操作）');
      projectSelectVisible();assertPreserved();
      assert.deepEqual([...PROJECT_PICKED].sort(),['asset:A','asset:B','asset:C','clip:range-A']);
      assert.ok(cards.every(c=>c.checkbox.checked));assert.equal(count.textContent,'全选范围：当前筛选已载入 3 项 · 已选 4 项 · 筛选外已选 1 项（仍参与操作）');
      assert.deepEqual(projectDragPayload('asset:A'),{assetIds:['A','B','C'],selectionCount:4,clipCount:1});
      assert.deepEqual(projectPickedAssets(),['A','B','C']);
      projectClearSelection();assertPreserved();assert.equal(PROJECT_PICKED.size,0);assert.equal(nodes['#projectBatchActions'].hidden,true);
      assert.ok(cards.every(c=>!c.checkbox.checked));assert.equal(count.textContent,'全选范围：当前筛选已载入 3 项 · 已选 0 项');
      projectClearSelection();assertPreserved();
      projectSelectEvent({},'asset:A');projectSelectEvent({shiftKey:true},'clip:range-A');
      assert.deepEqual([...PROJECT_PICKED],['asset:A','asset:B','clip:range-A']);assertPreserved();
      projectSelectEvent({metaKey:true},'asset:B');assert.deepEqual([...PROJECT_PICKED],['asset:A','clip:range-A']);assertPreserved();
      projectClearSelection();
      for(const handler of ['projectSelectVisible()','projectClearSelection()','projectCopyFiles()']){
        const button=[...barHTML.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)].find(m=>m[1].includes(handler));
        assert.ok(button[1].includes('workspace-action'));assert.ok(button[2].includes('<svg'));
      }
      assert.ok(mainHTML.includes('openAssetMore(event,'));
      assert.ok(!mainHTML.includes('未写备注'));assert.ok(!mainHTML.includes('stars'));
      assert.ok(!mainHTML.includes('project-card-actions'));assert.ok(!mainHTML.includes('未打标'));
      projectFilter('kind','video');assert.equal(renders,2);assert.equal(cards.length,4);
      assert.notEqual(cards[0].preview,originalPreviews[0]);
    """)


def test_tool_menu_escapes_header_clipping_and_shared_actions_keep_equal_dimensions():
    source = (WEB / "index.html").read_text()
    style = (WEB / "workspace-ui.css").read_text()
    # Regress the actual clipping ancestor, rather than raising only the menu z-index.
    assert ".top{overflow:hidden}" not in source
    assert ".top{overflow:visible;z-index:52;" in style
    assert "max-height:calc(100dvh - var(--app-top-height) - 20px);overflow-y:auto" in style
    assert ".top .workspace-action,.bar .workspace-action{height:var(--control-size);width:var(--action-width);" in style
    assert "--control-size:32px;--action-width:80px;" in style
    assert '<span data-ui-icon="tasks"></span><span>任务</span>' in source
    assert 'id="browseModeLabel" class="sr-only"' not in source


def test_modal_content_replacement_preserves_original_focus_and_blurs_before_hiding():
    run_js("""
      const main={inert:false},body={},opener={isConnected:true,closest:()=>main.inert?main:null,focus(){document.activeElement=this}};
      const close={focus(){document.activeElement=this},blur(){document.activeElement=body}};
      const drawer={inert:false,contains:el=>el===close,querySelector:()=>close,setAttribute(k,v){if(k==='aria-hidden'&&v==='true')assert.notEqual(document.activeElement,close)},focus(){document.activeElement=this}};
      globalThis.document={activeElement:opener,querySelectorAll:()=>[main]};globalThis.requestAnimationFrame=f=>f();
      MiyingWorkspace.openDialog(drawer);assert.equal(document.activeElement,close);
      MiyingWorkspace.closeDialog(drawer,{restoreFocus:false,preserveFocus:true});MiyingWorkspace.openDialog(drawer);assert.equal(document.activeElement,close);
      MiyingWorkspace.closeDialog(drawer);assert.equal(document.activeElement,opener);assert.equal(main.inert,false);
    """)
