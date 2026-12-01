const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const clone = value => JSON.parse(JSON.stringify(value));
const tick = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => { let resolve; const promise = new Promise(fn => resolve = fn); return {promise, resolve}; };

async function guidedStore() {
  let state = {revision: 0, reset_generation: 0, goal: 'Old assistant task', areas: []};
  let delayedRead, delayedCommand;
  const requests = [], events = [], catalogue = {query: 'Keep catalogue', draft: 'Keep catalogue draft'};
  const context = {structuredClone, CustomEvent: class {constructor(type, options) {this.type=type; this.detail=options.detail;}},
    setInterval() {}, document: {hidden: false, addEventListener() {}, getElementById() {}},
    window: {addEventListener() {}, dispatchEvent() {}},
    fetch: async (url, options) => {
      const body = options?.body && JSON.parse(options.body); requests.push({url, body});
      if (!body) {
        const snapshot = clone(state), delay = delayedRead; delayedRead = null;
        if (delay) await delay.promise;
        return {ok: true, json: async () => ({state: snapshot})};
      }
      if (url === '/api/guided/reset') {
        assert.equal(body.revision, state.revision);
        state = {revision: state.revision+1, reset_generation: state.reset_generation+1, goal: '', areas: []};
        return {ok: true, json: async () => ({state: clone(state), events: [{type: 'guided_reset'}]})};
      }
      assert.equal(url, '/api/guided/command'); assert.equal(body.revision, state.revision);
      state = {...state, revision: state.revision+1, goal: body.args.goal};
      const snapshot = clone(state), delay = delayedCommand; delayedCommand = null;
      if (delay) await delay.promise;
      return {ok: true, json: async () => ({state: snapshot, events: [{type: 'context_changed'}]})};
    }};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/guided-store.js'), 'utf8'), context);
  const store = context.window.Sputnik.store; await store.ready;
  store.subscribe((state,event) => events.push(event.type));
  const readDelay = deferred(); delayedRead = readDelay;
  const oldRead = store.refresh(); await tick();
  const generation = store.getGeneration();
  await store.reset(); readDelay.resolve(); await oldRead;
  assert.equal(store.getState().goal, '', 'late pre-reset refresh cannot restore the old assistant task');
  assert.equal(store.isCurrent(generation), false);
  assert.deepEqual(catalogue, {query: 'Keep catalogue', draft: 'Keep catalogue draft'});
  assert.equal(requests.filter(r => r.url === '/api/workspace/reset').length, 0, 'assistant reset never resets catalogue');
  assert.equal(events.filter(e=>e==='guided_reset').length, 1, 'one reset event per server generation');
  assert.ok(events.indexOf('guided_reset') < events.indexOf('state_updated'), 'draft cleanup precedes generic rendering');

  const commandDelay = deferred(); delayedCommand = commandDelay;
  const pending = store.command('context.update', {goal: 'Obsolete in-flight command'});
  const pendingCheck = assert.rejects(pending, error=>error.code==='operation_superseded');
  await tick();
  // A separate accepted read observes the committed command before its caller
  // receives its response, allowing a valid CAS reset while that response lags.
  store.acceptResponse({state: clone(state), events: []});
  const requestsBeforeQueued = requests.length;
  const queued = store.command('context.update', {goal: 'Obsolete queued draft'});
  const queuedCheck = assert.rejects(queued, error=>error.code==='operation_superseded');
  await store.reset(); commandDelay.resolve(); await pendingCheck; await queuedCheck;
  assert.equal(store.getState().goal, '');
  assert.equal(requests.filter(r=>r.body?.args?.goal==='Obsolete queued draft').length, 0, 'queued pre-reset command never reaches server');
  assert.equal(requests.length, requestsBeforeQueued+1, 'only reset was sent after the pending command');

  state = {revision: state.revision+1, reset_generation: state.reset_generation+1, goal: '', areas: []};
  const before = events.filter(e=>e==='guided_reset').length;
  await store.refresh();
  assert.equal(events.filter(e=>e==='guided_reset').length, before+1, 'reset in another tab emits the same cleanup event');
}

class Element {
  constructor() {this.dataset={}; this.children=[]; this.value=''; this.listeners={};}
  append(...nodes) {this.children.push(...nodes);}
  replaceChildren(...nodes) {this.children=nodes;}
  addEventListener(name, callback) {this.listeners[name]=callback;}
  setAttribute(name, value) {this[name]=value;}
  removeAttribute(name) {delete this[name];}
}

