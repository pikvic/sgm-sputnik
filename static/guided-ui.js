"use strict";
(() => {
  const {store}=window.Sputnik, root=document.getElementById("guided-workspace");
  const esc=value=>String(value??"").replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const steps=[['context','Контекст'],['plan','Продукты и поиск'],['results','Выдача и пакет'],['delivery','Получение']];
  let products=[], pending=false;
  const label=(title,body)=>`<label class="field"><span>${title}</span>${body}</label>`;
  const input=(name,value,type="text",extra="")=>`<input name="${name}" type="${type}" value="${esc(value)}" ${extra}>`;
  const button=(text,action,extra="")=>`<button type="button" data-action="${action}" ${extra}>${text}</button>`;
  const options=(rows,value,empty="Выберите")=>`<option value="">${empty}</option>`+rows.map(row=>`<option value="${esc(row.id)}" ${row.id===value?'selected':''}>${esc(row.name||row.role||row.id)}</option>`).join('');
  function status(text){document.getElementById('guided-status').textContent=text;}
  const formSelector='#guided-context form,#guided-plan form';
  const formKey=f=>f.dataset.form+':'+(f.dataset.id||'');
  function busyControls(){
    for(const b of root.querySelectorAll('#guided-context button,#guided-plan button,.guided-steps button,#guided-reset')){
      if(pending){if(b.dataset.pendingDisabled===undefined)b.dataset.pendingDisabled=String(b.disabled);b.disabled=true;}
      else if(b.dataset.pendingDisabled!==undefined){b.disabled=b.dataset.pendingDisabled==='true';delete b.dataset.pendingDisabled;}
    }
  }
  function markDirty(f){if(f){f.dataset.dirty='true';f.dataset.editVersion=String(Number(f.dataset.editVersion||0)+1);}}
  async function act(name,args,options){
    pending=true;root.setAttribute('aria-busy','true');busyControls();
    const searching=name.startsWith('search.'),observed=store.getGeneration?.();const current=()=>observed===undefined||store.isCurrent(observed);
    status(searching?'Выполняется поиск по именованному плану…':'Сохраняем изменения…');
    try{const response=await store.command(name,args,options);if(!current())throw Object.assign(new Error('Задача сброшена.'),{code:'operation_superseded'});status(searching?'Поиск завершён. Статусы и результаты сохранены.':'Сохранено.');return response;}
    catch(error){if(current())status(error.message);throw error;}
    finally{if(current()){pending=false;root.removeAttribute('aria-busy');busyControls();}}
  }
  function limitations(values){const rows=values||[];return rows.length?`<p class="muted">${esc(rows.slice(0,2).join(' '))}</p>${rows.length>2?`<details><summary>Все ограничения · ${rows.length}</summary><ul>${rows.map(v=>`<li>${esc(v)}</li>`).join('')}</ul></details>`:''}`:'';}
  function context(s){
    document.getElementById('guided-context').innerHTML=`<section class="panel"><p class="eyebrow">Такт 1</p><h2>Задача, участки и время</h2><form data-form="goal">${label('Что вы хотите исследовать?',`<textarea name="goal" maxlength="600" rows="3" required>${esc(s.goal)}</textarea>`)}<button>Сохранить задачу</button></form></section>
    <section class="panel"><h2>Участки исследования</h2>${s.areas.map(a=>`<form data-form="area" data-id="${esc(a.id)}" class="guided-area">${label('Название участка',input('name',a.name,'text','required maxlength="600"'))}<p class="muted">${esc(a.bbox?.join(', '))} · WGS 84 · ${esc(a.coordinate_source?.label||'Источник координат сохранён')}</p><div class="assistant-actions"><button>Сохранить название</button>${button('На карте','map',`data-id="${esc(a.id)}"`)}${button('Удалить','remove-area',`data-id="${esc(a.id)}"`)}</div></form>`).join('')}
    <details><summary>Добавить участок по названию или координатам</summary><form data-form="add-area"><div data-place-search></div>${label('Название участка',input('name','','text','required maxlength="600"'))}<div class="guided-coordinates">${['Запад','Юг','Восток','Север'].map((n,i)=>label(n+', °',input('c'+i,'','number','required step="any"'))).join('')}</div><p class="muted">WGS 84, долгота/широта. Поиск подставляет координаты в черновик; участок сохраняется кнопкой ниже.</p><button>Добавить участок</button></form></details></section>
    <section class="panel"><h2>Именованные интервалы</h2><p class="muted">Связи с участками задаются в конкретных поисках. Статическим слоям интервал не требуется.</p>${s.intervals.map(t=>intervalForm(t)).join('')}<details><summary>Добавить интервал</summary>${intervalForm({})}</details></section><div class="guided-footer">${button('Продукты и поиск →','step',`data-step="plan" class="primary"`)}</div>`;
  }
  function intervalForm(t){return `<form class="guided-interval" data-form="interval" data-id="${esc(t.id||'')}">${label('Название',input('name',t.name,'text','required maxlength="600"'))}${label('С',input('start',t.start,'date','required'))}${label('По',input('end',t.end,'date','required'))}<div class="assistant-actions"><button>${t.id?'Сохранить':'Добавить'}</button>${t.id?button('Удалить','remove-interval',`data-id="${esc(t.id)}"`):''}</div></form>`;}
  const temporal=p=>p.release_year?`Год карты: ${p.release_year}`:p.date_query==='none'?`Без фильтра по дате наблюдения · ${typeof p.observation_interval==='object'?JSON.stringify(p.observation_interval):p.observation_interval||'временная опора продукта'}`:'';
  function plan(s){
    const proposal=s.proposals?.at(-1);
    document.getElementById('guided-plan').innerHTML=`<section class="panel"><p class="eyebrow">Такт 2</p><h2>Продукты и именованные поиски</h2><p class="muted">Рекомендации и состав каналов опираются на задачу. Предложение показано до применения; поиск запускается отдельно.</p><form data-form="propose"><div class="guided-fields">${label('Участок',`<select name="area_id">${options(s.areas,'','Все подходящие участки')}</select>`)}${label('Интервал',`<select name="interval_id">${options(s.intervals,'','По задаче')}</select>`)}${label('Продукт (необязательно)',`<select name="product">${options(products,'','Рекомендовать по задаче')}</select>`)}</div><button>Предложить продукты и план</button></form>
    ${proposal?`<section class="guided-proposal"><h3>Предложение</h3><p>${esc(proposal.summary)}</p>${(proposal.unknowns||[]).map(u=>`<p class="guided-warning">${esc(u.question||u)}</p>`).join('')}${(proposal.plans||[]).map(p=>`<article><strong>${esc(p.name)}</strong><p>${esc(p.product)} · ${esc(p.reason)} · ${esc(temporal(p))}</p>${limitations(p.limitations)}</article>`).join('')}${button('Применить показанный план','apply-proposal',`data-id="${esc(proposal.id)}" ${proposal.base_revision!==s.revision?'disabled':''}`)}${proposal.base_revision!==s.revision?'<p class="muted">Контекст изменился. Получите новое предложение.</p>':''}</section>`:''}</section>
    <section class="panel"><h2>Принятые поиски</h2>${s.plans.length?s.plans.map(p=>planForm(p,s)).join(''):'<p class="muted">План пока пуст. Запросите предложение или задайте конкретное сочетание.</p>'}<details><summary>Добавить конкретный поиск</summary>${planForm({},s)}</details></section>
    <section class="panel"><h2>Выполнения</h2>${s.runs.map(r=>`<p>${esc(r.plan_name)} · ${esc(r.status)} · ${r.items?.length||0} записей ${r.error?'· '+esc(typeof r.error==='object'?r.error.message:r.error):''}</p>`).join('')||'<p class="muted">Поиски ещё не запускались.</p>'}<div class="assistant-actions">${button('Запустить видимый план','run-all','class="primary"')}${button('К общей выдаче →','step','data-step="results"')}</div></section>`;
  }
  function planForm(p,s){const product=products.find(x=>x.id===p.product), profiles=product?.profiles||[];return `<form data-form="plan" data-id="${esc(p.id||'')}" class="guided-plan-row">${label('Название поиска',input('name',p.name,'text','required maxlength="600"'))}<div class="guided-fields">${label('Участок',`<select name="area_id" required>${options(s.areas,p.area_id)}</select>`)}${label('Интервал',`<select name="interval_id">${options(s.intervals,p.interval_id,'Не нужен статическому слою')}</select>`)}${label('Продукт',`<select name="product" required>${options(products,p.product)}</select>`)}</div><details><summary>Профиль материалов и дополнительные условия</summary><div class="guided-fields">${label('Профиль материалов',`<select name="profile_id" required>${options(profiles,p.profile_id||profiles[0]?.id)}</select>`)}${label('Год карты WorldCover',`<select name="release_year" data-worldcover><option value="">Не применимо</option><option ${p.release_year===2020?'selected':''}>2020</option><option ${p.release_year===2021?'selected':''}>2021</option></select>`)}</div></details><p>${esc(p.reason||'')}</p><p class="muted">${esc(temporal(p))}</p>${limitations(p.limitations)}${p.stale?'<p class="guided-warning">Условия изменились. Проверьте и сохраните актуальный план перед запуском.</p>':''}<details><summary>Каналы, маски и основания</summary><p>${esc(p.profile_id||'Выберите профиль по задаче')}</p>${profiles.filter(x=>x.id===p.profile_id).map(x=>`<p>${esc(x.reason)}</p><ul>${(x.required||[]).map(r=>`<li>${esc(r.semantic)} · ${esc((r.asset_keys||[]).join(" / "))}${r.resolution?" · "+esc(r.resolution)+" м":""}${r.mask?" · маска качества":""}</li>`).join("")}</ul>`).join('')}</details><div class="assistant-actions"><button>${p.id?'Сохранить условия':'Добавить поиск'}</button>${p.id?button('Запустить','run',`data-id="${esc(p.id)}" ${p.stale?'disabled':''}`)+button('Исключить','remove-plan',`data-id="${esc(p.id)}"`):''}</div></form>`;}
  function render(s,event){if(!s)return;if(s.products)products=s.products;const reset=event?.type==='guided_reset';const drafts=new Map([...root.querySelectorAll(formSelector)].filter(f=>!reset&&f.dataset.dirty).map(f=>[formKey(f),f]));for(const el of root.querySelectorAll('[data-place-search]'))if(![...drafts.values()].some(f=>f.contains(el)))window.SputnikPlaces?.get?.(el)?.destroy();if(reset){pending=false;root.removeAttribute('aria-busy');status('Новая задача помощника. Каталог сохранён.');}const focused=document.activeElement;const caret=focused&&typeof focused.selectionStart==='number'?[focused.selectionStart,focused.selectionEnd]:null;
    const step=s.step||'context';for(const [id]of steps)document.getElementById('guided-'+({context:'context',plan:'plan',results:'results',delivery:'delivery'}[id])).hidden=id!==step;
    for(const b of root.querySelectorAll('[data-step]')){if(b.dataset.step===step)b.setAttribute('aria-current','step');else b.removeAttribute('aria-current');}
    document.getElementById('guided-summary').textContent=`Участков: ${s.areas.length} · интервалов: ${s.intervals.length} · поисков: ${s.plans.length} · выбранных снимков: ${s.selections.length}`;
    context(s);plan(s);
    for(const f of root.querySelectorAll('#guided-context form,#guided-plan form'))f.dataset.revision=s.revision;
    for(const year of root.querySelectorAll('[data-worldcover]'))year.closest('label').hidden=year.closest('form').querySelector('[name="product"]').value!=='esa-worldcover';
    for(const f of root.querySelectorAll(formSelector)){
      const draft=drafts.get(formKey(f));if(draft){f.replaceWith(draft);for(let parent=draft.parentElement;parent&&parent!==root;parent=parent.parentElement)if(parent.tagName==='DETAILS')parent.open=true;}
    }
    for(const f of root.querySelectorAll(formSelector)){
      f.querySelector('[data-draft-notice]')?.remove();
      if(f.dataset.dirty&&Number(f.dataset.revision)!==s.revision){
        const notice=document.createElement('p');notice.dataset.draftNotice='true';notice.className='guided-warning';
        notice.textContent='Условия изменились. Ваши несохранённые правки оставлены на экране и относятся к прежней версии. ';
        const discard=document.createElement('button');discard.type='button';discard.dataset.action='discard-draft';discard.textContent='Отменить эти правки и перечитать';notice.append(discard);f.append(notice);
      }
    }
    const areaDraft=root.querySelector('form[data-form="add-area"]');
    if(areaDraft)window.SputnikPlaces?.mount(areaDraft.querySelector('[data-place-search]'),{onApply(value){
      if(pending)throw new Error('Дождитесь сохранения. Координаты пока не изменены.');
      areaDraft.elements.name.value=value.name;
      value.bbox.forEach((v,i)=>{areaDraft.elements['c'+i].value=Number(v.toFixed(6));});
      areaDraft.placeSelection=value;markDirty(areaDraft);
    }});
    if(focused&&root.contains(focused)){focused.focus({preventScroll:true});if(caret)focused.setSelectionRange(...caret);}
    busyControls();
    if(event?.type==='conflict'||event?.type==='error')status(event.message);
  }
  root.addEventListener('input',e=>{const f=e.target.closest('#guided-context form,#guided-plan form');if(f?.dataset.form==='add-area'&&/^c[0-3]$/.test(e.target.name))delete f.placeSelection;markDirty(f);});
  root.addEventListener('submit',async e=>{const f=e.target.closest('form[data-form]');if(!f)return;e.preventDefault();if(pending){status('Дождитесь сохранения. Новые правки остаются в форме.');return;}const submittedVersion=f.dataset.editVersion;const d=Object.fromEntries(new FormData(f)),s=store.getState(),id=f.dataset.id;const revision=Number(f.dataset.revision);const save=(name,args)=>act(name,args,{revision});
    try{if(f.dataset.form==='goal')await save('context.update',{goal:d.goal});
    if(f.dataset.form==='area'){const a=s.areas.find(a=>a.id===id);await save('area.upsert',{area:{...a,name:d.name}});}
    if(f.dataset.form==='add-area')await save('area.upsert',{area:{name:d.name,bbox:[0,1,2,3].map(i=>Number(d['c'+i])),...(f.placeSelection?{geometry:f.placeSelection.geometry,coordinate_source:f.placeSelection.coordinate_source}:{})}});
    if(f.dataset.form==='interval')await save('interval.upsert',{interval:{...d,...(id?{id}:{})}});
    if(f.dataset.form==='propose')await save('plan.propose',{...(d.area_id?{area_ids:[d.area_id]}:{}),...(d.interval_id?{interval_ids:[d.interval_id]}:{}),...(d.product?{products:[d.product]}:{})});
    if(f.dataset.form==='plan')await save('plan.upsert',{plan:{...d,...(id?{id}:{}),interval_id:d.interval_id||null,release_year:d.release_year?Number(d.release_year):null}});
    if(f.dataset.editVersion===submittedVersion)delete f.dataset.dirty;
    render(store.getState(),{type:'saved'});status('Сохранено. Другие несохранённые правки оставлены в формах.');}catch{} });
  root.addEventListener('click',async e=>{const b=e.target.closest('[data-action]');if(!b)return;if(pending){status('Дождитесь завершения текущего действия. Правки в формах сохраняются.');return;}if(b.dataset.action==='discard-draft'){delete b.closest('form').dataset.dirty;render(store.getState(),{type:'discard'});return;}const id=b.dataset.id;try{switch(b.dataset.action){case'step':await act('step.set',{step:b.dataset.step});break;case'map':await window.Sputnik.showArea(id);break;case'remove-area':await act('area.remove',{id});break;case'remove-interval':await act('interval.remove',{id});break;case'remove-plan':await act('plan.remove',{id});break;case'apply-proposal':await act('proposal.apply',{id});break;case'run':await act('search.run',{plan_ids:[id]});break;case'run-all':{const ids=store.getState().plans.filter(p=>p.enabled!==false&&!p.stale).map(p=>p.id);for(let i=0;i<ids.length;i+=6)await act('search.run',{plan_ids:ids.slice(i,i+6)});break;}}}catch{} });
  root.addEventListener('change',e=>{const edited=e.target.closest('#guided-context form,#guided-plan form');markDirty(edited);if(e.target.name!=='product')return;const f=e.target.closest('[data-form="plan"]');if(!f)return;const select=f.querySelector('[name="profile_id"]');const profiles=products.find(p=>p.id===e.target.value)?.profiles||[];select.innerHTML=options(profiles,profiles[0]?.id);f.querySelector('[data-worldcover]').closest('label').hidden=e.target.value!=='esa-worldcover';});
  function mode(guided){root.hidden=!guided;document.getElementById('manual-workspace').hidden=guided;document.getElementById('assistant-workspace').hidden=true;document.getElementById('manual-mode').setAttribute('aria-pressed',String(!guided));document.getElementById('assistant-mode').setAttribute('aria-pressed',String(guided));if(!guided){requestAnimationFrame(()=>map?.resize());window.selectionWorkspace?.refresh?.().catch(()=>{});}else store.refresh().catch(e=>status(e.message));}
  document.getElementById('manual-mode').addEventListener('click',()=>{mode(false);history.replaceState(null,'','#manual');});document.getElementById('assistant-mode').addEventListener('click',()=>{mode(true);history.replaceState(null,'','#assistant');});
  window.addEventListener('hashchange',()=>mode(location.hash!=='#manual'));store.subscribe(render);
  fetch('/api/catalog').then(r=>r.json()).then(data=>{products=store.getState()?.products||data;render(store.getState());}).catch(e=>status(e.message));
  store.ready.then(s=>{products=s.products||products;render(s);}).catch(e=>status(e.message));
  document.getElementById('guided-reset')?.addEventListener('click',async()=>{if(pending)return;if(!confirm('Начать новую задачу ИИ-помощника? Его условия, поиски, выбранные снимки, черновики и диалог будут очищены. Каталог и использованные квоты сохранятся.'))return;pending=true;busyControls();try{await store.reset();status('Новая задача помощника. Каталог сохранён.');}catch(error){status(error.message);}finally{pending=false;busyControls();}});
  mode(location.hash!=='#manual');
})();
