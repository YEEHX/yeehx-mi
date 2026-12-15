/* Timecode selections are metadata only; exporting creates source references. */
window.ClipTools=(()=>{
  let sequence=0;
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const stamp=s=>{const n=Math.max(0,Number(s)||0);return `${Math.floor(n/60)}:${(n%60).toFixed(2).padStart(5,'0')}`};
  async function open(aid='',{clipId='',projectId=''}={}){
    const seq=++sequence,drawerSeq=DETAIL_SEQ,requestOptions={signal:drawerSignal()};
    let r,projects,data;
    try{[r,projects,data]=await Promise.all([
      jget('/api/clips',{...(aid?{asset_id:aid}:{}),...(projectId?{project_id:projectId}:{})},true,requestOptions),jget('/api/projects',null,true,requestOptions),aid?jget('/api/asset/'+aid,null,true,requestOptions):Promise.resolve(null)
    ])}catch(error){if(error.name!=='AbortError')toast('片段工具读取失败：'+error.message,'err');return;}
    if(seq!==sequence||drawerSeq!==DETAIL_SEQ)return;
    const duration=Number(data?.facts?.duration)||30;
    let editing='';const selectedClips=new Set();
    const editable=can('can_write'),exportable=can('can_export');
    const options=(projects.projects||[]).map(p=>`<option value="${esc(p.project_id)}">${esc(p.name)}</option>`).join('');
    let h='<p class="muted">保存范围、备注和目标项目；片段与整素材共同出现在项目的已选清单中，不裁切原片。</p>';
    if(aid&&editable)h+=`<video id="clipVideo" controls preload="metadata" style="width:100%;max-height:260px" src="/api/asset/${encodeURIComponent(aid)}/media"></video>
      <div class="field"><label for="clipTitle">片段名称</label><input id="clipTitle" data-draft maxlength="120" value="${esc(data?.name||'')} · 片段"></div>
      <div class="row"><label>入点（秒）<input id="clipIn" data-draft type="number" min="0" step="0.01" value="0"></label><button class="btn" id="clipTakeIn">取当前时间</button></div>
      <div class="row"><label>出点（秒）<input id="clipOut" data-draft type="number" min="0" step="0.01" value="${Math.min(duration,30)}"></label><button class="btn" id="clipTakeOut">取当前时间</button></div>
      <div class="field"><label>保存到<select id="clipProject" data-draft><option value="">此素材详情（尚未归入项目）</option>${options}</select></label></div>
      <div class="field"><label>用途 / 时间码备注<textarea id="clipNote" data-draft maxlength="10000"></textarea></label></div>
      <div class="row"><button class="btn red" id="clipSave">保存片段</button><button class="btn" id="clipNew">新建另一个片段</button></div>`;
    h+=`<div id="clipSavedTarget" role="status"></div><div class="sec"><label>此素材的片段<input id="clipQuery" placeholder="片段名称或备注"></label></div><div id="clipList"></div>`;
    if(exportable)h+=`<div class="row" id="clipExportActions" hidden><button class="btn" id="clipJson">导出清单</button><button class="btn" id="clipXml">送到 Final Cut</button><span class="muted" id="clipExportCount" role="status"></span></div>`;
    if(!openDrawer(aid?'片段与时间码':'查找已选片段','<section id="clipPanel">'+h+'</section>',true))return;
    const panel=document.getElementById('clipPanel'),version=DETAIL_SEQ,alive=()=>panel.isConnected&&version===DETAIL_SEQ;
    const allRows=r.clips||[];
    const choose=row=>{
      if(!row||!editable||!alive())return;
      if(!aid)return open(row.asset_id,{clipId:row.clip_id,projectId});
      if(!UI_STATE.confirmDiscard(document.getElementById('drawer')))return;
      editing=row.clip_id;document.getElementById('clipTitle').value=row.title;
      document.getElementById('clipIn').value=row.in_seconds;document.getElementById('clipOut').value=row.out_seconds;
      document.getElementById('clipNote').value=row.note;document.getElementById('clipProject').value=row.project_id||'';
      document.getElementById('clipSave').textContent='保存修改';document.getElementById('clipTitle').focus();markDrawerClean();
    };
    const render=rows=>{
      const box=document.getElementById('clipList');if(!box)return;
      box.innerHTML=rows.length?rows.map(c=>`<div class="sec" data-clip="${esc(c.clip_id)}"><label><input type="checkbox" data-export-clip="${esc(c.clip_id)}" ${selectedClips.has(c.clip_id)?'checked':''} ${c.removed?'disabled':''}> ${esc(c.title)}</label><div>${stamp(c.in_seconds)} → ${stamp(c.out_seconds)} · ${esc(c.name)}</div>${c.note?`<p>${esc(c.note)}</p>`:''}${c.stale?'<p style="color:#e9a23b">原文件已变化，请重新确认时间范围后导出。</p>':''}${editable?`<details class="workspace-menu"><summary class="btn icon-btn" aria-label="更多：${esc(c.title)}" title="更多">${MiyingActions.icon('more')}</summary><div class="menu-body"><button class="btn" data-edit>编辑片段</button><button class="btn menu-danger" data-remove>移除片段</button></div></details>`:''}</div>`).join(''):'<p class="muted">暂无片段。保存后可按名称和备注查找。</p>';
      const syncSelected=()=>{const group=document.getElementById('clipExportActions');if(group)group.hidden=!selectedClips.size;const count=document.getElementById('clipExportCount');if(count)count.textContent='已选 '+selectedClips.size+' 个片段'};
      box.querySelectorAll('[data-export-clip]').forEach(input=>input.addEventListener('change',()=>{input.checked?selectedClips.add(input.dataset.exportClip):selectedClips.delete(input.dataset.exportClip);syncSelected()}));syncSelected();
      box.querySelectorAll('[data-edit]').forEach(button=>button.onclick=()=>choose(rows.find(c=>c.clip_id===button.closest('[data-clip]').dataset.clip)));
      box.querySelectorAll('[data-remove]').forEach(button=>{
        const row=rows.find(c=>c.clip_id===button.closest('[data-clip]').dataset.clip);
        button.textContent=row.removed?'撤销移除':'移除片段';
        const edit=button.parentElement.querySelector('[data-edit]');if(edit)edit.disabled=!!row.removed;
        button.onclick=async()=>{
          button.disabled=true;
          try{await jpost('/api/clips/'+row.clip_id+'/remove',{undo:!!row.removed});
            if(!alive())return;row.removed=!row.removed;if(row.removed)selectedClips.delete(row.clip_id);renderFiltered();
          }catch(e){toast(e.message||'操作失败')}finally{if(button.isConnected)button.disabled=false}
        };
      });
    };
    const renderFiltered=()=>{if(!alive())return;const q=document.getElementById('clipQuery').value.trim().toLowerCase();render(allRows.filter(c=>(c.title+' '+c.note).toLowerCase().includes(q)))};
    renderFiltered();
    document.getElementById('clipQuery').oninput=renderFiltered;
    if(clipId)choose(allRows.find(c=>c.clip_id===clipId));
    if(aid&&editable){
      if(projectId&&!clipId){document.getElementById('clipProject').value=projectId;markDrawerClean()}
      document.getElementById('clipNew').onclick=()=>{
        if(!UI_STATE.confirmDiscard(document.getElementById('drawer')))return;
        editing='';document.getElementById('clipTitle').value=(data?.name||'')+' · 片段';
        document.getElementById('clipIn').value=0;document.getElementById('clipOut').value=Math.min(duration,30);
        document.getElementById('clipNote').value='';document.getElementById('clipProject').value=projectId;
        document.getElementById('clipSave').textContent='保存片段';markDrawerClean();document.getElementById('clipTitle').focus();
      };
      const video=document.getElementById('clipVideo');
      const observer=new MutationObserver(()=>{if(!document.getElementById('drawer').classList.contains('on')||!video.isConnected){disposeVideo(video);observer.disconnect()}});
      observer.observe(document.getElementById('drawer'),{attributes:true,attributeFilter:['class'],childList:true,subtree:true});
      document.getElementById('clipTakeIn').onclick=()=>{document.getElementById('clipIn').value=video.currentTime.toFixed(2)};
      document.getElementById('clipTakeOut').onclick=()=>{document.getElementById('clipOut').value=video.currentTime.toFixed(2)};
      document.getElementById('clipSave').onclick=async e=>{
        const button=e.currentTarget;
        const disabled=[...panel.querySelectorAll('input,textarea,select,button')].map(el=>[el,el.disabled]);
        disabled.forEach(([el])=>el.disabled=true);
        try{const result=await jpost('/api/clips',{asset_id:aid,clip_id:editing||null,title:document.getElementById('clipTitle').value,
          in_seconds:Number(document.getElementById('clipIn').value),out_seconds:Number(document.getElementById('clipOut').value),
          note:document.getElementById('clipNote').value,project_id:document.getElementById('clipProject').value||null});
          if(!alive())return;
          editing=result.clip.clip_id;const at=allRows.findIndex(row=>row.clip_id===editing);
          const saved={...result.clip,name:data?.name||result.clip.name};if(at<0)allRows.unshift(saved);else allRows[at]=saved;
          const target=projects.projects.find(p=>p.project_id===saved.project_id);
          document.getElementById('clipSavedTarget').innerHTML=target?`<p>已保存到「${esc(target.name)}」的已选清单。</p><button class="btn" id="clipOpenTarget">查看项目已选清单</button>`:'<p>已保存到此素材的详情；再次打开素材的片段工具即可找回。</p>';
          document.getElementById('clipOpenTarget')?.addEventListener('click',()=>projectOpen(saved.project_id));
          window.dispatchEvent(new CustomEvent('miying-clip-saved',{detail:saved}));
          toast(target?`片段已保存到「${target.name}」`:'片段已保存到素材详情','ok');button.textContent='保存修改';markDrawerClean();renderFiltered();
        }catch(err){toast(err.message||'保存失败')}finally{disabled.forEach(([el,wasDisabled])=>{if(el.isConnected)el.disabled=wasDisabled})}
      };
    }
    if(exportable)for(const [id,format]of [['clipJson','json'],['clipXml','fcpxml']])document.getElementById(id).onclick=async()=>{
      const clip_ids=allRows.filter(row=>selectedClips.has(row.clip_id)&&!row.removed).map(row=>row.clip_id);
      if(!clip_ids.length)return toast('请先选择要导出的片段','err');
      const url='/api/clips/export?'+new URLSearchParams({asset_id:aid,project_id:projectId,format,clip_ids:clip_ids.join(',')});
      const response=await fetch(url);if(!response.ok){const error=await response.json();return toast(error.detail||'导出失败')}
      const blob=URL.createObjectURL(await response.blob()),link=document.createElement('a');link.href=blob;link.download='miying-clips.'+format;link.click();setTimeout(()=>URL.revokeObjectURL(blob),1000);
    };
  }
  return {open,openLibrary:(projectId='')=>open('',{projectId})};
})();
