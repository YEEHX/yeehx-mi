"""Settings remounts reuse disk checks and update individual cards only."""
from pathlib import Path
import subprocess


def test_hidden_checks_are_cached_coalesced_and_explicitly_refreshable():
    source = Path(__file__).parents[1] / 'web/hidden-folders.js'
    script = r'''
const assert=require('node:assert/strict'),fs=require('fs'),vm=require('vm');
const gates=[],window={},confirmation=[];
const timers=new Map();let timer=0;
const fetch=(url,options={})=>new Promise((resolve,reject)=>gates.push({url,options,resolve:data=>resolve({ok:true,json:async()=>data}),reject}));
const context={window,fetch,AbortController,setTimeout:f=>{timers.set(++timer,f);return timer},clearTimeout:id=>timers.delete(id),confirmAction:(...args)=>confirmation.push(args)};
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),context);
class Box{
 constructor(){this.isConnected=true;this.writes=0;this.patches=0;this.nodes=[];this.events={};}
 set innerHTML(html){this.html=html;this.writes++;this.nodes=[...html.matchAll(/<article[^>]*data-hidden-id="([^"]+)"[\s\S]*?<\/article>/g)].map(match=>{const box=this;return {dataset:{hiddenId:match[1]},html:match[0],set outerHTML(value){this.html=value;box.patches++}}});}
 get innerHTML(){return this.html}
 querySelectorAll(){return this.nodes}
 addEventListener(kind,callback){this.events[kind]=callback}
 removeEventListener(kind){delete this.events[kind]}
 contains(){return true}
}
const row={folder_id:'one',volume_id:'offline-disk',rel_path:'folder',path:'/Volumes/Disk/folder',name:'folder',path_state:'recorded'};
const flush=async()=>{for(let n=0;n<12;n++)await Promise.resolve()};
const lists=()=>gates.filter(g=>g.url==='/api/hidden');
const checks=()=>gates.filter(g=>g.url==='/api/hidden/check');
(async()=>{
 const first=new Box(),firstView=window.MiyingHiddenFolders.mount(first);
 lists().at(-1).resolve({folders:[row]});await flush();assert.equal(checks().length,1);
 firstView.destroy();first.isConnected=false;
 const second=new Box(),secondView=window.MiyingHiddenFolders.mount(second);
 lists().at(-1).resolve({folders:[row]});await flush();assert.equal(checks().length,1,'in-flight check must survive remount');
 const fullWrites=second.writes;
 checks()[0].resolve({folders:[{folder_id:'one',path_state:'offline',can_forget:true}]});await flush();
 assert.equal(second.writes,fullWrites,'check results must not repaint the settings box');
 assert.match(second.nodes[0].html,/硬盘未连接/);assert.match(second.nodes[0].html,/移除隐藏记录/);
 assert.equal(second.patches,1);
 secondView.destroy();const third=new Box(),thirdView=window.MiyingHiddenFolders.mount(third);
 lists().at(-1).resolve({folders:[row]});await flush();assert.equal(checks().length,1,'completed result reused');
 assert.match(third.innerHTML,/硬盘未连接/);
 thirdView.refresh();thirdView.refresh();await flush();assert.equal(checks().length,2,'overlapping refreshes coalesce');
 checks()[1].reject(Error('unavailable'));await flush();assert.match(third.nodes[0].html,/暂不能确认/);
 thirdView.destroy();const fourth=new Box(),fourthView=window.MiyingHiddenFolders.mount(fourth);
 lists().at(-1).resolve({folders:[row]});await flush();assert.equal(checks().length,2,'failed checks wait for explicit retry');
 const button={dataset:{hiddenAction:'forget'},isConnected:true,hasAttribute:()=>false,closest:()=>({dataset:{hiddenId:'one'}})};
 fourth.events.click({target:{closest:()=>button}});
 assert.equal(confirmation.length,1,'unknown and offline records remain removable');
 assert.equal(confirmation[0][0],'移除隐藏记录');
 assert.match(confirmation[0][1].join(' '),/接回后/);assert.match(confirmation[0][1].join(' '),/不代表原路径已不存在/);
 fourthView.refresh();await flush();assert.equal(checks().length,3);
 checks()[2].resolve({folders:[{folder_id:'one',path_state:'available'}]});await flush();
 assert.match(fourth.nodes[0].html,/目录存在/);
 fourthView.destroy();assert.equal(timers.size,0);
 console.log('hidden UI cache, coalescing, patch and offline removal checks passed');
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    result = subprocess.run(['node', '-e', script, str(source)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
