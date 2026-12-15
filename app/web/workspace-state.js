/* Small, browser-independent state helpers; no API calls or media writes. */
(function (root) {
  'use strict';
  const snapshots = new WeakMap(), focusBefore = new WeakMap(), dialogs = [], panels = new Set();
  const memoryDrafts = new Map(), draftPrefix = 'miying_asset_draft_v1:';
  let draftStorageOK = true;
  function readAssetDraft(id) {
    if (memoryDrafts.has(id)) return memoryDrafts.get(id);
    try { const value=JSON.parse(root.localStorage.getItem(draftPrefix+id)||'{}');return value&&typeof value==='object'?value:{}; } catch { return {}; }
  }
  function writeAssetDraft(id, fields) {
    memoryDrafts.set(id, fields);
    try { if(Object.keys(fields).length)root.localStorage.setItem(draftPrefix+id,JSON.stringify(fields));else root.localStorage.removeItem(draftPrefix+id);draftStorageOK=true; }
    catch { draftStorageOK=false; }
    return draftStorageOK;
  }
  function setAssetDraft(id, field, value, base) {
    const fields={...readAssetDraft(id)};
    if(value===base)delete fields[field];else fields[field]={value,base,updatedAt:Date.now()};
    return writeAssetDraft(id,fields);
  }
  function commitAssetDraft(id, field, saved) {
    const fields={...readAssetDraft(id)},draft=fields[field];
    if(!draft||draft.value===saved)delete fields[field];else fields[field]={...draft,base:saved};
    return writeAssetDraft(id,fields);
  }
  function discardAssetDraft(id, field) { const fields={...readAssetDraft(id)};delete fields[field];return writeAssetDraft(id,fields); }
  const draftIds = new Set(['assetNote','assetDesc','tagName','tagAliases','tagNote','projectItemNote','projectEditName','projectEditNote','projectNewName','projectNewNote']);
  const snapshotTargets = targets => (targets || []).map(target => ({...target}));
  const confirmedAction = (action, targets) => {
    const confirmed = snapshotTargets(targets);
    return () => action(snapshotTargets(confirmed));
  };
  const draftValues = element => element ? [...element.querySelectorAll('input,textarea,select')].filter(el => draftIds.has(el.id)||el.hasAttribute('data-draft')).map(el => [el.id, el.value]) : [];
  function markClean(element) { if (element) snapshots.set(element, JSON.stringify(draftValues(element))); }
  function isDirty(element) {
    if (!element || !element.classList.contains('on')) return false;
    const before = snapshots.get(element);
    return before !== undefined && before !== JSON.stringify(draftValues(element));
  }
  function confirmDiscard(element) {
    // Asset fields are saved as local drafts on every input; closing never discards them.
    if(element?.dataset?.panelKind==='detail')return true;
    if (!isDirty(element)) return true;
    if (!root.confirm('这份文字还没有保存。放弃修改并离开？')) return false;
    markClean(element);
    return true;
  }
  function backgroundState() {
    const active = dialogs.at(-1);
    root.document.querySelectorAll('.top,#layout,#scanbox,#filterFab,#credit').forEach(el => { el.inert = !!active; });
    dialogs.forEach(el => { el.inert = el !== active; });
    panels.forEach(el => { el.inert = !!active && el !== active; });
  }
  function openDialog(element, options = {}) {
    if (!element) return;
    const modal=options.modal!==false,index=dialogs.indexOf(element);
    if(!modal){
      if(index>=0)dialogs.splice(index,1);
      focusBefore.delete(element);panels.add(element);element.setAttribute('role','complementary');element.setAttribute('aria-modal','false');element.setAttribute('aria-hidden','false');element.inert=false;backgroundState();return;
    }
    panels.delete(element);
    if (!dialogs.includes(element)) { if(!focusBefore.has(element))focusBefore.set(element, root.document.activeElement); dialogs.push(element); }
    element.setAttribute('role','dialog'); element.setAttribute('aria-modal','true'); element.setAttribute('aria-hidden','false');
    element.inert = false; element.tabIndex = -1; backgroundState();
    root.requestAnimationFrame(() => { if (dialogs.at(-1) === element && !element.contains(root.document.activeElement)) (element.querySelector('input:not([type="hidden"]),textarea,button') || element).focus({preventScroll:true}); });
  }
  function closeDialog(element, options = {}) {
    if (!element) return;
    const previous=focusBefore.get(element),panel=panels.delete(element),index=dialogs.indexOf(element);
    if(!options.preserveFocus)focusBefore.delete(element);
    // Move focus before aria-hidden; inert does not synchronously blur in all browsers.
    if(element.contains?.(root.document.activeElement))root.document.activeElement?.blur?.();
    if(index<0){if(panel){element.inert=true;element.setAttribute('aria-hidden','true');backgroundState()}return;}
    dialogs.splice(index,1);element.inert=true;backgroundState();
    if(options.restoreFocus!==false){
      const active=dialogs.at(-1);
      if(previous?.isConnected&&!previous.closest('[inert]'))previous.focus({preventScroll:true});
      else if(active)active.focus({preventScroll:true});
      else if(previous?.closest('[data-task-id]')){
        // A task can move from running to completed while its detail drawer is open.
        const id=previous.closest('[data-task-id]').dataset.taskId;
        const row=[...root.document.querySelectorAll('#scanbox [data-task-id]')].find(el=>el.dataset.taskId===id);
        const target=row?.querySelector('.task-title');
        (target?.getClientRects().length&&!target.closest('[inert]')?target:root.document.querySelector('#tasksBtn'))?.focus({preventScroll:true});
      }
    }
    element.setAttribute('aria-hidden','true');
  }
  function readSavedSearches() { try { const list=JSON.parse(root.localStorage.getItem('miying_saved_searches')||'[]');return Array.isArray(list)?list.slice(0,30):[]; } catch { return []; } }
  function saveSearch(entry) {
    const rows=readSavedSearches().filter(row=>row.name!==entry.name); rows.unshift({...entry});
    root.localStorage.setItem('miying_saved_searches',JSON.stringify(rows.slice(0,30)));return rows.slice(0,30);
  }
  function removeSearch(name) { const rows=readSavedSearches().filter(row=>row.name!==name);root.localStorage.setItem('miying_saved_searches',JSON.stringify(rows));return rows; }
  root.MiyingWorkspace = {snapshotTargets,confirmedAction,markClean,isDirty,confirmDiscard,openDialog,closeDialog,readSavedSearches,saveSearch,removeSearch,readAssetDraft,setAssetDraft,commitAssetDraft,discardAssetDraft,draftStorageOK:()=>draftStorageOK};
  if(root.document?.addEventListener)root.document.addEventListener('DOMContentLoaded',()=>{const top=root.document.querySelector('.top');if(top&&root.ResizeObserver)new root.ResizeObserver(()=>root.document.documentElement.style.setProperty('--app-top-height',top.getBoundingClientRect().height+'px')).observe(top)});
  if (root.document?.addEventListener) root.document.addEventListener('keydown', event => {
    const dialog=dialogs.at(-1); if (!dialog || event.key!=='Tab') return;
    const focusable=[...dialog.querySelectorAll('button:not(:disabled),input:not(:disabled):not([type="hidden"]),textarea:not(:disabled),select:not(:disabled),a[href],[tabindex="0"]')].filter(el=>!el.hidden&&el.getClientRects().length&&!el.closest('[inert]'));
    if(!focusable.length){event.preventDefault();dialog.focus();return;}
    const first=focusable[0],last=focusable.at(-1),current=root.document.activeElement;
    if(event.shiftKey&&(current===first||!dialog.contains(current))){event.preventDefault();last.focus();}
    else if(!event.shiftKey&&(current===last||!dialog.contains(current))){event.preventDefault();first.focus();}
  },true);
})(typeof window!=='undefined'?window:globalThis);
