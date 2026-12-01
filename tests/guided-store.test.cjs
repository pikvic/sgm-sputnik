const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
(async()=>{
 let revision=0,conflict=false,delay=null;const calls=[],roots={'guided-results':{replaceChildren(){this.cleared=true;}}};
 const c={structuredClone,setInterval(){},CustomEvent:class{constructor(type,options){this.type=type;this.detail=options.detail;}},document:{hidden:false,addEventListener(){},getElementById:id=>roots[id]},window:{addEventListener(){},dispatchEvent(){}},fetch:async(path,options)=>{
 const body=options?.body?JSON.parse(options.body):null;calls.push({path,body});
 if(!body){const observed=revision;if(delay){const d=delay;delay=null;await d.promise;}return{ok:true,json:async()=>({state:{revision:observed,areas:[]}})};}
 if(conflict){conflict=false;revision++;return{ok:false,status:409,json:async()=>({error:'Conflict',code:'revision_conflict'})};}
 if(body.revision!==revision)return{ok:false,status:409,json:async()=>({error:'Conflict',code:'revision_conflict'})};revision++;return{ok:true,json:async()=>({state:{revision,areas:[]},events:[{type:'context_changed',revision}]})};}};
 vm.runInNewContext(fs.readFileSync(require('node:path').join(__dirname,'../static/guided-store.js'),'utf8'),c);const api=c.window.Sputnik,store=api.store;await store.ready;
 await store.command('context.update',{goal:'First'});await store.command('step.set',{step:'plan'});assert.equal(store.getState().revision,2);
 let mounted=0,updates=0;api.register('scenes',{mount(root,provided){mounted++;assert.equal(provided.store,store);assert(root.cleared);},onState(){updates++;}});assert.equal(mounted,1);assert.equal(updates,1);assert.throws(()=>api.register('scenes',{}));
 const snapshot=store.getState();snapshot.revision=-99;assert.equal(store.getState().revision,2);
 const d={};d.promise=new Promise(resolve=>d.resolve=resolve);delay=d;const read=store.refresh();await Promise.resolve();await store.command('context.update',{goal:'Second'});d.resolve();await read;assert.equal(store.getState().revision,3,'late read rejected');
 conflict=true;const before=calls.length;await assert.rejects(store.command('context.update',{goal:'stale'}),/Conflict/);assert.equal(calls.slice(before).filter(c=>c.body).length,1,'no hidden reapply');assert.equal(store.getState().revision,4);assert(updates>1);
 const renderedRevision=store.getState().revision;revision++;await store.refresh();
 const beforeDirty=calls.length;await assert.rejects(store.command('context.update',{goal:'old form draft'},{revision:renderedRevision}),/Conflict/);
 assert.equal(calls[beforeDirty].body.revision,renderedRevision,'explicit rendered revision survives refresh');assert.equal(revision,5,'dirty form cannot overwrite external mutation');
 const events=[];store.subscribe((state,event)=>events.push(event.type));
 store.acceptResponse({state:{revision:5,areas:[]},events:[{type:'scene_focused',revision:5}]});assert(events.includes('scene_focused'),'equal revision chat delivers presentation event');
 store.acceptResponse({state:{revision:1,areas:[]},events:[{type:'area_shown',revision:1}]});assert(!events.includes('area_shown'),'stale response cannot present stale geometry');assert.equal(store.getState().revision,5);

 console.log('guided store: CAS, late responses, conflict refresh, snapshots, lifecycle PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
