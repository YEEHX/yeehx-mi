"""Exercise actual estimate UI functions with delayed replies and fake timers."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE=(Path(__file__).resolve().parents[1]/'web'/'reference-spec.js').read_text()
NODE=shutil.which('node')
pytestmark=pytest.mark.skipif(not NODE,reason='Node unavailable')


def run(body):
    result=subprocess.run([NODE,'-'],input="const assert=require('node:assert/strict');(async()=>{"+body+"})().catch(e=>{console.error(e);process.exit(1)});",text=True,capture_output=True,timeout=10)
    assert result.returncode==0,result.stderr


BASE="""
const nodes=new Map(),$=id=>{if(!nodes.has(id))nodes.set(id,{classList:{add(){},remove(){}},textContent:'',value:''});return nodes.get(id)};
const state={preflight:{preflight_id:'rp_test',valid:1,rows:[{item_key:'a'}]},job:null},estimate={session:'ui-test',revision:0,activeRevision:null,controller:null,timer:null,polling:null,cursor:0,items:new Map()};
const timers=new Map();let timerId=0,quality=92,renders=0;
const setTimeout=(fn,ms)=>{timers.set(++timerId,{fn,ms});return timerId},clearTimeout=id=>timers.delete(id);
const config=()=>({jpeg_quality:quality}),updateControls=()=>{},renderRows=()=>{renders++},megabytes=bytes=>(bytes/1e6).toFixed(2)+' MB';
const response=(body)=>({revision:body.revision,status:'done',total:1,valid:1,selected_count:1,estimated_count:1,estimated_bytes:body.config.jpeg_quality*100,failed_count:0,cursor:1,has_more:false,plan:[{item_key:'a',status:'ready'}],updates:[{item_key:'a',status:'ready',estimated_bytes:body.config.jpeg_quality*100}]});
"""
ESTIMATE=SOURCE[SOURCE.index('  function cancelEstimate('):SOURCE.index('  async function choose(')]


def test_dragging_many_steps_submits_only_settled_parameters():
    run(BASE+"const calls=[];const request=async(path,body)=>{calls.push({path,body});return response(body)};"+ESTIMATE+"""
for(quality=92;quality<=100;quality++)scheduleEstimate();quality=100;
assert.equal(calls.length,0);assert.equal(timers.size,1);
const timer=[...timers.values()][0];assert.equal(timer.ms,400);await timer.fn();
assert.equal(calls.length,1);assert.equal(calls[0].path,'/estimate');assert.equal(calls[0].body.config.jpeg_quality,100);
assert.equal(estimate.items.get('a').estimated_bytes,10000);
""")


def test_reversed_estimate_responses_never_replace_newer_settings():
    run(BASE+"""
const pending=[],calls=[];const request=(path,body)=>{calls.push({path,body});if(path.endsWith('/cancel'))return Promise.resolve({ok:true});return new Promise(resolve=>pending.push({body,resolve}));};
"""+ESTIMATE+"""
cancelEstimate(true);const first=beginEstimate('auto');
quality=100;cancelEstimate(true);const second=beginEstimate('auto');
assert.equal(pending.length,2);pending[1].resolve(response(pending[1].body));await second;
pending[0].resolve(response(pending[0].body));await first;
assert.equal(estimate.items.get('a').estimated_bytes,10000);assert.equal(renders,1);
assert.equal(calls.filter(x=>x.path.endsWith('/cancel')).length,1);
""")


def test_export_sends_current_quality_and_destination_once():
    actual=SOURCE[SOURCE.index('  async function start() {'):SOURCE.index('  async function poll(jobId)')]
    run(BASE+"""
quality=100;$('outputDir').value='/tmp/chosen';const calls=[];
const request=async(path,body)=>{calls.push({path,body});return{job_id:'rj_test'}};
const cancelEstimate=()=>{},poll=async()=>{},status=()=>{},localStorage={setItem(){}},history={replaceState(){}},location={pathname:'/web/reference-spec.html'};
"""+actual+"""
await start();assert.equal(calls.length,1);assert.equal(calls[0].path,'/start');
assert.equal(calls[0].body.config.jpeg_quality,100);assert.equal(calls[0].body.output_dir,'/tmp/chosen');
""")
