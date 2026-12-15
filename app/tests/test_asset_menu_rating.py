"""Rating saves and scrolling dismiss only the relevant asset action menu."""
from pathlib import Path
import shutil
import subprocess

import pytest


WEB = Path(__file__).resolve().parents[1] / 'web'
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node required for JS behavior')


def run_js(body):
    source = (WEB / 'workspace-refinement.js').read_text()
    result = subprocess.run(
        [NODE, '-'],
        input="const assert=require('node:assert/strict');(async()=>{\n" + HARNESS + source + body
        + "\n})().catch(e=>{console.error(e);process.exitCode=1})",
        text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr or result.stdout


HARNESS = r'''
const notices=[],requests=[],pending=[],focusCalls=[],listeners={};let ratingPromise=null;
const window={addEventListener(){},innerWidth:1200,innerHeight:900};
class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.dataset={};this.style={};this.listeners={};this.offsetWidth=230;this.offsetHeight=280}
  setAttribute(){}
  appendChild(child){this.children.push(child);child.parentElement=this;return child}
  remove(){if(this.parentElement)this.parentElement.children=this.parentElement.children.filter(x=>x!==this);this.parentElement=null}
  get isConnected(){return this===document.body||!!this.parentElement?.isConnected}
  contains(target){return target===this||this.children.some(child=>child.contains(target))}
  closest(selector){return selector==='.asset-more-menu'&&this.className==='asset-more-menu'?this:this.parentElement?.closest(selector)}
  querySelectorAll(tag){return this.children.flatMap(child=>[...(child.tagName===tag?[child]:[]),...child.querySelectorAll(tag)])}
  querySelector(tag){return this.querySelectorAll(tag)[0]}
  addEventListener(name,handler){this.listeners[name]=handler}
  focus(options){document.activeElement=this;focusCalls.push({element:this,options})}
}
const document={body:new Element('body'),activeElement:null,createElement:tag=>new Element(tag),
  getElementById:id=>document.body.children.find(x=>x.id===id),
  addEventListener(name,fn,options){(listeners[name]??=[]).push({fn,options})}};
const can=key=>key==='can_rate',esc=String,attr=String,MiyingActions={icon:()=>''};
const shownA=[{asset_id:'A',score:0},{asset_id:'B',score:0}];
let mouseRatingPrefix='';
const starButtons=(score,prefix)=>{mouseRatingPrefix=prefix;return '<button>stars</button>'};
const toast=(message,kind)=>notices.push([message,kind]);
const miyingSetRating=(id,score)=>{requests.push([id,score]);if(ratingPromise)return ratingPromise;return new Promise(resolve=>pending.push(resolve))};
const tick=async()=>{for(let i=0;i<8;i++)await Promise.resolve()};
const event=key=>({key,preventDefault(){},stopPropagation(){},stopImmediatePropagation(){}});
function openMenu(id='A'){
  const trigger=new Element('button');document.body.appendChild(trigger);
  openAssetMore({target:{closest:()=>trigger},currentTarget:{getBoundingClientRect:()=>({right:500,bottom:200})},preventDefault(){},stopPropagation(){}},id);
  return document.getElementById('assetMoreMenu');
}
function clickRating(menu,score){const button={closest:()=>menu};return function(){return eval(mouseRatingPrefix+score+')')}.call(button)}
'''


def test_mouse_rating_waits_for_save_then_closes_with_feedback_and_retry_on_failure():
    run_js(r'''
      const menu=openMenu(),trigger=menu._trigger;
      const saving=clickRating(menu,5);
      assert.deepEqual(requests,[['A',5]]);assert.equal(notices.length,0);
      assert.equal(document.getElementById('assetMoreMenu'),menu);
      pending.shift()({ok:false,score:0});await saving;
      assert.equal(document.getElementById('assetMoreMenu'),menu);assert.equal(notices.length,0);
      const retry=clickRating(menu,5);pending.shift()({ok:true,score:5});await retry;
      assert.deepEqual(notices,[['已设为 5 星','ok']]);assert.equal(document.getElementById('assetMoreMenu'),undefined);
      assert.equal(document.activeElement,trigger);assert.deepEqual(focusCalls.at(-1).options,{preventScroll:true});
      const clearMenu=openMenu();const clear=clickRating(clearMenu,0);pending.shift()({ok:true,score:0});await clear;
      assert.deepEqual(notices.at(-1),['已取消星级','ok']);
    ''')


def test_keyboard_rating_uses_the_same_success_and_failure_behavior():
    run_js(r'''
      const menu=openMenu();menu.listeners.keydown(event('5'));
      assert.deepEqual(requests,[['A',5]]);assert.equal(document.getElementById('assetMoreMenu'),menu);
      pending.shift()({ok:false,score:0});await tick();assert.equal(document.getElementById('assetMoreMenu'),menu);
      menu.listeners.keydown(event('4'));pending.shift()({ok:true,score:4});await tick();
      assert.deepEqual(notices,[['已设为 4 星','ok']]);assert.equal(document.getElementById('assetMoreMenu'),undefined);
    ''')


def test_latest_rating_notifies_once_and_old_save_does_not_close_new_menu_or_steal_focus():
    run_js(r'''
      const menu=openMenu();let resolve;ratingPromise=new Promise(done=>resolve=done);
      const first=clickRating(menu,5),last=clickRating(menu,3);
      resolve({ok:true,score:3});await Promise.all([first,last]);ratingPromise=null;
      assert.deepEqual(requests,[['A',5],['A',3]]);assert.deepEqual(notices,[['已设为 3 星','ok']]);
      const oldMenu=openMenu('A'),saving=clickRating(oldMenu,4),newMenu=openMenu('B');
      const active=document.activeElement,focusCount=focusCalls.length;
      pending.shift()({ok:true,score:4});await saving;
      assert.equal(document.getElementById('assetMoreMenu'),newMenu);assert.equal(document.activeElement,active);assert.equal(focusCalls.length,focusCount);
    ''')


def test_scroll_and_outside_pointer_dismiss_without_focus_changes_but_menu_scroll_stays_open():
    run_js(r'''
      const menu=openMenu(),scroll=listeners.scroll[0];
      assert.equal(scroll.options.capture,true);assert.equal(scroll.options.passive,true);
      const focusCount=focusCalls.length;scroll.fn({target:menu});assert.equal(document.getElementById('assetMoreMenu'),menu);
      scroll.fn({target:menu.querySelector('button')});assert.equal(document.getElementById('assetMoreMenu'),menu);
      scroll.fn({target:document});assert.equal(document.getElementById('assetMoreMenu'),undefined);assert.equal(focusCalls.length,focusCount);
      const other=openMenu(),outside=new Element('input');document.activeElement=outside;const count=focusCalls.length;
      listeners.pointerdown[0].fn({target:outside});assert.equal(document.getElementById('assetMoreMenu'),undefined);
      assert.equal(document.activeElement,outside);assert.equal(focusCalls.length,count);
      const savingMenu=openMenu(),saving=clickRating(savingMenu,5);scroll.fn({target:document});const afterScroll=focusCalls.length;
      pending.shift()({ok:true,score:5});await saving;assert.equal(focusCalls.length,afterScroll);assert.deepEqual(notices.at(-1),['已设为 5 星','ok']);
    ''')
