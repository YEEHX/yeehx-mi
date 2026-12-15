/* Local image specification tool. Native drag paths never inferred from filenames. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const api = '/api/reference-spec';
  const state = {paths: [], assetIds: [], folder: '', format: 'JPEG', preflight: null, job: null, page: 0, sequence: 0, controller: null, polling: null, busy: false, rows: [], rowKey: ''};
  const estimate = {session:(crypto.randomUUID?.() || 'estimate-'+Date.now()+'-'+Math.random().toString(36).slice(2)), revision:0, activeRevision:null, controller:null, timer:null, polling:null, cursor:0, items:new Map()};
  const megabytes = bytes => (bytes/1000000).toFixed(2)+' MB';
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const dimension = a => (a || []).join(' × ');
  const labels = {ready:'可导出', pending:'等待继续', running:'处理中', done:'已完成', failed:'失败', cancelled:'已停止'};
  async function request(path, body, signal) {
    const response = await fetch(api + path, {method: body === undefined ? 'GET' : 'POST', headers: body === undefined ? {} : {'Content-Type':'application/json'}, body: body === undefined ? undefined : JSON.stringify(body), signal});
    if (path === '/presets' && response.status === 404) throw new Error('当前运行的觅影服务尚未载入新功能，请关闭并重新启动觅影后再打开此工具');
    let data;
    try { data = await response.json(); } catch { throw new Error('服务响应异常，请确认觅影服务仍在运行'); }
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '参数有误，请检查输入');
    return data;
  }
  function status(message, error=false) { $('status').textContent = message; $('status').classList.toggle('error', error); }
  function config() {
    return {max_long_edge: Number($('maxLongEdge').value), min_short_edge: Number($('minShortEdge').value), max_bytes: Math.floor(Number($('maxMB').value)*1000000), min_ratio:Number($('minRatio').value), max_ratio:Number($('maxRatio').value), pad_min_ratio:Number($('padMinRatio').value), pad_max_ratio:Number($('padMaxRatio').value), format:state.format, jpeg_quality:Number($('jpegQuality').value), padding:$('padding').value, strip_private_metadata:$('privacy').checked};
  }
  function updatePresetSummary() {
    const cfg=config();
    $('presetSummary').innerHTML=`长边 ≤${esc(cfg.max_long_edge)} px · 严格小于 ${esc($('maxMB').value)} MB<br>宽高比 ${esc(cfg.min_ratio)}–${esc(cfg.max_ratio)}`;
  }
  function restoreConfig(doc) {
    const cfg=doc.config;
    for(const[id,key]of [['maxLongEdge','max_long_edge'],['minShortEdge','min_short_edge'],['jpegQuality','jpeg_quality'],['minRatio','min_ratio'],['maxRatio','max_ratio'],['padMinRatio','pad_min_ratio'],['padMaxRatio','pad_max_ratio']])$(id).value=cfg[key];
    $('maxMB').value=cfg.max_bytes/1000000;$('padding').value=cfg.padding;$('privacy').checked=cfg.strip_private_metadata;$('outputDir').value=doc.output_dir||'';
    format(cfg.format);
  }
  function hasInputs() { return state.paths.length || state.assetIds.length || state.folder; }
  function active() { return !!state.job && ['pending','running','paused','cancelling'].includes(state.job.task?.status); }
  function updateControls() {
    const running = active();
    $('exportButton').disabled = state.busy || running || !!state.job || !state.preflight?.valid || state.configValid===false;
    $('exportButton').textContent = running ? '正在导出…' : state.job ? '本批已处理' : '导出副本';
    $('clearFiles').disabled = state.busy || running || !hasInputs() && !state.job;
    $('stopButton').hidden = !running;
    $('stopButton').disabled = state.job?.task?.status === 'cancelling';
    $('stopButton').textContent = state.job?.task?.status === 'cancelling' ? '正在停止…' : '停止';
    $('resumeButton').hidden = !state.job || !['cancelled','failed','partial','paused'].includes(state.job.task?.status);
    $('jobDetails').hidden = !state.job;
    $('estimatePanel').hidden = !!state.job || !state.preflight;
    $('estimateAll').disabled = state.busy || running || !!state.job;
    document.querySelectorAll('.recipe input,.recipe select,.format-switch button,#chooseFiles,#chooseFolder,#chooseOutput,#resetOutput,#recursive,#excludeGenerated').forEach(el => { el.disabled = running || state.busy || !!state.job; });
    $('folderOptions').hidden = !state.folder;
    $('folderPath').textContent = state.folder;
    $('jpegQuality').disabled ||= state.format === 'PNG';
    $('qualityControl').hidden = state.format === 'PNG';
  }
  function renderRows(rows) {
    state.rows = rows;
    const visible=rows.slice(state.page*100,(state.page+1)*100);
    const key = JSON.stringify([visible, state.page, rows.length, visible.map(row=>estimate.items.get(row.item_key))]);
    if (key === state.rowKey) return;
    state.rowKey = key;
    $('fileCount').textContent = rows.length;
    $('emptyState').hidden = !!rows.length;
    $('resultsWrap').hidden = !rows.length;
    $('pagination').hidden = rows.length <= 100;
    const pages = Math.max(1, Math.ceil(rows.length/100));
    state.page = Math.min(state.page, pages - 1);
    $('pageLabel').textContent = `${state.page + 1} / ${pages}`;
    $('previousPage').disabled = state.page === 0;
    $('nextPage').disabled = state.page >= pages-1;
    $('rows').innerHTML = rows.slice(state.page * 100, (state.page + 1)*100).map(row => {
      const estimated = estimate.items.get(row.item_key);
      if(estimated?.status==='ready' && !state.job)row={...row,...estimated};
      const pad = row.padding || {};
      const parts = [['left','左'],['right','右'],['top','上'],['bottom','下']].filter(([key]) => pad[key]).map(([key,name]) => `${name} ${pad[key]}px`);
      const note = row.error || (row.status === 'done' ? `${row.format} · 实际 ${megabytes(row.file_size)}${row.png_readback_check ? ' · PNG 回读通过' : ''}` : estimated?.status==='ready' ? `预估约 ${megabytes(estimated.estimated_bytes)}` : estimated?.status==='failed' ? `估算失败：${estimated.error}` : row.phase || '');
      return `<tr><td><span class="file-name">${esc(row.name)}</span><span class="file-path" title="${esc(row.source_path)}">${esc(row.source_path)}</span></td><td><span class="size-line">${esc(dimension(row.original_size))}</span>${row.new_size ? `<span class="row-note">→ ${esc(dimension(row.new_size))}</span>` : ''}<span class="row-note">${esc(parts.join(' / ') || (row.new_size ? '无需补边' : ''))}${row.padding_color ? ' · '+esc(row.padding_color) : ''}</span></td><td><span class="row-state ${esc(row.status)}">${esc(labels[row.status] || row.status)}</span><span class="row-note" title="${esc((row.warnings || []).join('\n'))}">${esc(note)}</span></td><td>${row.output_path ? `<button class="icon-button reveal-button" data-reveal="${esc(row.item_key)}" title="在访达中显示" aria-label="在访达中显示 ${esc(row.name)}">↗</button>` : ''}</td></tr>`;
    }).join('');
    $('rows').querySelectorAll('[data-reveal]').forEach(button => button.addEventListener('click', () => reveal({item_key:button.dataset.reveal})));
  }
  function clear() {
    cancelEstimate(true);
    state.sequence++; state.controller?.abort(); clearTimeout(state.polling);
    Object.assign(state, {paths:[], assetIds:[], folder:'', preflight:null, job:null, rows:[], page:0, busy:false});
    $('jobDetails').open=false; $('listNotice').textContent='';
    try { localStorage.removeItem('miying_reference_job'); } catch {}
    history.replaceState(null, '', location.pathname);
    renderRows([]); status('等待添加图片'); $('summary').textContent='先添加需要处理的图片'; $('progressText').textContent='原文件始终只读'; $('progress').hidden=true; updateControls();
  }
  async function preflight() {
    if (state.job || !hasInputs()) return;
    cancelEstimate(true);
    const sequence = ++state.sequence;
    state.controller?.abort(); state.controller = new AbortController();
    state.preflight = null; state.busy = true; updateControls(); status('正在预检图片、方向与输出位置…');
    try {
      const response = await request('/preflight', {paths:state.paths, asset_ids:state.assetIds, folder:state.folder, recursive:$('recursive').checked, exclude_generated:$('excludeGenerated').checked, output_dir:$('outputDir').value.trim(), config:config()}, state.controller.signal);
      if (sequence !== state.sequence) return;
      state.preflight = response; state.configValid=true; renderRows(response.rows);
      $('summary').textContent = `${response.valid} 张可以导出${response.total-response.valid ? ` · ${response.total-response.valid} 张需检查` : ''}`;
      $('progressText').textContent = '仅预检；点击导出后才会生成副本';
      status(response.total ? '预检完成。输出尺寸可能为满足体积限制进一步缩小。单张失败不影响其他图片。' : '这个文件夹中没有符合条件的图片。');
      if(response.total)beginEstimate('auto');
    } catch (error) { if (sequence === state.sequence && error.name !== 'AbortError') { status(error.message,true); $('summary').textContent='预检未通过，请检查设置'; } }
    finally { if (sequence === state.sequence) { state.busy = false; updateControls(); } }
  }
  function cancelEstimate(clearResults=false) {
    const activeRevision=estimate.activeRevision;
    estimate.revision++; estimate.activeRevision=null;
    estimate.controller?.abort(); clearTimeout(estimate.timer); clearTimeout(estimate.polling);
    if(activeRevision!==null)request('/estimate/'+estimate.session+'/cancel',{revision:activeRevision}).catch(()=>{});
    if(clearResults)estimate.items.clear();
    $('estimateStop').hidden=true;
  }
  function scheduleEstimate() {
    if(state.job || !state.preflight)return;
    cancelEstimate(true); state.configValid=false; updateControls();
    $('resultsWrap').classList.add('estimate-stale');
    $('estimateSummary').textContent='设置已变化，等待重新估算…';
    estimate.timer=setTimeout(()=>beginEstimate('auto'),400);
  }
  function showEstimate(doc) {
    for(const item of doc.updates)estimate.items.set(item.item_key,item);
    estimate.cursor=doc.cursor;
    const pending=['pending','running'].includes(doc.status);
    $('estimateSummary').textContent=`已估算 ${doc.estimated_count} / ${doc.total} 张${doc.estimated_count ? ' · 已估算合计约 '+megabytes(doc.estimated_bytes) : ''}${doc.failed_count ? ' · 估算失败 '+doc.failed_count+' 张' : ''}${pending ? ' · 计算中…' : doc.selected_count<doc.valid ? ' · 仅部分图片' : ''}`;
    $('estimateAll').hidden=doc.selected_count>=doc.valid;
    $('estimateStop').hidden=!pending;
    renderRows(state.preflight.rows);
    return pending || doc.has_more;
  }
  async function beginEstimate(scope) {
    if(state.job || !state.preflight)return;
    const revision=estimate.revision, preflightId=state.preflight.preflight_id;
    estimate.activeRevision=revision; estimate.cursor=0;
    estimate.controller=new AbortController();
    try {
      const doc=await request('/estimate',{preflight_id:preflightId,config:config(),session_id:estimate.session,revision,scope},estimate.controller.signal);
      if(revision!==estimate.revision || state.job || state.preflight?.preflight_id!==preflightId)return;
      const plan=new Map(doc.plan.map(row=>[row.item_key,row]));
      state.preflight.rows=state.preflight.rows.map(row=>({...row,...plan.get(row.item_key)}));
      state.preflight.valid=doc.valid; state.configValid=true;
      $('resultsWrap').classList.remove('estimate-stale');
      $('summary').textContent=`${doc.valid} 张可以导出${doc.total-doc.valid ? ' · '+(doc.total-doc.valid)+' 张需检查' : ''}`;
      if(showEstimate(doc))estimate.polling=setTimeout(()=>pollEstimate(revision),doc.has_more?0:500);
      updateControls();
    } catch(error) { if(revision===estimate.revision && error.name!=='AbortError'){$('estimateSummary').textContent=error.message;state.configValid=false;updateControls();} }
  }
  async function pollEstimate(revision) {
    if(revision!==estimate.revision || state.job)return;
    try {
      const doc=await request('/estimate/'+estimate.session+'?revision='+revision+'&cursor='+estimate.cursor,undefined,estimate.controller.signal);
      if(revision!==estimate.revision || state.job)return;
      if(showEstimate(doc))estimate.polling=setTimeout(()=>pollEstimate(revision),doc.has_more?0:500);
    } catch(error) { if(revision===estimate.revision && error.name!=='AbortError'){$('estimateSummary').textContent=error.message;$('estimateStop').hidden=true;} }
  }
  async function choose(kind, target=false) {
    try {
      const bridge = window.pywebview?.api;
      const method = kind === 'files' ? 'choose_files' : 'choose_folder';
      const response = bridge?.[method] ? await bridge[method]() : await request('/dialog/'+kind);
      if (kind === 'files') {
        const paths = Array.isArray(response) ? response : response.paths || [];
        if (paths.length) { state.paths=[...new Set([...state.paths,...paths])]; await preflight(); }
      } else {
        const path = typeof response === 'string' ? response : response.path;
        if (!path) return;
        if (target) $('outputDir').value=path;
        else {state.folder=path;await preflight();}
      }
    } catch (error) { status(error.message,true); }
  }
  async function acceptPaths(paths) {
    if (active() || state.job) return status('请先完成当前批次，再点击“新一批”添加图片。');
    const usable = (Array.isArray(paths) ? paths : []).filter(path=>typeof path==='string' && (/^\//.test(path) || /^[A-Za-z]:[\\/]/.test(path)));
    if (!usable.length) return status('没有取得原生完整路径，请使用“选择图片”。',true);
    state.paths=[...new Set([...state.paths,...usable])]; await preflight();
  }
  async function start() {
    if (!state.preflight?.valid || state.busy || state.job) return;
    state.busy=true; updateControls();
    cancelEstimate(true);
    try {
      const response=await request('/start',{preflight_id:state.preflight.preflight_id,config:config(),output_dir:$('outputDir').value.trim()});
      try { localStorage.setItem('miying_reference_job',response.job_id); } catch {}
      history.replaceState(null,'',location.pathname+'?job='+encodeURIComponent(response.job_id));
      await poll(response.job_id);
    } catch(error) { status(error.message,true); }
    finally { state.busy=false; updateControls(); }
  }
  async function poll(jobId) {
    clearTimeout(state.polling);
    try {
      const doc=await request('/job/'+encodeURIComponent(jobId));
      const changedJob=state.job?.job_id!==doc.job_id;
      state.job=doc;if(changedJob){cancelEstimate(true);restoreConfig(doc);$('listNotice').textContent='';$('jobDetails').open=false;}renderRows(doc.rows);
      const done=doc.rows.filter(r=>r.status==='done').length, failed=doc.rows.filter(r=>r.status==='failed').length;
      $('summary').textContent=`已导出 ${done} / ${doc.total} 张${failed ? ` · 失败 ${failed} 张` : ''}`;
      $('progressText').textContent=doc.task?.status==='cancelled' ? '已停止；完成的副本保留，可继续未完成项' : active() ? '原图只读 · 当前解码结束后可安全停止' : '成功的图片可在访达中查看，失败原因显示在对应图片下';
      $('progress').hidden=false; $('progress').value=doc.total ? (done+failed)/doc.total*100 : 0;
      status(active() ? '正在本地处理。关闭工具窗口后，可从工具入口返回当前任务。' : failed ? '本批处理已结束，部分图片失败。错误已逐项记录，其他副本正常保留。' : doc.task?.status==='cancelled' ? '本批已停止。' : '本批已完成；所有已输出图片的原文件 SHA-256 前后校验一致。');
      updateControls();
      if(active()) state.polling=setTimeout(()=>poll(jobId),1000);
    } catch(error) { status(error.message,true); state.polling=setTimeout(()=>poll(jobId),3000); }
  }
  async function reveal(payload) { try { await request('/job/'+state.job.job_id+'/reveal',payload); } catch(error) { status(error.message,true); } }
  async function exportList() {
    const jobId=state.job?.job_id;
    if(!jobId || $('exportList').disabled)return;
    $('exportList').disabled=true;
    try {
      const result=await request('/job/'+jobId+'/reveal',{csv:true});
      if(state.job?.job_id===jobId)$('listNotice').textContent=`处理清单已在访达中显示 · ${(result.size_bytes/1024).toFixed(1)} KB`;
    } catch(error) { if(state.job?.job_id===jobId)$('listNotice').textContent=error.message; }
    finally { $('exportList').disabled=false; }
  }
  function format(value) {
    state.format=value;
    ['JPEG','PNG'].forEach(key=>{ $('format'+key).classList.toggle('selected',key===value); $('format'+key).setAttribute('aria-pressed',String(key===value)); });
    $('qualityValue').value=$('jpegQuality').value;
    $('jpegQuality').setAttribute('aria-valuetext','JPG 质量 '+$('jpegQuality').value);
    $('longEdgePreset').value=['2048','3072','4096'].includes($('maxLongEdge').value)?$('maxLongEdge').value:'custom';
    $('encodingNote').textContent=value==='PNG' ? 'PNG 无损，体积取决于尺寸和画面内容。保存后回读验证主体像素。' : `JPG 质量 ${$('jpegQuality').value}。有损编码，主体像素检查在编码前完成。`;
    updatePresetSummary();
    scheduleEstimate();updateControls();
  }
  $('chooseFiles').addEventListener('click',()=>choose('files'));
  $('chooseFolder').addEventListener('click',()=>choose('folder'));
  $('chooseOutput').addEventListener('click',()=>choose('folder',true));
  $('resetOutput').addEventListener('click',()=>{ $('outputDir').value=''; });
  $('clearFiles').addEventListener('click',clear);
  $('exportButton').addEventListener('click',start);
  $('exportList').addEventListener('click',exportList);
  $('stopButton').addEventListener('click',async()=>{ try { await request('/job/'+state.job.job_id+'/cancel',{}); await poll(state.job.job_id); } catch(e) { status(e.message,true); } });
  $('resumeButton').addEventListener('click',async()=>{ try { await request('/job/'+state.job.job_id+'/resume',{}); await poll(state.job.job_id); } catch(e) { status(e.message,true); } });
  $('previousPage').addEventListener('click',()=>{state.page--;renderRows(state.rows);});
  $('nextPage').addEventListener('click',()=>{state.page++;renderRows(state.rows);});
  $('formatJPEG').addEventListener('click',()=>format('JPEG'));
  $('formatPNG').addEventListener('click',()=>format('PNG'));
  document.querySelectorAll('.recipe input:not(#jpegQuality):not(#outputDir),.recipe select:not(#longEdgePreset):not(#preset)').forEach(el=>el.addEventListener('change',()=>{if(el.closest('#advanced'))$('preset').value='custom';format(state.format);}));
  ['recursive','excludeGenerated'].forEach(id=>$(id).addEventListener('change',preflight));
  $('jpegQuality').addEventListener('input',()=>format(state.format));
  $('longEdgePreset').addEventListener('change',()=>{if($('longEdgePreset').value==='custom'){$('advanced').open=true;$('maxLongEdge').focus();return;}$('maxLongEdge').value=$('longEdgePreset').value;format(state.format);});
  $('estimateAll').addEventListener('click',()=>{cancelEstimate(true);beginEstimate('all');});
  $('estimateStop').addEventListener('click',()=>{cancelEstimate(false);state.configValid=true;updateControls();$('estimateSummary').textContent+=' · 已停止';});
  window.MiyingToolShell.init({themeButton:'themeToggle'});
  ['dragenter','dragover'].forEach(name=>$('dropZone').addEventListener(name,event=>{event.preventDefault();$('dropZone').classList.add('dragging');}));
  $('dropZone').addEventListener('dragleave',event=>{if(!$('dropZone').contains(event.relatedTarget))$('dropZone').classList.remove('dragging');});
  document.addEventListener('dragover',event=>event.preventDefault());
  document.addEventListener('drop',event=>{event.preventDefault();$('dropZone').classList.remove('dragging');if(!window.pywebview?.api)status('浏览器不会提供原文件完整路径。请用“选择图片”，或在觅影桌面工具窗口拖入。',true);});
  window.addEventListener('miying-native-drop',event=>acceptPaths(event.detail?.paths));
  function receiveAssets(event) {
    if(state.job)return status('当前批次已保留。请点击“新一批”后，再从素材库发送图片。');
    state.assetIds=[...new Set([...state.assetIds,...(event.detail?.asset_ids||[])])];preflight();
  }
  window.addEventListener('miying-reference-assets',receiveAssets);
  window.addEventListener('miying-assets',receiveAssets);
  window.addEventListener('miying-reference-job',event=>{
    const job=event.detail?.job_id;
    if(!job)return;
    if(active()&&state.job.job_id!==job)return status('当前批次仍在运行，完成后再打开另一批结果。');
    state.sequence++;state.controller?.abort();state.preflight=null;
    history.replaceState(null,'',location.pathname+'?job_id='+encodeURIComponent(job));
    try{localStorage.setItem('miying_reference_job',job);}catch{}
    poll(job);
  });
  window.addEventListener('pagehide',()=>{state.controller?.abort();clearTimeout(state.polling);if(estimate.activeRevision!==null)navigator.sendBeacon(api+'/estimate/'+estimate.session+'/cancel',new Blob([JSON.stringify({revision:estimate.activeRevision})],{type:'application/json'}));cancelEstimate(false);});
  $('dropZone').addEventListener('keydown',event=>{if(event.target===$('dropZone') && ['Enter',' '].includes(event.key)){event.preventDefault();choose('files');}});
  async function init() {
    try {
      const data=await request('/presets'); const preset=data.presets[0];
      $('sourceNote').textContent=`核验日期 ${preset.verified_at}。${preset.source_note} ${preset.caution}`;
      $('sourceLink').href=preset.source_url;
      $('preset').addEventListener('change',()=>{if($('preset').value==='seedance'){for(const[id,key]of [['maxLongEdge','max_long_edge'],['minShortEdge','min_short_edge'],['jpegQuality','jpeg_quality'],['minRatio','min_ratio'],['maxRatio','max_ratio'],['padMinRatio','pad_min_ratio'],['padMaxRatio','pad_max_ratio']])$(id).value=data.defaults[key];$('maxMB').value=data.defaults.max_bytes/1000000;format(state.format);}});
      const query=new URLSearchParams(location.search);state.assetIds=(query.get('asset_ids')||'').split(',').filter(Boolean);
      let job=query.get('job')||query.get('job_id');try{if(!job&&!state.assetIds.length)job=localStorage.getItem('miying_reference_job');}catch{}
      if(job) await poll(job); else if(state.assetIds.length)await preflight();
    }catch(error){status(error.message,true);}
    updateControls();
  }
  init();
})();
