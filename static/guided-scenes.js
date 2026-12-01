"use strict";
(() => {
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const keyOf = (run, item) => run + "\n" + item;
  const day = value => value ? String(value).slice(0, 10) : "Дата не указана";
  const percent = value => typeof value === "number" && Number.isFinite(value) ? value.toFixed(1) + "%" : "неизвестен";
  const rectangle = bbox => { const [w,s,e,n] = bbox; return {type:"Polygon",coordinates:[[[w,s],[e < w ? e + 360 : e,s],[e < w ? e + 360 : e,n],[w,n],[w,s]]]}; };
  function validBox(b) { return Array.isArray(b) && b.length === 4 && b.every(Number.isFinite) && b[0] >= -180 && b[0] <= 180 && b[2] >= -180 && b[2] <= 180 && b[1] >= -90 && b[3] <= 90 && b[1] < b[3] && b[0] !== b[2] && !(b[0] === 180 && b[2] === -180); }
  function validGeometry(g) {
    if(g?.type !== "Polygon" || g.coordinates?.length !== 1) return false;
    const r = g.coordinates[0];
    return Array.isArray(r) && r.length >= 4 && r.length <= 150 && r.every(p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite) && p[0] >= -540 && p[0] <= 540 && Math.abs(p[1]) <= 90) && JSON.stringify(r[0]) === JSON.stringify(r.at(-1));
  }
  function temporal(run, item = {}) {
    const product = run.query?.product || run.product;
    if(product === "jrc-gsw") return "Историческая сводка воды 1984–2020 (v1.3)";
    if(product === "alos-dem") return "Статическая DSM; исходные наблюдения 2006–2011";
    if(product === "usgs-3dep") return "Статический рельеф США; исходная эпоха уточняется";
    if(product === "copernicus-dem") return "Статическая модель поверхности; дата STAC не является датой съёмки участка";
    const interval = item.start_date || item.end_date ? `${day(item.start_date || item.date)} — ${day(item.end_date || item.start_date || item.date)}` : day(item.date);
    if(product === "modis-lst") return "Восьмисуточный композит: " + interval;
    if(product === "esa-worldcover") return "Годовая карта покрова: " + interval;
    return interval;
  }
  function areaPayload(area, bbox, geometryText, geometryChanged) {
    if(geometryChanged) {
      const geometry = JSON.parse(geometryText);
      if(!validGeometry(geometry)) throw Error("Нужен GeoJSON Polygon с одним замкнутым кольцом до 150 вершин. Окончательная проверка выполняется сервером.");
      return {id:area.id,name:area.name,geometry,coordinate_source:{kind:"user",label:"GeoJSON, введённый пользователем"}};
    }
    if(!validBox(bbox)) throw Error("Проверьте границы WGS 84: долготы от −180 до 180, широты от −90 до 90, юг меньше севера. Для перехода через 180° запад может быть больше востока.");
    if(JSON.stringify(bbox) === JSON.stringify(area.bbox)) return structuredClone(area);
    return {id:area.id,name:area.name,bbox,coordinate_source:{kind:"user",label:"Прямоугольник, заданный пользователем"}};
  }
  // Pure helpers are exposed for the component's regression tests, without a second store.
  window.SputnikSceneHelpers = {temporal,percent,rectangle,validBox,validGeometry,areaPayload,keyOf};
  let state, root, api, list, status, resultMap, modalMap, dialog, modalArea, modalOriginalFocus, modalBaseRevision;
  let active = null, generation = 0, resetGeneration = 0, signature = "", filter = "", selectedOnly = false, observer, resizeObserver;
  let loading = 0, waiting = [], detailCache = new Map(), pendingSelections = new Set(), drawing = false, firstCorner = null;
  const empty = {type:"FeatureCollection",features:[]};
  const feature = geometry => geometry ? {type:"Feature",geometry,properties:{}} : empty;
  const productName = product => state?.products?.find(p => p.id === product)?.name || product || "Продукт";
  const findRun = id => state?.runs?.find(r => r.id === id);
  const findItem = (run, id) => run?.items?.find(i => i.id === id);
  const choice = (run, item) => state?.selections?.find(s => s.run_id === run && s.item_id === item);
  const note = text => { if(status) status.textContent = text; };
  function createMap(container, message) {
    if(!window.maplibregl || typeof window.maplibregl.Map !== "function") { message.textContent = "Карта недоступна в этом браузере. Координаты и GeoJSON остаются доступны."; return null; }
    const holder = {map:null,ready:false,data:null};
    try {
      // Some shipped MapLibre builds do not export supported(). Construction is
      // the final capability check, and WebGL failure must not abort the forms.
      if(typeof window.maplibregl.supported === "function" && !window.maplibregl.supported()) { message.textContent = "Карта недоступна в этом браузере. Координаты и GeoJSON остаются доступны."; return null; }
      holder.map = new window.maplibregl.Map({container,center:[105,55],zoom:2,attributionControl:true,
        style:{version:8,sources:{base:{type:"raster",tiles:["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],tileSize:256,attribution:'© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap contributors</a>'}},layers:[{id:"base",type:"raster",source:"base"}]}});
      holder.map.addControl(new window.maplibregl.NavigationControl({showCompass:false}),"top-right");
      holder.map.addControl(new window.maplibregl.ScaleControl({unit:"metric"}),"bottom-left");
      holder.map.on("load",() => {
        for(const [name,color] of [["aoi","#e4a818"],["footprint","#008ac5"]]) {
          holder.map.addSource(name,{type:"geojson",data:empty});
          holder.map.addLayer({id:name+"-fill",type:"fill",source:name,paint:{"fill-color":color,"fill-opacity":0.12}});
          holder.map.addLayer({id:name+"-line",type:"line",source:name,paint:{"line-color":color,"line-width":3}});
        }
        holder.ready = true;if(holder.data) updateMap(holder,holder.data);
      });
      holder.map.on("error",() => { message.textContent = "Часть слоёв карты недоступна. Геометрия и метаданные сохранены; превью показано отдельно."; });
      return holder;
    } catch { message.textContent = "Не удалось открыть карту. Используйте координаты и GeoJSON."; return null; }
  }
  function updateMap(holder, data) {
    if(!holder) return;
    holder.data = data;if(!holder.ready) return;
    const map = holder.map;
    for(const name of ["scene-raster"]) { if(map.getLayer(name)) map.removeLayer(name);if(map.getSource(name)) map.removeSource(name); }
    if(data.tilejson) {
      map.addSource("scene-raster",{type:"raster",url:data.tilejson,tileSize:256,attribution:"Microsoft Planetary Computer"});
      map.addLayer({id:"scene-raster",type:"raster",source:"scene-raster",paint:{"raster-fade-duration":0}},"aoi-fill");
    }
    map.getSource("aoi").setData(feature(data.geometry));
    map.getSource("footprint").setData(feature(data.footprint));
    if(data.bbox) {
      const [w,s,e,n] = data.bbox;
      map.fitBounds([[w,Math.max(-85,s)],[e < w ? e + 360 : e,Math.min(85,n)]],{padding:42,maxZoom:15,duration:0});
    }
    map.resize();
  }
  function detail(runId,itemId) {
    const key = keyOf(runId,itemId);
    if(detailCache.has(key)) return detailCache.get(key);
    const promise = new Promise((resolve,reject) => { waiting.push({runId,itemId,resolve,reject});pump(); });
    detailCache.set(key,promise);promise.catch(()=>detailCache.delete(key));return promise;
  }
  function pump() {
    while(loading < 2 && waiting.length) {
      const job = waiting.shift();loading++;
      api.store.command("scene.detail",{run_id:job.runId,item_id:job.itemId}).then(r => job.resolve(r.result.detail),job.reject).finally(() => {loading--;pump();});
    }
  }
  function thumbnail(el) {
    const runId = el.dataset.run, itemId = el.dataset.item, observed=resetGeneration;
    detail(runId,itemId).then(d => {
      if(observed!==resetGeneration)return;
      for(const row of list.querySelectorAll(".gs-thumb")) if(row.dataset.run === runId && row.dataset.item === itemId) {
        row.replaceChildren();if(d.preview) { const image=document.createElement("img");image.src=d.preview;image.alt="Превью сцены "+itemId;image.loading="lazy";image.onerror=()=>{row.textContent="Превью недоступно";};row.append(image); } else row.textContent="Нет готового превью";
      }
    }).catch(() => { if(observed===resetGeneration&&el.isConnected) el.textContent="Превью недоступно"; });
  }
  function renderList() {
    if(!state) return;
    const focused = document.activeElement?.dataset;
    observer?.disconnect();
    list.innerHTML = (state.runs || []).map(run => {
      const items=(run.items || []).filter(item => (!selectedOnly || choice(run.id,item.id)) && (!filter || [run.plan_name,item.id,item.platform,temporal(run,item)].join(" ").toLocaleLowerCase().includes(filter)));
      const q=run.query || {}, area=run.area || {};
      return `<section class="gs-group"><header><h3>${esc(run.plan_name || "Поиск из каталога")}</h3><span>${esc(productName(q.product))} · ${esc(run.status)}</span></header><details><summary>Фактические условия и происхождение</summary><p>${esc(area.name)} · ${esc(q.bbox?.join(", "))} · WGS 84</p><p>${q.start?esc(q.start+" — "+q.end):esc(temporal(run))}</p><p>Профиль: ${esc(run.profile_id)} v${esc(run.profile_version)} · Выполнение: ${esc(run.id)} · Проверено: ${esc(run.checked_at || "ещё выполняется")}</p></details>${run.historical?'<p class="gs-warning">Сохранённая выдача для прежних условий. Её выбор и происхождение сохранены.</p>':''}${run.error?`<p class="gs-warning">${esc(typeof run.error === "object" ? run.error.message : run.error)}</p>`:''}${items.map(item => {
        const selected=choice(run.id,item.id), key=keyOf(run.id,item.id), busy=pendingSelections.has(key);
        return `<article class="gs-row ${active?.key === key?'is-focused':''}" data-run="${esc(run.id)}" data-item="${esc(item.id)}"><input type="checkbox" data-action="select" data-run="${esc(run.id)}" data-item="${esc(item.id)}" aria-label="${selected?'Убрать':'Выбрать'} ${esc(item.id)} из ${esc(run.plan_name)}" ${selected?'checked':''} ${busy?'disabled':''}><button type="button" class="gs-thumb" data-action="focus" data-run="${esc(run.id)}" data-item="${esc(item.id)}" aria-label="Превью и карта ${esc(item.id)}">Превью…</button><div><h4>${esc(temporal(run,item))}</h4><p>${esc(item.platform || productName(q.product))} · Геометрический охват: ${percent(item.overlap_percent)}</p><p>Облачность всей сцены: ${typeof item.cloud === 'number'?percent(item.cloud):'не указана / не применима'}</p><p class="muted">${esc(item.id)}${item.polarizations?' · '+esc(item.polarizations.join(', ')):''}${item.orbit?' · '+esc(item.orbit):''}</p></div><button type="button" data-action="focus" data-run="${esc(run.id)}" data-item="${esc(item.id)}">На карте</button></article>`;
      }).join('') || `<p class="muted">${filter || selectedOnly?'Нет записей по фильтру.':run.next?'На этой странице нет пересечений. Можно получить следующую страницу.':run.status === 'running'?'Поиск выполняется…':'Записей нет.'}</p>`}<div class="gs-run-actions">${run.next && !run.limited?`<button type="button" data-action="more" data-run="${esc(run.id)}">Следующая страница этого поиска</button>`:''}${run.limited?'<p class="muted">Достигнут предел 200 записей. Уточните поиск.</p>':''}<button type="button" data-action="retry" data-run="${esc(run.id)}">Повторить поиск</button></div></section>`;
    }).join('') || '<p class="muted">Выполните именованные поиски на втором такте. Все выдачи сохранятся здесь.</p>';
    for(const el of list.querySelectorAll(".gs-thumb")) observer ? observer.observe(el) : thumbnail(el);
    if(focused?.action && focused.run && focused.item) for(const el of list.querySelectorAll("[data-action]")) if(el.dataset.action === focused.action && el.dataset.run === focused.run && el.dataset.item === focused.item) {el.focus({preventScroll:true});break;}
    document.getElementById("gs-selected").textContent = `Выбрано снимков: ${state.selections?.length || 0}. Каналы и маски определяются серверным профилем задачи.`;
  }
  async function focusScene(runId,itemId) {
    const run=findRun(runId), item=findItem(run,itemId);if(!item) return;
    const request=++generation;active={runId,itemId,key:keyOf(runId,itemId)};renderList();
    document.getElementById("gs-detail-title").textContent = `${run.plan_name} · ${temporal(run,item)}`;
    document.getElementById("gs-detail").textContent="Загружаю карточку…";
    document.getElementById("gs-preview").replaceChildren();
    updateMap(resultMap,{geometry:run.area?.geometry || run.query.geometry,bbox:run.query.bbox,footprint:item.geometry});
    // Only the explicit scene_focused event enters this path. Thumbnail reads,
    // polling and selection updates must keep the user's scroll position.
    requestAnimationFrame(()=>{if(request === generation)root.querySelector(".gs-map-panel")?.scrollIntoView({block:"start",behavior:"auto"});});
    try {
      const d=await detail(runId,itemId);if(request !== generation || active?.key !== keyOf(runId,itemId)) return;
      updateMap(resultMap,{geometry:run.area?.geometry || run.query.geometry,bbox:run.query.bbox,footprint:item.geometry,tilejson:d.tilejson});
      const preview=document.getElementById("gs-preview");preview.replaceChildren();
      if(d.preview) {const image=document.createElement("img");image.src=d.preview;image.alt="Обзор выбранной сцены "+item.id;image.onerror=()=>{preview.textContent="Изображение недоступно. Геометрия и файлы остаются доступны.";};preview.append(image);} else preview.textContent="Готового превью нет. На карте доступны область поиска и footprint; исходник можно выбрать в пакет.";
      document.getElementById("gs-detail").innerHTML=`<p>${esc(productName(run.query.product))} · ${esc(temporal(run,item))}</p><p>Охват участка: ${percent(item.overlap_percent)} · Облачность всей сцены: ${typeof item.cloud==='number'?percent(item.cloud):'не указана / не применима'}</p>${d.preview_note?`<p class="gs-warning">${esc(d.preview_note)}</p>`:''}<p class="muted">${d.tilejson?'На карте геопривязанные тайлы поставщика.':'На карте подложка и геометрия; подложка не является изображением выбранной сцены.'} Обычное превью показано отдельно.</p><details><summary>Доступные ресурсы и метаданные</summary><p>Выбор снимка использует состав профиля ${esc(run.profile_id)}, а не все перечисленные файлы.</p><ul>${(d.files||[]).map(f=>`<li>${esc(f.title||f.key)} · ${typeof f.size==='number'?f.size.toLocaleString('ru-RU')+' байт':'размер уточняется'} <a href="/api/download?${esc(new URLSearchParams({product:run.query.product,id:item.id,asset:f.key}))}" target="_blank" rel="noopener">Оригинал</a></li>`).join('')}</ul><pre>${esc(JSON.stringify(d.metadata,null,2))}</pre></details>${d.source?`<a href="${esc(d.source)}" target="_blank" rel="noopener">Запись поставщика</a>`:''}`;
    } catch(error) {if(request === generation) document.getElementById("gs-detail").textContent=error.message;}
  }
  function modalBox() {return [...dialog.querySelectorAll("[data-coordinate]")].map(e=>e.value.trim() ? Number(e.value) : NaN);}
  function draftFromBox(b) {
    dialog.querySelectorAll("[data-coordinate]").forEach((el,i)=>{el.value=b[i];});
    const g=rectangle(b);dialog.querySelector("textarea").value=JSON.stringify(g,null,2);dialog.dataset.geometryChanged="false";
    updateMap(modalMap,{geometry:g,bbox:b});
  }
  function openArea(id) {
    const area=state?.areas?.find(a=>a.id===id);if(!area)return;
    if(dialog.open)dialog.close();modalArea=structuredClone(area);modalBaseRevision=state.revision;modalOriginalFocus=document.activeElement;
    if(!modalOriginalFocus || modalOriginalFocus === document.body)modalOriginalFocus=[...document.querySelectorAll('[data-action="map"]')].find(el=>el.dataset.id === id);
    drawing=false;firstCorner=null;
    dialog.querySelector("h2").textContent=area.name;dialog.querySelector("[role=status]").textContent="Перемещение и масштабирование карты не меняют область поиска.";
    dialog.querySelectorAll("[data-coordinate]").forEach((el,i)=>{el.value=area.bbox[i];});
    dialog.querySelector("textarea").value=JSON.stringify(area.geometry || rectangle(area.bbox),null,2);dialog.dataset.geometryChanged="false";
    dialog.showModal();updateMap(modalMap,{geometry:area.geometry || rectangle(area.bbox),bbox:area.bbox});requestAnimationFrame(()=>modalMap?.map.resize());
  }
  function mount(target, context) {
    root=target;api=context;
    root.innerHTML=`<section class="panel gs-map-panel"><p class="eyebrow">Такт 3</p><h2 id="gs-detail-title">Посмотрите и выберите снимки</h2><div id="gs-map" class="gs-map" aria-label="Область поиска и footprint выбранной сцены"></div><p id="gs-map-note" class="muted"></p><p class="gs-legend"><span>▰ Область поиска</span><span>▱ Footprint сцены</span></p><details><summary>Крупное превью сцены</summary><div id="gs-preview" class="gs-preview">Выберите строку выдачи.</div></details><div id="gs-detail"></div></section><section class="panel"><h2>Общая выдача</h2><div class="gs-filters"><label>Фильтр по названию, дате или платформе<input type="search" id="gs-filter"></label><label><input type="checkbox" id="gs-only-selected"> Только выбранные</label></div><p class="muted">Геометрический охват и облачность всей сцены не подтверждают отсутствие облаков внутри участка. Качество пикселей отдельно не проверено.</p><p id="gs-status" role="status" aria-live="polite"></p><div id="gs-list"></div></section><section class="panel gs-selection"><p id="gs-selected"></p><button type="button" data-action="delivery" class="primary">Проверить пакет →</button></section>`;
    list=document.getElementById("gs-list");status=document.getElementById("gs-status");
    resultMap=createMap(document.getElementById("gs-map"),document.getElementById("gs-map-note"));
    const modalRoot=document.getElementById("guided-map-root");
    modalRoot.innerHTML=`<dialog class="gs-modal" aria-labelledby="gs-modal-title"><header><h2 id="gs-modal-title"></h2><button type="button" data-modal="close" autofocus>Закрыть</button></header><div id="gs-modal-map" class="gs-map"></div><p id="gs-modal-map-note" class="muted"></p><div class="gs-coordinate-fields">${["Запад","Юг","Восток","Север"].map((t,i)=>`<label>${t}, °<input type="number" step="any" data-coordinate="${i}" required></label>`).join('')}</div><p class="muted">WGS 84. Числовые границы — охватывающий прямоугольник. Их изменение заменяет форму прямоугольником. Без изменений исходный Polygon сохраняется.</p><div class="gs-run-actions"><button type="button" data-modal="draw">Выделить прямоугольник</button><button type="button" data-modal="view">Взять текущий вид карты</button></div><details><summary>Редактировать GeoJSON Polygon</summary><label>Одно замкнутое кольцо, без отверстий<textarea rows="5" spellcheck="false"></textarea></label></details><p role="status" aria-live="polite"></p><button type="button" class="primary" data-modal="apply">Применить область</button></dialog>`;
    dialog=modalRoot.querySelector("dialog");modalMap=createMap(document.getElementById("gs-modal-map"),document.getElementById("gs-modal-map-note"));
    dialog.addEventListener("close",()=>{drawing=false;firstCorner=null;const trigger=modalOriginalFocus?.isConnected ? modalOriginalFocus : [...document.querySelectorAll('[data-action="map"]')].find(el=>el.dataset.id === modalArea?.id);trigger?.focus?.({preventScroll:true});});
    dialog.addEventListener("input",e=>{if(e.target.matches("textarea"))dialog.dataset.geometryChanged="true";});
    dialog.addEventListener("change",e=>{
      if(e.target.matches("[data-coordinate]")){const b=modalBox();if(validBox(b))draftFromBox(b);}
      if(e.target.matches("textarea"))try{const g=JSON.parse(e.target.value);if(validGeometry(g))updateMap(modalMap,{geometry:g});}catch{}
    });
    dialog.addEventListener("click",async e=>{
      const action=e.target.closest("[data-modal]")?.dataset.modal;if(!action)return;
      const message=dialog.querySelector("[role=status]");
      if(action === "close")dialog.close();
      if(action === "draw") {drawing=!!modalMap;firstCorner=null;message.textContent=drawing?"Щёлкните два противоположных угла прямоугольника. Затем примените область.":"Карта недоступна. Введите числовые координаты.";}
      if(action === "view" && modalMap) {const b=modalMap.map.getBounds(),box=[((b.getWest()+180)%360+360)%360-180,b.getSouth(),((b.getEast()+180)%360+360)%360-180,b.getNorth()];if(validBox(box) && b.getEast()-b.getWest()<360){draftFromBox(box);message.textContent="Вид карты перенесён в черновик. Для изменения поиска нажмите «Применить область».";}else message.textContent="Слишком широкий вид карты. Приблизьте нужный участок или введите координаты.";}
      if(action === "apply") {
        const button=e.target;button.disabled=true;
        try { const area=areaPayload(modalArea,modalBox(),dialog.querySelector("textarea").value,dialog.dataset.geometryChanged === "true");await api.store.command("area.upsert",{area},{revision:modalBaseRevision});dialog.close();note("Область сохранена. Старые выдачи и выбор сохранили прежние условия."); }
        catch(error){message.textContent=error.status === 409 ? "Подбор изменился после открытия карты. Черновик не применён. Закройте карту и откройте участок заново, чтобы увидеть актуальные условия. Ваш черновик пока остаётся в этом окне." : error.message;}finally{button.disabled=false;}
      }
    });
    modalMap?.map.on("click",e=>{if(!drawing)return;if(!firstCorner){firstCorner=e.lngLat;dialog.querySelector("[role=status]").textContent="Выберите противоположный угол.";}else{const other=e.lngLat;const b=[Math.min(firstCorner.lng,other.lng),Math.min(firstCorner.lat,other.lat),Math.max(firstCorner.lng,other.lng),Math.max(firstCorner.lat,other.lat)];drawing=false;firstCorner=null;if(validBox(b))draftFromBox(b);}});
    if(window.IntersectionObserver)observer=new IntersectionObserver(entries=>{for(const entry of entries)if(entry.isIntersecting){observer.unobserve(entry.target);thumbnail(entry.target);}},{rootMargin:"120px"});
    if(window.ResizeObserver){resizeObserver=new ResizeObserver(()=>{resultMap?.map.resize();if(dialog.open)modalMap?.map.resize();});resizeObserver.observe(root);resizeObserver.observe(modalRoot);}
    root.addEventListener("input",e=>{if(e.target.id === "gs-filter"){filter=e.target.value.trim().toLocaleLowerCase();renderList();}});
    root.addEventListener("change",async e=>{
      if(e.target.id === "gs-only-selected"){selectedOnly=e.target.checked;renderList();return;}
      if(e.target.dataset.action !== "select")return;
      const run=e.target.dataset.run,item=e.target.dataset.item,key=keyOf(run,item),selected=choice(run,item);pendingSelections.add(key);e.target.disabled=true;
      try {await api.store.command(selected?"scene.remove":"scene.select",selected?{id:selected.id}:{run_id:run,item_id:item});note(selected?"Снимок убран из пакета.":"Снимок добавлен вместе с ресурсами профиля.");}
      catch(error){if(error.code!=='operation_superseded')note(error.message+(error.details?.missing?" "+JSON.stringify(error.details.missing):""));}
      finally{pendingSelections.delete(key);renderList();}
    });
    root.addEventListener("click",async e=>{
      const b=e.target.closest("button[data-action]");if(!b)return;
      try {if(b.dataset.action === "focus")await api.focusScene(b.dataset.run,b.dataset.item);
        if(b.dataset.action === "more" || b.dataset.action === "retry"){b.disabled=true;await api.store.command(b.dataset.action === "more"?"search.more":"search.retry",{run_id:b.dataset.run});}
        if(b.dataset.action === "delivery")await api.store.command("step.set",{step:"delivery"});
      }catch(error){if(error.code!=='operation_superseded')note(error.message);}finally{b.disabled=false;}
    });
  }
  function onState(value,event) {
    state=value;if(!state)return;
    if(event?.type==='guided_reset'){
      generation++;resetGeneration++;active=null;signature="";filter="";selectedOnly=false;drawing=false;firstCorner=null;
      observer?.disconnect();pendingSelections.clear();detailCache.clear();
      for(const job of waiting)job.reject(Object.assign(new Error('Задача помощника сброшена.'),{code:'operation_superseded'}));waiting=[];
      if(dialog?.open)dialog.close();modalArea=null;modalOriginalFocus=null;modalBaseRevision=null;
      for(const input of dialog?.querySelectorAll('input,textarea')||[])input.value='';
      document.getElementById('gs-filter').value='';document.getElementById('gs-only-selected').checked=false;
      document.getElementById('gs-detail-title').textContent='Посмотрите и выберите снимки';document.getElementById('gs-preview').textContent='Выберите строку выдачи.';document.getElementById('gs-detail').replaceChildren();
      updateMap(resultMap,{});updateMap(modalMap,{});resultMap?.map.jumpTo?.({center:[105,55],zoom:2});modalMap?.map.jumpTo?.({center:[105,55],zoom:2});
      if(dialog){dialog.querySelector('h2').textContent='';dialog.querySelector('[role=status]').textContent='';dialog.dataset.geometryChanged='false';for(const el of dialog.querySelectorAll('details'))el.open=false;}
      note('');
    }
    if(dialog?.open && state.revision !== modalBaseRevision)dialog.querySelector("[role=status]").textContent="Подбор изменился после открытия карты. Этот черновик относится к прежней ревизии; применение потребует открыть актуальный участок заново.";
    const next=JSON.stringify([state.runs,state.selections]);if(next !== signature){signature=next;renderList();}
    if(event?.type === "area_shown")openArea(event.payload.area_id);
    if(event?.type === "scene_focused")focusScene(event.payload.run_id,event.payload.item_id);
    if(event?.type === "step_changed" || event?.type === "restored")requestAnimationFrame(()=>resultMap?.map.resize());
  }
  window.Sputnik.register("scenes",{mount,onState,unmount(){observer?.disconnect();resizeObserver?.disconnect();resultMap?.map.remove();modalMap?.map.remove();dialog?.remove();}});
})();
