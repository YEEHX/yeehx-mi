/* Projects contain real folder references and one persistent selected list. */
let PROJECT_CURRENT=localStorage.getItem('miying_project')||'';
let PROJECT_ITEMS=[],PROJECT_META=null,PROJECT_TOTAL=0,PROJECT_SOURCES=[],PROJECT_BROWSE=null;
let PROJECT_LOAD_SEQ=0,PROJECT_EXPORT_BUSY=false,PROJECT_CREATE_BUSY=false,PROJECT_DRAG=[],PROJECT_UNDO=null,PROJECT_ANCHOR='';
let PROJECT_PICKER_IDS=[],PROJECT_PICKER_SEQ=0;
let PROJECT_PICKED=new Set(),PROJECT_SOURCE_FILTER=new Set(),PROJECT_KIND_FILTER=new Set(),PROJECT_EXPORT_IDS=[];
const projectKey=x=>x.selection_id||'asset:'+x.asset_id;
const projectSourceLabel=k=>({ai:'AI',real:'实拍',unknown:'未确认'}[k]||'未确认');
const projectIcon=(name,text)=>`${MiyingActions.icon(name)}<span>${text}</span>`;
const projectStamp=s=>`${Math.floor(Number(s||0)/60)}:${(Number(s||0)%60).toFixed(2).padStart(5,'0')}`;
const projectDuration=seconds=>{const n=Math.max(0,Math.round(Number(seconds)||0));return `${Math.floor(n/60)}:${String(n%60).padStart(2,'0')}`};
async function renderProjects(seq=NAVSEQ){
  const d=await jget('/api/projects');if(seq!==NAVSEQ||VIEW!=='projects')return;
  PROJECT_META=null;$('#side').innerHTML='';$('#crumbs').innerHTML='';shownA=[];shownF=[];
  $('#bar').innerHTML=`<button class="btn red workspace-action" onclick="projectCreatePrompt()">${projectIcon('plus','新建项目')}</button><span class="muted">关联真实文件夹，跨目录选片；加入时只添加引用</span>`;
  const rows=d.projects||[];
  $('#main').innerHTML=rows.length?`<div class="sec">项目 · ${rows.length} 个</div><div class="folders">${rows.map(p=>`<div class="folder" title="${attr(p.name)} · ${p.item_count||0} 条素材${p.stale_count?' · 有离线引用':''}" onclick="projectOpen('${esc(p.project_id)}')">${p.saved_preview_url?`<img class="cover" src="${attr(p.saved_preview_url)}" alt="${attr(p.name)} · 已保存的预览图" loading="lazy" decoding="async" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'muted',textContent:'暂无预览'}))">`:`<div class="fic" title="暂无预览"><span class="folder-icon"></span></div>`}<div class="fn">${attr(p.name)}</div></div>`).join('')}</div>`:emptyBox('还没有项目','新建项目并关联素材文件夹，或从素材库加入所选内容');
}
function projectCreatePrompt(){
  openDrawer('新建项目',`<div class="field"><label>项目名称</label><input id="projectNewName" data-draft style="width:100%" placeholder="例如：长江的颜色"></div><div class="field"><label>真实素材文件夹（可稍后添加）</label><div class="row"><input id="projectNewPath" data-draft style="flex:1" placeholder="选择真实文件夹"><button class="btn" onclick="projectChooseNewFolder()">选择</button></div></div><div class="field"><label>项目备注</label><textarea id="projectNewNote" data-draft style="width:100%"></textarea></div><button class="btn red" onclick="projectCreate()">创建项目</button>`);setTimeout(()=>$('#projectNewName')?.focus(),50);
}
async function projectChooseNewFolder(){const seq=DETAIL_SEQ;const d=window.pywebview?.api?await pywebview.api.choose_folder():await jget('/api/dialog/export_folder');if(seq===DETAIL_SEQ&&d.path)$('#projectNewPath').value=d.path;}
async function projectCreate(addSelected=false){
  if(PROJECT_CREATE_BUSY)return;const picked=drawerTargets().filter(t=>t.type==='asset').map(t=>t.id),seq=DETAIL_SEQ;
  const name=$('#projectNewName')?.value.trim();if(!name)return toast('请输入项目名称','err');
  const note=$('#projectNewNote')?.value.trim()||'',path=$('#projectNewPath')?.value.trim()||'';PROJECT_CREATE_BUSY=true;
  try{const d=await jpost('/api/projects',{name,note});PROJECT_CURRENT=d.project.project_id;localStorage.setItem('miying_project',PROJECT_CURRENT);
    if(path){const r=await jpost(`/api/projects/${PROJECT_CURRENT}/paths`,{paths:[path]});if(r.errors?.length)toast(r.errors.map(e=>e.error).join('；'),'err')}
    if(addSelected&&picked.length)await jpost(`/api/projects/${PROJECT_CURRENT}/items`,{asset_ids:picked});
    if(seq===DETAIL_SEQ)closeDrawer(true);toast(`已创建「${name}」`,'ok');if(VIEW==='projects')projectOpen(PROJECT_CURRENT);
  }finally{PROJECT_CREATE_BUSY=false}
}
async function projectOpen(id,{keepBrowse=false}={}){
  if(!closeDrawer())return;cancelViewRequests();const previous=PROJECT_CURRENT,seq=++NAVSEQ,loadSeq=++PROJECT_LOAD_SEQ;prepareWorkspaceView('projects');
  PROJECT_CURRENT=id;localStorage.setItem('miying_project',id);if(!keepBrowse)PROJECT_BROWSE=null;
  if(previous!==id){PROJECT_PICKED.clear();PROJECT_SOURCE_FILTER.clear();PROJECT_KIND_FILTER.clear()}
  let d;try{d=await jget(`/api/projects/${id}/selections`)}catch(error){failWorkspaceView(seq,'projects',error);return}
  if(seq!==NAVSEQ||loadSeq!==PROJECT_LOAD_SEQ||VIEW!=='projects'||PROJECT_CURRENT!==id)return;
  PROJECT_META=d.project;PROJECT_TOTAL=d.total||0;PROJECT_ITEMS=d.items||[];PROJECT_SOURCES=d.sources||[];
  PROJECT_PICKED=new Set([...PROJECT_PICKED].filter(k=>PROJECT_ITEMS.some(x=>projectKey(x)===k)));
  projectRender();finishWorkspaceView(seq,'projects');rememberWorkspaceRoute();
}
function projectVisibleItems(){return (PROJECT_BROWSE?.items||PROJECT_ITEMS).filter(x=>(!PROJECT_SOURCE_FILTER.size||PROJECT_SOURCE_FILTER.has(x.source_type||'unknown'))&&(!PROJECT_KIND_FILTER.size||PROJECT_KIND_FILTER.has(x.kind)))}
function projectFilter(kind,key){const set=kind==='source'?PROJECT_SOURCE_FILTER:PROJECT_KIND_FILTER;set.has(key)?set.delete(key):set.add(key);projectRender()}
function projectRender(){
  if(VIEW!=='projects'||!PROJECT_META)return;const p=PROJECT_META,items=projectVisibleItems();$('#side').hidden=false;document.body.dataset.hasFacets='true';shownA=items.filter(x=>x.exists!==false);shownF=[];
  const scroll=$('#side').scrollTop;
  $('#side').innerHTML=`<div class="sec"><b>项目位置</b></div><button class="btn project-nav ${PROJECT_BROWSE?'':'on'}" style="width:100%" onclick="PROJECT_BROWSE=null;projectRender()">已选清单 · ${PROJECT_TOTAL}</button><div class="sec">真实文件夹</div>${PROJECT_SOURCES.map(s=>`<div class="sec"><button class="btn project-nav" style="width:100%;text-align:left;overflow:hidden" title="${attr(s.path||s.path_hint||'尚未检查原始位置')}" onclick="projectBrowse('${esc(s.source_id)}')">${attr(s.name)}${s.source_state==='offline'?' · 硬盘离线':s.source_state==='missing'?' · 目录缺失':''}</button><label class="muted">来源 <select onchange="projectSetSource('${esc(s.source_id)}',this.value)">${['unknown','ai','real'].map(k=>`<option value="${k}" ${s.source_type===k?'selected':''}>${projectSourceLabel(k)}</option>`).join('')}</select></label></div>`).join('')}<button class="btn" onclick="projectAddFolder()">${projectIcon('plus','添加文件夹引用')}</button><div class="sec project-filters"><b>来源</b><div>${['ai','real','unknown'].map(k=>`<button class="btn filter-option ${PROJECT_SOURCE_FILTER.has(k)?'on':''}" onclick="projectFilter('source','${k}')">${projectSourceLabel(k)}</button>`).join('')}</div></div><div class="sec project-filters"><b>媒体类型</b><div>${['photo','raw','video','film','red','timelapse'].map(k=>`<button class="btn filter-option ${PROJECT_KIND_FILTER.has(k)?'on':''}" onclick="projectFilter('kind','${k}')">${attr(kindLabel(k))}</button>`).join('')}</div></div>`;
  $('#side').scrollTop=scroll;
  $('#crumbs').innerHTML=`<a onclick="go('projects')">项目</a> / ${attr(p.name)}${PROJECT_BROWSE?' / '+attr(PROJECT_BROWSE.path):' / 已选清单'}`;
  $('#bar').innerHTML=`<button class="btn workspace-action" onclick="go('projects')">${projectIcon('back','返回')}</button><button class="btn workspace-action" onclick="projectSelectVisible()" title="全选当前筛选中已载入的 ${items.length} 项，保留筛选外选择">${projectIcon('select','全选')}</button><span class="project-batch-actions" id="projectBatchActions" hidden>${PROJECT_BROWSE?`<button class="btn red workspace-action" onclick="projectAddBrowseSelected()">${projectIcon('plus','加入项目')}</button>`:`<button class="btn red workspace-action" onclick="projectExportOpen(PROJECT_CURRENT,PROJECT_META.name)">${projectIcon('export','导出所选')}</button>`}<button class="btn workspace-action" onclick="projectClearSelection()">${projectIcon('close','取消选择')}</button><button class="btn workspace-action" onclick="projectCopyFiles()">${projectIcon('folder','复制文件')}</button></span><button class="btn workspace-action" onclick="projectEdit('${esc(PROJECT_CURRENT)}')">${projectIcon('tools','项目设置')}</button><span class="muted" id="projectPickedCount" role="status" aria-live="polite"></span>${typeof thumbnailSizeControl==='function'?thumbnailSizeControl():''}`;
  const folders=PROJECT_BROWSE?`${PROJECT_BROWSE.parent?`<button class="btn" onclick="projectBrowse('${esc(PROJECT_BROWSE.source.source_id)}','${esc(PROJECT_BROWSE.parent)}')">上一级</button>`:''}<div class="folders">${PROJECT_BROWSE.directories.map(d=>`<div class="folder" onclick="projectBrowse('${esc(PROJECT_BROWSE.source.source_id)}','${esc(d.path)}')"><div class="fn">${attr(d.name)}</div></div>`).join('')}</div>`:'';
  const undo=PROJECT_UNDO&&PROJECT_UNDO.projectId===PROJECT_CURRENT?`<div class="sec">已移出引用 <button class="btn" onclick="projectUndoRemove()">撤销</button></div>`:'';
  $('#main').innerHTML=undo+`<div class="sec project-list-summary"><span>${PROJECT_BROWSE?'文件夹':'已选清单'} · ${items.length} 项</span><details><summary>项目说明</summary><p class="muted">直接拖动画面可带出原文件；多选后拖任意已选画面可带出整组。项目内排序使用小把手。片段范围与备注通过“送到 Final Cut”保留，也可从访达拖入文件或文件夹。</p>${p.note?`<p>${attr(p.note)}</p>`:''}</details></div>`+(!PROJECT_BROWSE&&PROJECT_ITEMS.length<PROJECT_TOTAL?`<div class="sec muted">已载入 ${PROJECT_ITEMS.length}/${PROJECT_TOTAL} 项；筛选与全选作用于已载入内容。<button class="btn" id="projectMore" onclick="loadMoreProject()">加载更多</button></div>`:'')+folders+(items.length?`<div class="project-grid">${items.map(x=>projectItemHTML(x)).join('')}</div>`:emptyBox(PROJECT_SOURCE_FILTER.size||PROJECT_KIND_FILTER.size?'当前条件没有结果':'还没有已选素材','打开关联文件夹，或从素材库加入整素材与片段'));
  projectSyncSelection();
}
function projectItemHTML(x){
  const key=projectKey(x),clip=x.selection_type==='clip';let preview=typeof cardPreviewHTML==='function'?cardPreviewHTML(x,`openLightboxById('${esc(x.asset_id)}')`):`<div class="thumbwrap" data-preview-id="${attr(x.asset_id)}" data-preview-kind="${attr(x.kind)}" data-preview-state="${attr(x.source_state||'unknown')}" onclick="openLightboxById('${esc(x.asset_id)}')"></div>`;
  if(!preview.includes('data-native-asset-id'))preview=preview.replace('<div ',`<div data-native-asset-id="${attr(x.asset_id)}" `);
  if(clip)preview=preview.replace('<div ',`<div data-preview-ts="${Number(x.in_seconds)||0}" `).replace(`openLightboxById('${esc(x.asset_id)}')`,`MediaTools.seekAsset('${esc(x.asset_id)}',${Number(x.in_seconds)||0})`);
  const duration=clip?Math.max(0,(Number(x.out_seconds)||0)-(Number(x.in_seconds)||0)):Number(x.duration)||0,score=Number(x.score)||0;
  const state=x.stale?'范围待确认':x.exists===false?'原片不可用':x.source_state==='offline'?'硬盘离线':x.source_state==='missing'?'原片缺失':'';
  return `<div class="project-card" data-project-asset="${attr(key)}" oncontextmenu="openAssetMore(event,'${esc(x.asset_id)}',{projectKey:'${esc(key)}',projectBrowse:${!!PROJECT_BROWSE}})" ondragover="projectDragOver(event)" ondragleave="projectDragLeave(event)" ondrop="projectDrop(event,'${esc(key)}')"><label class="project-card-drag" title="选择素材"><input type="checkbox" aria-label="选择 ${attr(clip?x.title:x.name)}" ${PROJECT_PICKED.has(key)?'checked':''} onclick="event.stopPropagation();projectSelectEvent(event,'${esc(key)}')"></label>${preview}<div class="project-card-body" onclick="${clip?`ClipTools.open('${esc(x.asset_id)}',{clipId:'${esc(x.clip_id)}',projectId:PROJECT_CURRENT})`:`openAsset('${esc(x.asset_id)}')`}"><div class="project-card-name" title="${attr(clip?x.title:x.name)}">${attr(clip?x.title:x.name)}</div></div><div class="project-card-meta">${clip?(duration?`<span>${projectDuration(duration)}</span>`:''):`<span data-duration-id="${attr(x.asset_id)}">${duration?projectDuration(duration):''}</span>`}${clip?'<span>片段</span>':''}<span class="card-rating-summary" data-rating-summary="${attr(x.asset_id)}" ${score?'':'hidden'} title="${score} 星">${score?'★'+score:''}</span>${state?`<span class="card-source-state">${state}</span>`:''}<span class="spacer"></span><span class="card-action-tail">${!PROJECT_BROWSE?`<button class="btn project-sort-handle" draggable="true" ondragstart="projectDragStart(event,'${esc(key)}')" ondragend="projectDragEnd(event)" title="拖动排序；多选后可移动整组" aria-label="拖动排序">⠿</button>`:''}${assetQuickActions(x.asset_id,{projectKey:key,projectBrowse:!!PROJECT_BROWSE})}</span></div></div>`;
}

