"""Exercise real manager event handlers with an inert DOM/network fixture."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node required for browser event behavior')


@pytest.mark.parametrize('existing_models', [False, True])
def test_endpoint_blur_preserves_pending_save_click_and_confirms_before_clear(existing_models):
    source = (Path(__file__).parents[1] / 'web/ai-connections.js').read_text()
    script = r'''
const assert=require('node:assert/strict'),vm=require('node:vm');
const hasModels=EXISTING_MODELS,purposes=['tagging','reference','search','ocr','transcription','embedding'];
const routes=Object.fromEntries(purposes.map(p=>[p,null]));
if(hasModels)routes.tagging={connection_id:'saved1',model:'vision'};
let state={revision:'r1',connections:hasModels?[{id:'saved1',name:'原有',provider:'local',base_url:'http://127.0.0.1:19001/v1',api_key:'',model:'vision',models:['vision']}]:[],routes};
let posts=[],confirmations=[],renders=0,dom={};
const input=field=>({dataset:{field},value:'',listeners:{},addEventListener(kind,fn){this.listeners[kind]=fn;}});
const makeBox=id=>{
 const fields=['name','provider','base_url','api_key','model'].map(input),buttons={models:{},remove:{},edit:{},manage:{},save:{}};
 return {dataset:{connection:id},fields,buttons,querySelectorAll(s){if(s==='[data-field]')return fields;if(s==='[data-remove-model]'||s==='[data-model-label]')return [];throw Error(s);},querySelector(s){return buttons[s.match(/data-action="([^"]+)"/)[1]];}};
};
const mount={isConnected:true,set innerHTML(html){
 renders++;dom={html,connections:[...html.matchAll(/data-connection="([^"]+)"/g)].map(m=>makeBox(m[1])),state:{textContent:''},save:{},reload:{},add:{},purposes:[]};
 for(const p of purposes){const fields=['choice'].map(route=>({dataset:{route},listeners:{},addEventListener(k,f){this.listeners[k]=f;}}));const test={};dom.purposes.push({dataset:{purpose:p},querySelectorAll:()=>fields,querySelector:()=>test});}
 },querySelector(s){return ({'[data-ai-state]':dom.state,'[data-ai-add]':dom.add,'[data-ai-save]':dom.save,'[data-ai-reload]':dom.reload})[s];},querySelectorAll(s){
 if(s==='[data-connection]')return dom.connections;if(s==='[data-purpose]')return dom.purposes;
 if(s==='[data-requires-saved]')return dom.connections.map(c=>c.buttons.models);
 if(s==='[data-test-result]'||s==='[data-route="connection_id"] option')return [];
 throw Error(s);
 }};
const window={confirm:message=>{confirmations.push(message);return true;},MiyingActions:{icon:()=>'<svg></svg>'}};
const fetch=async(url,opts)=>{
 if(url==='/api/settings/ai/models')return {ok:true,json:async()=>({ok:false,error:'连接失败，请检查服务是否启动或地址是否正确',diagnostic:'HTTPConnectionPool <failure>'})};
 assert.equal(url,'/api/settings/ai');if(opts.method==='POST'){const sent=JSON.parse(opts.body);posts.push(sent);state={...sent,revision:'r2'};}return {ok:true,json:async()=>JSON.parse(JSON.stringify(state))};};
vm.runInNewContext(SOURCE,{window,fetch,crypto:{randomUUID:()=> 'new-connection-000'},console,Date});
(async()=>{
 await window.MiyingAISettings.mount(mount);
 if(hasModels){
  await dom.connections[0].buttons.models.onclick();
  assert.ok(dom.state.textContent.includes('已保存列表未改变'));
  assert.ok(!dom.state.textContent.includes('HTTPConnectionPool'));
  assert.ok(dom.html.includes('查看错误详情'));
  assert.ok(dom.html.includes('HTTPConnectionPool &lt;failure&gt;'));
  assert.ok(dom.html.includes('原有 · vision'));
  dom.connections[0].buttons.edit.onclick();
  assert.equal(posts.length,0,'failed refresh does not save over the list or assignment');
 }
 if(!hasModels)dom.add.onclick();
 const saveButton=dom.save,box=dom.connections[0],field=box.fields.find(x=>x.dataset.field==='base_url'),before=renders;
 field.value='http://127.0.0.1:19002/v1';field.listeners.change();
 assert.equal(renders,before,'blur must not reconstruct the form and swallow a pending click');
 assert.equal(dom.save,saveButton);assert.equal(confirmations.length,0,'address typing does not prompt on blur');
 await saveButton.onclick();assert.equal(posts.length,1,'first save click sends one request');
 assert.equal(posts[0].connections[0].base_url,'http://127.0.0.1:19002/v1');
 if(hasModels){assert.equal(confirmations.length,1);assert.ok(confirmations[0].includes('素材打标'));assert.equal(posts[0].routes.tagging,null);assert.deepEqual(posts[0].connections[0].models,[]);}
 else assert.equal(confirmations.length,0);
 assert.equal(dom.state.textContent,'AI 设置已保存；已有任务仍使用原配置');
 assert.ok(!dom.html.includes('aria-label="素材打标连接"'));assert.ok(dom.html.includes('aria-label="素材打标模型"'));
 assert.ok(!dom.html.includes('默认模型'));
 assert.ok(dom.html.includes('已保存连接'));assert.ok(dom.html.includes('各功能使用的模型'));
})().catch(e=>{console.error(e);process.exitCode=1;});
'''.replace('EXISTING_MODELS', json.dumps(existing_models)).replace('SOURCE', json.dumps(source))
    result = subprocess.run([NODE, '-'], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


@pytest.mark.parametrize('outcome', ['success', 'refused', 'timeout', 'invalid_json'])
def test_fetch_feedback_is_immediate_in_clicked_connection_and_survives_rerender(outcome):
    source = (Path(__file__).parents[1] / 'web/ai-connections.js').read_text()
    script = r'''
const assert=require('node:assert/strict'),vm=require('node:vm');
const purposeNames=['tagging','reference','search','ocr','transcription','embedding'];
const routes=Object.fromEntries(purposeNames.map(p=>[p,p==='tagging'?{connection_id:'first',model:'old'}:null]));
const state={revision:'r1',connections:[{id:'first',name:'本机 LM Studio',provider:'local',base_url:'http://localhost:1234/v1',api_key:'',model:'old',models:['old']}],routes};
let dom={},complete,abortTimer,modelRequests=0;
const makeBox=id=>{
 const buttons={models:{},remove:{},edit:{},manage:{},save:{}};
 return {dataset:{connection:id},buttons,querySelectorAll:()=>[],querySelector:s=>buttons[s.match(/data-action="([^"]+)"/)[1]]};
};
const mount={isConnected:true,classList:{add(){}},set innerHTML(html){
 dom={html,connections:[makeBox('first')],state:{textContent:''},save:{},reload:{},add:{},purposes:purposeNames.map(p=>({dataset:{purpose:p},querySelectorAll:()=>[],querySelector:()=>({})}))};
 },querySelector(s){return {'[data-ai-state]':dom.state,'[data-ai-add]':dom.add,'[data-ai-save]':dom.save,'[data-ai-reload]':dom.reload}[s];},querySelectorAll(s){return {'[data-connection]':dom.connections,'[data-purpose]':dom.purposes}[s]||[];}};
const sandbox={window:{confirm:()=>true,MiyingActions:{icon:()=>'<svg></svg>'}},Date,AbortController,TypeError,
 setTimeout:callback=>{abortTimer=callback;return 1},clearTimeout:()=>{abortTimer=null},
 fetch:async(url,options)=>{
  if(url==='/api/settings/ai')return {ok:true,json:async()=>JSON.parse(JSON.stringify(state))};
  assert.equal(url,'/api/settings/ai/models');assert.equal(options.method,'POST');modelRequests++;
  assert.deepEqual(JSON.parse(options.body),{connection_id:'first',revision:'r1'});
  return new Promise((resolve,reject)=>{
   complete=resolve;options.signal.addEventListener('abort',()=>{const error=new Error('abort');error.name='AbortError';reject(error)});
  });
 }};
vm.runInNewContext(SOURCE,sandbox);
(async()=>{
 await sandbox.window.MiyingAISettings.mount(mount);
 const result=dom.connections[0].buttons.models.onclick();
 assert.equal(modelRequests,1);assert.ok(dom.html.includes('获取中…'));
 assert.ok(dom.html.includes('data-connection="first" aria-busy="true"'));
 assert.ok(dom.html.includes('data-connection-state="pending"'));
 assert.ok(dom.html.includes('正在获取模型列表…'));
 await dom.connections[0].buttons.models.onclick();assert.equal(modelRequests,1,'busy click must not send twice');
 const outcome=OUTCOME;
 if(outcome==='success'){
  const updated=JSON.parse(JSON.stringify(state));updated.revision='r2';updated.connections[0].models=['new','old'];
  complete({ok:true,json:async()=>({ok:true,models:['new','old'],fetched_count:1,unlisted_count:1,settings:updated})});
 }else if(outcome==='refused')complete({ok:true,json:async()=>({ok:false,error:'无法连接本机 LM Studio，请确认本地服务已启动（端口 1234）',diagnostic:'Connection refused'})});
 else if(outcome==='invalid_json')complete({ok:false,json:async()=>{throw Error('Invalid JSON')}});
 else abortTimer();
 await result;
 assert.ok(!dom.html.includes('获取中…'));assert.ok(dom.html.includes('data-connection="first" aria-busy="false"'));
 const status=dom.state.textContent;
 if(outcome==='success'){
  assert.ok(dom.html.includes('data-connection-state="success"'));
  assert.ok(status.includes('已获取 1 个模型并保存'));assert.ok(status.includes('用途分配未改变'));
  assert.ok(dom.html.includes('value="[&quot;first&quot;,&quot;old&quot;]" selected'));
 }else{
  assert.ok(dom.html.includes('data-connection-state="error"'));
  assert.ok(dom.html.includes('value="[&quot;first&quot;,&quot;old&quot;]" selected'));
  if(outcome==='refused'){assert.ok(status.includes('LM Studio'));assert.ok(status.includes('已保存列表未改变'));assert.ok(dom.html.includes('查看错误详情'));}
  if(outcome==='timeout')assert.ok(status.includes('获取模型超时'));
  if(outcome==='invalid_json')assert.ok(status.includes('无法识别的响应'));
 }
 dom.connections[0].buttons.edit.onclick();
 assert.ok(dom.html.includes(status),'feedback must survive opening editor');
 assert.equal(modelRequests,1);assert.equal(abortTimer,null);
})().catch(error=>{console.error(error);process.exitCode=1});
'''.replace('SOURCE', json.dumps(source)).replace('OUTCOME', json.dumps(outcome))
    result = subprocess.run([NODE, '-'], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout
