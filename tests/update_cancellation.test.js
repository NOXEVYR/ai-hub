'use strict';
const test=require('node:test'), assert=require('node:assert/strict'), vm=require('node:vm');
const {readFileSync}=require('node:fs'), path=require('node:path');
const source=readFileSync(path.join(__dirname,'../frontend/app.js'),'utf8');
const start=source.indexOf('  let polling = null;');
const end=source.indexOf('  setInterval(pollJobs, 2500);',start);
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const idA='a'.repeat(32),idB='b'.repeat(32);
const running=(id=idA,values={})=>({name:'check-updates',status:'running',job_id:id,cancellable:true,cancel_requested:false,progress:'更新检查 2/10：最新 1 · 信息不足 1 · 检查错误 0',...values});
function fixture(){
  const requests=[],elements=new Map(),toasts=[];let refreshes=0;
  for(const key of ['#jobbar','#jobbar-text','#sidebar-status','#jobbar-cancel']){
    const classes=new Set(['hidden']);
    elements.set(key,{textContent:'',innerHTML:'',hidden:true,disabled:false,title:'',onclick:null,
      classList:{add:c=>classes.add(c),remove:c=>classes.delete(c),contains:c=>classes.has(c)}});
  }
  const context={api:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject})),
    $:key=>elements.get(key),esc:escape,route:()=>refreshes++,toast:(...args)=>toasts.push(args)};
  vm.runInNewContext(source.slice(start,end)+'\nthis.poll=pollJobs;',context);
  const polls=()=>requests.filter(x=>x.url==='/api/jobs');
  const posts=()=>requests.filter(x=>x.url.endsWith('/cancel'));
  return {poll:context.poll,requests,polls,posts,elements,toasts,refreshes:()=>refreshes,
    button:elements.get('#jobbar-cancel'),bar:elements.get('#jobbar'),sidebar:elements.get('#sidebar-status'),
    async snapshot(jobs){context.poll();polls().at(-1).resolve({jobs});await flush();}};
}

test('cancel control only appears for the exact running cancellable model check',async()=>{
  const f=fixture();
  await f.snapshot([{name:'scan',status:'running',job_id:idA,cancellable:true}]);
  assert.equal(f.button.hidden,true);assert.equal(f.button.onclick,null);
  await f.snapshot([running(idA,{cancellable:false})]);assert.equal(f.button.hidden,true);
  await f.snapshot([running(idA,{job_id:''})]);assert.equal(f.button.hidden,true);
  await f.snapshot([running()]);assert.equal(f.button.hidden,false);assert.equal(f.button.disabled,false);
  assert.equal(f.button.textContent,'取消检查');assert.match(f.sidebar.innerHTML,/检查中/);
});

test('cancel binds job identity, suppresses duplicates and never marks a live worker stopped',async()=>{
  const f=fixture();await f.snapshot([running()]);
  const click=f.button.onclick,pending=click();click();
  assert.equal(f.posts().length,1);
  assert.deepEqual(JSON.parse(JSON.stringify(f.posts()[0].options)),{body:{job_id:idA}});
  assert.equal(f.button.disabled,true);assert.match(f.button.textContent,/安全停止/);
  assert.equal(f.bar.classList.contains('hidden'),false);assert.equal(f.refreshes(),0);
  await f.snapshot([running()]);
  assert.equal(f.button.disabled,true);f.button.onclick();assert.equal(f.posts().length,1);
  f.posts()[0].resolve({accepted:true,cancel_requested:true,job_id:idA,status:'running'});await pending;
  assert.equal(f.button.disabled,true);assert.equal(f.bar.classList.contains('hidden'),false);
  assert.equal(f.refreshes(),0);assert(!f.sidebar.innerHTML.includes('已取消'));
  f.polls().at(-1).resolve({jobs:[running(idA,{cancel_requested:true})]});await flush();
  assert.equal(f.button.disabled,true);
  await f.snapshot([running(idA,{status:'cancelled',cancel_requested:true,stop_reason:'cancelled',progress:'已取消；保留已完成的 2 个模型结果。'})]);
  assert.equal(f.button.hidden,true);assert.equal(f.bar.classList.contains('hidden'),true);
  assert.equal(f.refreshes(),1);assert.match(f.sidebar.innerHTML,/已取消/);assert.match(f.sidebar.innerHTML,/保留已完成/);
});

test('a stale click cannot cancel the next model-check run',async()=>{
  const f=fixture();await f.snapshot([running()]);const oldClick=f.button.onclick;
  await f.snapshot([running(idB)]);await oldClick();assert.equal(f.posts().length,0);
  const pending=f.button.onclick();assert.equal(f.posts()[0].options.body.job_id,idB);
  f.posts()[0].resolve({accepted:true,cancel_requested:true,job_id:idB,status:'running'});await pending;
});

