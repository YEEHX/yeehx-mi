"""Run the manual full-video cache in Node with inert fetch, video and URL objects."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "web"
CACHE = WEB / "video-cache.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="Node is needed for video cache behavior checks")

HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const ticks=async(n=8)=>{for(let i=0;i<n;i++)await Promise.resolve()};
const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
const until=async(predicate)=>{for(let i=0;i<80&&!predicate();i++)await ticks();assert.ok(predicate(),'Expected asynchronous state was never reached')};
let fetchImpl=()=>Promise.reject(new Error('Unexpected fetch')),clockNow=1000;
const requests=[],created=[],revoked=[],notices=[];
class FakeURL extends URL {
  static createObjectURL(blob){const url='blob:test-'+(created.length+1);created.push({url,blob});return url}
  static revokeObjectURL(url){revoked.push(url)}
}
class Control extends EventTarget {
  constructor(){super();this.disabled=false;this.isConnected=true;this.textContent='完整缓存';this.title='';this.dataset={};this.attrs={};this.style={pointerEvents:''};this.classList={add(){},remove(){},toggle(){}}}
  setAttribute(key,value){this.attrs[key]=String(value)}
  removeAttribute(key){delete this.attrs[key]}
  getAttribute(key){return this.attrs[key]??null}
  remove(){this.isConnected=false}
}
class Video extends Control {
  constructor({paused=true,autoEvents=true}={}){
    super();this._src='/api/asset/A/media';this._time=3.25;this.paused=paused;
    this.readyState=2;this.duration=12.345;this.mediaDuration=12.345;this.seeking=false;this.error=null;
    this.volume=.6;this.muted=true;this.loop=false;this.playbackRate=1.25;
    this.playCalls=0;this.pauseCalls=0;this.loadCalls=0;this.srcChanges=[];
    this.autoEvents=autoEvents;this.failURLs=new Set();this._loadGeneration=0;
  }
  get src(){return this._src}
  set src(value){this._src=String(value);this.srcChanges.push(this._src);this.readyState=0;this._time=0}
  get currentSrc(){return this._src}
  get currentTime(){return this._time}
  set currentTime(value){this._time=Number(value);this.seeking=true;queueMicrotask(()=>{this.seeking=false;this.emit('seeked')})}
  getAttribute(key){return key==='src'?this._src:super.getAttribute(key)}
  setAttribute(key,value){if(key==='src')this.src=value;else super.setAttribute(key,value)}
  removeAttribute(key){if(key==='src'){this._src='';this.readyState=0}else super.removeAttribute(key)}
  emit(name){if(typeof this['on'+name]==='function')this['on'+name](new Event(name));this.dispatchEvent(new Event(name))}
  pause(){this.pauseCalls++;this.paused=true;this.emit('pause')}
  play(){this.playCalls++;this.paused=false;this.emit('play');return Promise.resolve()}
  load(){
    this.loadCalls++;const generation=++this._loadGeneration;this.readyState=0;this.error=null;
    if(!this.autoEvents)return;
    queueMicrotask(()=>{
      if(generation!==this._loadGeneration)return;
      if(this.failURLs.has(this.src)||this.failBlob&&this.src.startsWith('blob:')){this.error={code:3};this.emit('error');return}
      this.duration=this.mediaDuration;this.readyState=1;this.emit('loadedmetadata');
      queueMicrotask(()=>{if(generation!==this._loadGeneration)return;this.readyState=2;this.emit('loadeddata');this.emit('canplay')});
    });
  }
}
function response({status=200,chunks=[new Uint8Array([1,2]),new Uint8Array([3,4])],length=4,range=null,read=null}={}){
  let index=0;const state={cancelled:0,released:0};
  const reader={read:read||(()=>Promise.resolve(index<chunks.length?{value:chunks[index++],done:false}:{done:true})),
                cancel:async()=>{state.cancelled++},releaseLock:()=>{state.released++}};
  return {status,ok:status>=200&&status<300,headers:{get(key){key=key.toLowerCase();return key==='content-length'?(length===null?null:String(length)):key==='content-range'?range:key==='content-type'?'video/mp4':null}},
          body:{getReader:()=>reader,cancel:async()=>{state.cancelled++}},state};
}
const sandbox={console,URL:FakeURL,Blob,AbortController,DOMException,TextEncoder,Uint8Array,Event,EventTarget,
  Date:class extends Date { static now(){return clockNow} },
  setTimeout,clearTimeout,queueMicrotask,performance,confirm:()=>true,
  fetch:(url,options={})=>{requests.push({url,options});return fetchImpl(url,options)}};
sandbox.window=sandbox;
vm.createContext(sandbox);
"""