function projectOpenItem(key){const x=(PROJECT_BROWSE?.items||PROJECT_ITEMS).find(x=>projectKey(x)===key);if(!x)return;if(x.selection_type==='clip')return ClipTools.open(x.asset_id,{clipId:x.clip_id,projectId:PROJECT_CURRENT});return openAsset(x.asset_id)}
function projectSyncSelection(){
  // Keep existing preview nodes, playback and scroll position alive.
  document.querySelectorAll('.project-grid [data-project-asset]').forEach(card=>{
    const selected=PROJECT_PICKED.has(card.dataset.projectAsset),checkbox=card.querySelector('.project-card-drag input[type="checkbox"]');
    if(checkbox)checkbox.checked=selected;card.classList.toggle('selected',selected);
  });
  const items=projectVisibleItems(),visible=items.filter(x=>PROJECT_PICKED.has(projectKey(x))).length,outside=PROJECT_PICKED.size-visible;
  const count=$('#projectPickedCount');if(count)count.textContent=`全选范围：当前筛选已载入 ${items.length} 项 · 已选 ${PROJECT_PICKED.size} 项${outside?' · 筛选外已选 '+outside+' 项（仍参与操作）':''}`;
  const actions=$('#projectBatchActions');if(actions)actions.hidden=!PROJECT_PICKED.size;
  window.MiyingNativeDrag?.selectionChanged();
}
function projectToggle(key,on){on?PROJECT_PICKED.add(key):PROJECT_PICKED.delete(key);PROJECT_ANCHOR=key;projectSyncSelection()}
function projectSelectEvent(event,key){
  const keys=projectVisibleItems().map(projectKey),at=keys.indexOf(key),anchor=keys.indexOf(PROJECT_ANCHOR);
  if(event.shiftKey&&at>=0&&anchor>=0){for(const k of keys.slice(Math.min(at,anchor),Math.max(at,anchor)+1))PROJECT_PICKED.add(k)}
  else {PROJECT_PICKED.has(key)?PROJECT_PICKED.delete(key):PROJECT_PICKED.add(key);PROJECT_ANCHOR=key}
  projectSyncSelection();
}
function projectSelectVisible(){for(const x of projectVisibleItems())PROJECT_PICKED.add(projectKey(x));projectSyncSelection()}
function projectClearSelection(){PROJECT_PICKED.clear();PROJECT_ANCHOR='';projectSyncSelection()}
async function projectBrowse(sourceId,path=''){const pid=PROJECT_CURRENT,seq=++PROJECT_LOAD_SEQ;const d=await jget(`/api/projects/${pid}/sources/${sourceId}/browse`,{path});if(seq!==PROJECT_LOAD_SEQ||pid!==PROJECT_CURRENT||VIEW!=='projects')return;PROJECT_PICKED.clear();PROJECT_BROWSE=d;projectRender()}
async function projectAddFolder(){const pid=PROJECT_CURRENT,seq=NAVSEQ;const d=window.pywebview?.api?await pywebview.api.choose_folder():await jget('/api/dialog/export_folder');if(d.path&&pid===PROJECT_CURRENT&&seq===NAVSEQ&&VIEW==='projects')await projectAddPaths([d.path])}
async function projectAddPaths(paths){if(!PROJECT_META)return toast('请先打开一个项目','err');const pid=PROJECT_CURRENT,navSeq=NAVSEQ;const d=await jpost(`/api/projects/${pid}/paths`,{paths});if(d.errors?.length)toast(d.errors.map(e=>e.error).join('；'),'err');else toast(`已添加 ${d.sources.length} 个文件夹、${d.asset_ids.length} 条文件引用；没有复制原片`,'ok');if(pid===PROJECT_CURRENT&&navSeq===NAVSEQ&&VIEW==='projects')await projectOpen(pid)}
async function projectSetSource(sourceId,source_type){const pid=PROJECT_CURRENT,navSeq=NAVSEQ,browse=PROJECT_BROWSE;await jpost(`/api/projects/${pid}/sources/${sourceId}`,{source_type},'PATCH');if(navSeq!==NAVSEQ||VIEW!=='projects'||PROJECT_CURRENT!==pid)return;if(browse)await projectBrowse(browse.source.source_id,browse.path);if(navSeq===NAVSEQ&&VIEW==='projects'&&PROJECT_CURRENT===pid)await projectOpen(pid,{keepBrowse:true})}
async function projectAddBrowseSelected(){const pid=PROJECT_CURRENT,navSeq=NAVSEQ;const ids=projectPickedAssets();if(!ids.length)return toast('请先选择素材');await jpost(`/api/projects/${pid}/items`,{asset_ids:ids});if(navSeq!==NAVSEQ||VIEW!=='projects'||PROJECT_CURRENT!==pid)return;PROJECT_PICKED=new Set(ids.map(id=>'asset:'+id));await projectOpen(pid);toast('已加入项目的已选清单','ok')}
function projectPatchRating(aid,score){for(const row of [...PROJECT_ITEMS,...(PROJECT_BROWSE?.items||[])])if(row.asset_id===aid)row.score=score}
function projectStar(aid,n){return window.miyingSetRating(aid,n)}
async function projectReveal(aid){try{await jpost('/api/asset/'+aid+'/reveal',{})}catch(e){toast(e.message||'原文件离线或无法显示','err')}}
function projectPickedAssets(){return [...new Set((PROJECT_BROWSE?.items||PROJECT_ITEMS).filter(x=>PROJECT_PICKED.has(projectKey(x))).map(x=>x.asset_id))]}
function projectDragPayload(key=''){
  const rows=PROJECT_BROWSE?.items||PROJECT_ITEMS,selected=key&&!PROJECT_PICKED.has(key)?rows.filter(x=>projectKey(x)===key):rows.filter(x=>PROJECT_PICKED.has(projectKey(x)));
  return {assetIds:[...new Set(selected.map(x=>x.asset_id))],selectionCount:selected.length,clipCount:selected.filter(x=>x.selection_type==='clip').length};
}
async function projectCopyFiles(){if(!window.pywebview?.api?.copy_asset_files)return toast('复制真实文件需要使用觅影桌面 APP','err');try{const d=await pywebview.api.copy_asset_files(projectPickedAssets());toast(`已复制 ${d.count} 个文件引用，请到访达粘贴`,'ok')}catch(e){toast(String(e),'err')}}
function projectNativeDrag(e){const data=projectDragPayload();if(!data.assetIds.length)return toast('请先选择要拖出的素材','err');if(!window.pywebview?.api?.drag_prepared_files)return toast('拖出真实文件需要使用更新后的觅影桌面 APP','err');MiyingNativeDrag.pointerdown(e,data.assetIds,data)}
function projectDragStart(e,key){
  if(PROJECT_ITEMS.length<PROJECT_TOTAL){e.preventDefault();return toast('请先加载全部已选清单后再排序','err')}
  PROJECT_DRAG=PROJECT_PICKED.has(key)?PROJECT_ITEMS.filter(x=>PROJECT_PICKED.has(projectKey(x))).map(projectKey):[key];
  e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('application/x-miying-project-selection',JSON.stringify(PROJECT_DRAG));
  document.querySelectorAll('[data-project-asset]').forEach(card=>card.classList.toggle('dragging',PROJECT_DRAG.includes(card.dataset.projectAsset)));
  toast(`移动 ${PROJECT_DRAG.length} 项，保持组内顺序`);
}
function projectDragOver(e){if(!PROJECT_DRAG.length||PROJECT_BROWSE)return;e.preventDefault();const r=e.currentTarget.getBoundingClientRect(),after=e.clientY>r.top+r.height/2;e.currentTarget.classList.toggle('drop-before',!after);e.currentTarget.classList.toggle('drop-after',after);e.currentTarget.dataset.dropAfter=after?'1':'0';e.dataTransfer.dropEffect='move'}
function projectDragLeave(e){if(e.currentTarget.contains(e.relatedTarget))return;e.currentTarget.classList.remove('drop-before','drop-after')}
function projectDragEnd(){PROJECT_DRAG=[];document.querySelectorAll('.project-card').forEach(c=>c.classList.remove('dragging','drop-before','drop-after'))}
function projectReorderGroup(items,keys,target,after){
  const picked=new Set(keys);if(picked.has(target))return items.slice();const moved=items.filter(x=>picked.has(projectKey(x))),rest=items.filter(x=>!picked.has(projectKey(x))),at=rest.findIndex(x=>projectKey(x)===target);if(at<0)return items.slice();rest.splice(at+(after?1:0),0,...moved);return rest;
}
async function projectDrop(e,key){
  if(!PROJECT_DRAG.length)return;e.preventDefault();const keys=PROJECT_DRAG.slice(),after=e.currentTarget.dataset.dropAfter==='1';projectDragEnd();if(keys.includes(key))return;
  const list=projectReorderGroup(PROJECT_ITEMS,keys,key,after),pid=PROJECT_CURRENT,navSeq=NAVSEQ;
  try{await jpost(`/api/projects/${pid}/selections/reorder`,{selection_ids:list.map(projectKey)});if(navSeq===NAVSEQ&&VIEW==='projects'&&pid===PROJECT_CURRENT){PROJECT_ITEMS=list;const grid=document.querySelector('.project-grid');if(grid){const nodes=new Map([...grid.children].map(node=>[node.dataset.projectAsset,node]));for(const item of projectVisibleItems()){const node=nodes.get(projectKey(item));if(node)grid.appendChild(node)}}}toast(`${keys.length} 项顺序已保存`,'ok')}
  catch(error){toast(error.message,'err')}
}
function projectItemNote(key){const x=PROJECT_ITEMS.find(x=>projectKey(x)===key||x.asset_id===key);if(!x)return;if(x.selection_type==='clip')return ClipTools.open(x.asset_id,{clipId:x.clip_id,projectId:PROJECT_CURRENT});openDrawer('项目素材备注',`<div class="field"><label>${attr(x.name)}</label><textarea id="projectItemNote" data-draft style="width:100%;min-height:100px">${attr(x.project_note||'')}</textarea></div><button class="btn red" onclick="projectSaveItemNote('${esc(x.asset_id)}')">保存</button>`)}
async function projectSaveItemNote(aid){const pid=PROJECT_CURRENT,seq=DETAIL_SEQ;await jpost(`/api/projects/${pid}/items/${aid}`,{note:$('#projectItemNote').value},'PATCH');if(seq!==DETAIL_SEQ)return;closeDrawer(true);projectOpen(pid)}
async function projectRemove(key){const item=PROJECT_ITEMS.find(x=>projectKey(x)===key||x.asset_id===key);if(!item)return;const pid=PROJECT_CURRENT,navSeq=NAVSEQ,order=PROJECT_ITEMS.map(projectKey);if(item.selection_type==='clip')await jpost(`/api/clips/${item.clip_id}/remove`,{});else await jpost(`/api/projects/${pid}/items/remove`,{asset_ids:[item.asset_id]});PROJECT_UNDO={projectId:pid,item,order};PROJECT_PICKED.delete(projectKey(item));if(navSeq===NAVSEQ&&VIEW==='projects'&&PROJECT_CURRENT===pid)await projectOpen(pid)}
async function projectUndoRemove(){const saved=PROJECT_UNDO,navSeq=NAVSEQ;if(!saved)return;PROJECT_UNDO=null;if(saved.item.selection_type==='clip')await jpost(`/api/clips/${saved.item.clip_id}/remove`,{undo:true});else{await jpost(`/api/projects/${saved.projectId}/items`,{asset_ids:[saved.item.asset_id]});await jpost(`/api/projects/${saved.projectId}/items/${saved.item.asset_id}`,{note:saved.item.project_note||''},'PATCH')}try{await jpost(`/api/projects/${saved.projectId}/selections/reorder`,{selection_ids:saved.order})}catch{}if(navSeq===NAVSEQ&&VIEW==='projects'&&PROJECT_CURRENT===saved.projectId)await projectOpen(saved.projectId)}
function projectEdit(id){const p=PROJECT_META||{};openDrawer('项目设置',`<div class="field"><label>名称</label><input id="projectEditName" data-draft style="width:100%" value="${attr(p.name||'')}"></div><div class="field"><label>备注</label><textarea id="projectEditNote" data-draft style="width:100%">${attr(p.note||'')}</textarea></div><div class="row"><button class="btn red" onclick="projectSave('${esc(id)}')">保存</button><button class="btn ghost" onclick="projectDelete('${esc(id)}','${esc(p.name||'')}')">删除项目</button></div>`)}
async function projectSave(id){const seq=DETAIL_SEQ;await jpost(`/api/projects/${id}`,{name:$('#projectEditName').value,note:$('#projectEditNote').value},'PATCH');if(seq===DETAIL_SEQ){closeDrawer(true);await projectOpen(id)}}
function projectDelete(id,name){confirmAction('删除项目',[`删除「${name}」的项目记录与引用。`,'保留原文件及已有片段记录。'],'删除项目',async()=>{await jpost(`/api/projects/${id}`,undefined,'DELETE');PROJECT_CURRENT='';localStorage.removeItem('miying_project');go('projects')})}
function projectPickerClose(){const el=$('#projectPicker');if(!el)return;UI_STATE.closeDialog(el);el.remove();PROJECT_PICKER_IDS=[];PROJECT_PICKER_SEQ++}
async function openProjectPicker(assetIds){
  const ids=[...new Set(Array.isArray(assetIds)?assetIds:(typeof selA!=='undefined'?[...selA]:[]))];if(!ids.length)return toast('请先选择素材','err');
  const seq=++PROJECT_PICKER_SEQ,d=await jget('/api/projects');if(seq!==PROJECT_PICKER_SEQ)return;
  const old=$('#projectPicker');if(old){UI_STATE.closeDialog(old);old.remove()}PROJECT_PICKER_IDS=ids;
  const el=document.createElement('div');el.id='projectPicker';el.className='on';el.style.cssText='position:fixed;inset:0;z-index:10050;background:#0008;display:flex;align-items:center;justify-content:center;padding:24px';
  el.innerHTML=`<section style="background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:14px;padding:20px;width:min(520px,100%);max-height:80vh;overflow:auto"><div class="row"><h3 style="flex:1">加入项目 · ${ids.length} 条素材</h3><button class="btn" onclick="projectPickerClose()" aria-label="关闭加入项目">关闭</button></div><p class="muted">只保存引用，不复制原片。</p>${(d.projects||[]).map(p=>`<div class="cand"><b>${attr(p.name)}</b><div class="spacer"></div><button class="btn red" onclick="projectAddSelected('${esc(p.project_id)}','${esc(p.name)}')">加入项目</button></div>`).join('')}<div class="field"><label for="projectPickerName">新建项目并加入</label><input id="projectPickerName" style="background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:8px;width:100%" placeholder="项目名称"></div><button class="btn" onclick="projectPickerCreate()">新建并加入</button><p id="projectPickerResult" role="status"></p></section>`;
  el.addEventListener('keydown',event=>{if(event.key==='Escape'){event.stopImmediatePropagation();event.preventDefault();projectPickerClose()}});document.body.appendChild(el);UI_STATE.openDialog(el);
}
async function projectPickerCreate(){
  const el=$('#projectPicker'),name=$('#projectPickerName')?.value.trim();if(!name)return toast('请输入项目名称','err');
  const ids=PROJECT_PICKER_IDS.slice();el.querySelectorAll('button').forEach(b=>b.disabled=true);
  try{const d=await jpost('/api/projects',{name});await jpost(`/api/projects/${d.project.project_id}/items`,{asset_ids:ids});if(el.isConnected){$('#projectPickerResult').textContent=`已创建「${name}」并加入 ${ids.length} 条素材`;el.querySelectorAll('button').forEach(b=>b.disabled=false)}toast(`已创建「${name}」并加入项目`,'ok')}
  catch(error){toast(error.message,'err');if(el.isConnected)el.querySelectorAll('button').forEach(b=>b.disabled=false)}
}
async function projectAddSelected(id,name){
  const picked=PROJECT_PICKER_IDS.slice(),el=$('#projectPicker');if(!picked.length||!el)return;el.querySelectorAll('button').forEach(b=>b.disabled=true);
  try{const d=await jpost(`/api/projects/${id}/items`,{asset_ids:picked});if(el.isConnected){$('#projectPickerResult').textContent=`已加入「${name}」：新增 ${d.added.length} 条，已有 ${d.existing.length} 条`;el.querySelectorAll('button').forEach(b=>b.disabled=false)}window.dispatchEvent(new CustomEvent('miying-project-items-added',{detail:{project_id:id,asset_ids:picked}}));toast(`已加入「${name}」：新增 ${d.added.length} 条，已有 ${d.existing.length} 条`,'ok')}
  catch(error){toast(error.message,'err');if(el.isConnected)el.querySelectorAll('button').forEach(b=>b.disabled=false)}
}
function projectExportOpen(id,name){PROJECT_EXPORT_IDS=PROJECT_ITEMS.filter(x=>PROJECT_PICKED.has(projectKey(x))).map(projectKey);if(!PROJECT_EXPORT_IDS.length)return toast('请先在已选清单中选择要导出的整素材或片段','err');PROJECT_EXPORT_BUSY=false;openDrawer('导出所选内容',`<div class="export-summary"><b>${attr(name)}</b><span>已选择 ${PROJECT_EXPORT_IDS.length} 项</span></div><div class="field"><label>保存到文件夹</label><div class="export-target-row"><input id="projectExpTarget" value="${attr(DESKTOP)}"><button class="btn" onclick="projectPickTarget()">选择</button></div></div><div class="field"><label>导出方式</label><select id="projectExpType" onchange="projectExportMode()"><option value="fcpxml">送到 Final Cut</option><option value="image">4K 图片（片段取入点画面）</option><option value="original">复制整素材主文件</option><option value="json">JSON 清单</option><option value="csv">CSV 表格</option></select></div><label class="row" id="projectFavRow"><input type="checkbox" id="projectFav">将五星标为 Final Cut 喜爱片段</label><p class="export-hint" id="projectExpHint"></p><p class="muted">直接拖入真实文件时，媒体是否复制由 Final Cut 的导入设置决定。</p><div id="projectExportResult" role="status"></div><button class="btn red" id="projectExportSubmit" onclick="projectRunExport('${esc(id)}')">送到 Final Cut</button>`);projectExportMode()}
function projectExportPick(k){$('#projectExpType').value=k;projectExportMode()}
function projectExportMode(){const k=$('#projectExpType')?.value;if(!k)return;$('#projectFavRow').style.display=k==='fcpxml'?'':'none';$('#projectExpHint').textContent=k==='fcpxml'?'生成所选素材与片段的导入文件，然后请 Final Cut 打开。保留支持的标签、备注和范围；需要在 Final Cut 内确认真正导入完成。':k==='image'?'只导出所选项，每项生成最长边不超过 3840 的图片；片段使用入点画面。':k==='original'?'仅复制所选的整素材主文件。片段请选择送到 Final Cut，保留入点和出点。':'只写入所选的整素材与片段，保留范围、备注和顺序。';$('#projectExportSubmit').textContent=k==='fcpxml'?'送到 Final Cut':'导出所选 '+PROJECT_EXPORT_IDS.length+' 项'}
async function projectPickTarget(){const seq=DETAIL_SEQ,d=await jget('/api/dialog/export_folder');if(seq===DETAIL_SEQ&&d.path)$('#projectExpTarget').value=d.path}
async function projectRunExport(id){if(PROJECT_EXPORT_BUSY)return;const format=$('#projectExpType').value,target=$('#projectExpTarget').value.trim();if(!target)return toast('请选择目标文件夹','err');const seq=DETAIL_SEQ,b=$('#projectExportSubmit');PROJECT_EXPORT_BUSY=true;b.disabled=true;b.textContent='正在生成所选内容…';try{const d=await jpost(`/api/projects/${id}/selections/export`,{selection_ids:PROJECT_EXPORT_IDS,target,format,favorite_5star:!!$('#projectFav').checked,open_application:format==='fcpxml'});if(seq===DETAIL_SEQ)$('#projectExportResult').innerHTML=`<p>${attr(d.message)}</p>${d.paths.map(p=>`<p style="overflow-wrap:anywhere">${attr(p)}</p>`).join('')}${d.open_error?`<p>${attr(d.open_error)}</p>`:''}`;toast(`已生成 ${d.count} 项所选内容`,'ok')}finally{PROJECT_EXPORT_BUSY=false;if(b.isConnected){b.disabled=false;projectExportMode()}}}
async function loadMoreProject(){if(PROJECT_ITEMS.length>=PROJECT_TOTAL||$('#projectMore')?.disabled)return;const pid=PROJECT_CURRENT,navSeq=NAVSEQ,seq=++PROJECT_LOAD_SEQ,b=$('#projectMore');if(b)b.disabled=true;try{const d=await jget(`/api/projects/${pid}/selections`,{limit:500,offset:PROJECT_ITEMS.length});if(navSeq!==NAVSEQ||seq!==PROJECT_LOAD_SEQ||VIEW!=='projects'||PROJECT_CURRENT!==pid)return;PROJECT_ITEMS=PROJECT_ITEMS.concat(d.items);PROJECT_TOTAL=d.total;projectRender()}finally{if(b?.isConnected)b.disabled=false}}
window.addEventListener('miying-native-drop',event=>{if(VIEW==='projects'&&PROJECT_META&&Array.isArray(event.detail?.paths))projectAddPaths(event.detail.paths).catch(e=>toast(e.message,'err'))});
window.addEventListener('miying-clip-saved',event=>{if(VIEW==='projects'&&event.detail?.project_id===PROJECT_CURRENT){const drawer=document.getElementById('drawer');const seq=PROJECT_LOAD_SEQ;jget(`/api/projects/${PROJECT_CURRENT}/selections`).then(d=>{if(seq!==PROJECT_LOAD_SEQ||VIEW!=='projects')return;PROJECT_ITEMS=d.items;PROJECT_TOTAL=d.total;projectRender()})}});

