/* Tool navigation and theme controls. Never starts processing or uploads a file. */
(function(root){
  'use strict';
  const routes={'reference-spec':'/web/reference-spec.html','reference-search':'/web/reference-search.html','dji-cleanup':'/web/dji-cleanup.html'},bound=new WeakSet();
  async function openTool(tool,options={}){
    if(!routes[tool])throw new Error('未知工具');
    const ids=[...new Set((options.asset_ids||[]).map(String).filter(Boolean))],job=options.job_id||null,folder=options.folder||null;
    if(root.pywebview?.api?.open_tool)return root.pywebview.api.open_tool(tool,ids,job,folder);
    if(tool==='reference-spec'&&root.pywebview?.api?.open_reference_spec)return root.pywebview.api.open_reference_spec(ids,job);
    const query=new URLSearchParams();if(ids.length)query.set('asset_ids',ids.join(','));if(job)query.set('job_id',job);if(folder)query.set('folder',folder);
    const popup=root.open(routes[tool]+(query.size?'?'+query:''),'miying-'+tool,'width=1040,height=780');
    if(!popup)throw new Error('小窗口被浏览器拦截，请允许弹出窗口后重试');
    return {opened:true};
  }
  async function openAsset(id){
    if(!id)throw new Error('素材不存在');
    if(root.pywebview?.api?.open_asset)return root.pywebview.api.open_asset(String(id));
    try{if(root.opener&&!root.opener.closed&&typeof root.opener.openAsset==='function'){root.opener.focus();await root.opener.openAsset(String(id));return;}}catch{}
    const popup=root.open('/?asset_id='+encodeURIComponent(id),'miying-library');
    if(!popup)throw new Error('请允许弹出素材库窗口');
  }
  const THUMBNAIL_KEY='miying_thumbnail_size';
  function setThumbnailSize(value,{persist=true}={}){
    const size=Math.min(420,Math.max(150,Math.round(Number(value)||240)));
    const anchor=[...(document.querySelectorAll?.('.result-card')||[])].find(node=>node.getBoundingClientRect().bottom>72),before=anchor?.getBoundingClientRect().top;
    document.documentElement.style?.setProperty('--asset-card-width',size+'px');
    const input=document.getElementById('toolThumbnailSize');if(input)input.value=String(size);
    const output=document.getElementById('toolThumbnailSizeValue');if(output)output.textContent=String(size);
    if(persist){try{root.localStorage?.setItem(THUMBNAIL_KEY,String(size))}catch{}}
    if(anchor&&typeof root.scrollBy==='function')root.scrollBy(0,anchor.getBoundingClientRect().top-before);
    return size;
  }
  function bindThumbnailSize(){
    const input=document.getElementById('toolThumbnailSize');if(!input||bound.has(input))return;bound.add(input);
    let saved;try{saved=root.localStorage?.getItem(THUMBNAIL_KEY)}catch{}setThumbnailSize(saved,{persist:false});
    input.addEventListener('input',()=>setThumbnailSize(input.value));
    document.addEventListener('keydown',event=>{
      if(!event.ctrlKey||event.metaKey||event.altKey||event.defaultPrevented||event.target.closest('input,textarea,select,[contenteditable="true"],[role="dialog"]'))return;
      if(!['+','=','-','_'].includes(event.key))return;event.preventDefault();setThumbnailSize(Number(input.value)+(['-','_'].includes(event.key)?-20:20));
    });
    root.addEventListener('storage',event=>{if(event.key===THUMBNAIL_KEY)setThumbnailSize(event.newValue,{persist:false})});
    root.addEventListener('miying-thumbnail-size',event=>setThumbnailSize(event.detail?.size,{persist:false}));
  }
  function init(options={}){
    document.getElementById(options.themeButton||'themeToggle')?.remove();
    if(options.thumbnails)bindThumbnailSize();
    if(!bound.has(document)){
      bound.add(document);
      document.addEventListener?.('click',event=>{for(const menu of document.querySelectorAll('.tool-menu[open]'))if(!menu.contains(event.target)||event.target.closest('button'))menu.open=false});
      document.addEventListener?.('keydown',event=>{if(event.key!=='Escape')return;const open=[...document.querySelectorAll('.tool-menu[open]')];if(!open.length)return;event.preventDefault();for(const menu of open)menu.open=false;open[0].querySelector('summary')?.focus()});
    }
    const version=root.MiyingTheme?.version;
    fetch('/api/health',{cache:'no-store'}).then(r=>r.ok?r.json():null).then(data=>{if(data?.ui_theme)root.MiyingTheme?.applyServer(data.ui_theme,version)}).catch(()=>{});
  }
  root.MiyingToolShell={openTool,openAsset,init,setThumbnailSize};

})(window);
