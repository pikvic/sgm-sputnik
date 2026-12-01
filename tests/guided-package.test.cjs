const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
let component;
vm.runInNewContext(fs.readFileSync('static/guided-package.js','utf8'),{window:{Sputnik:{register(name,value){assert.equal(name,'package');component=value;}}}});
const handlers={},root={innerHTML:'',addEventListener(kind,handler){handlers[kind]=handler;}};
component.mount(root,{store:{getState(){return state;}}});
let state={selections:[{id:'s1',run_id:'r1',plan_name:'First',product:'sentinel-2',files:[],query:{bbox:[1,2,3,4]}}],
  products:[{id:'sentinel-2',capabilities:{crop:'supported'}}],package_id:'p1',package_stale:false,
  package:{id:'p1',mode:'original',status:'queued',created_at:'2026-12-01T10:00:00Z',selection_ids:['s1'],parts:{}}};
const checked=mode=>new RegExp(`value="${mode}" checked`).test(root.innerHTML);
component.onState(state,{type:'restored'});assert(checked('original'),'restore accepted original mode');
handlers.change({target:{name:'package-mode',value:'crop'}});assert(checked('crop'),'local draft changes mode');
component.onState({...state,package:{...state.package,status:'running'}},{type:'state_updated'});
assert(checked('crop'),'ordinary polling preserves local draft');
state={...state,package_id:'p2',package:{...state.package,id:'p2',status:'queued'}};
component.onState(state,{type:'package_updated',reason:'package.prepare'});
assert(checked('original'),'chat-created package synchronizes method');
handlers.change({target:{name:'package-mode',value:'crop'}});
state={...state,estimate:{mode:'original',checked_at:'2026-12-01T11:00:00Z',selection_ids:['s1'],groups:[],resources:[],warnings:[]}};
component.onState(state,{type:'package_estimated'});assert(checked('original'),'chat estimate synchronizes method');
handlers.change({target:{name:'package-mode',value:'crop'}});
component.onState(state,{type:'step_changed'});assert(checked('crop'),'unrelated events preserve local method');
console.log('guided package: restored/chat method, polling draft, unrelated events PASS');