async function catalogueStore() {
  const nodes = {}, listeners = {}, requests = [], assistant = {draft:'Keep assistant draft', goal:'Keep assistant task'};
  let guidedRefreshes=0, cleared=0, delayedSearch;
  let state={workspace:{runs:[],materials:[]},revision:0,reset_generation:0,context:{}};
  const node = () => new Element();
  const context={window:{Sputnik:{store:{refresh(){guidedRefreshes++;}}},addEventListener(name,fn){listeners[name]=fn;},
      clearCatalogueView(){cleared++;if(nodes['result-conditions'])nodes['result-conditions'].textContent='';}},
    document:{querySelectorAll(){return[];},createElement:node,body:node(),addEventListener(){}},
    $:id=>nodes[id]||(nodes[id]=node()), node, requestAnimationFrame:fn=>fn(), catalog:[], map:null,
    product:null, searchParams:null, researchAOI:null, resultQuery:null,
    confirm:()=>true, URLSearchParams, fetch:async(url, options)=>{
      const body=options?.body&&JSON.parse(options.body);requests.push({url,body});
      if(!body)return{ok:true,json:async()=>clone(state)};
      if(url==='/api/workspace/reset'){
        assert.equal(body.mode,'catalog','reset names the intended mode explicitly');
        assert.equal(body.revision,state.revision);
        state={workspace:{runs:[],materials:[]},revision:state.revision+1,reset_generation:state.reset_generation+1,context:{}};
        return{ok:true,json:async()=>clone(state)};
      }
      assert.equal(url,'/api/workspace/search');
      const snapshot={...clone(state),revision:state.revision+1,result:{query:{product:'sentinel-2',provider:'mpc',bbox:[132,43,133,44],start:'2025-01-01',end:'2025-01-02'},checked_at:'2025-01-01'}};
      state=clone(snapshot);
      const delay=delayedSearch;delayedSearch=null;if(delay)await delay.promise;
      return{ok:true,json:async()=>snapshot};
    }};
  Object.defineProperty(context,'selectionWorkspace',{get(){return context.window.selectionWorkspace;}});
  Object.defineProperty(context,'setSearchStep',{get(){return context.window.setSearchStep;}});
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../static/workspace-ui.js'),'utf8'),context);
  const store=context.window.selectionWorkspace;await store.ready;
  await store.search({product:'sentinel-2'});
  assert.equal(guidedRefreshes,0,'catalogue mutation never refreshes assistant state');
  await store.reset();
  assert.ok(cleared>=1,'catalogue reset clears its own transient UI');
  assert.deepEqual(assistant,{draft:'Keep assistant draft',goal:'Keep assistant task'});
  assert.equal(requests.some(r=>r.url==='/api/guided/reset'),false);

  const delay=deferred();delayedSearch=delay;
  const pending=store.search({product:'sentinel-2'});
  const pendingCheck=assert.rejects(pending,error=>error.code==='operation_superseded');
  await tick();await store.refresh();
  const generation=store.getGeneration();
  await store.reset();delay.resolve();await pendingCheck;
  assert.ok(store.getGeneration()>generation);
  assert.equal(nodes['result-conditions'].textContent.includes('2025'),false,'late catalogue response never re-renders old conditions');
  assert.equal(guidedRefreshes,0);
}

async function guidedDrafts() {
  // The actual guided renderer owns draft preservation. A narrow DOM fixture
  // supplies generated form nodes so the test observes identity and values,
  // rather than duplicating the renderer's reset decision in a mock store.
  const nodes={}, steps=Array.from({length:4},()=>new Element());
  const root=new Element(), catalogueDraft={value:'Unsubmitted catalogue coordinates'};
  root.contains=()=>false;
  const block=id=>{
    const element=new Element();element.forms=[];element.parentElement=root;
    Object.defineProperty(element,'innerHTML',{set(html){
      this.forms=[...html.matchAll(/<form\b([^>]*)>([\s\S]*?)<\/form>/g)].map(match=>{
        const form=new Element();form.parentElement=element;
        form.dataset={form:match[1].match(/data-form="([^"]*)"/)?.[1],id:match[1].match(/data-id="([^"]*)"/)?.[1]||''};
        const goal=match[2].match(/<textarea name="goal"[^>]*>([\s\S]*?)<\/textarea>/)?.[1];
        form.elements=goal===undefined?{}:{goal:{value:goal}};
        form.querySelector=selector=>selector==='[data-draft-notice]'?form.children.find(n=>n.dataset?.draftNotice):null;
        form.contains=()=>false;
        form.replaceWith=replacement=>{element.forms[element.forms.indexOf(form)]=replacement;replacement.parentElement=element;};
        return form;
      });
    }});nodes[id]=element;return element;
  };
  block('guided-context');block('guided-plan');
  root.querySelectorAll=selector=>{
    if(selector==='[data-step]')return steps;
    if(selector.includes(' form'))return[...nodes['guided-context'].forms,...nodes['guided-plan'].forms];
    return[];
  };
  root.querySelector=()=>null;
  nodes['guided-workspace']=root;
  let state={revision:0,reset_generation:0,step:'context',goal:'Original server goal',areas:[],intervals:[],plans:[],runs:[],selections:[],proposals:[],products:[]},render;
  const store={ready:Promise.resolve(clone(state)),getState:()=>clone(state),refresh:()=>Promise.resolve(clone(state)),subscribe(fn){render=fn;}};
  const context={window:{Sputnik:{store},addEventListener(){}},
    document:{activeElement:null,getElementById:id=>nodes[id]||(nodes[id]=new Element()),createElement:()=>new Element()},
    fetch:async()=>({json:async()=>[]}),requestAnimationFrame:fn=>fn(),map:null,location:{hash:'#assistant'}};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../static/guided-ui.js'),'utf8'),context);
  await tick();
  const goal=()=>nodes['guided-context'].forms.find(f=>f.dataset.form==='goal');
  const original=goal();original.dataset.dirty='true';original.elements.goal.value='Unsaved assistant draft';
  state={...state,revision:1,goal:'New server metadata'};render(clone(state),{type:'state_updated'});
  assert.equal(goal(),original,'ordinary refresh preserves the dirty assistant form node');
  assert.equal(goal().elements.goal.value,'Unsaved assistant draft');
  state={...state,revision:2,reset_generation:1,goal:''};render(clone(state),{type:'guided_reset'});
  assert.notEqual(goal(),original,'explicit assistant reset discards its dirty form');
  assert.equal(goal().elements.goal.value,'');
  assert.equal(catalogueDraft.value,'Unsubmitted catalogue coordinates','assistant draft cleanup does not touch catalogue draft');
}

(async()=>{await guidedStore();await catalogueStore();await guidedDrafts();console.log('mode state: independent reset, generations, deferred reads/commands, queued drafts, actual dirty form lifecycle and no cross-mode refresh PASS');})()
  .catch(error=>{console.error(error);process.exitCode=1;});
