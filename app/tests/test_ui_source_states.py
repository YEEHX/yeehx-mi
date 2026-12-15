"""Render actual UI functions: unknown availability must not become offline."""
from pathlib import Path
import shutil
import subprocess

import pytest

WEB = Path(__file__).parents[1] / 'web'
NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node needed for actual UI function checks')


def run(source):
    result = subprocess.run([NODE, '-'], input="const assert=require('node:assert/strict');\n(async()=>{\n" + source +
                            "\n})().catch(e=>{console.error(e);process.exitCode=1});", capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout


def test_project_source_sidebar_only_reports_verified_unavailable_states():
    run(r'''
const localStorage={getItem:()=>null},window={addEventListener(){}},attr=String,esc=String;
const MiyingActions={icon:()=>''},kindLabel=String,emptyBox=()=>'';
let VIEW='projects',shownA=[],shownF=[];
const nodes={'#side':{scrollTop:0},'#crumbs':{},'#bar':{},'#main':{}};
const $=id=>nodes[id],document={body:{dataset:{}},addEventListener(){},querySelectorAll(){return []}};
''' + (WEB / 'projects.js').read_text() + r'''
PROJECT_META={name:'项目'};PROJECT_CURRENT='P';PROJECT_TOTAL=0;
for(const [source_state,label] of [['unknown',''],['online',''],['offline','硬盘离线'],['missing','目录缺失']]){
 PROJECT_SOURCES=[{source_id:'S',name:'项目素材目录',source_state,online:null,path_hint:'/Volumes/Recorded/Folder'}];
 projectRender();const html=nodes['#side'].innerHTML;
 assert.ok(html.includes('title="/Volumes/Recorded/Folder"'));
 if(label)assert.ok(html.includes('项目素材目录 · '+label));
 else{assert.ok(!html.includes('硬盘离线'));assert.ok(!html.includes('目录缺失'));}
}
PROJECT_SOURCES=[{source_id:'S',name:'未探测目录',source_state:'unknown',online:false}];projectRender();
assert.ok(!nodes['#side'].innerHTML.includes('离线'),'explicit unknown wins over a stale legacy boolean');
assert.ok(nodes['#side'].innerHTML.includes('尚未检查原始位置'));
''')


def test_duplicate_previews_preserve_unknown_and_explicit_source_states():
    html = (WEB / 'index.html').read_text()
    actual = html[html.index('async function showDuplicates('):html.index('async function ignoreDupGroup(')]
    run(r'''
let DUP_SHOW_IGNORED=false,DUP_SEQ=0,SETTINGS_VIEW_SEQ=1,VIEW='settings';
const nodes={'#dupHint':{},'#dupList':{}},$=id=>nodes[id],attr=String,fmtSize=()=> '1 MB',states=[];
const cardPreviewHTML=x=>(states.push(x.source_state),'<div>preview</div>');
const rows=[{asset_id:'A',name:'未知',volume:'待检查盘',source_state:'unknown',online:null},
 {asset_id:'B',name:'断开',volume:'离线盘',source_state:'offline',online:false},
 {asset_id:'C',name:'缺失',volume:'在线盘',source_state:'missing',online:true},
 {asset_id:'D',name:'无状态',volume:'旧记录盘',online:null}];
const jget=async()=>({groups:rows.map(x=>({items:[x],count:2,content_id:x.asset_id}))});
''' + actual + r'''
await showDuplicates();
assert.deepEqual(states,['unknown','offline','missing','unknown']);
const output=nodes['#dupList'].innerHTML;
assert.ok(output.includes('待检查盘 · 1 MB'));
assert.ok(output.includes('旧记录盘 · 1 MB'));
assert.ok(output.includes('离线盘 · 硬盘离线 · 1 MB'));
assert.ok(output.includes('在线盘 · 原片缺失 · 1 MB'));
''')
