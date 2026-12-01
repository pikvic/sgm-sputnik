"use strict";
(() => {
  let state = null, queue = Promise.resolve();
  const listeners = new Set(), components = new Map();
  const copy = value => value == null ? value : structuredClone(value);
  function emit(event) {
    for (const listener of listeners) listener(copy(state), event);
    if (event) window.dispatchEvent(new CustomEvent("sputnik:guided-event", {detail:event}));
  }
  function accept(value, events = []) {
    if (!value || state && value.revision < state.revision) return;
    state = copy(value); emit({type:"state_updated",revision:state.revision});
    for (const event of events) emit(event);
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
  async function refresh() { const data = await http("/api/guided"); accept(data.state,data.events); return copy(state); }
  function command(name,args = {},options = {}) {
    // Capture the revision when the user submits; queued edits must not gain fresh authority.
    const baseRevision = options.revision ?? state?.revision;
    const task = queue.catch(() => {}).then(async () => {
      if (!state) await store.ready;
      try {
        const data = await http("/api/guided/command",{command:name,args,revision:baseRevision ?? state.revision});
        accept(data.state,data.events); return data;
      } catch(error) {
        if(error.status === 409) { await refresh(); emit({type:"conflict",message:error.message}); }
        throw error;
      }
    });
    queue = task; return task;
  }
  const store = {getState:()=>copy(state),refresh,command,acceptResponse(response){accept(response.state,response.events);},subscribe(listener){listeners.add(listener);return()=>listeners.delete(listener);}};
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
  window.addEventListener("sputnik:workspace-reset",()=>refresh().catch(()=>{}));
  setInterval(()=>{if(!document.hidden && ["queued","running"].includes(state?.package?.status))refresh().catch(()=>{});},3000);
})();
