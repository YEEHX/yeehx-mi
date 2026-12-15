"""Exercise saved-preview, native scrubbing, and rating ordering contracts."""
from pathlib import Path
import subprocess
import shutil
import pytest

WEB=Path(__file__).resolve().parents[1]/'web'
NODE=shutil.which('node')
pytestmark=pytest.mark.skipif(not NODE, reason='Node required for JS behavior')

def source(start,end):
    text=(WEB/'index.html').read_text()
    return text[text.index(start):text.index(end,text.index(start))]

def run(js):
    p=subprocess.run([NODE,'-'],input="const assert=require('node:assert/strict');(async()=>{\n"+js+"\n})().catch(e=>{console.error(e);process.exitCode=1})",text=True,capture_output=True,timeout=10)
    assert p.returncode==0,p.stderr

def test_last_rating_wins_and_clicking_current_rating_cancels_without_rebuilding_media():
    run('''
    const a={asset_id:'A',score:1},shownA=[a],calls=[],pending=[],changes=[];
    const video={currentTime:47,paused:false},drawer={value:'unsaved note',scrollTop:313};
    const window={_DETAIL:a,dispatchEvent(e){changes.push(e.detail)}},CSS={escape:String};
    const document={querySelectorAll(){return []}},can=()=>true,toast=()=>{},clearRatingPreview=()=>{};
    const CustomEvent=function(type,args){this.detail=args.detail};
    const jpost=(url,body)=>{calls.push(body.score);return new Promise(resolve=>pending.push(resolve))};
    const tick=async()=>{for(let i=0;i<8;i++)await Promise.resolve()};
    '''+source('const RATING_WRITES=','let PREVIEW_TARGETS=')+'''
    const first=miyingSetRating('A',1);assert.equal(a.score,0);assert.deepEqual(calls,[0]);
    miyingSetRating('A',4);miyingSetRating('A',3);assert.equal(a.score,3);assert.deepEqual(calls,[0]);
    pending.shift()({});await tick();assert.deepEqual(calls,[0,3]);
    pending.shift()({});await first;assert.equal(a.score,3);
    const next=miyingSetRating('A',3);assert.equal(a.score,0);pending.shift()({});await next;
    assert.deepEqual(calls,[0,3,0]);assert.equal(video.currentTime,47);assert.equal(video.paused,false);
    assert.equal(drawer.value,'unsaved note');assert.equal(drawer.scrollTop,313);
    ''')

def test_star_hover_lights_all_preceding_stars_and_clears_transient_state():
    run('''
    const classes=()=>{const set=new Set();return {add:k=>set.add(k),remove:k=>set.delete(k),toggle:(k,v)=>v?set.add(k):set.delete(k),contains:k=>set.has(k)}};
    const stars=Array.from({length:5},()=>({classList:classes()})),wrap={classList:classes(),querySelectorAll:()=>stars};
    '''+source('function previewRating(', 'function starButtons(')+'''
    previewRating(wrap,4);assert.deepEqual(stars.map(x=>x.classList.contains('rating-preview-on')),[true,true,true,true,false]);
    clearRatingPreview(wrap);assert.ok(stars.every(x=>!x.classList.contains('rating-preview-on')));assert.equal(wrap.classList.contains('rating-preview'),false);
    ''')

def test_scrubbing_reuses_one_muted_original_player_and_releases_it():
    run('''
    const created=[],style={setProperty(){}},classList={add(){},remove(){}};
    const wrap={isConnected:true,classList,style,appendChild(v){this.player=v}};
    const CARD_SCRUB={token:1,wrap,aid:'V',duration:10,p:.2,video:null};let resumes=0;
    const window={MiyingPreviews:{resumeReads(){resumes++}}};
    const document={createElement(tag){assert.equal(tag,'video');const v={readyState:1,seeking:false,duration:10,classList,setAttribute(){},load(){this.loaded=(this.loaded||0)+1},pause(){this.paused=true},removeAttribute(k){delete this[k]},remove(){this.removed=true}};created.push(v);return v}};
    const fetch=()=>{throw Error('scrubbing must not request images')};
    '''+source('function cardScrubStart(', 'function cardImageAttrs(')+'''
    cardScrubStart(1);const player=CARD_SCRUB.video;assert.equal(created.length,1);assert.equal(player.muted,true);assert.equal(player.src,'/api/asset/V/media');
    player.onloadedmetadata();assert.equal(player.currentTime,2);CARD_SCRUB.p=.7;cardScrubSeek(1);assert.equal(player.currentTime,7);assert.equal(created.length,1);
    player.onseeked();cardScrubStop();assert.equal(CARD_SCRUB.video,null);assert.equal(player.src,undefined);assert.equal(player.paused,true);assert.equal(player.removed,true);assert.equal(player.loaded,2);assert.equal(resumes,1);
    ''')

def test_saved_preview_markup_and_status_do_not_require_ai_or_online_source():
    run('''
    const attr=String,thumb=(f,v)=>f?'/thumbs/'+f:'',window={MiyingPreviews:{resume(){}},addEventListener(){}};
    const cardOriginalAttrs=()=>'',missingThumbHTML=()=>'<div>missing</div>',assetTaggingState=a=>a.tagging_state||'pending',statusText=s=>s,MiyingActions={icon:()=>''};
    '''+source('function savedPreviewHTML(', 'const CARD_VIDEO_KINDS=')+'''
    const a={asset_id:'RED',kind:'red',name:'original.r3d',thumb:'old.jpg',source_state:'online',tagging_state:'pending'};
    const html=cardPreviewHTML(a);assert.ok(html.includes('src="/thumbs/old.jpg"'));assert.ok(html.includes('class="saved-preview thumbfg"'));
    assert.ok(!html.includes('/preview?'));assert.ok(assetStatesHTML(a).includes('预览图已保存'));assert.ok(assetStatesHTML(a).includes('pending'));
    assert.ok(assetStatesHTML({...a,thumb:'',preview_state:'missing'}).includes('预览图未生成'));
    ''')


def test_project_dialog_does_not_close_inert_detail_or_release_its_video():
    run('''
    let pointerdown,closed=0;const video={currentTime:27},draft={value:'unsaved'};
    const drawer={inert:true,dataset:{panelKind:'detail'},classList:{contains(){return true}},contains(){return false}};
    const $=()=>drawer,LB={open:false},closeDrawer=()=>{closed++;video.currentTime=0;draft.value=''};
    const document={addEventListener(name,handler){pointerdown=handler}};
    '''+source("document.addEventListener('pointerdown',event=>{", "document.addEventListener('click',()=>{if(!$('#drawer')")+'''
    pointerdown({target:{closest(){return false}}});assert.equal(closed,0);assert.equal(video.currentTime,27);assert.equal(draft.value,'unsaved');
    drawer.inert=false;pointerdown({target:{closest(){return false}}});assert.equal(closed,1,'ordinary outside click still closes detail');
    ''')
