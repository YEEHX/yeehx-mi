"""Execute the actual scope controls against navigation and AI-request state."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for UI behavior')
def test_scope_controls_preserve_active_request_and_restore_context_choices():
    source = (Path(__file__).parents[1] / 'web/index.html').read_text()
    scope = source[source.index('function searchScopePayload()'):source.index('function resetSearchStateForBrowse()')]
    busy = source[source.index('function setAISearchBusy(on)'):source.index('function invalidateAIRequest(')]
    script = r'''
const assert=require('node:assert/strict'),vm=require('node:vm');
let buttons=[],searches=0,modeUpdates=0;
const scopeBox={set innerHTML(value){this.html=value;buttons=[...value.matchAll(/<button[^>]+data-search-scope="([^"]+)"[^>]*>/g)].map(match=>({dataset:{searchScope:match[1]},disabled:/\sdisabled(?:\s|>)/.test(match[0])}));}};
const combo={classList:{toggle(){}}},input={},mode={};
const nodes={'#searchScopeButtons':scopeBox,'#searchCombo':combo,'#q':input,'#searchModeBtn':mode};
const context={VOL:null,REL:'',DIR:'',VIEW:'fs',AIQ_CTRL:null,SEARCH_SCOPE_CHOICE:'folder',SEARCH_SCOPE:null,BROWSE_FOLDER_LABEL:'',BROWSE_VOLUME_LABEL:'',
 $:selector=>nodes[selector],attr:String,baseName:()=> '文件夹',browseVolumeName:()=> '硬盘',
 doSearch:refresh=>{assert.equal(refresh,true);searches++},updateSearchModeUI:()=>modeUpdates++,syncSearchMore:()=>{},
 document:{querySelectorAll:selector=>{assert.equal(selector,'[data-search-scope]');return buttons;}}};
vm.createContext(context);vm.runInContext(SOURCE,context);
const states=()=>Object.fromEntries(buttons.map(button=>[button.dataset.searchScope,button.disabled]));
context.updateSearchScopeUI();
assert.equal(context.SEARCH_SCOPE_CHOICE,'global');assert.equal(context.SEARCH_SCOPE,null);
assert.deepEqual(states(),{folder:true,volume:true,global:false});
context.setSearchScope('folder');assert.equal(context.SEARCH_SCOPE_CHOICE,'global');
context.VOL='disk';context.SEARCH_SCOPE_CHOICE='folder';context.updateSearchScopeUI();
assert.equal(context.SEARCH_SCOPE_CHOICE,'volume');assert.deepEqual(states(),{folder:true,volume:false,global:false});
assert.deepEqual(JSON.parse(JSON.stringify(context.SEARCH_SCOPE)),{volume_id:'disk',rel_path:''});
context.REL='项目/拍摄';context.setSearchScope('folder');
assert.equal(searches,0);assert.deepEqual(JSON.parse(JSON.stringify(context.SEARCH_SCOPE)),{volume_id:'disk',rel_path:'项目/拍摄'});
context.VIEW='search';context.setSearchScope('global');assert.equal(searches,1);
context.setSearchScope('unexpected');assert.equal(searches,1);assert.equal(context.SEARCH_SCOPE_CHOICE,'global');
context.AIQ_CTRL={};context.setAISearchBusy(true);
assert.deepEqual(states(),{folder:true,volume:true,global:true});assert.equal(input.disabled,true);assert.equal(mode.textContent,'取消');
context.setSearchScope('folder');assert.equal(context.SEARCH_SCOPE_CHOICE,'global');assert.equal(searches,1);
context.updateSearchScopeUI();
assert.deepEqual(states(),{folder:true,volume:true,global:true},'rerender must keep scope disabled throughout an active AI request');
context.AIQ_CTRL=null;context.setAISearchBusy(false);
assert.deepEqual(states(),{folder:false,volume:false,global:false});assert.equal(input.disabled,false);assert.equal(modeUpdates,1);
context.VOL=null;context.REL='';context.updateSearchScopeUI();context.setAISearchBusy(false);
assert.deepEqual(states(),{folder:true,volume:true,global:false});
'''.replace('SOURCE', json.dumps(scope + '\n' + busy))
    result = subprocess.run([shutil.which('node'), '-'], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout
