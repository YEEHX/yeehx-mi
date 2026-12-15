/* Source bytes stay in memory; the durable server job is the recoverable state. */
(function(root){
 'use strict';
 const $=id=>document.getElementById(id),KEY='miying_reference_search_job',state={file:null,preview:'',job:null,epoch:0,timer:null,requestId:'',busy:false};
 const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const duration=seconds=>{const n=Math.max(0,Math.round(Number(seconds)||0));return `${Math.floor(n/60)}:${String(n%60).padStart(2,'0')}`};
 const active=()=>state.busy||['pending','calling','queued','running','preparing'].includes(state.job?.status);
 function status(message,error=false){$('status').textContent=message;$('status').classList.toggle('error',error)}
 function remember(id){try{if(id){sessionStorage.setItem(KEY,id);localStorage.setItem(KEY,id)}else{sessionStorage.removeItem(KEY);localStorage.removeItem(KEY)}}catch{}}
 async function request(path,options={}){const response=await fetch('/api/media-tools/reference'+path,options);if(!response.ok){let message='请求失败';try{const error=await response.json();message=error.detail||error.error||message}catch{}const error=new Error(message);error.status=response.status;throw error}return response.json()}
 function controls(){const busy=active();for(const id of ['chooseImage','replaceImage','newSearch','querySearch'])$(id).disabled=busy;$('runSearch').disabled=busy||!state.file||!!state.job;$('runSearch').textContent=busy?'正在查找…':state.job?.status==='done'?'已完成识图':state.job?'请新建查找':'识图并查找';$('query').disabled=busy;if(state.file){const phase=state.job?({pending:'等待识图',calling:'正在识图',done:'已完成识图',failed:'查找未完成',cancelled:'查找已停止'}[state.job.status]||'正在处理'):state.busy?'正在提交':'尚未发送';$('fileInfo').textContent=(state.file.size/1024/1024).toFixed(2)+' MB · '+phase}}
 function releasePreview(){if(state.preview)URL.revokeObjectURL(state.preview);state.preview='';$('preview').removeAttribute('src')}
 let resultPreviews=null,resultReads=0;
 function releaseResultSession(session){if(session)fetch('/api/previews/release',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:session,purge:true}),keepalive:true}).catch(()=>{})}
 function clearResultFrame(record){
  record.visible=false;record.controller?.abort();releaseResultSession(record.session);record.session='';
  if(record.url)URL.revokeObjectURL(record.url);record.url='';record.img.removeAttribute('src');record.img.hidden=true;record.label.hidden=false;record.label.textContent='按需预览';
 }
 function releaseResults(){if(!resultPreviews)return;resultPreviews.disposed=true;resultPreviews.observer?.disconnect();resultPreviews.records.forEach(clearResultFrame);resultPreviews=null}
 function pumpResultPreviews(){
  const view=resultPreviews;if(!view||view.disposed)return;
  for(const record of view.records){
   if(resultReads>=2)break;if(!record.visible||record.loading||record.url||record.failed)continue;
   record.loading=true;resultReads++;record.controller=new AbortController();const signal=record.controller.signal,session='reference-'+crypto.randomUUID();record.session=session;
   record.label.textContent='正在读取画面…';
   (async()=>{try{
    const asset=record.asset,offline=['offline','missing'].includes(asset.source_state)&&asset.thumb;
    const preview=asset.preview_url||'/api/asset/'+encodeURIComponent(asset.asset_id)+'/preview';
    const url=offline?'/thumbs/'+encodeURIComponent(asset.thumb):(preview+(preview.includes('?')?'&':'?')+'px=640&session_id='+encodeURIComponent(session));
    const response=await fetch(url,{signal,cache:'no-store'});if(!response.ok){let message='当前格式暂时无法预览';try{message=(await response.json()).detail||message}catch{}throw new Error(message)}
    const blob=await response.blob();if(signal.aborted||view.disposed||!record.visible)return;
    record.url=URL.createObjectURL(blob);record.img.src=record.url;record.img.hidden=false;record.label.textContent=offline?'离线小图':'';record.label.hidden=!offline;
   }catch(error){if(!signal.aborted&&!view.disposed){record.failed=true;record.label.textContent=error.message||'无法读取预览'}}finally{
    record.loading=false;resultReads--;if(signal.aborted||view.disposed||!record.visible)releaseResultSession(session);pumpResultPreviews();
   }})();
  }
 }
 function observeResultPreviews(items){
  const view={disposed:false,records:[],observer:null};resultPreviews=view;
  $('resultGrid').querySelectorAll('[data-preview-index]').forEach(node=>{if(node.dataset.previewIndex===undefined)return;const index=Number(node.dataset.previewIndex),img=node.querySelector('img'),label=node.querySelector('[data-preview-status]');if(!img||!label)return;view.records.push({node,img,label,asset:items[index],visible:false,loading:false,url:'',failed:false,session:''})});
  if(root.IntersectionObserver){view.observer=new root.IntersectionObserver(entries=>{for(const entry of entries){const record=view.records.find(item=>item.node===entry.target);if(!record)continue;if(entry.isIntersecting){record.visible=true;record.failed=false}else clearResultFrame(record)}pumpResultPreviews()},{rootMargin:'0px'});view.records.forEach(record=>view.observer.observe(record.node))}
  else{view.records.forEach(record=>record.visible=true);pumpResultPreviews()}
 }
 function acceptFile(file){
  if(active())return status('当前图片仍在处理中，完成后再开始新的查找。');
  if(!file||!file.size||file.size>10*1024*1024||!['image/jpeg','image/png','image/webp'].includes(file.type))return status('请选择 10 MB 以内的 JPG、PNG 或 WebP 图片。',true);
  state.epoch++;clearTimeout(state.timer);releasePreview();releaseResults();state.file=file;state.job=null;state.requestId=crypto.randomUUID();remember('');
  state.preview=URL.createObjectURL(file);$('preview').src=state.preview;$('previewWrap').hidden=false;$('dropZone').hidden=true;$('fileName').textContent=file.name||'参考图片';$('fileInfo').textContent=(file.size/1024/1024).toFixed(2)+' MB · 尚未发送';$('searchResults').hidden=true;status('图片已就绪。点击“识图并查找”后才会发送。');controls();
 }
 async function acceptSource(payload){
  if(active())return status('当前查找尚未完成，请稍后添加图片。');const epoch=++state.epoch;status('正在读取参考图片…');
  try{const response=await fetch('/api/media-tools/reference/source',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});if(!response.ok){let error;try{error=await response.json()}catch{}throw new Error(error?.detail||'图片无法读取')}const blob=await response.blob();if(epoch!==state.epoch)return;acceptFile(new File([blob],payload.path?.split(/[\\/]/).pop()||'素材库图片',{type:blob.type}));}catch(error){if(epoch===state.epoch)status(error.message,true)}
 }
 function renderResult(result){
  releaseResults();
  const items=result.items||result.assets||[];$('searchResults').hidden=false;$('query').value=result.query||'';$('resultCount').textContent=`共 ${result.total??items.length} 条 · 显示 ${items.length} 条`;
  const interpretation=result.interpretation||{},privacy=interpretation.privacy||{};$('modelNote').textContent=interpretation.model?`识图模型：${interpretation.model}${interpretation.provider==='mock'?' · 模拟结果':''}${privacy.endpoint?' · '+(privacy.leaves_device?'服务 '+privacy.endpoint:'本机服务'):''}`:'';
  $('emptyResults').hidden=!!items.length;$('resultGrid').innerHTML=items.map((a,i)=>`<article class="result-card"><button class="result-image" type="button" data-open="${i}" data-preview-index="${i}" title="查看素材详情"><img alt="${esc(a.name||'素材预览')}" hidden><span data-preview-status>按需预览</span></button><div class="result-body"><button class="result-name" type="button" data-open="${i}" title="${esc(a.name||a.asset_id)}">${esc(a.name||a.asset_id)}</button><div class="result-meta">${a.duration?`<span>${duration(a.duration)}</span>`:''}${Number(a.score)>0?`<span class="card-rating-summary" title="${Number(a.score)} 星">★${Number(a.score)}</span>`:''}<details class="tool-menu"><summary aria-label="更多：${esc(a.name||a.asset_id)}" title="更多"><svg class="tool-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/></svg></summary><div class="tool-menu-content"><button class="button subtle" type="button" data-open="${i}">查看详情</button>${a.match_reason?`<p>${esc(a.match_reason)}</p>`:''}</div></details></div></div></article>`).join('');
  observeResultPreviews(items);
  $('resultGrid').querySelectorAll('[data-open]').forEach(button=>button.addEventListener('click',async()=>{try{await MiyingToolShell.openAsset(items[Number(button.dataset.open)].asset_id)}catch(error){status(error.message,true)}}));
 }
 async function poll(jobId,epoch=state.epoch){
  clearTimeout(state.timer);
  try{const doc=await request('/jobs/'+encodeURIComponent(jobId));if(epoch!==state.epoch)return;state.job=doc;remember(jobId);
   if(doc.result)renderResult(doc.result);
   if(['failed','cancelled'].includes(doc.status))status(doc.error||'查找未完成，可以重新开始。',true);
   else if(doc.status==='done'||doc.status==='completed'){status(doc.result?.semantic_degraded?'图片已识别，结果使用关键词检索。':'查找完成。结果已保留，打开素材不会清空列表。');if(state.file)$('fileInfo').textContent=(state.file.size/1024/1024).toFixed(2)+' MB · 已完成识图';}
   else{status('正在识别图片并检索素材… 关闭窗口后任务仍会继续。');state.timer=setTimeout(()=>poll(jobId,epoch),1000)}
   controls();
  }catch(error){if(epoch!==state.epoch)return;status('暂时无法读取任务：'+error.message,true);if(error.status===404||error.status===400){state.job=null;remember('');controls()}else state.timer=setTimeout(()=>poll(jobId,epoch),3000)}
 }
 async function run(){
  if(!state.file||active()||state.job)return;state.busy=true;controls();status('正在提交查找…');const epoch=state.epoch;
  try{const doc=await request('/jobs?limit=24&request_id='+encodeURIComponent(state.requestId),{method:'POST',headers:{'Content-Type':state.file.type},body:state.file});if(epoch!==state.epoch)return;state.job={job_id:doc.job_id,status:'pending'};remember(doc.job_id);await poll(doc.job_id,epoch)}catch(error){if(epoch===state.epoch)status(error.message,true)}finally{state.busy=false;controls()}
 }
 async function rerun(event){
  event.preventDefault();const query=$('query').value.trim();if(active()||!state.job?.job_id||!query)return;
  state.busy=true;controls();const epoch=state.epoch;status('正在按关键词重新查找…');
  try{const result=await request('/jobs/'+encodeURIComponent(state.job.job_id)+'/query',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query,limit:24})});if(epoch!==state.epoch)return;const data=result.result||result;state.job.result=data;renderResult(data);status('已更新结果，本次没有再次识别图片。')}catch(error){if(epoch===state.epoch)status(error.message,true)}finally{state.busy=false;controls()}
 }
 function reset(){if(active())return;state.epoch++;clearTimeout(state.timer);releasePreview();releaseResults();state.file=null;state.job=null;state.requestId='';remember('');$('imageFile').value='';$('previewWrap').hidden=true;$('dropZone').hidden=false;$('searchResults').hidden=true;status('选择图片后再开始。');controls()}
 function receiveJob(id){if(!id)return;if(active()&&state.job?.job_id!==id)return status('当前查找正在运行，完成后再打开另一条记录。');state.epoch++;state.job={job_id:id,status:'pending'};controls();poll(id,state.epoch)}
 MiyingToolShell.init({thumbnails:true});$('chooseImage').addEventListener('click',()=>$('imageFile').click());$('replaceImage').addEventListener('click',()=>$('imageFile').click());$('imageFile').addEventListener('change',()=>acceptFile($('imageFile').files[0]));$('runSearch').addEventListener('click',run);$('queryForm').addEventListener('submit',rerun);$('newSearch').addEventListener('click',reset);
 ['dragenter','dragover'].forEach(name=>$('dropZone').addEventListener(name,event=>{event.preventDefault();$('dropZone').classList.add('dragging')}));$('dropZone').addEventListener('dragleave',()=>$('dropZone').classList.remove('dragging'));
 document.addEventListener('dragover',event=>event.preventDefault());document.addEventListener('drop',event=>{event.preventDefault();$('dropZone').classList.remove('dragging');if(root.pywebview?.api)return;const files=event.dataTransfer?.files;if(files?.length)acceptFile(files[0])});
 root.addEventListener('miying-native-drop',event=>{const path=event.detail?.paths?.[0];if(path)acceptSource({path})});
 for(const name of ['miying-assets','miying-reference-assets'])root.addEventListener(name,event=>{const asset_id=event.detail?.asset_ids?.[0];if(asset_id)acceptSource({asset_id})});
 root.addEventListener('miying-reference-job',event=>receiveJob(event.detail?.job_id));root.addEventListener('miying-tool-job',event=>receiveJob(event.detail?.job_id));
 root.addEventListener('beforeunload',()=>{clearTimeout(state.timer);releasePreview();releaseResults()});
 const query=new URLSearchParams(location.search),asset=query.get('asset_id')||query.get('asset_ids')?.split(',')[0];let job=query.get('job_id');try{job ||= sessionStorage.getItem(KEY)||localStorage.getItem(KEY)}catch{}
 if(query.get('job_id'))receiveJob(job);else if(asset)acceptSource({asset_id:asset});else if(job)receiveJob(job);
})(window);
