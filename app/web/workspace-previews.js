/* Saved images display immediately; missing images use bounded on-demand decoding. */
(function(root){
 'use strict';
 const MAX_READERS=3,MAX_PIXELS=8*1024*1024,EDGE=640,states=new Map();
 const session=root.crypto?.randomUUID?.()||('view-'+Date.now()+'-'+Math.random().toString(36).slice(2));
 let readers=0,pixels=0,cacheHits=0,observer,mutations,scheduled=false,suspended=false,readsPaused=false;
 function releaseRemote(ids,purge=false){fetch('/api/previews/release',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session_id:session,asset_ids:ids,purge}),keepalive:true}).catch(()=>{});}
 function notice(s,message,reason='unavailable'){const label=s.el.querySelector('.preview-note');if(label)label.textContent=s.el.dataset.previewUrl?'暂无预览':message;s.el.title=message;s.el.dataset.previewStatus='unavailable';s.el.dataset.previewReason=reason;if(s.el.dataset.previewUrl)s.folderTerminal=true;}
 function sourceReady(s){s.el.dataset.previewState='online';delete s.el.dataset.previewError;delete s.el.dataset.previewReason;s.folderTerminal=false;s.el.title='';const label=s.el.querySelector('.preview-note');if(label)label.textContent='';s.el.closest?.('.cell')?.querySelectorAll('.media-meta .offline').forEach(label=>label.remove());}
 function freeSource(s){clearTimeout(s.timer);if(s.media){s.media.onload=s.media.onerror=null;s.media.removeAttribute('src');s.media=null}if(s.url){URL.revokeObjectURL(s.url);s.url=null}}
 function release(s,remote=true){++s.token;s.abort?.abort();s.abort=null;freeSource(s);if(s.canvas){pixels-=s.canvas.width*s.canvas.height;s.canvas.width=s.canvas.height=0;s.canvas.remove();s.canvas=null}if(s.reading){s.reading=false;readers--}s.ready=false;if(remote&&s.remote)releaseRemote([s.id]);s.remote=false;if(!s.folderTerminal)delete s.el.dataset.previewStatus;}
 function alive(s,token){return s.token===token&&s.visible&&s.el.isConnected&&!suspended&&!document.hidden}
 function finish(s,token){if(s.token!==token)return;freeSource(s);s.abort=null;if(s.reading){s.reading=false;readers--}schedule()}
 function fail(s,token,message,reason='unavailable'){if(!alive(s,token))return;notice(s,message,reason);s.abort?.abort();finish(s,token);++s.token;if(s.remote)releaseRemote([s.id]);s.remote=false}
 function canvasEdge(){const visible=Math.max(1,[...states.values()].filter(x=>x.visible).length);return Math.min(EDGE,Math.max(16,Math.floor(Math.sqrt(MAX_PIXELS/visible))))}
 function rebalance(){const edge=canvasEdge();for(const s of states.values()){const old=s.canvas;if(!old||!s.visible||Math.max(old.width,old.height)<=edge)continue;const scale=edge/Math.max(old.width,old.height),small=document.createElement('canvas');small.width=Math.max(1,Math.floor(old.width*scale));small.height=Math.max(1,Math.floor(old.height*scale));small.className='viewport-preview';small.getContext('2d').drawImage(old,0,0,small.width,small.height);pixels+=small.width*small.height-old.width*old.height;old.width=old.height=0;old.remove();s.el.appendChild(small);s.canvas=small}}
 function paint(s,source,token){if(!alive(s,token)||s.ready)return;const w=source.naturalWidth||source.width,h=source.naturalHeight||source.height;if(!w||!h){fail(s,token,'此图片没有可显示的画面');return}
  // Fit every visible card into the canvas budget instead of leaving later cards
  // blank after the first 35 full-size canvases. Decoded JPEGs remain <=640 px.
  const edge=canvasEdge();
  const scale=Math.min(1,edge/Math.max(w,h)),cw=Math.max(1,Math.floor(w*scale)),ch=Math.max(1,Math.floor(h*scale));
  if(pixels+cw*ch>MAX_PIXELS){notice(s,'可见预览内存已满，滚动后继续读取');finish(s,token);return}
  const canvas=document.createElement('canvas');canvas.width=cw;canvas.height=ch;canvas.className='viewport-preview';canvas.getContext('2d').drawImage(source,0,0,cw,ch);
  s.el.appendChild(canvas);s.canvas=canvas;pixels+=cw*ch;s.ready=true;s.el.dataset.previewStatus='ready';finish(s,token);
 }
 function loadOffline(s,token,hint){freeSource(s);s.abort=null;s.el.title=hint+'；当前显示已保存的离线小图';const image=s.media=document.createElement('img');
  image.onload=()=>{paint(s,image,token);if(alive(s,token)&&s.ready){s.el.dataset.previewStatus='offline';const label=s.el.querySelector('.preview-note');if(label)label.textContent='离线小图 · 原片暂不可访问'}};
  image.onerror=()=>{if(alive(s,token)){notice(s,hint+'；离线小图无法显示');finish(s,token)}};
  s.timer=setTimeout(()=>{if(alive(s,token)){notice(s,hint+'；离线小图读取超时');finish(s,token)}},8000);image.src=s.el.dataset.previewOffline;
 }
 async function loadOriginal(s,token){if(!alive(s,token))return;s.remote=true;const ctrl=s.abort=new AbortController();s.timer=setTimeout(()=>fail(s,token,s.el.dataset.previewUrl?'文件夹读取较慢；可打开文件夹继续浏览':'画面读取超时；可点击查看说明','timeout'),20000);
  const base=s.el.dataset.previewUrl||('/api/asset/'+encodeURIComponent(s.id)+'/preview');
  const url=base+(base.includes('?')?'&':'?')+'px='+(s.el.dataset.previewUrl?320:EDGE)+'&apply_lut=true&session_id='+encodeURIComponent(session)+(s.el.dataset.previewUrl?'&preview_id='+encodeURIComponent(s.id):'');
  try{const response=await fetch(url,{signal:ctrl.signal,cache:'no-store'});if(!alive(s,token))return;if(response.status===204){const reason=response.headers?.get('X-Preview-State')||'empty',message=decodeURIComponent(response.headers?.get('X-Preview-Message')||'暂无预览');fail(s,token,message,reason);return}if(!response.ok){let message='此格式暂时无法预览';try{const d=await response.json();message=d.detail||d.error||message}catch{}const error=new Error(message);error.status=response.status;throw error}const blob=await response.blob();if(!alive(s,token))return;
   if(response.headers?.get('X-Preview-Cache')==='hit'){cacheHits++;s.el.dataset.previewCache='hit'}else s.el.dataset.previewCache='miss';
   s.el.dataset.previewLut=decodeURIComponent(response.headers?.get('X-Preview-Lut')||'');
   const duration=Number(response.headers?.get('X-Preview-Duration'));if(Number.isFinite(duration)&&duration>0){s.el.dataset.previewDuration=String(duration);root.dispatchEvent?.(new CustomEvent('miying-preview-metadata',{detail:{asset_id:s.id,duration}}))}
   const saved=response.headers?.get('X-Preview-Saved')==='1',checked=response.headers?.get('X-Preview-Source-Checked')!=='0';s.url=URL.createObjectURL(blob);const image=s.media=document.createElement('img');image.onload=()=>{paint(s,image,token);if(alive(s,token)&&s.ready){if(checked)sourceReady(s);if(saved)root.dispatchEvent?.(new CustomEvent('miying-preview-saved',{detail:{asset_id:s.id}}))}};image.onerror=()=>{if(alive(s,token)){notice(s,'临时解码图片无法显示');finish(s,token)}};image.src=s.url;
  }catch(error){if(alive(s,token)){const message=error.name==='AbortError'?(s.el.dataset.previewUrl?'文件夹读取较慢；可打开文件夹继续浏览':'画面读取超时；可点击查看说明'):String(error.message).slice(0,160);
   if(error.status===409&&!s.el.dataset.previewUrl){s.el.dataset.previewState='unknown';s.el.dataset.previewError=message;if(s.el.dataset.previewOffline){loadOffline(s,token,message);return}}
   notice(s,message);finish(s,token)}}
 }
 function start(s){if(s.el.querySelector('.saved-preview')){s.ready=true;s.el.dataset.previewStatus='saved';return}s.reading=true;readers++;const token=++s.token;s.el.dataset.previewStatus='loading';
  if(['offline','missing'].includes(s.el.dataset.previewState)){const hint=s.el.dataset.previewState==='offline'?'硬盘离线 · 接回硬盘后显示原片':'原片缺失 · 请检查真实位置';if(s.el.dataset.previewOffline)loadOffline(s,token,hint);else{notice(s,hint);finish(s,token)}return}
  // All formats share the server's revision/LUT-aware renderer. A browser-native
  // video screenshot bypassed automatic Log restoration and could expose black frames.
  loadOriginal(s,token);
 }
 function pump(){scheduled=false;if(suspended||readsPaused||document.hidden)return;for(const s of states.values()){if(readers>=MAX_READERS)break;if(s.visible&&!s.reading&&!s.ready&&s.el.dataset.previewStatus!=='unavailable')start(s)}}
 function schedule(){if(scheduled)return;scheduled=true;root.requestAnimationFrame(pump)}
 function scan(){for(const [el,s] of states){if(!el.isConnected){release(s);observer.unobserve(el);states.delete(el)}}document.querySelectorAll('[data-preview-id]').forEach(el=>{if(states.has(el))return;const s={el,id:el.dataset.previewId,token:0,visible:false,reading:false,ready:false};states.set(el,s);observer.observe(el)});schedule()}
 function releaseAll(purge=false){suspended=true;for(const s of states.values())release(s,false);releaseRemote([],purge===true)}
 function resume(){suspended=false;scan();schedule()}
 function init(){if(!root.IntersectionObserver)return;observer=new IntersectionObserver(entries=>{for(const e of entries){const s=states.get(e.target);if(!s)continue;s.visible=e.isIntersecting;if(!s.visible)release(s)}rebalance();schedule()},{rootMargin:'0px',threshold:.01});mutations=new MutationObserver(()=>{scan()});mutations.observe(document.body,{subtree:true,childList:true});scan()}
 root.MiyingPreviews={retry(el){const s=states.get(el);if(s){s.folderTerminal=false;delete s.el.dataset.previewReason;release(s);schedule()}else scan()},scan,releaseAll,resume,session,releaseRemote,pauseReads(){readsPaused=true;for(const s of states.values())if(s.reading)release(s)},resumeReads(){readsPaused=false;schedule()},getStats:()=>({suspended,readsPaused,savedImages:document.querySelectorAll('.saved-preview').length,readers,pixels,cacheHits,canvases:[...states.values()].filter(s=>s.canvas).length,session,maxReaders:MAX_READERS,maxPixels:MAX_PIXELS})};
 document.addEventListener('DOMContentLoaded',init);document.addEventListener('visibilitychange',()=>document.hidden?releaseAll():resume());root.addEventListener('beforeunload',()=>releaseAll(true));root.addEventListener('pagehide',()=>releaseAll(true));root.addEventListener('pageshow',resume);
})(window);