window.addEventListener('miying-rating-changed',event=>projectPatchRating(event.detail.asset_id,event.detail.score));
document.addEventListener('click',event=>{if(VIEW!=='projects'||!(event.metaKey||event.ctrlKey||event.shiftKey))return;const card=event.target.closest('[data-project-asset]');if(!card||event.target.closest('button,input,textarea,select'))return;event.preventDefault();event.stopImmediatePropagation();projectSelectEvent(event,card.dataset.projectAsset)},true);
document.addEventListener('keydown',event=>{if(event.defaultPrevented||VIEW!=='projects'||!PROJECT_META||(typeof LB!=='undefined'&&LB.open)||event.target.closest('input,textarea,select,[contenteditable="true"],[role="dialog"],[role="menu"],#drawer')||document.querySelector('[role="dialog"][aria-hidden="false"]'))return;if((event.metaKey||event.ctrlKey)&&event.key.toLowerCase()==='a'){event.preventDefault();event.stopImmediatePropagation();projectSelectVisible()}else if(event.key==='Escape'){event.preventDefault();event.stopImmediatePropagation();projectClearSelection()}},true);
window.addEventListener('miying-project-items-added',async event=>{
  const pid=event.detail?.project_id,seq=PROJECT_LOAD_SEQ;if(VIEW!=='projects'||PROJECT_CURRENT!==pid||PROJECT_BROWSE)return;
  try{const d=await jget(`/api/projects/${pid}/selections`,{limit:Math.max(500,PROJECT_ITEMS.length+event.detail.asset_ids.length)});if(seq!==PROJECT_LOAD_SEQ||VIEW!=='projects'||PROJECT_CURRENT!==pid||PROJECT_BROWSE)return;PROJECT_ITEMS=d.items;PROJECT_TOTAL=d.total;
    let grid=document.querySelector('.project-grid');if(!grid){document.querySelector('#main .empty')?.remove();grid=document.createElement('div');grid.className='project-grid';$('#main').appendChild(grid)}if(grid){const seen=new Set([...grid.children].map(el=>el.dataset.projectAsset));for(const row of projectVisibleItems())if(!seen.has(projectKey(row)))grid.insertAdjacentHTML('beforeend',projectItemHTML(row));shownA=projectVisibleItems().filter(x=>x.exists!==false);projectSyncSelection()}
  }catch(error){toast('已保存项目引用，刷新项目可查看新增素材','ok')}
});
