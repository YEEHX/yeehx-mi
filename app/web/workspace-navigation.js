/* Each view owns its chrome; selection updates cannot replace page-specific actions. */
const WORKSPACE_VIEW_LAYOUT={fs:{facets:true,assets:true,label:'素材库'},search:{facets:true,assets:true,label:'搜索'},featured:{facets:false,assets:true,label:'精选'},pending:{facets:false,assets:false,label:'待复核'},tags:{facets:false,assets:false,label:'标签'},projects:{facets:false,assets:false,label:'项目'},settings:{facets:false,assets:false,label:'设置'}};
function workspaceViewLayout(view=VIEW){return WORKSPACE_VIEW_LAYOUT[view]||{facets:false,assets:false,label:'页面'}}
function applyWorkspaceChrome(){
 const layout=workspaceViewLayout(),hasFacets=layout.facets||(VIEW==='projects'&&typeof PROJECT_META!=='undefined'&&!!PROJECT_META);document.body.dataset.view=VIEW;document.body.dataset.hasFacets=String(hasFacets);document.body.dataset.hasAssetActions=String(layout.assets);
 const side=$('#side');if(side)side.hidden=!hasFacets;if(!hasFacets)document.body.classList.remove('side-open');
 const browse=$('#browseModeBtn');if(browse)browse.hidden=!layout.assets;
}
function prepareWorkspaceView(view){
 VIEW=view;shownA=[];shownF=[];CURSOR=-1;clearSel();renderNav();
 $('#side').innerHTML='';$('#bar').innerHTML='';$('#crumbs').innerHTML='';
 $('#main').innerHTML=`<div class="page-loading" role="status">正在打开${workspaceViewLayout(view).label}…</div>`;
 $('#main').setAttribute('aria-busy','true');
}
function finishWorkspaceView(seq,view){if(seq===NAVSEQ&&VIEW===view)$('#main').removeAttribute('aria-busy')}
function failWorkspaceView(seq,view,error){
 if(seq!==NAVSEQ||VIEW!==view||error?.name==='AbortError')return;
 $('#bar').innerHTML='';$('#crumbs').innerHTML='';$('#main').removeAttribute('aria-busy');
 $('#main').innerHTML=`<div class="empty"><b>${workspaceViewLayout(view).label}暂时无法载入</b><p class="muted">${attr(String(error?.message||'请稍后重试').slice(0,140))}</p><button class="btn" onclick="go('${view}')">重新载入</button></div>`;
}
/* Browser history and saved searches stay on this computer. They never call a model. */
let NAV_HISTORY_REPLAY=false,NAV_HISTORY_LAST='';
function workspaceRoute(){
 return {view:VIEW,dir:DIR,q:Q,displayQ:$('#q')?.value||'',facets:JSON.parse(JSON.stringify(FACETS)),scope:SEARCH_SCOPE,scopeChoice:SEARCH_SCOPE_CHOICE,volume:VOL,relative:REL,volumeLabel:BROWSE_VOLUME_LABEL,folderLabel:BROWSE_FOLDER_LABEL,media:SEARCH_MEDIA,fsMedia:FS_MEDIA,sort:SEARCH_SORT,project:VIEW==='projects'&&typeof PROJECT_META!=='undefined'&&PROJECT_META?PROJECT_CURRENT:''};
}
function rememberWorkspaceRoute(replace=false){
 if(NAV_HISTORY_REPLAY||REFRESH_RUNNING)return;
 const route=workspaceRoute(),key=JSON.stringify(route);if(key===NAV_HISTORY_LAST&&!replace)return;NAV_HISTORY_LAST=key;
 try{localStorage.setItem('miying_last_workspace',key);const method=replace||!history.state?.miying?'replaceState':'pushState';history[method]({miying:route},'',location.pathname+location.search+'#'+route.view)}catch{}
}
async function restoreWorkspaceRoute(route){
 if(!route||!closeDrawer())return false;if(LB.open)closeLightbox();NAV_HISTORY_REPLAY=true;
 try{
  if(route.view==='search'){
   cancelViewRequests();DIR=route.dir||'';VOL=route.volume||null;REL=route.relative||'';BROWSE_VOLUME_LABEL=route.volumeLabel||'';BROWSE_FOLDER_LABEL=route.folderLabel||'';SEARCH_SCOPE_CHOICE=route.scopeChoice||'global';updateSearchScopeUI();
   Q=route.q||'';FACETS=route.facets||{};SEARCH_SCOPE=route.scope||null;SEARCH_MEDIA=route.media||'all';SEARCH_SORT=route.sort||'default';$('#q').value=route.displayQ||Q;await doSearch(true);
  }else if(route.view==='projects'&&route.project){await projectOpen(route.project)}
  else if(['featured','projects','pending','tags','settings'].includes(route.view)){await go(route.view)}
  else{FS_MEDIA=route.fsMedia||'all';const opened=await openFS(route.dir||'');if(opened===false)await openFS('')}
  const restored=workspaceRoute();NAV_HISTORY_LAST=JSON.stringify(restored);try{localStorage.setItem('miying_last_workspace',NAV_HISTORY_LAST);history.replaceState({miying:restored},'',location.pathname+location.search+'#'+restored.view)}catch{}return true;
 }finally{NAV_HISTORY_REPLAY=false}
}
window.addEventListener('popstate',event=>{if(event.state?.miying)restoreWorkspaceRoute(event.state.miying)});
function saveCurrentSearch(){
 if(VIEW!=='search')return;const route=workspaceRoute(),suggested=route.displayQ||'筛选素材',name=prompt('保存搜索名称（只保存在这台电脑）',suggested);if(!name?.trim())return;
 UI_STATE.saveSearch({name:name.trim(),route});toast('搜索条件已保存；下次会重新查询当前素材库','ok');
}
function openSavedSearches(){const rows=UI_STATE.readSavedSearches();openDrawer('保存的搜索',`<div class="sec muted">只保存在这台电脑。再次打开会按保存的范围与条件查询最新素材，不会调用 AI 理解。</div>${rows.length?rows.map((row,index)=>`<div class="cand"><div style="flex:1;min-width:0"><b>${attr(row.name)}</b><div class="muted">${attr(row.route?.folderLabel||'全库')}</div></div><button class="btn" onclick="runSavedSearch(${index})">打开</button><button class="btn ghost" onclick="removeSavedSearch(${index})">移除</button></div>`).join(''):'<div class="empty">搜索结果页点击「保存搜索」即可收在这里。</div>'}`)}
async function runSavedSearch(index){const row=UI_STATE.readSavedSearches()[index];if(!row)return;if(await restoreWorkspaceRoute(row.route)){NAV_HISTORY_LAST='';rememberWorkspaceRoute()}}
function removeSavedSearch(index){const row=UI_STATE.readSavedSearches()[index];if(row)UI_STATE.removeSearch(row.name);openSavedSearches()}
