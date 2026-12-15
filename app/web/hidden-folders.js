/* Disk checks survive settings remounts; only explicit refresh repeats a check. */
(function(root){
 'use strict';
 const mounts=new WeakMap(),cache=new Map(),pending=new Map(),views=new Set();
 let listing=null;
 const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const label={recorded:'待检查',checking:'检查中',available:'目录存在',missing:'原路径不存在',offline:'硬盘未连接',identity_changed:'硬盘身份已变化',unknown:'暂不能确认'};
 const key=row=>JSON.stringify([row.folder_id,row.volume_id,row.rel_path,row.path||'']);
 function notify(message,type){if(typeof toast==='function')toast(message,type);else if(typeof root.toast==='function')root.toast(message,type)}
 async function request(url,body){
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),18000);
  try{
   const response=await fetch(url,{signal:controller.signal,...(body!==undefined?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
   const data=await response.json();if(!response.ok)throw Error(data.detail||'暂时无法完成');return data;
  }finally{clearTimeout(timer)}
 }
 function list(){if(!listing)listing=request('/api/hidden').finally(()=>{listing=null});return listing}
 function publish(keys){for(const view of views)view.update(keys)}
 function clearCache(ids){const wanted=ids&&new Set(ids);for(const saved of cache.keys())if(!wanted||wanted.has(JSON.parse(saved)[0]))cache.delete(saved)}
 async function checkRows(rows,{refresh=false}={}){
  const wanted=rows.filter(row=>!pending.has(key(row))&&(refresh||!cache.has(key(row))));
  if(wanted.length){
   const keys=wanted.map(key);
   const job=request('/api/hidden/check',{folder_ids:wanted.map(row=>row.folder_id)}).then(result=>{
    const found=new Map((result.folders||[]).map(row=>[row.folder_id,row]));
    wanted.forEach((row,i)=>cache.set(keys[i],{...(found.get(row.folder_id)||{path_state:'unknown'}),error:''}));
   }).catch(error=>{
    keys.forEach(saved=>cache.set(saved,{path_state:'unknown',error:error.name==='AbortError'?'检查超时，可点击刷新位置重试':String(error.message).slice(0,100)}));
   }).finally(()=>{keys.forEach(saved=>pending.delete(saved));publish(new Set(keys))});
   keys.forEach(saved=>pending.set(saved,job));publish(new Set(keys));
  }
  await Promise.all(rows.map(row=>pending.get(key(row))).filter(Boolean));
 }
 function mount(box,options={}){
  mounts.get(box)?.destroy();
  const state={rows:[],dead:false,revision:0,loading:null,checking:null};
  const alive=()=>!state.dead&&box.isConnected&&(!options.isCurrent||options.isCurrent());
  function card(original){
   const saved=key(original),row={...original,...cache.get(saved)},status=pending.has(saved)?'checking':row.path_state||'recorded';
   const path=row.path||row.rel_path||'',name=row.name==='(根)'?(row.volume_name||path.split('/').filter(Boolean).pop()||'硬盘'):row.name==='Desktop'?'桌面':row.name;
   return `<article class="hidden-folder-card" data-hidden-id="${esc(row.folder_id)}"><div class="hidden-folder-icon" aria-hidden="true">${root.MiyingActions?.icon('folder')||'▱'}</div><div class="hidden-folder-info"><b title="${esc(name)}">${esc(name)}</b><span class="hidden-folder-path" title="${esc(path)}">${esc(path||'原位置未记录')}</span><span class="hidden-folder-status" data-state="${esc(status)}">${esc(label[status]||label.unknown)}</span>${row.system_path_compatible?'<small class="muted">系统更新后的同一路径</small>':''}${row.error?`<small class="muted">${esc(row.error)}</small>`:''}</div><div class="hidden-folder-actions"><button class="btn" data-hidden-action="restore">恢复显示</button><button class="btn ghost" data-hidden-action="forget">移除隐藏记录</button>${['unknown','offline','identity_changed'].includes(status)?'<button class="btn ghost" data-hidden-action="check">刷新位置</button>':''}</div></article>`;
  }
  function paint(){if(alive())box.innerHTML=state.rows.length?`<div class="hidden-folders-toolbar"><span class="muted">${state.rows.length} 条隐藏记录 · 显示上次检查结果</span><button class="btn ghost" data-check-hidden-all>刷新位置</button></div><div class="hidden-folder-grid">${state.rows.map(card).join('')}</div>`:'<span class="muted">没有隐藏文件夹</span>'}
  function update(keys){
   if(!alive())return;
   for(const node of box.querySelectorAll('[data-hidden-id]')){
    const row=state.rows.find(item=>item.folder_id===node.dataset.hiddenId);
    if(row&&keys.has(key(row)))node.outerHTML=card(row);
   }
  }
  function checkAll(refresh=false){
   if(state.checking)return state.checking;
   const rows=state.rows.filter(row=>refresh||(!cache.has(key(row))&&!pending.has(key(row))));
   const groups=[...new Set(rows.map(row=>row.volume_id))].map(id=>rows.filter(row=>row.volume_id===id));let next=0;
   state.checking=Promise.all([0,1].map(async()=>{while(alive()&&next<groups.length){const group=groups[next++];for(let i=0;i<group.length;i+=100)await checkRows(group.slice(i,i+100),{refresh})}})).finally(()=>{state.checking=null});
   return state.checking;
  }
  function load(){
   if(state.loading)return state.loading;
   const revision=++state.revision;
   if(!state.rows.length)box.innerHTML='<span class="muted">正在读取隐藏记录…</span>';
   state.loading=list().then(result=>{
    if(!alive()||revision!==state.revision)return;
    if(!Array.isArray(result.folders))throw Error('隐藏记录返回异常');
    state.rows=result.folders;paint();void checkAll();
   }).catch(()=>{if(alive()&&revision===state.revision)box.innerHTML='<span class="muted">隐藏记录读取失败，其他设置可继续使用。</span> <button class="btn" data-reload-hidden>重新读取</button>'}).finally(()=>{state.loading=null});
   return state.loading;
  }
  async function change(row,operation,button){
   button.disabled=true;
   try{
    const result=await request('/api/hidden/'+encodeURIComponent(row.folder_id)+'/'+operation,operation==='forget'?{confirmed:true}:{});
    clearCache(result.folder_ids||[row.folder_id]);
    if(!alive())return;
    notify(operation==='forget'?'已移除隐藏记录，原文件和素材资料保留；接回硬盘后会重新显示':'已恢复显示','ok');
    await load();
   }catch(error){notify(error.message,'err');if(button.isConnected)button.disabled=false}
  }
  function click(event){
   const button=event.target.closest('button');if(!button||!box.contains(button))return;
   if(button.hasAttribute('data-check-hidden-all'))return void checkAll(true);
   if(button.hasAttribute('data-reload-hidden'))return void load();
   const row=state.rows.find(item=>item.folder_id===button.closest('[data-hidden-id]')?.dataset.hiddenId);if(!row)return;
   const action=button.dataset.hiddenAction;
   if(action==='check')return void checkRows([row],{refresh:true});
   if(action==='restore')return void change(row,'restore',button);
   if(action==='forget'){
    const execute=()=>change(row,'forget',button);
    if(typeof confirmAction==='function')confirmAction('移除隐藏记录',['只移除隐藏设置；原文件、素材资料、标签、备注和项目引用全部保留。','这不代表原路径已不存在。硬盘接回后，该位置会重新显示。'],'移除记录',execute);
    else if(root.confirm?.('只移除隐藏设置，保留原文件和素材资料；硬盘接回后会重新显示。继续？'))void execute();
   }
  }
  box.addEventListener('click',click);
  const api={reload:load,refresh:()=>checkAll(true),update,destroy(){state.dead=true;views.delete(api);box.removeEventListener('click',click)}};
  mounts.set(box,api);views.add(api);void load();return api;
 }
 root.MiyingHiddenFolders={mount,clearCache};
})(window);
