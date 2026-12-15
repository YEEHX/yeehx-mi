/* Real-file dragging owns the image gesture; project sorting owns its handle. */
(function(root){
  'use strict';
  const prepared=new Map(),visible=new Set(),observed=new Set();
  const MAX_PREPARED=64,MAX_WARMING=3;
  let gesture=null,pointerHeld=false,suppressedClick=null,refreshTimer=null,warmTimer=null;
  let visibilityObserver=null,mutationObserver=null,warming=0,warmQueue=[];
  const bridge=()=>root.pywebview?.api;
  const clean=ids=>[...new Set((ids||[]).filter(id=>typeof id==='string'&&id))];
  const keyFor=ids=>JSON.stringify(clean(ids).slice().sort());
  const excluded='button,input,select,a,video[controls],[data-project-sort-handle],.project-sort-handle';
  function payload(element){
    const project=element?.closest('[data-project-asset]');
    if(project&&typeof projectDragPayload==='function')return projectDragPayload(project.dataset.projectAsset);
    const aid=element?.dataset.nativeAssetId;
    return {assetIds:aid?(typeof selA!=='undefined'&&selA.has(aid)?[...selA]:[aid]):[],selectionCount:0,clipCount:0};
  }
  function report(message,error=false){if(typeof toast==='function')toast(message,error?'err':'ok')}
  function state(element,text){if(element)element.dataset.nativeDragState=text}
  function held(value,element,ids=[]){
    pointerHeld=value;
    if(element){if(value)element.dataset.nativeDragHeld='1';else delete element.dataset.nativeDragHeld}
    // Stop pending seeks as well as the playing hover preview before moving files.
    if(value&&typeof cardScrubStop==='function')cardScrubStop();
    if(root.dispatchEvent&&typeof root.CustomEvent==='function')root.dispatchEvent(new root.CustomEvent('miying-native-drag-gesture',{detail:{held:value,assetIds:ids}}));
  }
  function trimPrepared(){
    for(const [key,record] of prepared){
      if(prepared.size<=MAX_PREPARED)break;
      if(key!==gesture?.key&&!record.pending)prepared.delete(key);
    }
  }
  function prepare(ids,element){
    ids=clean(ids);if(!ids.length||!bridge()?.prepare_asset_drag)return Promise.resolve(null);
    const key=keyFor(ids),existing=prepared.get(key);
    if(existing&&(existing.pending||existing.expires>Date.now())){
      state(element,existing.result?`可拖出 ${existing.result.count} 个文件`:(existing.error||'正在准备文件'));
      return existing.promise;
    }
    const record={expires:0,result:null,error:'',pending:true,promise:null};
    let request;
    try{request=bridge().prepare_asset_drag(ids)}catch(error){request=Promise.reject(error)}
    record.promise=Promise.resolve(request).then(result=>{
      if(!result?.token||!result.count)throw new Error('未能准备原文件');
      record.result=result;record.pending=false;
      record.expires=Date.now()+Math.max(1000,(Number(result.expires_in)||90)*1000-15000);
      state(element,`可拖出 ${result.count} 个文件`);trimPrepared();return result;
    }).catch(error=>{
      record.error=String(error);record.pending=false;record.expires=Date.now()+5000;
      state(element,record.error);trimPrepared();return null;
    });
    prepared.set(key,record);trimPrepared();state(element,'正在准备文件');return record.promise;
  }
  function pumpWarmQueue(){
    if(!bridge()?.prepare_asset_drag)return;
    while(warming<MAX_WARMING&&warmQueue.length){
      const element=warmQueue.shift();
      if(!element.isConnected||!visible.has(element))continue;
      const data=payload(element);if(!data.assetIds?.length)continue;
      const key=keyFor(data.assetIds),record=prepared.get(key);
      if(record?.result&&!record.pending&&record.expires<Date.now()+20000&&gesture?.key!==key)prepared.delete(key);
      warming++;
      prepare(data.assetIds,element).finally(()=>{warming--;pumpWarmQueue()});
    }
  }
  function warmVisible(){
    warmQueue=[...visible].filter(element=>element.isConnected).slice(0,MAX_PREPARED);
    pumpWarmQueue();
  }
  function observeCards(){
    if(!bridge()?.prepare_asset_drag)return;
    for(const element of observed){
      if(!element.isConnected){visibilityObserver?.unobserve(element);observed.delete(element);visible.delete(element)}
    }
    for(const element of document.querySelectorAll('[data-native-asset-id]')){
      element.querySelectorAll('img').forEach(img=>img.draggable=false);
      if(observed.has(element))continue;
      observed.add(element);
      if(visibilityObserver)visibilityObserver.observe(element);
      else if(element.getBoundingClientRect){
        const rect=element.getBoundingClientRect();
        if(rect.bottom>0&&rect.top<root.innerHeight&&rect.right>0&&rect.left<root.innerWidth)visible.add(element);
      }
    }
    warmVisible();
  }
  function scheduleObserve(){clearTimeout(warmTimer);warmTimer=setTimeout(observeCards,40)}
  function startWarmup(){
    if(!bridge()?.prepare_asset_drag)return;
    if(!visibilityObserver&&typeof root.IntersectionObserver==='function'){
      visibilityObserver=new root.IntersectionObserver(entries=>{
        for(const entry of entries){if(entry.isIntersecting)visible.add(entry.target);else visible.delete(entry.target)}
        warmVisible();
      },{rootMargin:'80px'});
    }
    if(!mutationObserver&&typeof root.MutationObserver==='function'&&document.documentElement){
      mutationObserver=new root.MutationObserver(scheduleObserve);
      mutationObserver.observe(document.documentElement,{childList:true,subtree:true});
    }
    scheduleObserve();selectionChanged();
    // The desktop bridge may arrive during the very first press. Continue that
    // same held gesture, never require a second drag to initialize it.
    if(gesture?.moved&&gesture.phase==='unavailable'&&pointerHeld)beginDrag(gesture);
  }
  function selectionChanged(){
    clearTimeout(refreshTimer);refreshTimer=setTimeout(()=>{
      const data=typeof VIEW!=='undefined'&&VIEW==='projects'&&typeof projectDragPayload==='function'?projectDragPayload():{assetIds:typeof selA!=='undefined'?[...selA]:[]};
      if(data.assetIds?.length)prepare(data.assetIds);
      warmVisible();
    },0);
  }
  function releaseCapture(g){
    if(g?.pointerId===undefined)return;
    try{g.element?.releasePointerCapture?.(g.pointerId)}catch{}
  }
  function samePointer(event,g){return event.pointerId===undefined||g.pointerId===undefined||event.pointerId===g.pointerId}
  function movedFromStart(event,g){return Math.hypot(event.clientX-g.x,event.clientY-g.y)>=6}
  function suppressClick(g){suppressedClick={pointerId:g.pointerId,expires:Date.now()+1000}}
  function markMoved(g){
    g.moved=true;suppressClick(g);
    // A stationary press must retain normal hit testing for titles and other
    // controls. Capture only once this gesture is actually a drag.
    try{g.element?.setPointerCapture?.(g.pointerId)}catch{}
  }
  function cancel(){
    const g=gesture;gesture=null;
    if(g){
      clearTimeout(g.waitTimer);releaseCapture(g);
      if(g.moved)suppressClick(g);
    }
    held(false,g?.element);
    document.querySelectorAll('.native-file-dragging').forEach(el=>el.classList.remove('native-file-dragging'));
  }
  function start(event,element,data){
    if(event.button!==0||event.isPrimary===false||event.ctrlKey||event.metaKey||event.shiftKey)return;
    data=data||payload(element);const ids=clean(data.assetIds);if(!ids.length)return;
    cancel();suppressedClick=null;held(true,element,ids);
    const promise=prepare(ids,element);
    gesture={x:event.clientX,y:event.clientY,pointerId:event.pointerId,ids,key:keyFor(ids),element,data,promise,phase:'pressed',moved:false};
    element?.querySelectorAll('img').forEach(img=>img.draggable=false);
  }
  async function move(event){
    const g=gesture;if(!g||!samePointer(event,g))return;
    if(!(event.buttons&1)){if(g.phase!=='native')cancel();return}
    if(g.phase!=='pressed'||!movedFromStart(event,g))return;
    markMoved(g);
    return beginDrag(g);
  }
  async function beginDrag(g){
    if(gesture!==g||!pointerHeld)return;
    if(!bridge()?.drag_prepared_files){
      g.phase='unavailable';report('请在觅影桌面窗口中拖出原文件',true);return;
    }
    g.phase='waiting';
    // Re-read readiness here: pywebview can finish connecting after pointerdown.
    g.promise=prepare(g.ids,g.element);
    g.waitTimer=setTimeout(()=>{if(gesture===g&&g.phase==='waiting')report('正在准备原文件，保持按住即可拖出')},180);
    // A fast first gesture resumes itself when ready. A released/cancelled
    // gesture can never wake later and start an unrelated file drag.
    const ready=await g.promise;
    clearTimeout(g.waitTimer);
    if(gesture!==g||!pointerHeld)return;
    if(!ready){report(prepared.get(g.key)?.error||'原文件暂时无法拖出',true);cancel();return}
    prepared.delete(g.key);g.phase='starting';g.element?.classList.add('native-file-dragging');
    const ranges=g.data.clipCount?`；${g.data.selectionCount} 项包含片段，合并为 ${ready.count} 个原文件，片段范围与备注可用“送到 Final Cut”`:'';
    report(`正在拖出 ${ready.count} 个真实文件${ranges}`);
    releaseCapture(g);
    try{
      const result=await bridge().drag_prepared_files(ready.token);
      if(!result?.started)throw new Error('桌面未能发起拖出');
      if(gesture===g)g.phase='native';
    }catch(error){if(gesture===g){report(String(error),true);cancel()}}
    prepare(g.ids,g.element);
  }
  root.MiyingNativeDrag={prepare,selectionChanged,refresh:observeCards,isPointerHeld:()=>pointerHeld,
    pointerdown:(event,ids,options={})=>start(event,event.currentTarget,{...options,assetIds:ids}),cancel};
  document.addEventListener('pointerover',event=>{
    const el=event.target.closest?.('[data-native-asset-id]');
    if(el&&!el.contains(event.relatedTarget)&&!pointerHeld){const data=payload(el);prepare(data.assetIds,el)}
  },true);
  document.addEventListener('pointerdown',event=>{
    // A new press is a new user action. Suppress only the click belonging to the
    // preceding drag, never the user's deliberate next click on a title.
    suppressedClick=null;
    const el=event.target.closest?.('[data-native-asset-id]');
    if(el&&!event.target.closest(excluded))start(event,el);
  },true);
  document.addEventListener('pointermove',move,true);
  document.addEventListener('pointerup',event=>{
    const g=gesture;if(!g||!samePointer(event,g))return;
    // Coalesced movement can leave only the release coordinates. It must not
    // open a picture, but it must never start a native drag after mouse-up.
    if(!g.moved&&movedFromStart(event,g))g.moved=true;
    if(g.moved)suppressClick(g);
    if(g.phase!=='native')cancel();
  },true);
  document.addEventListener('pointercancel',event=>{if(gesture&&samePointer(event,gesture)&&gesture.phase!=='starting'&&gesture.phase!=='native')cancel()},true);
  document.addEventListener('dragstart',event=>{
    if(event.target.closest?.('[data-native-asset-id]')&&!event.target.closest(excluded))event.preventDefault();
  },true);
  document.addEventListener('click',event=>{
    // After capture/release the browser may retarget click to the card or its
    // title. The gesture identity, not the final hit target, owns this click.
    if(suppressedClick&&event.detail!==0&&Date.now()<suppressedClick.expires&&samePointer(event,suppressedClick)){
      suppressedClick=null;event.preventDefault();event.stopImmediatePropagation();
    }
  },true);
  document.addEventListener('keydown',event=>{if(event.key==='Escape')cancel()},true);
  root.addEventListener('miying-native-drag-ended',event=>{
    cancel();const d=event.detail||{};
    report(d.accepted?`目标应用已接受 ${d.count} 个文件；导入结果请在目标应用确认`:'拖出已取消或目标未接收',!d.accepted);
  });
  root.addEventListener('pywebviewready',startWarmup);root.addEventListener('pagehide',cancel);
  root.addEventListener('blur',()=>{if(gesture?.phase!=='starting'&&gesture?.phase!=='native')cancel()});
  document.addEventListener('visibilitychange',()=>{if(document.hidden)cancel();else startWarmup()});
  // Renew visible file metadata before expiry; this never decodes media.
  const renewal=setInterval(()=>{if(!document.hidden)warmVisible()},60000);renewal.unref?.();
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',startWarmup,{once:true});else startWarmup();
})(window);
