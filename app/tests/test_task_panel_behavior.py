"""Execute the real task panel functions against inert API and lightweight DOM objects."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

INDEX = Path(__file__).resolve().parents[1] / "web" / "index.html"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="Node is needed for task panel behavior checks")

HARNESS = r"""
const assert=require('node:assert/strict');
const ticks=async(n=8)=>{for(let i=0;i<n;i++)await Promise.resolve()};
const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
let document;
class Element {
  constructor(tag='div'){
    this.tagName=tag.toUpperCase();this.children=[];this.parentElement=null;this.attrs={};
    this.dataset={};this.style={};this.className='';this.hidden=false;this.disabled=false;this.open=false;
    this.scrollTop=0;this._text='';this.onclick=null;this.id='';this.title='';this.inert=false;
  }
  setAttribute(key,value){
    this.attrs[key]=String(value);
    if(key==='id')this.id=String(value);
    if(key==='class')this.className=String(value);
    if(key==='hidden')this.hidden=true;
    if(key.startsWith('data-'))this.dataset[key.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(value);
  }
  getAttribute(key){return this.attrs[key]??null}
  hasAttribute(key){return Object.hasOwn(this.attrs,key)}
  removeAttribute(key){delete this.attrs[key];if(key==='hidden')this.hidden=false}
  appendChild(child){return this.insertBefore(child,null)}
  insertBefore(child,before){
    if(child===before)return child;
    if(child.parentElement){const prior=child.parentElement;prior.children.splice(prior.children.indexOf(child),1)}
    const index=before===null?this.children.length:this.children.indexOf(before);
    assert.ok(index>=0,'insertBefore reference must be a child');this.children.splice(index,0,child);child.parentElement=this;return child;
  }
  remove(){if(this.parentElement){const parent=this.parentElement;parent.children.splice(parent.children.indexOf(this),1);this.parentElement=null}}
  get firstElementChild(){return this.children[0]||null}
  get isConnected(){for(let current=this;current;current=current.parentElement)if(current===root)return true;return false}
  getClientRects(){
    if(!this.isConnected)return [];
    for(let current=this;current;current=current.parentElement)if(current.hidden||current.style.display==='none'||current!==this&&current.tagName==='DETAILS'&&!current.open)return [];
    return [{}];
  }
  get textContent(){return this._text+this.children.map(child=>child.textContent).join('')}
  set textContent(value){this.children.forEach(child=>{child.parentElement=null});this.children=[];this._text=String(value)}
  set innerHTML(html){this.textContent='';parseHTML(String(html),this)}
  matches(selector){
    if(selector.startsWith('#'))return this.id===selector.slice(1);
    if(selector.startsWith('.'))return this.className.split(/\s+/).includes(selector.slice(1));
    if(selector==='[inert]')return this.inert||this.hasAttribute('inert');
    if(selector==='[data-task-id]')return Object.hasOwn(this.dataset,'taskId');
    return this.tagName.toLowerCase()===selector.toLowerCase();
  }
  querySelectorAll(selector){const choices=selector.split(',').map(part=>part.trim()),found=[];for(const child of this.children){if(choices.some(choice=>child.matches(choice)))found.push(child);found.push(...child.querySelectorAll(selector))}return found}
  querySelector(selector){return this.querySelectorAll(selector)[0]||null}
  contains(other){for(let current=other;current;current=current.parentElement)if(current===this)return true;return false}
  closest(selector){for(let current=this;current;current=current.parentElement)if(current.matches(selector))return current;return null}
  focus(){document.activeElement=this}
  click(){if(!this.disabled&&this.onclick)return this.onclick()}
}
function parseHTML(html,parent){
  const stack=[parent];
  for(const token of html.match(/<[^>]+>|[^<]+/g)||[]){
    if(token.startsWith('<!--'))continue;
    if(token.startsWith('</')){stack.pop();continue}
    if(token.startsWith('<')){
      const match=token.match(/^<([\w-]+)([\s\S]*?)\/?\s*>$/);if(!match)continue;
      const el=new Element(match[1]);
      for(const attr of match[2].matchAll(/([\w:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g))el.setAttribute(attr[1],attr[2]??attr[3]??attr[4]??'');
      stack.at(-1).appendChild(el);if(!token.endsWith('/>')&&!['input','br','hr','img'].includes(match[1]))stack.push(el);
    }else stack.at(-1)._text+=token;
  }
}
const root=new Element('body');
document={activeElement:null,createElement:tag=>new Element(tag),querySelector:selector=>root.querySelector(selector),
  querySelectorAll:selector=>selector==='#scanbox [data-task-id]'?root.querySelector('#scanbox').querySelectorAll('[data-task-id]'):root.querySelectorAll(selector)};
const $=selector=>document.querySelector(selector);
const posts=[],gets=[],notices=[],detailIDs=[],timers=new Map();let timerID=0,refreshes=0,writable=true;
const emptySnapshot=()=>({active:0,tasks:[],recent:[],completed:[],ai_paused:false,pending_candidates:0});
const task=(id,overrides={})=>({task_id:id,title:'打标 '+id,status:'running',done:1,total:10,failed:0,...overrides});
let getImpl=async()=>emptySnapshot();
const jget=(url,...args)=>{gets.push({url,args});return getImpl(url,...args)};
const jpost=async(url,body)=>{posts.push({url,body});return {ok:true}};
const toast=(...args)=>notices.push(args),can=()=>writable,refresh=()=>{refreshes++};
const openTaskDetail=id=>detailIDs.push(id);
const setTimeout=(callback,ms)=>{const id=++timerID;timers.set(id,{callback,ms});return id},clearTimeout=id=>timers.delete(id);
const runTimers=async ms=>{for(const [id,timer] of [...timers])if(timer.ms===ms){timers.delete(id);await timer.callback()}};
let TASK_HINT_TIMER=null,TASK_COLLAPSED=false,TASK_LAST_ACTIVE=0;
"""


def run_js(body: str, *, with_workspace: bool = False):
    source = INDEX.read_text(encoding="utf-8")
    start = source.index("let TASK_PANEL_OPEN=")
    functions = source[start:source.index("async function openTaskDetail(id)", start)]
    shell_start = source.index('<section id="scanbox"')
    shell_end = source.index("</section>", shell_start) + len("</section>")
    entry = re.search(r'<button id="tasksBtn"[^>]*>.*?</button>', source)
    assert entry is not None
    shell = entry.group() + source[shell_start:shell_end] + '<span id="nav-pending"></span>'
    script = HARNESS + "\nroot.innerHTML=" + json.dumps(shell) + ";\n" + functions
    if with_workspace:
        script += "\nconst window={document,requestAnimationFrame:callback=>callback()};\n"
        script += (INDEX.parent / "workspace-state.js").read_text(encoding="utf-8")
    script += "\n(async()=>{\n" + body + "\n})().catch(error=>{console.error(error);process.exitCode=1});"
    result = subprocess.run([NODE, "-"], input=script, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def test_completed_history_alone_does_not_open_panel_on_startup():
    run_js(r"""
      getImpl=async()=>({...emptySnapshot(),completed:[task('past',{status:'done',done:10})]});await pollTasks();
      assert.equal($('#scanbox').style.display,'none');assert.equal($('#tasksBtn').getAttribute('aria-expanded'),'false');
      assert.equal($('#taskCompletedList').children.length,1);assert.equal(posts.length,0);
    """)


def test_open_close_never_posts_and_inflight_poll_cannot_reopen_closed_panel():
    run_js(r"""
      const gate=deferred();getImpl=()=>gate.promise;openTasks();
      assert.equal($('#scanbox').style.display,'flex');assert.equal(document.activeElement,$('#taskClose'));
      closeTasks();assert.equal($('#scanbox').style.display,'none');assert.equal(document.activeElement,$('#tasksBtn'));
      gate.resolve({...emptySnapshot(),active:1,tasks:[task('late')]});await ticks();
      assert.equal($('#scanbox').style.display,'none');assert.equal($('#taskActiveList').children.length,1);
      assert.equal($('#tasksBtn').getAttribute('aria-expanded'),'false');assert.deepEqual(posts,[]);
      assert.deepEqual(gets.map(x=>x.url),['/api/tasks']);
    """)


@pytest.mark.parametrize("old_result", ["success", "failure"])
def test_explicit_task_hint_reopens_and_invalidates_older_poll(old_result):
    run_js(r"""
      const gate=deferred();getImpl=()=>gate.promise;const old=pollTasks();closeTasks();
      showTaskHint('刚提交的新任务');assert.equal($('#scanbox').style.display,'flex');
      assert.equal($('#taskHint').textContent,'刚提交的新任务');
      if('RESULT'==='success')gate.resolve({...emptySnapshot(),active:1,tasks:[task('obsolete')]});else gate.reject(new Error('old network failure'));
      await old;assert.equal($('#taskHint').textContent,'刚提交的新任务');assert.equal($('#taskActiveList').children.length,0);
      getImpl=async()=>({...emptySnapshot(),active:1,tasks:[task('current')]});await runTimers(500);
      assert.equal($('#taskActiveList').children[0].dataset.taskId,'current');assert.equal($('#scanbox').style.display,'flex');
      assert.equal(posts.length,0);
    """.replace("RESULT", old_result))


@pytest.mark.parametrize("failure", [False, True])
def test_empty_or_failed_get_keeps_panel_manually_openable_and_closable(failure):
    run_js(r"""
      getImpl=async()=>{if(FAILURE)throw new Error('offline');return emptySnapshot()};
      openTasks();await ticks();assert.equal($('#scanbox').style.display,'flex');
      if(FAILURE)assert.ok($('#taskHint').textContent.includes('无法读取任务'));else assert.equal($('#taskEmpty').hidden,false);
      closeTasks();assert.equal($('#scanbox').style.display,'none');await pollTasks();assert.equal($('#scanbox').style.display,'none');
      openTasks();await ticks();assert.equal($('#scanbox').style.display,'flex');closeTasks();assert.equal(posts.length,0);
    """.replace("FAILURE", str(failure).lower()))


def test_poll_preserves_collapsed_history_scroll_focus_and_button_nodes():
    run_js(r"""
      let snapshot={...emptySnapshot(),active:1,tasks:[task('A')],completed:[task('old',{status:'done',done:10})]};
      getImpl=async()=>snapshot;openTasks();await ticks();
      const row=$('#taskActiveList').children[0],title=row.querySelector('.task-title'),stop=row.querySelector('.task-action');
      const history=$('#taskHistory'),historyRow=$('#taskCompletedList').children[0],body=$('#taskPanelBody');
      history.open=true;body.scrollTop=137;title.focus();toggleTasks();
      snapshot={...snapshot,tasks:[task('A',{done:7,current_label:'第七张'})]};await pollTasks();
      assert.equal($('#taskPanelBody'),body);assert.equal(body.hidden,true);assert.equal(body.scrollTop,137);
      assert.equal($('#taskHistory'),history);assert.equal(history.open,true);assert.equal($('#taskCompletedList').children[0],historyRow);
      assert.equal($('#taskActiveList').children[0],row);assert.equal(row.querySelector('.task-title'),title);assert.equal(row.querySelector('.task-action'),stop);
      assert.equal(document.activeElement,title);assert.equal(row.querySelector('.progress').firstElementChild.style.width,'70%');
      assert.ok(row.querySelector('.task-label').textContent.includes('第七张'));
      toggleTasks();assert.equal(body.hidden,false);assert.equal(history.open,true);assert.equal(body.scrollTop,137);
    """)


def test_rows_reorder_and_remove_without_replacing_surviving_buttons():
    run_js(r"""
      const container=$('#taskActiveList');syncTaskRows(container,[task('A'),task('B'),task('C')],'active');
      const a=container.children[0],b=container.children[1],c=container.children[2],title=b.querySelector('.task-title');
      syncTaskRows(container,[task('B',{done:9}),task('C')],'active');
      assert.deepEqual(container.children,[b,c]);assert.equal(a.parentElement,null);assert.equal(b.querySelector('.task-title'),title);
      title.click();assert.deepEqual(detailIDs,['B']);assert.equal(posts.length,0);
    """)


def test_cancel_and_dismiss_buttons_each_send_only_their_own_api():
    run_js(r"""
      syncTaskRows($('#taskActiveList'),[task('work')],'active');
      syncTaskRows($('#taskRecentList'),[task('failed',{status:'failed',error:'source offline'})],'recent');
      const stop=$('#taskActiveList').children[0].querySelector('.task-action'),dismiss=$('#taskRecentList').children[0].querySelector('.task-action');
      await stop.click();await ticks();assert.deepEqual(posts.map(p=>p.url),['/api/task/work/cancel']);
      await dismiss.click();await ticks();assert.deepEqual(posts.map(p=>p.url),['/api/task/work/cancel','/api/task/failed/dismiss']);
      assert.ok(notices[0][0].includes('后台退出'));assert.equal(posts.some(p=>p.url.includes('pause_ai')),false);
    """)


def test_readonly_view_has_no_stop_or_ai_pause_controls():
    run_js(r"""
      writable=false;TASK_SNAPSHOT={...emptySnapshot(),active:1,tasks:[task('A',{title:'生成描述与标签'})]};renderTasks();
      const row=$('#taskActiveList').children[0],stop=row.querySelector('.task-action');
      assert.equal(stop.hidden,true);assert.equal(row.className.includes('has-action'),false);assert.equal($('#taskPauseAI').hidden,true);
      row.querySelector('.task-title').click();assert.deepEqual(detailIDs,['A']);closeTasks();assert.equal(posts.length,0);
    """)


def test_cancelling_task_disables_stop_while_preserving_the_same_button():
    run_js(r"""
      const list=$('#taskActiveList');syncTaskRows(list,[task('A')],'active');const row=list.children[0],stop=row.querySelector('.task-action');
      syncTaskRows(list,[task('A',{status:'cancelling'})],'active');
      assert.equal(row.querySelector('.task-action'),stop);assert.equal(stop.disabled,true);assert.ok(row.querySelector('.task-state').textContent.includes('等待当前工作退出'));
      stop.click();assert.equal(posts.length,0);
    """)


def test_a_newer_poll_wins_over_out_of_order_success_and_failure():
    run_js(r"""
      const old=deferred(),fresh=deferred();let index=0;getImpl=()=>[old,fresh][index++].promise;
      const first=pollTasks(),second=pollTasks();fresh.resolve({...emptySnapshot(),active:1,tasks:[task('fresh')]});await second;
      old.reject(new Error('outdated failure'));await first;
      assert.equal($('#taskActiveList').children[0].dataset.taskId,'fresh');assert.equal($('#taskHint').hidden,true);
    """)


@pytest.mark.parametrize("replacement", ["visible", "missing", "hidden"])
def test_closing_task_detail_focuses_replacement_title_or_task_entry(replacement):
    run_js(r"""
      TASK_PANEL_OPEN=true;TASK_SNAPSHOT={...emptySnapshot(),active:1,tasks:[task('A')]};renderTasks();
      const oldRow=$('#taskActiveList').children[0],oldTitle=oldRow.querySelector('.task-title');oldTitle.focus();
      const drawer=new Element('section');drawer.appendChild(new Element('button'));root.appendChild(drawer);
      window.MiyingWorkspace.openDialog(drawer);assert.equal($('#scanbox').inert,true);
      TASK_SNAPSHOT={...emptySnapshot(),completed:'REPLACEMENT'==='missing'?[]:[task('A',{status:'done',done:10})]};renderTasks();
      assert.equal(oldTitle.isConnected,false);assert.equal(oldTitle.closest('[data-task-id]'),oldRow);
      $('#taskHistory').open=true;
      const newTitle=$('#taskCompletedList').children[0]?.querySelector('.task-title');
      if('REPLACEMENT'==='hidden')$('#taskHistory').open=false;
      window.MiyingWorkspace.closeDialog(drawer);
      assert.equal($('#scanbox').inert,false);
      assert.equal(document.activeElement,'REPLACEMENT'==='visible'?newTitle:$('#tasksBtn'));
      assert.equal(posts.length,0);
    """.replace("REPLACEMENT", replacement), with_workspace=True)


def test_asset_note_save_hides_only_its_discard_control_and_keeps_tasks_closed():
    source = INDEX.read_text(encoding="utf-8")
    drafts = source[source.index("function updateDraftStatus(field)"):source.index("function bindAssetDrafts(d)")]
    save = source[source.index("async function saveDetailField(id,field)"):source.index("async function saveAssetDesc(id)")]
    run_js(r"""
      const storage=new Map();window.localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
      const UI_STATE=window.MiyingWorkspace;window._DETAIL={asset_id:'A',note:'已存备注',desc_ai:'已存描述'};
      const shownA=[window._DETAIL],DETAIL_SEQ=1,detailAlive=()=>true;
      const drawer=new Element();root.appendChild(drawer);
      drawer.innerHTML='<textarea id="assetNote"></textarea><textarea id="assetDesc"></textarea><div id="draft-note"></div><div id="draft-desc_ai"></div><button id="discard-note"></button><button id="discard-desc_ai"></button><button id="save-note"></button>';
      for(const id of ['note','desc_ai'])$('#draft-'+id).classList={toggle(){}};
      $('#assetNote').value='新备注';$('#assetDesc').value='还没保存的描述';
    """ + drafts + save + r"""
      getImpl=async()=>({...emptySnapshot(),active:1,tasks:[task('background')]});
      openTasks();await ticks();closeTasks();persistAssetDrafts();
      assert.equal($('#discard-note').hidden,false);assert.equal($('#discard-desc_ai').hidden,false);
      await saveDetailField('A','note');
      assert.equal($('#draft-note').textContent,'已保存到素材');assert.equal($('#discard-note').hidden,true);
      assert.equal($('#discard-desc_ai').hidden,false);assert.equal(UI_STATE.readAssetDraft('A').desc_ai.value,'还没保存的描述');
      await pollTasks();assert.equal($('#scanbox').style.display,'none');assert.equal(TASK_PANEL_OPEN,false);
      // Repeated draft synchronization after save must not resurrect its button or the task panel.
      persistAssetDrafts();await pollTasks();
      assert.equal($('#discard-note').hidden,true);assert.equal($('#scanbox').style.display,'none');
      assert.deepEqual(posts,[{url:'/api/asset/A/desc',body:{note:'新备注'}}]);
    """, with_workspace=True)
