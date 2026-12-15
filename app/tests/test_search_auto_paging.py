"""Paging resumes at a visible footer and pauses on failed or stale requests."""
from pathlib import Path
import shutil
import subprocess

import pytest

HTML = (Path(__file__).resolve().parents[1] / 'web' / 'index.html').read_text()
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node required for browser behavior')


def source(start, end):
    return HTML[HTML.index(start):HTML.index(end, HTML.index(start))]


def run_js(body):
    result = subprocess.run([NODE, '-'], input="const assert=require('node:assert/strict');(async()=>{\n"
                            + body + "\n})().catch(e=>{console.error(e);process.exitCode=1})",
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def test_visible_footer_resumes_after_busy_and_pauses_on_error_end_or_navigation():
    run_js(r'''
      let VIEW='search',SEARCH_BUSY=true,SEARCH_OFFSET=120,SEARCH_TOTAL=265,shownA=Array(120),calls=0,top=820;
      const frames=[],events={},observers=[];
      const button={setAttribute(){},getBoundingClientRect:()=>({top,bottom:top+40})};
      const $=()=>button,requestAnimationFrame=fn=>(frames.push(fn),frames.length);
      class IntersectionObserver {constructor(fn,options){this.fn=fn;observers.push(this)}observe(){}disconnect(){this.closed=true}}
      const window={innerHeight:800,IntersectionObserver,addEventListener:(name,fn)=>events[name]=fn};
      const doSearch=reset=>{assert.equal(reset,false);calls++;SEARCH_BUSY=true};
      const flush=()=>{while(frames.length)frames.shift()()};
    ''' + source('let SEARCH_MORE_OBSERVER=', 'function setAISearchBusy(') + r'''
      syncSearchMore();assert.equal(button.disabled,true);assert.equal(calls,0);
      SEARCH_BUSY=false;syncSearchMore();flush();assert.equal(calls,1,'visible footer resumes after busy work finishes');
      events.scroll();events.wheel({deltaY:100});flush();assert.equal(calls,1,'no duplicate request while busy');
      SEARCH_BUSY=false;SEARCH_MORE_ERROR='加载失败，点击重试';syncSearchMore();events.scroll();flush();assert.equal(calls,1);
      assert.equal(button.disabled,false);assert.equal(button.textContent,'加载失败，点击重试');
      SEARCH_MORE_ERROR='';top=3000;syncSearchMore();flush();assert.equal(calls,1,'not near the footer');
      top=800;observers.at(-1).fn([{isIntersecting:true}]);assert.equal(calls,2);
      SEARCH_BUSY=false;AIQ_CTRL=new AbortController();syncSearchMore();checkSearchMore();assert.equal(calls,2);assert.equal(button.disabled,true);
      AIQ_CTRL=null;
      SEARCH_BUSY=false;SEARCH_OFFSET=265;checkSearchMore();assert.equal(calls,2);
      SEARCH_OFFSET=120;VIEW='fs';checkSearchMore();assert.equal(calls,2);
      VIEW='search';delete window.IntersectionObserver;syncSearchMore();flush();assert.equal(calls,3,'scroll fallback works without observer');
    ''')


def test_pages_append_unique_cards_keep_existing_nodes_and_advance_raw_offset():
    run_js(r'''
      let VIEW='search',SEARCH_OFFSET=2,SEARCH_TOTAL=6,SEARCH_MORE_ERROR='',shownA=[{asset_id:'A'},{asset_id:'B'}],shownF=[];
      let SEARCH_SEMANTIC_COVERAGE,SEARCH_SEMANTIC_PARTIAL;const SEARCH_HYBRID=false,window={};
      const oldCard={selected:true,video:{currentTime:12}},appended=[];
      const grid={insertAdjacentHTML:(where,html)=>appended.push(html)},button={parentElement:{}};
      const $=s=>s==='#main .grid'?grid:s==='#moreBtn'?button:null;
      const updateSearchClearUI=()=>{},renderBar=()=>{},syncSearchMore=()=>{},assetCard=a=>a.asset_id,searchMoreHTML=()=>'<div>all</div>';
    ''' + source('function applySearchResponse(', 'async function doSearch(') + r'''
      applySearchResponse({assets:[{asset_id:'B'},{asset_id:'C'}],total:6},false);
      assert.deepEqual(shownA.map(a=>a.asset_id),['A','B','C']);assert.equal(SEARCH_OFFSET,4);assert.deepEqual(appended,['C']);
      applySearchResponse({assets:[],total:6},false);assert.ok(SEARCH_MORE_ERROR.includes('点击重试'));assert.equal(SEARCH_OFFSET,4);
      SEARCH_MORE_ERROR='';applySearchResponse({assets:[{asset_id:'A'},{asset_id:'B'}],total:6},false);
      assert.ok(SEARCH_MORE_ERROR.includes('点击重试'));assert.equal(SEARCH_OFFSET,4,'fully repeated page must retry same offset');
      applySearchResponse({assets:[{asset_id:'D'},{asset_id:'E'}],total:6},false);
      assert.equal(SEARCH_OFFSET,6);assert.equal(button.parentElement.outerHTML,'<div>all</div>');
      assert.equal(oldCard.selected,true);assert.equal(oldCard.video.currentTime,12);
    ''')


def test_failed_paging_can_retry_without_skipping_and_ignores_old_page_after_navigation():
    run_js(r'''
      let VIEW='search',SEARCH_BUSY=false,SEARCH_CTRL=null,SEARCH_SEQ=0,NAVSEQ=1,SEARCH_OFFSET=120,SEARCH_TOTAL=265;
      let SEARCH_MORE_ERROR='',SEARCH_MORE_RETRY_RESET=false,fail=true,resolvePage,applied=0;
      const SEARCH_PAGE=120,Q='test',FACETS={},SEARCH_SCOPE=null,SEARCH_MEDIA='all',SEARCH_SORT='default',SEARCH_HYBRID=false;let AIQ_CTRL=null;
      const stopCardOriginalPreview=()=>{},invalidateAIRequest=()=>{},syncSearchMore=()=>{},toast=()=>{};
      const bodies=[],fetch=async(url,options)=>{bodies.push(JSON.parse(options.body));if(fail)throw Error('offline');return new Promise(done=>resolvePage=done)};
      const applySearchResponse=()=>applied++,tick=async()=>{for(let i=0;i<8;i++)await Promise.resolve()};
    ''' + source('async function doSearch(reset=true)', 'function searchMediaSwitch()') + r'''
      await doSearch(false);assert.equal(SEARCH_BUSY,false);assert.equal(SEARCH_OFFSET,120);assert.ok(SEARCH_MORE_ERROR.includes('重试'));
      fail=false;const retry=doSearch(false);await tick();doSearch(false);assert.equal(bodies.length,2);assert.equal(bodies[1].offset,120);
      NAVSEQ++;VIEW='fs';resolvePage({ok:true,json:async()=>({assets:[{asset_id:'new'}],total:265})});await retry;
      assert.equal(applied,0,'late page must not append into a new view');
      VIEW='search';fail=true;await doSearch(true);assert.equal(bodies.at(-1).offset,0);assert.equal(SEARCH_MORE_RETRY_RESET,true);
      AIQ_CTRL=new AbortController();const count=bodies.length;await doSearch(false);assert.equal(bodies.length,count);assert.equal(AIQ_CTRL.signal.aborted,false);
    ''')


def test_rating_result_reports_failure_and_final_saved_score():
    run_js(r'''
      const shownA=[{asset_id:'A',score:2}],window={dispatchEvent(){}},document={querySelectorAll:()=>[]};
      const CSS={escape:String},CustomEvent=function(){},can=()=>true,toast=()=>{},clearRatingPreview=()=>{};
      let fail=true;const jpost=async()=>{if(fail)throw Error('offline')};
    ''' + source('const RATING_WRITES=', 'let PREVIEW_TARGETS=') + r'''
      assert.deepEqual(await miyingSetRating('A',5),{ok:false,score:2});assert.equal(shownA[0].score,2);
      fail=false;assert.deepEqual(await miyingSetRating('A',5),{ok:true,score:5});
      assert.deepEqual(await miyingSetRating('A',5),{ok:true,score:0});
    ''')


def test_submitting_ai_search_preserves_previous_page_filters_until_success():
    run_js(r'''
      let SEARCH_MODE='ai',FACETS={tag:['original']},SEARCH_SCOPE={volume_id:'original'},Q='old',ai=0,text=0;
      const $=()=>({value:'new query'}),searchScopePayload=()=>({volume_id:'new'});
      const doAISearch=q=>{assert.equal(q,'new query');ai++},doSearch=()=>text++,invalidateAIRequest=()=>{};
    ''' + source('function submitTopSearch()', 'function updateSearchClearUI()') + r'''
      submitTopSearch();assert.equal(ai,1);assert.deepEqual(FACETS,{tag:['original']});assert.deepEqual(SEARCH_SCOPE,{volume_id:'original'});assert.equal(Q,'old');
      SEARCH_MODE='text';submitTopSearch();assert.equal(text,1);assert.deepEqual(FACETS,{});assert.deepEqual(SEARCH_SCOPE,{volume_id:'new'});assert.equal(Q,'new query');
    ''')
