'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const ui=require('../frontend/continuity.js');

const state={target:'dot',goal:'完成两镜头改稿',checks:'物品连续',paths:false,refs:[]};
test('handoff leaves both private titles and transcripts on the computer even if paths are enabled',()=>{
  const refs=[{group:'sessions',id:'one',title:'private chat',messages:['private content'],shared:false},
    {group:'files',path:'C:/private/movie.mov',title:'movie.mov',shared:false}];
  const text=ui.compose({...state,refs,paths:true});
  assert.match(text,/用智群/);
  assert.match(text,/物品连续/);
  assert.doesNotMatch(text,/private|movie|one/);
  assert.equal((text.match(/未共享/g)||[]).length,2);
});
test('shared references carry pointers only and never read messages or evidence',()=>{
  const refs=[{group:'sessions',id:'session_123',title:'look\nhere',messages:['hidden'],shared:true},
    {group:'documents',id:'doc_1',path:'C:/demo/trace.md',title:'review',content:'hidden'}];
  const summary=ui.compose({...state,refs});
  assert.match(summary,/look here/);
  assert.match(summary,/session_123/);
  assert.doesNotMatch(summary,/demo|hidden/);
  assert.match(ui.compose({...state,refs,paths:true}),/demo/);
  assert.match(ui.compose({...state,target:'gemini'}),/不运行脚本/);
});
test('deep links are scoped to the same workspace and file equality is preserved',()=>{
  const path=String.raw`F:\a & b\demo.mov`,root='F:/Example';
  for(const [group,target] of Object.entries({sessions:'traces',projects:'projects',documents:'reports',
    tasks:'collaboration',memories:'collaboration',files:'traces',capabilities:'capabilities'})) {
    const [page,params]=ui.routeFor({group,id:'abc',tool:'codex',path},root);
    assert.equal(params.workspace,root);
    assert.equal(page,target);
    if(group==='files')assert.equal(params.file_exact,path);
  }
  assert.equal(ui.routeFor({group:'files',path:''},root),null);
});
test('explicit registration, a discovered executable and heartbeat stay separate',()=>{
  const entries=ui.mergeClients({registered:[{tool:'codex',name:'Codex',enabled:true,origin:'legacy_usage',mode:'mcp_stdio'}],
    detected:[{tool:'antigravity',running:true},{tool:'antigravity',running:false}]},
  {recent_clients:[{tool:'codex',last_seen:321}]});
  assert.equal(entries.length,2);
  assert.equal(entries[0].registration,'历史记录');assert.equal(entries[0].seen,321);
  assert.equal(entries[1].running,true);assert.equal(entries[1].registration,undefined);
  assert.equal(entries[1].seen,undefined);
});
test('navigation snapshots detach reference objects and UI labels escape markup',()=>{
  const source={...state,refs:[{title:'A'}]};
  const saved=ui.capture({_continuity:source});
  source.refs[0].title='changed';
  assert.equal(saved.refs[0].title,'A');
  assert.equal(ui.esc('<img alt="a&b">'),'&lt;img alt=&quot;a&amp;b&quot;&gt;');
});
