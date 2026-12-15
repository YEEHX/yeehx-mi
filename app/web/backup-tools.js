/* Backup creation and staged restore use the server's validated preview token. */
window.BackupTools=(()=>{
 const summaryHTML=summary=>[['assets','素材记录'],['folders','文件夹'],['tags','标签'],['projects','项目']].filter(([key])=>summary?.[key]!=null).map(([key,label])=>`<span class="chip">${label} ${Number(summary[key])||0}</span>`).join(' ');
 function pendingHTML(pending){
  if(!pending)return '';
  return `<div class="field">${summaryHTML(pending.summary)}<p>${pending.status==='failed'?'恢复未执行：'+attr(pending.error||'验证失败')+'。当前资料库未被替换，请取消此安排后重新预览。':'已安排在下次停止并重新启动觅影时恢复。'}</p><button class="btn ghost" onclick="BackupTools.cancelPending()">取消恢复安排</button></div>`;
 }
 function open(){
  if(!can('can_settings'))return;
  if(!openDrawer('完整备份与恢复',`<div class="field"><b>创建完整备份包</b><p class="muted">包括素材库元数据、项目、非敏感设置、参考图与自定义 LUT。默认不含缩略图；不会复制原素材或保存模型密钥。</p><label>目标文件夹（留空使用觅影备份目录）</label><div class="export-target-row"><input id="bundleDestination" placeholder="可留空"><button class="btn" id="bundlePick">选择</button></div><label class="row"><input type="checkbox" id="bundleThumbs"><span>附带缩略图（占用更多空间）</span></label><label>保留最近 <input id="bundleRetain" type="number" min="1" max="20" value="3" style="width:72px"> 份同类备份</label><button class="btn red" id="bundleCreate">创建备份包</button><div id="bundleResult" class="muted" aria-live="polite"></div></div><div class="field"><b>从备份恢复</b><p class="muted">先验证备份并查看记录数量，再输入确认短语。恢复安排在下次重启时执行，运行中不会替换数据库。</p><label>本地 .sqlite 或 .zip 备份的完整路径</label><input id="restorePath" placeholder="粘贴本机备份文件的完整路径" style="width:100%"><button class="btn" id="restorePreview">验证并预览</button><div id="restoreSummary" aria-live="polite"></div></div>`,true))return;
  const seq=DETAIL_SEQ,alive=()=>seq===DETAIL_SEQ;
  document.getElementById('bundlePick').onclick=async()=>{const result=await jget('/api/dialog/export_folder');if(alive())document.getElementById('bundleDestination').value=result.path};
  document.getElementById('bundleCreate').onclick=async event=>{
   const button=event.currentTarget;button.disabled=true;button.textContent='正在创建备份…';const resultBox=document.getElementById('bundleResult');
   try{const destination=document.getElementById('bundleDestination').value.trim();const result=await jpost('/api/backup/bundle',{destination:destination||undefined,include_thumbnails:document.getElementById('bundleThumbs').checked,retain:Number(document.getElementById('bundleRetain').value)||3});if(!alive())return;resultBox.textContent='备份已创建：'+result.bundle.path+'（'+fmtSize(result.bundle.size)+'）';toast('完整备份包已创建','ok')}finally{if(button.isConnected){button.disabled=false;button.textContent='创建备份包'}}
  };
  document.getElementById('restorePreview').onclick=async event=>{
   const path=document.getElementById('restorePath').value.trim();if(!path)return toast('请填写备份文件路径');const button=event.currentTarget;button.disabled=true;const box=document.getElementById('restoreSummary');box.textContent='正在验证文件和数据库…';
   try{const result=await jpost('/api/backup/restore/preview',{path});if(!alive())return;box.innerHTML=`<div class="field"><p>已验证的备份<span class="path-value">${attr(path)}</span></p><p class="muted">恢复目标<span class="path-value">${attr(result.target_database||'当前资料库')}</span></p>${summaryHTML(result.summary)}<p class="muted">恢复会替换当前库记录、描述、标签、星级和项目；原素材保持原位。恢复后需重新填写模型密钥，局域网访问会关闭。${result.summary?.include_thumbnails?'此包包含缩略图。':''}</p><label>输入 YEEHX 确认安排下次重启恢复</label><input id="restorePhrase" autocomplete="off" placeholder="YEEHX"><button class="btn red" id="restoreStage">安排恢复</button></div>`;
    document.getElementById('restoreStage').onclick=async click=>{const phrase=document.getElementById('restorePhrase').value.trim();if(phrase!=='YEEHX')return toast('请输入 YEEHX 确认');const stageButton=click.currentTarget;stageButton.disabled=true;try{const staged=await jpost('/api/backup/restore/stage',{preview_id:result.preview_id,confirm:phrase});if(!alive())return;box.innerHTML='<div class="field">已安排恢复。请先停止觅影，再重新启动；下次启动时应用这份备份。<button class="btn ghost" id="restoreCancel">取消此次安排</button></div>';document.getElementById('restoreCancel').onclick=cancelPending;toast(staged.requires_restart?'已安排恢复，重启后生效':'恢复安排已保存','ok')}finally{if(stageButton.isConnected)stageButton.disabled=false}};
   }finally{if(button.isConnected)button.disabled=false}
  };
 }
 async function cancelPending(){await jpost('/api/backup/restore/stage',undefined,'DELETE');toast('已取消待恢复安排','ok');closeDrawer(true);if(VIEW==='settings')renderSettings()}
 return {open,cancelPending,summaryHTML,pendingHTML};
})();
