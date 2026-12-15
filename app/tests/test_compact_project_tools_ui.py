"""Card and tool interactions keep the same media nodes while controls change."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / 'web'
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node is needed for browser controller tests')


def run_js(body):
    result = subprocess.run([NODE, '-'], input="const assert=require('node:assert/strict'),vm=require('node:vm');\n" + body, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def test_project_card_menu_keeps_clip_identity_and_drag_ignores_unrelated_selection():
    code = (WEB / 'projects.js').read_text()
    run_js("""
      const localStorage={getItem:()=>null},window={addEventListener(){}},document={addEventListener(){}},esc=String,attr=String;
      const MiyingActions={icon:()=>'<svg></svg>'};
      const quickActions=[];const assetQuickActions=(id,options)=>{quickActions.push([id,options]);return '<span class="card-quick-actions"><button title="在素材库中定位"></button><button title="在访达中显示"></button><button title="更多"></button></span>'};
      const cardPreviewHTML=x=>'<div class="thumbwrap" data-preview-id="'+x.asset_id+'"></div>';
      let VIEW='projects';
    """ + code + """
      const a={asset_id:'A',name:'素材 A',selection_id:'clip:rangeA',selection_type:'clip',clip_id:'rangeA',title:'开场',kind:'video',in_seconds:4,out_seconds:9,score:4};
      PROJECT_ITEMS=[a,{asset_id:'B',kind:'video',duration:12}];PROJECT_PICKED.add('asset:B');
      const html=projectItemHTML(a);
      assert.ok(html.includes('开场'));assert.ok(html.includes('0:05'));assert.ok(html.includes('★4'));
      assert.ok(html.includes("projectKey:'clip:rangeA'"));assert.ok(html.includes('data-preview-ts="4"'));
      assert.equal((html.match(/<button /g)||[]).length,4);assert.deepEqual(quickActions[0],['A',{projectKey:'clip:rangeA',projectBrowse:false}]);assert.equal((html.match(/draggable="true"/g)||[]).length,1);
      assert.ok(html.includes('project-sort-handle'));assert.ok(!html.includes('未写备注'));assert.ok(!html.includes('starButtons'));
      assert.deepEqual(projectDragPayload('clip:rangeA'),{assetIds:['A'],selectionCount:1,clipCount:1});
      PROJECT_PICKED.add('clip:rangeA');assert.deepEqual(projectDragPayload('clip:rangeA'),{assetIds:['A','B'],selectionCount:2,clipCount:1});
      const calls=[];const ClipTools={open:(...args)=>calls.push(args)},openAsset=id=>calls.push(id);PROJECT_CURRENT='P';
      projectOpenItem('clip:rangeA');assert.deepEqual(calls[0],['A',{clipId:'rangeA',projectId:'P'}]);
      projectOpenItem('asset:B');assert.equal(calls[1],'B');
      PROJECT_BROWSE={items:PROJECT_ITEMS};assert.ok(!projectItemHTML(a).includes('draggable="true"'));assert.deepEqual(quickActions.at(-1),['A',{projectKey:'clip:rangeA',projectBrowse:true}]);
    """)


def test_tool_thumbnail_resize_preserves_nodes_and_anchor_and_syncs_without_writing_back():
    source = json.dumps((WEB / 'tool-shell.js').read_text())
    run_js("""
      const writes=[],moves=[],listeners={},keys={};let size=240;const listen=(key,fn)=>(keys[key]??=[]).push(fn),fire=(key,event)=>keys[key].forEach(fn=>fn(event));
      const input={value:'240',addEventListener:listen},output={textContent:''};
      const card={frame:{decoded:true},getBoundingClientRect:()=>({top:size/2,bottom:300})};
      const document={documentElement:{style:{setProperty:(key,value)=>{assert.equal(key,'--asset-card-width');size=parseInt(value)}}},getElementById:id=>({toolThumbnailSize:input,toolThumbnailSizeValue:output}[id]),querySelectorAll:selector=>selector==='.result-card'?[card]:[],addEventListener:listen};
      const window={localStorage:{getItem:()=> '280',setItem:(...args)=>writes.push(args)},addEventListener:(key,fn)=>listeners[key]=fn,scrollBy:(...args)=>moves.push(args)};
      const fetch=()=>Promise.resolve({ok:false});
      vm.runInNewContext(SOURCE,{document,window,fetch,URLSearchParams});window.MiyingToolShell.init({thumbnails:true});
      assert.equal(input.value,'280');assert.equal(writes.length,0);const media=card.frame;
      input.value='320';fire('input');assert.equal(size,320);assert.equal(card.frame,media);assert.deepEqual(moves.at(-1),[0,20]);assert.deepEqual(writes[0],['miying_thumbnail_size','320']);
      let prevented=0;fire('keydown',{ctrlKey:true,key:'+',target:{closest:()=>null},preventDefault(){prevented++}});assert.equal(size,340);assert.equal(prevented,1);
      fire('keydown',{ctrlKey:true,key:'-',target:{closest:()=>({})},preventDefault(){prevented++}});assert.equal(size,340);assert.equal(prevented,1);
      listeners.storage({key:'miying_thumbnail_size',newValue:'180'});assert.equal(size,180);assert.equal(writes.length,2);
      window.MiyingToolShell.setThumbnailSize(999);assert.equal(size,420);window.MiyingToolShell.setThumbnailSize(1);assert.equal(size,150);assert.equal(card.frame,media);
    """.replace('SOURCE', source))


def test_text_records_mount_is_read_only_and_ai_disclosure_stays_with_opt_in_action():
    source = json.dumps((WEB / 'media-tools.js').read_text())
    run_js("""
      (async()=>{
        const calls=[],listeners={},status={textContent:''},records={innerHTML:''};let writable=true;
        const button={addEventListener:(name,fn)=>listeners[name]=fn};
        const host={isConnected:true,querySelectorAll:()=>[],querySelector:selector=>({'[data-status]':status,'[data-records]':records,'[data-ocr-run]':button}[selector]||null)};
        const container={isConnected:true,dataset:{},innerHTML:'',querySelector:()=>host};
        const window={},result={kind:'photo',annotations:[],capabilities:{ocr:true,vision_model:'Cloud & Vision',privacy:{leaves_device:true}}};
        const jget=async url=>{calls.push(['GET',url]);return result},jpost=async(...args)=>calls.push(['POST',...args]);
        vm.runInNewContext(SOURCE,{window,DETAIL_SEQ:1,jget,jpost,can:()=>writable});
        await window.MediaTools.mountDetail('A',container);
        assert.deepEqual(calls,[['GET','/api/media-tools/asset/A/annotations']]);
        const html=container.innerHTML,details=html.indexOf('<details class="text-record-create">');
        assert.ok(html.indexOf('暂无文字记录')<details);
        assert.ok(html.indexOf('所选画面或音频会发送到设置中的在线模型服务。')>details);
        assert.ok(html.indexOf('Cloud &amp; Vision')>details);
        assert.ok(!html.includes('<details open'));
        await listeners.click();
        assert.equal(calls[1][0],'POST');assert.equal(calls[1][1],'/api/media-tools/asset/A/ocr');
        assert.equal(calls[2][0],'GET');assert.ok(status.textContent.includes('已保存'));
        writable=false;container.dataset={};
        await window.MediaTools.mountDetail('B',container);
        assert.ok(container.innerHTML.includes('data-records'));
        assert.ok(!container.innerHTML.includes('text-record-create'));
        assert.ok(!container.innerHTML.includes('data-ocr-run'));
        assert.equal(calls.filter(x=>x[0]==='POST').length,1);
      })().catch(error=>{console.error(error);process.exitCode=1});
    """.replace('SOURCE', source))
