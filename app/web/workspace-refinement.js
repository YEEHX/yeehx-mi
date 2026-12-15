/* Shared compact browsing controls. Resizing only changes CSS, never media nodes. */
function thumbnailSize(){try{return Math.max(150,Math.min(420,Number(localStorage.getItem('miying_thumbnail_size'))||240))}catch{return 240}}
function setThumbnailSize(value){
  const size=Math.max(150,Math.min(420,Number(value)||240)),x=window.scrollX,y=window.scrollY;
  document.documentElement.style.setProperty('--asset-card-width',size+'px');
  try{localStorage.setItem('miying_thumbnail_size',String(size))}catch{}
  window.dispatchEvent(new CustomEvent('miying-thumbnail-size',{detail:{size}}));
  document.querySelectorAll('[data-thumbnail-size]').forEach(el=>el.value=size);
  window.scrollTo(x,y);
}
function thumbnailSizeControl(){return `<label class="thumbnail-size" title="缩略图大小 · Ctrl + / −"><span>画面</span><input data-thumbnail-size type="range" min="150" max="420" step="10" value="${thumbnailSize()}" aria-label="缩略图大小" oninput="setThumbnailSize(this.value)"></label>`}
function quickActionAsset(aid){return [...(typeof shownA==='undefined'?[]:shownA),...(typeof PROJECT_ITEMS==='undefined'?[]:PROJECT_ITEMS),...(typeof PROJECT_BROWSE==='undefined'?[]:PROJECT_BROWSE?.items||[])].find(x=>x.asset_id===aid)||(window._DETAIL?.asset_id===aid?window._DETAIL:{})}
function assetQuickActions(aid,options={}){
  const id=esc(aid),opts=attr(JSON.stringify(options));
  const button=(name,label,action)=>`<button type="button" class="btn icon-btn" data-quick-action="${name}" aria-label="${label}" title="${label}" onclick="event.stopPropagation();${action}">${MiyingActions.icon(name==='reveal'?'folder':name)}</button>`;
  return `<span class="asset-quick-actions" role="group" aria-label="素材快捷操作">${button('locate','库内定位',`locateAssetInLibrary('${id}',this)`)}${can('can_write')?button('reveal','在访达中显示',`revealAsset('${id}')`):''}<button type="button" class="btn icon-btn card-more" title="更多" aria-label="更多" onclick="openAssetMore(event,'${id}',${opts})">${MiyingActions.icon('more')}</button></span>`;
}
function closeAssetMore(options={}){const menu=document.getElementById('assetMoreMenu');if(!menu)return;const trigger=menu._trigger;menu.remove();if(options.restoreFocus!==false&&trigger?.isConnected&&typeof trigger.focus==='function')trigger.focus({preventScroll:true})}
async function rateAssetMore(menu,score){
  if(!menu?.dataset.assetId)return;
  const revision=menu._ratingRevision=(menu._ratingRevision||0)+1;
  const result=await miyingSetRating(menu.dataset.assetId,score);
  if(revision!==menu._ratingRevision||!result?.ok)return;
  toast(result.score?`已设为 ${result.score} 星`:'已取消星级','ok');
  // A save can finish after scrolling away or opening another asset's menu.
  if(document.getElementById('assetMoreMenu')===menu)closeAssetMore({restoreFocus:menu.contains(document.activeElement)});
}
function openAssetMore(event,aid,options={}){
  event?.preventDefault();event?.stopPropagation();closeAssetMore({restoreFocus:false});
  const a=quickActionAsset(aid);
  const menu=document.createElement('div');menu.id='assetMoreMenu';menu.className='asset-more-menu';menu.dataset.assetId=aid;menu.setAttribute('role','menu');menu.setAttribute('aria-label','素材更多操作');menu._trigger=event?.target?.closest?.('button,.cell,.project-card');
  const action=(label,fn,icon)=>{const b=document.createElement('button');b.className='btn';b.type='button';b.setAttribute('role','menuitem');b.innerHTML=MiyingActions.icon(icon)+`<span>${label}</span>`;b.onclick=()=>{closeAssetMore({restoreFocus:false});fn()};menu.appendChild(b)};
  action('详情',()=>options.projectKey?projectOpenItem(options.projectKey):openAsset(aid),'image');
  if(can('can_write')){
    action('加入项目',()=>openProjectPicker([aid]),'basket');
    action('预览',()=>openGeneratePreviews([{type:'asset',id:aid}]),'image');
    action('在访达中显示',()=>revealAsset(aid),'folder');
    action('库内定位',()=>locateAssetInLibrary(aid),'locate');
    action(options.projectKey&&!options.projectBrowse?'项目备注':'备注',()=>options.projectKey&&!options.projectBrowse?projectItemNote(options.projectKey):openAssetNote(aid),'tools');
    if(options.projectKey&&!options.projectBrowse)action('移出项目',()=>projectRemove(options.projectKey),'close');
  }
  if(can('can_rate')){const row=document.createElement('div');row.className='menu-rating';row.dataset.ratingId=aid;row.innerHTML=`<span>评分</span>${starButtons(Number(a.score)||0,"rateAssetMore(this.closest('.asset-more-menu'),",'清除')}`;menu.appendChild(row)}
  document.body.appendChild(menu);
  const r=event?.currentTarget?.getBoundingClientRect?.(),x=event?.type==='contextmenu'?event.clientX:(r?.right||event?.clientX||20),y=event?.type==='contextmenu'?event.clientY:(r?.bottom||event?.clientY||20);
  menu.style.left=Math.max(8,Math.min(x-menu.offsetWidth,window.innerWidth-menu.offsetWidth-8))+'px';menu.style.top=Math.max(8,Math.min(y+4,window.innerHeight-menu.offsetHeight-8))+'px';menu.querySelector('button')?.focus({preventScroll:true});
  menu.addEventListener('keydown',e=>{e.stopPropagation();const rows=[...menu.querySelectorAll('button')],i=rows.indexOf(document.activeElement);if(e.key==='Escape'){e.preventDefault();e.stopImmediatePropagation();closeAssetMore()}else if(['ArrowDown','ArrowUp'].includes(e.key)){e.preventDefault();rows[(i+(e.key==='ArrowDown'?1:rows.length-1))%rows.length]?.focus()}else if(/^[0-5]$/.test(e.key)&&can('can_rate')){e.preventDefault();rateAssetMore(menu,Number(e.key))}else if(e.key==='Tab')closeAssetMore()});
}
async function openAssetNote(aid){await openAsset(aid);const note=document.getElementById('assetNote');if(note){const group=note.closest('details');if(group)group.open=true;note.focus()}}
function openFolderInfo(key){const f=(typeof shownF!=='undefined'?shownF:[]).find(x=>(x.folder_id||'path:'+x.path)===key)||(typeof FOLDER!=='undefined'?FOLDER:null);if(!f)return;
  openDrawer('文件夹信息',`<div class="field"><b>${attr(f.name||baseName(f.path))}</b><p class="muted">${attr(f.path||DIR||'')}</p></div>${folderProgressHTML(f)}<p class="muted">${Number(f.child_dirs)||0} 个子文件夹 · 数量仅统计当前文件夹中已找到的素材，不含子文件夹。</p>${f.folder_id?`<div class="row action-group"><button class="btn" onclick="openGeneratePreviews([{type:'folder',id:'${f.folder_id}'}])">预览</button><button class="btn" onclick="resetFolderPreview('${f.folder_id}')">自动选图</button></div><label class="row folder-preview-policy"><input type="checkbox" ${(f.save_on_browse??f.save_previews)?'checked':''} onchange="setFolderSavePreview('${f.folder_id}',this)"><span>保留首次浏览的固定预览图</span></label>`:''}`);
}
document.addEventListener('pointerdown',e=>{const menu=document.getElementById('assetMoreMenu');if(menu&&!menu.contains(e.target))closeAssetMore({restoreFocus:false})},true);
document.addEventListener('scroll',e=>{const menu=document.getElementById('assetMoreMenu');if(menu&&!menu.contains(e.target))closeAssetMore({restoreFocus:false})},{capture:true,passive:true});
document.addEventListener('contextmenu',e=>{const card=e.target.closest('.cell[data-id],.project-card[data-project-asset]');if(!card||e.target.closest('input,textarea'))return;const project=card.dataset.projectAsset;openAssetMore(e,card.dataset.id||card.querySelector('[data-native-asset-id]')?.dataset.nativeAssetId,project?{projectKey:project,projectBrowse:!!PROJECT_BROWSE}:{})});
document.addEventListener('keydown',e=>{if(!e.ctrlKey||e.metaKey||e.altKey||e.target.closest('input,textarea,select,[contenteditable="true"]')||document.querySelector('[role="dialog"][aria-hidden="false"]'))return;if(!['fs','search','featured','projects'].includes(typeof VIEW==='undefined'?'':VIEW))return;if(['+','=','-','_'].includes(e.key)){e.preventDefault();e.stopImmediatePropagation();setThumbnailSize(thumbnailSize()+(['-','_'].includes(e.key)?-20:20))}},true);
document.addEventListener('DOMContentLoaded',()=>setThumbnailSize(thumbnailSize()));
window.addEventListener('miying-native-drag-gesture',event=>{if(event.detail?.held&&typeof cardScrubStop==='function')cardScrubStop()});
window.addEventListener('miying-preview-changed',event=>{const row=event.detail;if(!row?.asset_id)return;for(const a of [...(typeof shownA==='undefined'?[]:shownA),...(typeof PROJECT_ITEMS==='undefined'?[]:PROJECT_ITEMS),...(typeof PROJECT_BROWSE==='undefined'?[]:PROJECT_BROWSE?.items||[])])if(a.asset_id===row.asset_id)Object.assign(a,row);if(window._DETAIL?.asset_id===row.asset_id)Object.assign(window._DETAIL,row)});
window.addEventListener('miying-preview-metadata',event=>{const row=event.detail;if(!row?.asset_id||!row.duration)return;for(const a of [...shownA,...(typeof PROJECT_ITEMS==='undefined'?[]:PROJECT_ITEMS)])if(a.asset_id===row.asset_id)a.duration=row.duration;document.querySelectorAll(`[data-duration-id="${CSS.escape(row.asset_id)}"]`).forEach(el=>el.textContent=lbFmt(row.duration))});
window.addEventListener('storage',event=>{if(event.key==='miying_thumbnail_size'){const size=thumbnailSize();document.documentElement.style.setProperty('--asset-card-width',size+'px');document.querySelectorAll('[data-thumbnail-size]').forEach(el=>el.value=size)}});
