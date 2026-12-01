"use strict";
(() => {
  let state = null, queue = Promise.resolve(), generation = 0, resetting = false;
  const listeners = new Set(), components = new Map();
  const copy = value => value == null ? value : structuredClone(value);
  function emit(event) {
    for (const listener of listeners) listener(copy(state), event);
    if (event) window.dispatchEvent(new CustomEvent("sputnik:guided-event", {detail:event}));
  }
  function accept(value, events = []) {
    if (!value || state && value.revision < state.revision) return;
    const reset = state && value.reset_generation !== state.reset_generation;
    if(reset)generation++;
    state = copy(value);
    if(reset)emit({type:"guided_reset",revision:state.revision});
    emit({type:"state_updated",revision:state.revision});
    for (const event of events) if(!reset || event.type !== 'guided_reset') emit(event);
  }
  async function http(path, body) {
    const response = await fetch(path, body === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.error || "Не удалось выполнить действие.");
      Object.assign(error, {status:response.status,code:data.code,details:data.details}); throw error;
    }
    return data;
  }
  const superseded = () => Object.assign(new Error('Действие относится к задаче до сброса.'),{code:'operation_superseded'});
  async function refresh() { const observed=generation;const data = await http("/api/guided");if(observed===generation)accept(data.state,data.events);return copy(state); }
  function command(name,args = {},options = {}) {
    // Capture the revision when the user submits; queued edits must not gain fresh authority.
    const baseRevision = options.revision ?? state?.revision, observed=generation;
    const task = queue.catch(() => {}).then(async () => {
      if(observed!==generation || resetting)throw superseded();
      if (!state) await store.ready;
      try {
        const data = await http("/api/guided/command",{command:name,args,revision:baseRevision ?? state.revision});
        if(observed!==generation)throw superseded();
        accept(data.state,data.events); return data;
      } catch(error) {
        if(observed===generation && error.status === 409) { await refresh(); emit({type:"conflict",message:error.message}); }
        throw error;
      }
    });
    queue = task; return task;
  }
  async function reset(){
    if(resetting)throw new Error('Сброс уже выполняется.');
    if(!state)await store.ready;
    const revision=state.revision;resetting=true;generation++;
    try {const response=await http('/api/guided/reset',{revision});accept(response.state,response.events);return response;}
    catch(error){await refresh().catch(()=>{});throw error;}
    finally{resetting=false;}
  }
  const store = {getState:()=>copy(state),getGeneration:()=>generation,isCurrent:value=>value===generation,refresh,command,reset,acceptResponse(response){accept(response.state,response.events);},subscribe(listener){listeners.add(listener);return()=>listeners.delete(listener);}};
  const roots = {scenes:"guided-results",package:"guided-delivery",assistant:"guided-assistant"};
  const api = {store,showArea:id=>store.command("area.show",{id}),focusScene:(runId,itemId)=>store.command("scene.focus",{run_id:runId,item_id:itemId})};
  window.Sputnik = {...api,register(name,component){
    if(components.has(name)) throw new Error("Компонент уже подключён: "+name);
    const root=document.getElementById(roots[name]); if(!root) throw new Error("Нет точки подключения: "+name);
    components.set(name,component);root.replaceChildren();component.mount(root,api);
    if(component.onState) { store.subscribe((value,event)=>component.onState(value,event));if(state)component.onState(copy(state),{type:"restored"}); }
  }};
  store.ready = refresh();store.ready.catch(error=>emit({type:"error",message:error.message}));
  window.addEventListener("focus",()=>refresh().catch(()=>{}));
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh().catch(()=>{});});
  setInterval(()=>{if(!document.hidden && ["queued","running"].includes(state?.package?.status))refresh().catch(()=>{});},3000);
})();