def run_js(body: str):
    source = CACHE.read_text(encoding="utf-8")
    script = HARNESS + "\nvm.runInContext(" + json.dumps(source) + ",sandbox);\n"
    script += r"""
const M=sandbox.MiyingVideoCache;
assert.ok(M&&typeof M.attach==='function');
const attach=(video=new Video(),button=new Control(),options={})=>({video,button,
  cache:M.attach(video,button,{size:4,notify:(msg,kind)=>notices.push({msg,kind}),loadTimeoutMs:100,...options})});
(async()=>{
""" + body + r"""
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run([NODE, "-"], input=script, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def index_function(start: str, end: str) -> str:
    source = (WEB / "index.html").read_text(encoding="utf-8")
    offset = source.index(start)
    return source[offset:source.index(end, offset)]


def preview_integration_body(kind: str) -> str:
    prepare = index_function(
        "function dpPrepareVideo(aid)" if kind == "detail" else "function lbPrepareVideo(a,seq)",
        "function dpToggle()" if kind == "detail" else "function lbDirectUnavailable(a,",
    )
    dispose = index_function("function disposeVideo(v)", "/* 把某素材")
    teardown = index_function(
        "function dpTeardown()" if kind == "detail" else "function lbTeardown()",
        "function drawerPlay(aid)" if kind == "detail" else "function closeLightbox()",
    )
    release = index_function("function releasePanelMedia(scope)", "function disposeDrawer()")
    return r"""
      const MiyingVideoCache=M,asset={asset_id:'A',size:4,thumb:'cover.jpg'};
      const window={_DETAIL:asset},DP={vid:null,aid:'A',dur:0,ts:0},LB={open:true,vid:null,_playSeq:1};
      let stageVideo=null,fallbacks=0,_SCRUB_TM=null;const nodes=new Map();
      for(const id of ['dpStage','dpCache','dpPlay','dpSeek','dpSeekFill','dpTime','lbStage','lbCache','lbPlay','lbSeek','lbRate','lbLoop'])nodes.set('#'+id,new Control());
      for(const id of ['dpStage','lbStage'])nodes.get('#'+id).appendChild=v=>{stageVideo=v;v.isConnected=true};
      const $=id=>nodes.get(id)||null,document={createElement:()=>new Video(),querySelector:selector=>selector==='#lbStage video'?(stageVideo?.isConnected?stageVideo:null):$(selector)};
      const applyVideoPrefs=()=>{},dpToggle=()=>{},lbBindStage=()=>{},lbBindSeek=()=>{},lbSyncBar=()=>{},lbFmt=String,lbA=()=>asset;
      const toast=(msg,kind)=>notices.push({msg,kind}),openLightboxById=()=>{fallbacks++},lbScrubInit=()=>{fallbacks++},lbDirectUnavailable=()=>{fallbacks++};
    """ + dispose + release + teardown + prepare + (
        "\n      dpPrepareVideo('A');\n" if kind == "detail" else "\n      lbPrepareVideo(asset,1);\n"
    ) + r"""
      const video=stageVideo;video.load();await ticks(20);
      assert.equal(video.readyState,2);video.pause();video.currentTime=3.25;await ticks();
      const cache=M.attach(video,$('#CACHE_BUTTON'));
    """.replace("CACHE_BUTTON", "dpCache" if kind == "detail" else "lbCache")


def test_attach_is_passive_and_explicit_start_fetches_the_complete_original():
    run_js(r"""
      fetchImpl=async()=>response();
      const {video,cache}=attach();
      assert.equal(cache.status,'idle');assert.equal(requests.length,0);assert.equal(M.isBusy(video),false);
      await cache.start();
      assert.equal(requests.length,1);assert.equal(requests[0].url,'/api/asset/A/media');
      const opts=requests[0].options;
      assert.equal((opts.method||'GET').toUpperCase(),'GET');assert.equal(opts.cache,'no-store');assert.equal(opts.credentials,'same-origin');
      assert.equal(new Headers(opts.headers||{}).has('Range'),false);
      assert.equal(created.length,1);assert.equal(created[0].blob.size,4);assert.equal(created[0].blob.type,'video/mp4');
      assert.equal(video.src,created[0].url);assert.equal(cache.status,'ready');assert.equal(M.isBusy(video),false);
      cache.dispose();
    """)


@pytest.mark.parametrize("paused", [True, False])
def test_success_preserves_playhead_playback_intent_and_preferences(paused):
    run_js(r"""
      fetchImpl=async()=>response();
      const video=new Video({paused:PAUSED}),{cache}=attach(video);
      const expected={time:video.currentTime,volume:video.volume,muted:video.muted,loop:video.loop,rate:video.playbackRate};
      await cache.start();
      assert.equal(cache.status,'ready');assert.equal(video.currentTime,expected.time);assert.equal(video.paused,PAUSED);
      assert.equal(video.volume,expected.volume);assert.equal(video.muted,expected.muted);
      assert.equal(video.loop,expected.loop);assert.equal(video.playbackRate,expected.rate);
      cache.dispose();
    """.replace("PAUSED", str(paused).lower()))


def test_duplicate_start_never_creates_parallel_fetches():
    run_js(r"""
      const gate=deferred();fetchImpl=()=>gate.promise;
      const {video,cache}=attach();const first=cache.start();await until(()=>requests.length===1);
      const second=cache.start();await ticks();assert.equal(requests.length,1);assert.equal(M.isBusy(video),true);
      gate.resolve(response());await Promise.all([first,second]);
      assert.equal(created.length,1);assert.equal(cache.status,'ready');cache.dispose();
    """)


def test_dispose_aborts_download_and_ignores_late_network_results():
    run_js(r"""
      const gate=deferred();fetchImpl=()=>gate.promise;
      const {video,cache}=attach();const operation=cache.start();await until(()=>requests.length===1);
      cache.dispose();assert.equal(requests[0].options.signal.aborted,true);assert.equal(cache.status,'disposed');
      video.isConnected=false;const previousChanges=video.srcChanges.length;
      gate.resolve(response());await operation;await ticks();
      assert.equal(video.srcChanges.length,previousChanges);assert.equal(created.length,0);assert.equal(cache.status,'disposed');
      cache.dispose();M.dispose(video);assert.equal(revoked.length,0);
    """)


def test_cancel_during_reader_wait_restores_original_and_can_retry():
    run_js(r"""
      const gate=deferred();let reads=0;
      fetchImpl=async()=>response({read:()=>{reads++;return gate.promise}});
      const {video,cache}=attach(new Video({paused:false}));const operation=cache.start();
      await until(()=>reads>0);const cancellation=cache.cancel();gate.resolve({done:true});
      await Promise.all([operation,cancellation]);
      assert.equal(requests[0].options.signal.aborted,true);assert.equal(cache.status,'idle');
      assert.equal(video.src,'/api/asset/A/media');assert.equal(video.currentTime,3.25);assert.equal(video.paused,false);
      assert.equal(created.length,0);
      fetchImpl=async()=>response();await cache.start();assert.equal(cache.status,'ready');cache.dispose();
    """)


@pytest.mark.parametrize("case", ["http", "partial", "content_range", "short", "long", "reader"])
def test_failed_or_partial_download_never_becomes_a_ready_blob_and_restores_original(case):
    variants = {
        "http": "response({status:503})",
        "partial": "response({status:206})",
        "content_range": "response({range:'bytes 0-3/8'})",
        "short": "response({length:8})",
        "long": "response({length:3})",
        "reader": "response({read:()=>Promise.reject(new Error('connection interrupted'))})",
    }
    run_js(r"""
      fetchImpl=async()=>RESPONSE;
      const {video,button,cache}=attach(new Video({paused:false}));await cache.start();
      assert.equal(cache.status,'idle');assert.equal(video.src,'/api/asset/A/media');
      assert.equal(video.currentTime,3.25);assert.equal(video.paused,false);
      assert.equal(created.length,0);assert.equal(button.disabled,false);assert.ok(notices.length>0);
      cache.dispose();
    """.replace("RESPONSE", variants[case]))


def test_blob_playback_error_falls_back_to_original_and_releases_blob():
    run_js(r"""
      fetchImpl=async()=>response();const video=new Video({paused:true});video.failBlob=true;
      const {cache}=attach(video);await cache.start();
      assert.equal(cache.status,'idle');assert.equal(video.src,'/api/asset/A/media');
      assert.equal(video.currentTime,3.25);assert.equal(video.paused,true);
      assert.equal(created.length,1);assert.deepEqual(revoked,[created[0].url]);assert.ok(notices.length);
      cache.dispose();assert.equal(revoked.length,1);
    """)


def test_dispose_ready_cache_releases_blob_exactly_once():
    run_js(r"""
      fetchImpl=async()=>response();const {video,cache}=attach();await cache.start();
      const url=video.src;assert.ok(url.startsWith('blob:'));cache.dispose();cache.dispose();M.dispose(video);
      assert.equal(cache.status,'disposed');assert.deepEqual(revoked,[url]);assert.equal(M.isBusy(video),false);
    """)


def test_load_timeout_recovers_without_leaving_busy_state_or_blob_url():
    run_js(r"""
      fetchImpl=async()=>response();const video=new Video();
      const normalLoad=video.load.bind(video);video.load=()=>{if(video.src.startsWith('blob:')){video.loadCalls++;return}normalLoad()};
      const {cache}=attach(video,new Control(),{loadTimeoutMs:15});await cache.start();
      assert.equal(cache.status,'idle');assert.equal(M.isBusy(video),false);assert.equal(video.src,'/api/asset/A/media');
      assert.equal(video.currentTime,3.25);assert.equal(created.length,1);assert.deepEqual(revoked,[created[0].url]);cache.dispose();
    """)


def test_large_file_confirmation_and_limit_happen_before_fetch():
    run_js(r"""
      let confirmations=0;const a=attach(new Video(),new Control(),{size:20,warnBytes:10,maxBytes:100,confirmLarge:bytes=>{confirmations++;assert.equal(bytes,20);return false}});
      await a.cache.start();assert.equal(confirmations,1);assert.equal(requests.length,0);assert.equal(a.cache.status,'idle');a.cache.dispose();
      const b=attach(new Video(),new Control(),{size:101,warnBytes:10,maxBytes:100,confirmLarge:()=>{throw new Error('hard limit must precede confirmation')}});
      await b.cache.start();assert.equal(requests.length,0);assert.equal(b.cache.status,'idle');b.cache.dispose();
    """)


def test_unknown_content_length_uses_received_bytes_and_enforces_stream_limit():
    run_js(r"""
      fetchImpl=async()=>response({length:null});const good=attach(new Video(),new Control(),{size:0,maxBytes:10});
      await good.cache.start();assert.equal(good.cache.status,'ready');good.cache.dispose();
      fetchImpl=async()=>response({length:null});const large=attach(new Video(),new Control(),{size:0,maxBytes:3});
      await large.cache.start();assert.equal(large.cache.status,'idle');assert.equal(large.video.src,'/api/asset/A/media');
      assert.equal(created.length,1);large.cache.dispose();
    """)


def test_controls_recover_their_original_disabled_states():
    run_js(r"""
      const gate=deferred();fetchImpl=()=>gate.promise;const enabled=new Control(),disabled=new Control();disabled.disabled=true;
      const {cache}=attach(new Video(),new Control(),{controls:[enabled,disabled]});const operation=cache.start();
      await until(()=>requests.length===1);assert.equal(enabled.disabled,true);assert.equal(disabled.disabled,true);
      gate.resolve(response());await operation;assert.equal(enabled.disabled,false);assert.equal(disabled.disabled,true);cache.dispose();
    """)


def test_same_progress_button_cancels_the_download_without_an_extra_control():
    run_js(r"""
      const gate=deferred();fetchImpl=()=>gate.promise;
      const {video,button,cache}=attach();button.dispatchEvent(new Event('click'));const operation=cache.task;
      await until(()=>requests.length===1);assert.equal(button.disabled,false);assert.ok(button.textContent.includes('取消'));
      button.dispatchEvent(new Event('click'));await cache.task;gate.resolve(response());await operation;
      assert.equal(cache.status,'idle');assert.equal(video.src,'/api/asset/A/media');assert.equal(created.length,0);
      assert.equal(requests[0].options.signal.aborted,true);cache.dispose();
    """)


def test_progress_updates_after_stream_bytes_and_never_claims_completion_early():
    run_js(r"""
      const gate=deferred();let reads=0;
      fetchImpl=async()=>response({read:()=>{reads++;clockNow+=101;return reads===1?Promise.resolve({done:false,value:new Uint8Array([1,2])}):gate.promise}});
      const {button,cache}=attach();const operation=cache.start();await until(()=>reads===2);
      assert.equal(cache.status,'loading');assert.ok(button.textContent.includes('50%'),button.textContent);assert.equal(created.length,0);
      const cancellation=cache.cancel();gate.resolve({done:true});await Promise.all([operation,cancellation]);cache.dispose();
    """)


@pytest.mark.parametrize("action", ["cancel", "dispose"])
def test_leaving_or_cancelling_during_blob_switch_cannot_late_start_old_preview(action):
    run_js(r"""
      fetchImpl=async()=>response();const video=new Video({paused:false,autoEvents:false}),{cache}=attach(video);
      const operation=cache.start();await until(()=>cache.status==='switching');assert.equal(created.length,1);
      if('ACTION'==='cancel'){
        video.autoEvents=true;await cache.cancel();await operation;
        assert.equal(video.src,'/api/asset/A/media');assert.equal(video.currentTime,3.25);assert.equal(video.paused,false);
        assert.equal(cache.status,'idle');
      }else{
        cache.dispose();video.isConnected=false;await operation;
        const calls=video.playCalls;video.emit('loadedmetadata');video.emit('loadeddata');video.emit('seeked');await ticks();
        assert.equal(video.playCalls,calls);assert.equal(cache.status,'disposed');assert.equal(video.src,'');
      }
      assert.deepEqual(revoked,[created[0].url]);cache.dispose();assert.equal(revoked.length,1);
    """.replace("ACTION", action))


def test_starting_another_video_releases_previous_blob_before_second_fetch():
    run_js(r"""
      fetchImpl=async()=>response();const first=attach();await first.cache.start();const firstURL=first.video.src;
      const other=new Video();other._src='/api/asset/B/media';const second=attach(other);
      fetchImpl=async url=>{
        assert.equal(url,'/api/asset/B/media');assert.equal(first.cache.status,'idle');
        assert.equal(first.video.src,'/api/asset/A/media');assert.deepEqual(revoked,[firstURL]);return response();
      };
      await second.cache.start();assert.equal(second.cache.status,'ready');assert.equal(created.length,2);
      first.cache.dispose();second.cache.dispose();assert.deepEqual(revoked,created.map(item=>item.url));
    """)


def test_blob_creation_failure_is_reported_and_normal_playback_is_restored():
    run_js(r"""
      fetchImpl=async()=>response();FakeURL.createObjectURL=()=>{throw new Error('memory allocation failed')};
      const {video,cache}=attach(new Video({paused:false}));await cache.start();
      assert.equal(cache.status,'idle');assert.equal(video.src,'/api/asset/A/media');assert.equal(video.paused,false);
      assert.equal(video.currentTime,3.25);assert.equal(created.length,0);assert.equal(revoked.length,0);
      assert.ok(notices.some(n=>n.msg.includes('memory allocation failed')));cache.dispose();
    """)


def test_failure_of_both_blob_and_original_restoration_still_releases_resources():
    run_js(r"""
      fetchImpl=async()=>response();const video=new Video();video.failBlob=true;video.failURLs.add(video.src);
      const {cache}=attach(video);await cache.start();
      assert.equal(cache.status,'idle');assert.equal(M.isBusy(video),false);
      assert.equal(video.src,'/api/asset/A/media');assert.deepEqual(revoked,created.map(item=>item.url));
      assert.ok(notices.some(n=>n.msg.includes('恢复失败')));cache.dispose();assert.equal(revoked.length,1);
    """)


@pytest.mark.parametrize("kind", ["detail", "lightbox"])
def test_real_preview_error_during_download_does_not_abort_cache_or_autoplay_paused_video(kind):
    run_js(preview_integration_body(kind) + r"""
      const gate=deferred();fetchImpl=()=>gate.promise;const operation=cache.start();await until(()=>requests.length===1);
      const callsBefore=video.playCalls;video.emit('error');await ticks();
      assert.equal(fallbacks,0);assert.equal(cache.status,'loading');assert.equal(requests[0].options.signal.aborted,false);
      gate.resolve(response());await operation;
      assert.equal(cache.status,'ready');assert.equal(video.currentTime,3.25);assert.equal(video.paused,true);
      assert.equal(video.playCalls,callsBefore,'Actual preview loadeddata handler must not resume a paused cache switch');
      video.emit('loadeddata');await ticks();
      assert.equal(cache.status,'ready');assert.equal(video.paused,true);assert.equal(video.currentTime,3.25);
      assert.equal(video.playCalls,callsBefore,'A late loadeddata after ready must not autoplay a paused preview');
      assert.equal(fallbacks,0);cache.dispose();
    """)


@pytest.mark.parametrize("kind", ["detail", "lightbox"])
def test_real_preview_teardown_aborts_late_cache_and_never_revives_old_video(kind):
    run_js(preview_integration_body(kind) + r"""
      const gate=deferred();fetchImpl=()=>gate.promise;const operation=cache.start();await until(()=>requests.length===1);
      TEARDOWN();const plays=video.playCalls;gate.resolve(response());await operation;await ticks();
      assert.equal(cache.status,'disposed');assert.equal(requests[0].options.signal.aborted,true);
      assert.equal(video.isConnected,false);assert.equal(created.length,0);assert.equal(video.playCalls,plays);
      assert.equal(fallbacks,0);
    """.replace("TEARDOWN", "dpTeardown" if kind == "detail" else "lbTeardown"))


@pytest.mark.parametrize("kind", ["detail", "lightbox"])
@pytest.mark.parametrize("outcome", ["cancel", "failure"])
def test_original_media_error_during_cache_reloads_same_url_on_cancel_or_failure(kind, outcome):
    run_js(preview_integration_body(kind) + r"""
      const gate=deferred();fetchImpl=()=>gate.promise;const operation=cache.start();await until(()=>requests.length===1);
      const initialLoads=video.loadCalls;video.error={code:3};video.emit('error');await ticks();
      assert.equal(fallbacks,0);assert.equal(cache.status,'loading');
      if('OUTCOME'==='cancel'){
        const recovery=cache.cancel();gate.resolve(response());await Promise.all([recovery,operation]);
      }else{gate.reject(new Error('download interrupted'));await operation}
      assert.equal(cache.status,'idle');assert.equal(video.src,'/api/asset/A/media');assert.ok(video.loadCalls>initialLoads);
      assert.equal(video.error,null);assert.equal(video.currentTime,3.25);assert.equal(video.paused,true);
      assert.equal(fallbacks,0);assert.equal(created.length,0);cache.dispose();
    """.replace("OUTCOME", outcome))


def test_emptied_original_media_reloads_on_cancel_even_without_media_error():
    run_js(r"""
      const gate=deferred();fetchImpl=()=>gate.promise;const {video,cache}=attach();const operation=cache.start();
      await until(()=>requests.length===1);video.readyState=0;const recovery=cache.cancel();gate.resolve(response());
      await Promise.all([recovery,operation]);
      assert.equal(cache.status,'idle');assert.equal(video.loadCalls,1);assert.equal(video.currentTime,3.25);
      assert.equal(video.readyState,2);assert.equal(video.paused,true);cache.dispose();
    """)


def test_browser_play_rejection_keeps_cache_ready_with_an_explicit_play_prompt():
    run_js(r"""
      fetchImpl=async()=>response();const video=new Video({paused:false});
      video.play=()=>Promise.reject(new Error('NotAllowedError'));
      const {cache}=attach(video);await cache.start();await ticks();
      assert.equal(cache.status,'ready');assert.equal(video.paused,true);
      assert.ok(notices.some(n=>n.msg.includes('点击播放')));cache.dispose();
    """)
