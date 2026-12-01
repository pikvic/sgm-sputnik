"use strict";
(() => {
  let root, api, state, mode="crop", pending=false, message="";
  let modeInitialized=false, observedPackage=null, observedEstimate=null, generation=0;
  function synchronizeMode(value,event){
    const pkg=value.package, estimate=value.estimate;
    const estimateKey=estimate?JSON.stringify([estimate.mode,estimate.checked_at,estimate.selection_ids]):null;
    const packageId=value.package_id||pkg?.id||null;
    if(!modeInitialized){
      mode=estimate&&(!pkg||estimate.checked_at>pkg.created_at)?estimate.mode:pkg?.mode||estimate?.mode||"crop";
      modeInitialized=true;
    }else if(packageId&&packageId!==observedPackage&&pkg?.mode){
      mode=pkg.mode;
    }else if(estimateKey&&estimateKey!==observedEstimate){
      mode=estimate.mode;
    }else if(event?.type==='package_estimated'&&estimate){
      mode=estimate.mode;
    }else if(event?.type==='package_updated'&&['package.prepare','package.retry'].includes(event.reason)&&pkg?.mode){
      mode=pkg.mode;
    }
    observedPackage=packageId;observedEstimate=estimateKey;
  }
  const esc=value=>String(value??"").replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const bytes=n=>n==null?"Размер уточняется":n>=1024**3?(n/1024**3).toFixed(2)+" ГиБ":n>=1024**2?(n/1024**2).toFixed(1)+" МиБ":n+" байт";
  const statuses={queued:"В очереди",running:"Подготавливается",ready:"Готов",partial:"Частичный результат",error:"Ошибка",expired:"Срок хранения истёк",empty:"Нет допустимых пикселей",unsupported:"Не поддержано"};
  const button=(label,action,disabled=false)=>`<button type="button" data-package-action="${action}" ${disabled?'disabled':''}>${label}</button>`;
  function render(){
    if(!state||!root)return;
    const selected=state.selections||[],groups=new Map();
    for(const selection of selected){const key=selection.run_id||selection.id;if(!groups.has(key))groups.set(key,[]);groups.get(key).push(selection);}
    const estimate=state.estimate, matching=estimate&&estimate.mode===mode&&JSON.stringify([...(estimate.selection_ids||[])].sort())===JSON.stringify(selected.map(s=>s.id).sort());
    const pkg=state.package, stale=state.package_stale||pkg&&pkg.mode!==mode||pkg?.selection_ids&&JSON.stringify([...pkg.selection_ids].sort())!==JSON.stringify(selected.map(s=>s.id).sort());
    const unsupported=mode==='crop'&&selected.some(s=>state.products?.find(p=>p.id===s.product)?.capabilities?.crop!=='supported');
    root.innerHTML=`<section class="panel guided-package"><p class="eyebrow">Такт 4</p><h2>Состав пакета по поискам</h2>${!selected.length?'<p>Выберите конкретные снимки в общей выдаче.</p>':''}
      ${[...groups.values()].map(rows=>`<article class="guided-package-group"><h3>${esc(rows[0].plan_name||'Сохранённый поиск')}</h3><p>${rows.length} снимков · ${rows.reduce((n,s)=>n+s.files.length,0)} файлов по профилям</p>${rows.map(s=>`<p><strong>${esc(s.product)}</strong> · ${esc(s.item_id)}</p><p class="muted">${esc(s.start_date||s.date||'Временная опора продукта')}${s.end_date?' — '+esc(s.end_date):''} · ${esc(s.role||'')}</p><p>${esc(s.files.map(f=>f.asset).join(', '))}</p><p class="muted">Область: ${esc(s.area?.name||s.query?.bbox?.join(', ')||'сохранённая геометрия поиска')}${s.historical?' · материалы прежних условий':''}</p>`).join('')}</article>`).join('')}
      <label class="guided-package-choice"><input type="radio" name="package-mode" value="crop" ${mode==='crop'?'checked':''}> Обрезать по сохранённой области каждого выбора</label><p class="muted">Предлагается по умолчанию для поддержанных профилей. Исходные сетки, числа, маски и масштаб сохраняются; настройки просмотра не применяются.</p>
      <label class="guided-package-choice"><input type="radio" name="package-mode" value="original" ${mode==='original'?'checked':''}> Получить исходные файлы без преобразований</label>
      ${unsupported?'<p class="guided-package-warning">Часть выбранных профилей пока не поддерживает обрезку. Можно получить оригиналы либо исключить эти снимки из пакета.</p>':''}
      <div class="assistant-actions">${button('Уточнить объём','estimate',pending||!selected.length)}${button('Подготовить пакет','prepare',pending||!selected.length||unsupported)}</div>
      ${matching?`<section class="guided-package-estimate"><h3>Оценка объёма</h3><p>Известный объём оригиналов: ${bytes(estimate.known_source_bytes)}; без известного размера: ${estimate.unknown_source_count}.</p><p>Размер обрезок и ZIP уточняется при подготовке.</p><p class="muted">Основание: STAC / HEAD, проверка ${esc(new Date(estimate.checked_at).toLocaleString('ru-RU'))}. Это не измеренный размер готового архива.</p>${estimate.groups.map(g=>`<p>${esc(g.name)}: ${bytes(g.known_source_bytes)}, неизвестно: ${g.unknown_source_count}</p>`).join('')}${estimate.warnings.map(w=>`<p class="muted">${esc(w)}</p>`).join('')}</section>`:estimate?'<p class="muted">Оценка относится к прежнему составу или способу подготовки.</p>':''}
      ${pkg?`<section class="guided-package-result"><h3>${esc(statuses[pkg.status]||pkg.status)}</h3>${stale?'<p class="guided-package-warning">Этот пакет относится к прежнему составу или способу подготовки. Его файлы сохраняются до истечения срока.</p>':''}<p>Срок хранения: ${esc(pkg.expires?new Date(pkg.expires).toLocaleString('ru-RU'):'уточняется')}</p>${Object.entries(pkg.parts||{}).map(([key,p])=>`<p>${esc(p.filename?.split('/').at(-1)?.slice(0,20)||key.slice(0,16))} · ${esc(statuses[p.status]||p.status)} ${p.bytes?'· '+bytes(p.bytes):''}${p.error?' · '+esc(p.error.message||p.error):''}</p>`).join('')}${pkg.error?`<p role="alert">${esc(pkg.error)}</p>`:''}${pkg.download_url?`<p>Фактический архив: ${bytes(pkg.bytes)}</p><a class="guided-package-download" href="${esc(pkg.download_url)}" download>${pkg.status==='partial'?'Скачать частичный пакет':'Скачать пакет с паспортом'}</a>`:''}<div class="assistant-actions">${button('Проверить состояние','refresh',pending)}${['partial','error'].includes(pkg.status)&&pkg.error_code!=='obsolete_recipe'?button('Повторить неудавшиеся части','retry',pending):''}</div></section>`:''}
      <p class="muted">Общий объём учитывает одинаковые исходники один раз. Разные обрезки одного снимка хранятся отдельно.</p><p class="muted">Пакет — временные файлы и паспорт фактических условий. Научную интерпретацию выполняет исследователь.</p><p role="status" aria-live="polite">${esc(message)}</p></section>`;
  }
  async function action(name,args={}){if(pending)return;const observed=generation;pending=true;message="Выполняется…";render();try{await api.store.command(name,args);if(observed===generation)message="Действие выполнено.";}catch(error){if(observed===generation)message=error.message;}finally{if(observed===generation){pending=false;state=api.store.getState();render();}}}
  window.Sputnik.register('package',{
    mount(target,shared){root=target;api=shared;root.addEventListener('change',e=>{if(e.target.name==='package-mode'){mode=e.target.value;message="Способ подготовки изменён. Можно уточнить объём или запустить новый пакет.";render();}});root.addEventListener('click',async e=>{const target=e.target.closest('[data-package-action]');if(!target)return;const kind=target.dataset.packageAction;if(kind==='refresh'){const observed=generation;try{await api.store.refresh();if(observed===generation)message="Состояние обновлено.";}catch(error){if(observed===generation)message=error.message;}if(observed===generation)render();}else if(kind==='retry')action('package.retry',{id:state.package_id});else action('package.'+kind,{mode});});},
    onState(value,event){if(event?.type==='guided_reset'){generation++;mode="crop";pending=false;message="";modeInitialized=false;observedPackage=null;observedEstimate=null;}synchronizeMode(value,event);state=value;render();}
  });
})();