test('late cancellation acknowledgment cannot disable or relabel a newer run',async()=>{
  const f=fixture();await f.snapshot([running()]);const pending=f.button.onclick();
  await f.snapshot([running(idB)]);assert.equal(f.button.disabled,false);
  f.posts()[0].resolve({accepted:true,cancel_requested:true,job_id:idA,status:'running'});await pending;
  assert.equal(f.button.disabled,false);assert.equal(f.button.textContent,'取消检查');
  assert.equal(f.toasts.length,0);assert.equal(f.refreshes(),0);
});

test('old poll cannot resurrect cancelled worker or erase current cancellation request',async()=>{
  const f=fixture();await f.snapshot([running()]);
  f.poll();const stale=f.polls().at(-1);
  const pending=f.button.onclick();
  f.posts()[0].resolve({accepted:true,cancel_requested:true,job_id:idA,status:'running'});await pending;
  stale.resolve({jobs:[running()]});await flush();assert.equal(f.button.disabled,true);
  f.polls().at(-1).resolve({jobs:[running(idA,{status:'cancelled'})]});await flush();
  assert.equal(f.button.hidden,true);assert.equal(f.refreshes(),1);
  f.poll();const staleRunning=f.polls().at(-1);
  await f.snapshot([running(idA,{status:'cancelled'})]);
  staleRunning.resolve({jobs:[running()]});await flush();
  assert.equal(f.button.hidden,true);assert.equal(f.refreshes(),1);
});

test('HTTP failure keeps running state, then polls authoritative cancellation state',async()=>{
  const f=fixture();await f.snapshot([running()]);const pending=f.button.onclick();
  f.posts()[0].reject(Error('连接中断，取消状态未知'));await pending;
  assert.equal(f.bar.classList.contains('hidden'),false);assert.equal(f.refreshes(),0);
  assert.deepEqual(f.toasts,[['连接中断，取消状态未知','err']]);
  f.polls().at(-1).resolve({jobs:[running(idA,{cancel_requested:true})]});await flush();
  assert.equal(f.button.disabled,true);assert(!f.sidebar.innerHTML.includes('已取消'));
});

test('late HTTP failure for old job does not notify or mutate the new job',async()=>{
  const f=fixture();await f.snapshot([running()]);const pending=f.button.onclick();
  await f.snapshot([running(idB)]);
  f.posts()[0].reject(Error('old failed request'));await pending;
  assert.equal(f.toasts.length,0);assert.equal(f.button.disabled,false);
});

test('a terminal POST response waits for GET before hiding the job bar',async()=>{
  const f=fixture();await f.snapshot([running()]);const pending=f.button.onclick();
  f.posts()[0].resolve({accepted:false,cancel_requested:false,job_id:idA,status:'done'});await pending;
  assert.equal(f.refreshes(),0);assert.equal(f.bar.classList.contains('hidden'),false);
  f.polls().at(-1).resolve({jobs:[running(idA,{status:'done'})]});await flush();
  assert.equal(f.refreshes(),1);assert.match(f.sidebar.innerHTML,/已完成/);
});

test('deadline and consecutive request failures remain distinct, escaped terminal states',async()=>{
  const f=fixture();await f.snapshot([running(idA,{status:'timed_out',stop_reason:'deadline',progress:'达到总时限'})]);
  assert.match(f.sidebar.innerHTML,/已达检查总时限/);assert.equal(f.button.hidden,true);
  await f.snapshot([running(idA,{status:'stopped',stop_reason:'network_failures',progress:'<img src=x>保留结果'})]);
  assert.match(f.sidebar.innerHTML,/连续请求失败保护/);assert(!f.sidebar.innerHTML.includes('<img'));
  assert.match(f.sidebar.innerHTML,/&lt;img/);
});

test('update center separates unchecked, insufficient information and actual errors',async()=>{
  const pages={},el={innerHTML:''};
  const context={pages,esc:escape,bindModelLinks:()=>{},api:async url=>url==='/api/overview'?
    {state_counts:{unchecked:3,unknown:7,error:2}}:{items:[]}};
  const begin=source.indexOf('  pages.updates =');
  const finish=source.indexOf('  // ================= 出图分析',begin);
  vm.runInNewContext(source.slice(begin,finish),context);await pages.updates(el);
  assert.match(el.innerHTML,/未检查 3 · 信息不足 7 · 检查错误 2/);
  assert(!el.innerHTML.includes('失败 9'));assert(!el.innerHTML.includes('网络错误 9'));
});
