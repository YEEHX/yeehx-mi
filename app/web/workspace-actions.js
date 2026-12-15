/* Shared, monochrome workspace icons and explicit local-tool entrypoints. */
(function(root){
  'use strict';
  const paths={
    folder:'<path d="M3 6h7l2 3h9v11H3Z"/>',
    locate:'<circle cx="12" cy="12" r="6"/><path d="M12 2v5m0 10v5M2 12h5m10 0h5"/>',
    plus:'<path d="M12 4v16M4 12h16"/>',
    back:'<path d="m10 5-7 7 7 7M3 12h18"/>',
    check:'<path d="m4 12 5 5L20 6"/>',
    edit:'<path d="m15 4 5 5M3 21l5-1L21 7l-5-5L3 15Zm0 0 5 5"/>',
    select:'<rect x="3" y="3" width="18" height="18" rx="3"/><path d="m7 12 3 3 7-7"/>',
    sync:'<path d="M20 8a8 8 0 0 0-14-3L3 8m0-5v5h5M4 16a8 8 0 0 0 14 3l3-3m0 5v-5h-5"/>',
    lock:'<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
    hide:'<path d="m3 3 18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.4 5.3A11 11 0 0 1 12 5c7 0 10 7 10 7a17 17 0 0 1-3 4M6.2 6.2A17 17 0 0 0 2 12s3 7 10 7a11 11 0 0 0 5-1.2"/>',
    erase:'<path d="m13 3 8 8-10 10H7l-5-5Zm-7 9 8 8M11 21h10"/>',
    trash:'<path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7"/>',
    search:'<circle cx="10" cy="10" r="6"/><path d="m15 15 6 6"/>',
    clean:'<path d="m15 3-4 8M8 11l8 4-4 7-8-4Zm-1 4 7 3"/>',
    tasks:'<path d="M9 5h11M9 12h11M9 19h11M3 5h.01M3 12h.01M3 19h.01"/>',
    grid:'<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    tools:'<path d="m14 6 4 4M3 21l8-8m2-10a6 6 0 0 0-7 7l-4 4a3 3 0 0 0 4 4l4-4a6 6 0 0 0 7-7l-4 4-4-4Z"/>',
    tag:'<path d="M3 3h8l10 10-8 8L3 11Z"/><circle cx="7" cy="7" r="1"/>',
    lut:'<path d="M4 5h16M4 12h16M4 19h16M8 3v4M16 10v4M10 17v4"/>',
    star:'<path d="m12 3 2.8 5.8 6.4.9-4.6 4.5 1.1 6.4-5.7-3-5.7 3 1.1-6.4-4.6-4.5 6.4-.9Z"/>',
    basket:'<path d="m7 9 5-6 5 6M3 9h18l-2 12H5ZM9 13v4m6-4v4"/>',
    frame:'<rect x="3" y="3" width="18" height="14" rx="2"/><path d="M12 7v6m-3-3 3 3 3-3M7 21h10"/>',
    export:'<path d="M12 16V3m-4 4 4-4 4 4M4 13v7h16v-7"/>',
    image:'<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8" cy="8" r="1"/><path d="m3 17 5-5 4 4 4-6 5 7"/>',
    scan:'<path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5M7 12h10"/>',
    help:'<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 0 1 5 0c0 2-2.5 2-2.5 4m0 3h.01"/>',
    more:'<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    close:'<path d="m6 6 12 12M18 6 6 18"/>',
    chevron:'<path d="m6 9 6 6 6-6"/>'
  };
  const icon=name=>`<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name]||paths.tools}</svg>`;
  const readableColors=new Map();
  const tagColorSelector='.tg[style],.chip[style],.tag-pill[style],.tag-choice[style],.facet-head[style],.facet .name[style],.tag-section h3[style],.prune-tag-name[style]';
  const luminance=rgb=>rgb.map(v=>{const s=v/255;return s<=.04045?s/12.92:Math.pow((s+.055)/1.055,2.4)}).reduce((v,c,i)=>v+c*[.2126,.7152,.0722][i],0);
  function parseTagRGB(value){
    const hex=value.match(/^#([\da-f]{3,8})$/i);
    if(hex&&[3,4,6,8].includes(hex[1].length)){const h=hex[1].length<=4?[...hex[1]].map(c=>c+c).join(''):hex[1];return [0,2,4].map(i=>parseInt(h.slice(i,i+2),16));}
    const rgb=value.match(/^rgba?\(\s*([\d.]+)(%)?[,\s]+([\d.]+)(%)?[,\s]+([\d.]+)(%)?/i);
    return rgb?[1,3,5].map(i=>Math.min(255,Math.max(0,Number(rgb[i])*(rgb[i+1]?2.55:1)))):null;
  }
  let colorCanvas;
  function readableTagColor(value){
    if(readableColors.has(value))return readableColors.get(value);
    let rgb=parseTagRGB(value);
    if(!rgb){try{colorCanvas ||= document.createElement('canvas').getContext('2d');colorCanvas.fillStyle='#202934';colorCanvas.fillStyle=value;rgb=parseTagRGB(colorCanvas.fillStyle);}catch{}}
    rgb ||= [32,41,52];
    // The selected-facet background is the darkest light-theme text surface.
    const background=luminance([223,232,246]),ratio=c=>(background+.05)/(luminance(c)+.05);
    let answer;
    if(ratio(rgb)>=4.65)answer=`rgb(${rgb.map(Math.round).join(', ')})`;
    else{let low=0,high=1;for(let i=0;i<14;i++){const mid=(low+high)/2;if(ratio(rgb.map(c=>c*mid))>=4.65)low=mid;else high=mid;}answer=`rgb(${rgb.map(c=>Math.floor(c*low)).join(', ')})`;}
    readableColors.set(value,answer);return answer;
  }
  function applyTagContrast(scope=document){
    const nodes=[...(scope.matches?.(tagColorSelector)?[scope]:[]),...scope.querySelectorAll(tagColorSelector)];
    const cloud=document.documentElement.dataset.uiTheme==='cloud',cinema=document.documentElement.dataset.uiLayout==='cinema';
    nodes.forEach(el=>{
      const current=el.style.color;if(!current||current==='inherit'||current==='currentcolor'||current.startsWith('var('))return;
      if(!el.dataset.sourceTagColor||(el.dataset.renderedTagColor&&current!==el.dataset.renderedTagColor))el.dataset.sourceTagColor=current;
      const original=el.dataset.sourceTagColor,darkSurface=el.closest('#lightbox')||(cinema&&el.closest('.cell .info'));
      el.style.color=cloud&&!darkSurface?readableTagColor(original):original;el.dataset.renderedTagColor=el.style.color;
    });
  }
  async function openTool(tool,options={}){document.querySelectorAll('details.workspace-menu[open],details.manage-menu[open]').forEach(el=>el.open=false);try{return await root.MiyingToolShell.openTool(tool,options)}catch(error){if(typeof toast==='function')toast(error.message,'err');return null}}
  root.MiyingActions={icon,readableTagColor,applyTagContrast,openTool};
  root.ReferenceSpec={openJob(jobId){return this.open([],String(jobId||''));},async open(ids=[],jobId=''){
    const assets=[...new Set(ids.map(String).filter(Boolean))];
    document.querySelectorAll('details.workspace-menu[open],details.manage-menu[open]').forEach(el=>el.open=false);
    try{
      if(root.MiyingToolShell){await root.MiyingToolShell.openTool('reference-spec',{asset_ids:assets,job_id:jobId});return;}
      if(root.pywebview?.api?.open_reference_spec){await root.pywebview.api.open_reference_spec(assets,jobId||null);return;}
      const suffix=jobId?'?job_id='+encodeURIComponent(jobId):assets.length?'?asset_ids='+encodeURIComponent(assets.join(',')):'';
      const win=root.open('/web/reference-spec.html'+suffix,'miying-reference-spec','width=1000,height=780');
      if(!win&&typeof toast==='function')toast('小窗口被浏览器拦截，请允许弹出窗口后重试','err');
    }catch(error){if(typeof toast==='function')toast('无法打开规格化工具：'+error.message,'err');}
  }};
  root.document.addEventListener('DOMContentLoaded',()=>{
    document.querySelectorAll('[data-ui-icon]').forEach(el=>{el.innerHTML=icon(el.dataset.uiIcon)});
    document.addEventListener('pointerdown',event=>{
      document.querySelectorAll('details.workspace-menu[open],details.manage-menu[open]').forEach(menu=>{if(!menu.contains(event.target))menu.open=false});
    });
    document.addEventListener('click',event=>{const button=event.target.closest('.workspace-menu button,.workspace-menu a,.manage-actions button');if(button&&!button.disabled)button.closest('details').open=false;});
    document.addEventListener('keydown',event=>{
      if(event.key!=='Escape')return;
      const menu=document.querySelector('details.workspace-menu[open],details.manage-menu[open]');
      if(menu){event.preventDefault();event.stopImmediatePropagation();menu.open=false;menu.querySelector('summary').focus();}
    },true);
  });
})(window);
