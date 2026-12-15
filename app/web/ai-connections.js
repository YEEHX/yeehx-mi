/* Saved connection cards and one grouped model choice per purpose. */
(() => {
  'use strict';
  let draft=null,saved=null,mountPoint=null,dirty=false,loading=null,busy=false,diagnostic='',activeConnection='',stateText='';
  const tests=new Map(),editing=new Set(),managing=new Set(),connectionStates=new Map();
  const purposes={tagging:'素材打标',reference:'图片找素材',search:'搜索理解',ocr:'画面文字',transcription:'语音转写',embedding:'含义相似搜索'};
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const clone=v=>JSON.parse(JSON.stringify(v));
  const icon=(name,label)=>`${window.MiyingActions?.icon(name)||''}<span>${esc(label)}</span>`;
  const modelName=(c,m)=>c.model_labels?.[m]||m;
  const routeKey=(c,m)=>JSON.stringify([c,m]);
  async function request(path,payload){
    const controller=path==='/models'&&typeof AbortController!=='undefined'?new AbortController():null;
    const timer=controller?setTimeout(()=>controller.abort(),15000):null;
    try{
      const r=await fetch('/api/settings/ai'+path,{method:payload?'POST':'GET',headers:{'Content-Type':'application/json'},...(payload?{body:JSON.stringify(payload)}:{}),...(controller?{signal:controller.signal}:{})});
      let d;try{d=await r.json()}catch{throw Error('服务返回了无法识别的响应，请重试')}
      if(!r.ok)throw Error(typeof d.detail==='string'?d.detail:'设置请求失败');return d;
    }catch(error){
      if(controller?.signal.aborted)throw Error('获取模型超时，请检查服务后重试；不会自动改用其他连接');
      if(error instanceof TypeError)throw Error('无法连接觅影服务，请确认觅影仍在运行后重试');
      throw error;
    }finally{if(timer!==null)clearTimeout(timer)}
  }
  function accept(result){saved=clone(result);draft=clone(result);dirty=false;tests.clear();stateText='';}
  function notice(text){stateText=text;const s=mountPoint?.querySelector('[data-ai-state]');if(s)s.textContent=text;}
  function changed(){dirty=true;tests.clear();mountPoint?.querySelectorAll('[data-test-result]').forEach(el=>el.textContent='尚未测试');notice('有未保存修改');mountPoint?.querySelectorAll('[data-requires-saved]').forEach(el=>el.disabled=true);}
  function usedBy(id,model){return Object.entries(draft.routes).filter(([,r])=>r?.connection_id===id&&(!model||r.model===model)).map(([p])=>p);}
  function clearRoutes(items){for(const p of items)draft.routes[p]=null;}
  function confirmRemoval(title,affected){return window.confirm(`${title}\n${affected.length?'将把这些用途设为“未配置”：'+affected.map(p=>purposes[p]).join('、')+'。':'没有用途引用。'}\n保存后生效；已有任务继续使用创建时配置。`);}
  async function operation(action,connectionId=''){
    if(busy)return;busy=true;diagnostic='';activeConnection=connectionId;
    const pending=connectionId?'正在获取模型列表…':'正在处理…';stateText=pending;
    if(connectionId)connectionStates.set(connectionId,{text:pending,kind:'pending',diagnostic:''});
    render();let result;
    try{const value=await action();result=typeof value==='string'?{text:value,kind:'success'}:value;}
    catch(error){result={text:error.message||'操作未完成，请重试',kind:'error'};}
    finally{
      result||={text:'操作已完成',kind:'success'};busy=false;activeConnection='';
      if(connectionId)connectionStates.set(connectionId,result);
      stateText=result.text;render();notice(result.text);
    }
  }
  function save(){
    const changedEndpoints=draft.connections.filter(c=>{const old=saved.connections.find(s=>s.id===c.id);return old&&old.models?.length&&(c.base_url.trim().replace(/\/$/,'')!==old.base_url||c.provider!==old.provider);});
    if(changedEndpoints.length){const refs=[...new Set(changedEndpoints.flatMap(c=>usedBy(c.id)))];if(!confirmRemoval('服务地址或类型已改变，将清空这些连接的旧模型列表：'+changedEndpoints.map(c=>c.name).join('、'),refs))return;for(const c of changedEndpoints){c.models=[];c.model='';c.model_labels={};c.models_source='none';c.models_updated_at=null;}clearRoutes(refs);}
    return operation(async()=>{accept(await request('',draft));editing.clear();return 'AI 设置已保存；已有任务仍使用原配置';});
  }
  function render(){
    if(!mountPoint?.isConnected||!draft)return;
    const selectable=draft.connections.filter(c=>saved.connections.some(s=>s.id===c.id));
    mountPoint.innerHTML=`<fieldset ${busy?'disabled':''} style="border:0;padding:0;min-width:0">
      <section class="settings-card"><div class="settings-card-head"><div><b>已保存连接</b><p>模型列表只说明服务返回了名称；看图和转写能力需分别测试。</p></div><button class="btn workspace-action" data-ai-add>${icon('plus','添加连接')}</button></div>
      <div data-ai-connections>${draft.connections.map(c=>{const existing=saved.connections.some(s=>s.id===c.id),edit=editing.has(c.id),manage=managing.has(c.id),status=connectionStates.get(c.id),fetching=busy&&activeConnection===c.id;return `<div class="ai-connection-card" data-connection="${esc(c.id)}" aria-busy="${fetching}">
        <div class="ai-connection-heading"><b>${esc(c.name)}</b><small class="muted">${c.provider==='local'?'本地 / 局域网':'在线'} · ${c.models?.length||0} 个模型</small></div>
        <div class="muted ai-connection-address">${esc(c.base_url)}</div>
        <div class="ai-connection-actions"><button class="btn workspace-action" data-requires-saved data-action="models" ${dirty||!existing||fetching?'disabled':''}>${icon('sync',fetching?'获取中…':'获取模型')}</button><button class="btn ghost workspace-action" data-action="manage" aria-expanded="${manage}">${icon('tasks','管理模型')}</button><button class="btn ghost workspace-action" data-action="edit" aria-expanded="${edit}">${icon('edit','编辑')}</button><button class="btn ghost workspace-action" data-action="remove">${icon('trash','删除')}</button></div>
        ${status?`<div class="ai-connection-status" data-connection-state="${status.kind}" role="status" aria-live="polite">${esc(status.text)}</div>${status.diagnostic?`<details class="ai-connection-diagnostic"><summary>查看错误详情</summary><pre>${esc(status.diagnostic)}</pre></details>`:''}`:''}
        ${edit?`<div class="ai-connection-editor"><label>名称 <input data-field="name" value="${esc(c.name)}" placeholder="例如：本机 LM Studio"></label><label>类型 <select data-field="provider"><option value="local" ${c.provider==='local'?'selected':''}>本地 / 局域网</option><option value="api" ${c.provider==='api'?'selected':''}>在线服务</option></select></label><label>地址 <input data-field="base_url" value="${esc(c.base_url)}" placeholder="http://127.0.0.1:1234/v1"></label><label>密钥 <input data-field="api_key" type="password" value="${esc(c.api_key)}" autocomplete="new-password" placeholder="${c.api_key_configured?'已保存，留空沿用':'按服务需要填写'}"></label><div class="ai-connection-editor-save"><button class="btn workspace-action" data-action="save">${icon('check','保存连接')}</button></div></div>`:''}
        ${manage?`<div class="ai-model-catalog">${c.models?.length?c.models.map(m=>`<div class="ai-model-entry"><div class="ai-model-editor-row"><input data-model-label="${esc(m)}" aria-label="${esc(m)}的显示名称" placeholder="好记的显示名称" value="${esc(c.model_labels?.[m]||'')}" style="flex:1;min-width:80px"><button class="btn ghost workspace-action" data-remove-model="${esc(m)}">${icon('trash','删除')}</button></div><small class="muted" style="overflow-wrap:anywhere">${esc(m)}${c.unlisted_models?.includes(m)?' · 本次列表未返回':''}</small></div>`).join(''):'尚无已保存模型，请先获取模型。'}<small class="muted">显示名称只用于界面；实际调用保留原模型 ID。修改后点击下方保存设置。</small></div>`:''}
        <small class="muted ai-catalog-stamp">${c.models_updated_at?'列表已保存 · '+new Date(c.models_updated_at*1000).toLocaleString():c.models?.length?'已保留原配置中的模型':'尚未获取模型列表'}</small></div>`;}).join('')||'<p class="muted">添加连接后获取模型，再为下方功能选择。</p>'}</div></section>
      <section class="settings-card"><div class="settings-card-head"><div><b>各功能使用的模型</b><p>每项直接选择连接下的模型。本地失败不会自动转在线。</p></div></div>
      ${Object.entries(purposes).map(([p,title])=>{const route=draft.routes[p]||{},c=selectable.find(c=>c.id===route.connection_id);return `<div class="ai-purpose-row" data-purpose="${p}"><label for="model-route-${p}">${title}</label><select id="model-route-${p}" data-route="choice" aria-label="${title}模型"><option value="">未配置</option>${selectable.filter(c=>c.models?.length).map(c=>`<optgroup label="${esc(c.name)}">${c.models.map(m=>`<option value="${esc(routeKey(c.id,m))}" ${route.connection_id===c.id&&route.model===m?'selected':''}>${esc(c.name)} · ${esc(modelName(c,m))}${c.unlisted_models?.includes(m)?'（本次未返回）':''}</option>`).join('')}</optgroup>`).join('')}</select><button class="btn workspace-action" data-requires-saved data-test="${p}" ${dirty||!c||!route.model?'disabled':''}>${icon('check','测试'+(p==='transcription'?'转写':p==='ocr'?'读字':p==='embedding'?'含义':p==='search'?'文字':'看图'))}</button><small class="muted" data-test-result>${esc(tests.get(p)||'尚未测试')}</small></div>`;}).join('')}</section>
      <div class="ai-settings-actions"><button class="btn workspace-action" data-ai-save>${icon('check','保存设置')}</button><button class="btn ghost workspace-action" data-ai-reload>${icon('sync','重新载入')}</button></div></fieldset><p role="status" data-ai-state>${esc(stateText||(dirty?'有未保存修改':'已保存'))}</p>${diagnostic?`<details><summary>查看错误详情</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(diagnostic)}</pre></details>`:''}`;
    mountPoint.querySelectorAll('[data-connection]').forEach(box=>{
      const c=draft.connections.find(c=>c.id===box.dataset.connection);
      box.querySelectorAll('[data-field]').forEach(input=>{
        const field=input.dataset.field;
        input.addEventListener(['provider','base_url'].includes(field)?'change':'input',()=>{c[field]=input.value;changed();});
      });
      box.querySelectorAll('[data-model-label]').forEach(input=>input.addEventListener('input',()=>{c.model_labels||={};c.model_labels[input.dataset.modelLabel]=input.value;changed();}));
      box.querySelector('[data-action="edit"]').onclick=()=>{editing.has(c.id)?editing.delete(c.id):editing.add(c.id);render();};
      box.querySelector('[data-action="manage"]').onclick=()=>{managing.has(c.id)?managing.delete(c.id):managing.add(c.id);render();};
      const saveButton=box.querySelector('[data-action="save"]');if(saveButton)saveButton.onclick=save;
      box.querySelector('[data-action="remove"]').onclick=()=>{const refs=usedBy(c.id);if(!confirmRemoval(`删除连接“${c.name}”？`,refs))return;draft.connections=draft.connections.filter(x=>x.id!==c.id);clearRoutes(refs);changed();render();};
      box.querySelectorAll('[data-remove-model]').forEach(button=>button.onclick=()=>{const model=button.dataset.removeModel,refs=usedBy(c.id,model);if(!confirmRemoval(`删除模型“${modelName(c,model)}”？`,refs))return;c.models=c.models.filter(m=>m!==model);if(c.model===model)c.model='';if(c.model_labels)delete c.model_labels[model];clearRoutes(refs);changed();render();});
      box.querySelector('[data-action="models"]').onclick=()=>{if(dirty)return notice('请先保存连接，再获取模型列表');return operation(async()=>{
        const d=await request('/models',{connection_id:c.id,revision:saved.revision});
        if(!d.ok)return {text:(d.error||'获取模型失败')+'；已保存列表未改变',kind:'error',diagnostic:d.diagnostic||''};
        accept(d.settings);const count=d.fetched_count??d.models?.length??0;
        return {text:`已获取 ${count} 个模型并保存${d.unlisted_count?`；仍在使用但本次未返回的 ${d.unlisted_count} 个模型已保留`:''}。用途分配未改变。`,kind:'success'};
      },c.id);};
    });
    mountPoint.querySelectorAll('[data-purpose]').forEach(box=>{
      const p=box.dataset.purpose;
      box.querySelectorAll('[data-route]').forEach(input=>input.addEventListener('change',()=>{if(input.value){const [connection_id,model]=JSON.parse(input.value);draft.routes[p]={connection_id,model};}else draft.routes[p]=null;changed();render();}));
      box.querySelector('[data-test]').onclick=()=>{if(dirty)return notice('请先保存用途分配，再测试');const route=saved.routes[p];if(!route)return;return operation(async()=>{const r=await request('/test',{...route,purpose:p,revision:saved.revision});tests.set(p,r.mock?'模拟通过，真实能力未验证':r.ok?'实际能力测试通过':'未通过：'+r.error);return tests.get(p);});};
    });
    mountPoint.querySelector('[data-ai-add]').onclick=()=>{const id='connection_'+crypto.randomUUID().replaceAll('-','').slice(0,16);draft.connections.push({id,name:'新连接',provider:'local',base_url:'http://127.0.0.1:1234/v1',api_key:'',model:'',models:[],model_labels:{},models_source:'none'});editing.add(id);changed();render();};
    mountPoint.querySelector('[data-ai-save]').onclick=save;
    mountPoint.querySelector('[data-ai-reload]').onclick=()=>{if(dirty&&!window.confirm('放弃当前未保存修改，重新载入已保存的 AI 设置？'))return;return operation(async()=>{accept(await request(''));editing.clear();return '已载入保存的连接与模型列表';});};
  }
  window.MiyingAISettings={async mount(element){mountPoint=element;if(!element)return;element.classList?.add('miying-ai-settings');if(!draft){loading||=request('').then(accept).finally(()=>loading=null);try{await loading;}catch(e){element.textContent='AI 设置读取失败：'+e.message;return;}}render();}};
})();
