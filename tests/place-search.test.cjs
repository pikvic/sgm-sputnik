const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.events = {};
    this.textContent = ''; this.value = ''; this.hidden = false; this.disabled = false;
    this.isConnected = true; this.classList = {add() {}};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  addEventListener(name, fn) { (this.events[name] ||= []).push(fn); }
  setAttribute(name, value) { this[name] = value; }
  getAttribute(name) { return this[name] ?? null; }
  querySelector() { return this.details ||= new Element('details'); }
  querySelectorAll() { return []; }
  focus() { this.focused = true; }
  click() { return this.fire('click', {}); }
  async fire(name, event) { for (const fn of this.events[name] || []) await fn(event); }
}
const nodes = root => [root, ...root.children.flatMap(nodes)];
const named = (root, tag, text) => nodes(root).find(n => n.tagName === tag && n.textContent === text);
const inputs = root => nodes(root).filter(n => n.tagName === 'INPUT');
const deferred = () => { let resolve; const promise = new Promise(fn => resolve = fn); return {promise, resolve}; };
const tick = () => new Promise(resolve => setImmediate(resolve));
const local = {id: 'geo:lens', name: 'Старая Линза', point: [60.606, 56.626], source: 'gazetteer', source_name: 'Wikidata · CC0', source_url: 'https://www.wikidata.org/wiki/Q1'};
const city = {id: 'osm:city:1', name: 'Владивосток', point: [131.8855, 43.1155], bbox: [131.5, 42.9, 132.4, 43.4], source: 'osm', source_name: 'OpenStreetMap / Nominatim', source_url: 'https://www.openstreetmap.org/relation/1'};
const requests = [], pending = [], pendingSessions = [];
const context = {window: {}, document: {createElement: tag => new Element(tag)}, AbortController, URLSearchParams,
  fetch: async (url, options) => {
    requests.push({url, options});
    if (url === '/api/assistant/session') return pendingSessions.shift()?.promise || {ok: true};
    const result = pending.shift();
    assert.ok(result, 'each geocode request has a deliberately scheduled response');
    return result.promise;
  }};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/place-search.js'), 'utf8'), context);
const places = context.window.SputnikPlaces;
const json = object => JSON.parse(JSON.stringify(object));

(async () => {
  const root = new Element('div'), applied = [];
  const mounted = places.mount(root, {onApply: value => applied.push(value)});
  assert.equal(places.mount(root, {}), mounted, 'rendering a preserved draft does not remount its search');
  const [query, radius] = inputs(root), find = named(root, 'BUTTON', 'Найти объект');
  assert.equal(query.getAttribute('form'), '', 'helper query is explicitly detached from the surrounding form');
  assert.equal(radius.getAttribute('form'), '', 'an invalid or hidden helper radius cannot participate in surrounding form validation');
  query.value = 'Старая Линза'; await query.fire('input', {});
  assert.equal(requests.length, 0, 'typing does not send an external request');
  const old = deferred(); pending.push(old);
  const searching = find.click(); await tick();
  assert.equal(requests.length, 2, 'session opens before the existing geocoder endpoint');
  assert.match(requests[1].url, /^\/api\/geocode\?/);
  query.value = 'Владивосток'; await query.fire('input', {});
  assert.equal(requests[1].options.signal.aborted, true, 'editing a query aborts its pending lookup');
  old.resolve({ok: true, json: async () => ({items: [local]})}); await searching;
  assert.equal(named(root, 'STRONG', 'Старая Линза'), undefined, 'late old results cannot be displayed under a newer unsent query');
  assert.equal(applied.length, 0);

  const next = deferred(); pending.push(next);
  let prevented = 0, stopped = 0;
  const enter = query.fire('keydown', {key: 'Enter', preventDefault() {prevented++;}, stopPropagation() {stopped++;}});
  await tick(); next.resolve({ok: true, json: async () => ({items: [city], attribution: 'Nominatim'})}); await enter; await tick();
  assert.equal(prevented, 1, 'Enter searches rather than submitting the surrounding area form');
  assert.equal(stopped, 1);
  assert.equal(applied.length, 0, 'finding candidates does not select or save one automatically');
  await named(root, 'BUTTON', 'Использовать охват источника').click();
  assert.equal(applied.length, 1);
  assert.deepEqual(json(applied[0].bbox), city.bbox);
  assert.equal(applied[0].coordinate_source.object_ref, city.id);
  assert.equal(applied[0].coordinate_source.kind, 'geocoder');
  assert.equal(applied[0].source_url, city.source_url);
  assert.match(applied[0].description, /не точная граница/);

  query.value = 'Старая Линза'; await query.fire('input', {});
  const pointResponse = deferred(); pending.push(pointResponse);
  const pointSearch = find.click(); await tick(); pointResponse.resolve({ok: true, json: async () => ({items: [local]})}); await pointSearch;
  await named(root, 'BUTTON', 'Выбрать точку').click();
  assert.equal(radius.value, '', 'the application never supplies an unrequested default radius');
  await named(root, 'BUTTON', 'Использовать точку и радиус').click();
  assert.equal(applied.length, 1, 'a point without an explicit radius cannot overwrite the area');
  radius.value = '2'; await named(root, 'BUTTON', 'Использовать точку и радиус').click();
  assert.equal(applied.length, 2);
  const area = applied[1];
  assert.equal(area.coordinate_source.kind, 'gazetteer');
  assert.equal(area.coordinate_source.object_ref, local.id);
  assert.equal(area.geometry.coordinates[0].length, 73);
  assert.deepEqual(json(area.geometry.coordinates[0][0]), json(area.geometry.coordinates[0].at(-1)));
  assert.ok(area.bbox[0] < local.point[0] && area.bbox[2] > local.point[0]);
  assert.ok(area.bbox[1] < local.point[1] && area.bbox[3] > local.point[1]);

  // Drive the real catalogue callback before MapLibre's deferred load event.
  // A selected circle must stay a circle when sources are eventually created.
  const catalogueNodes = {}, mapEvents = {}, sources = {};
  let applyCatalogue;
  class Map {
    addControl() {}
    on(name, callback) { mapEvents[name] = callback; }
    addSource(name) { sources[name] = {setData(value) { this.data = value; }}; }
    addLayer() {}
    getSource(name) { return sources[name]; }
    getLayer() { return null; }
    getCanvas() { return {style: {}}; }
    fitBounds() {}
  }
  const maplibregl = {Map, NavigationControl: class {}, ScaleControl: class {}};
  const catalogueContext = vm.createContext({maplibregl,
    window: {maplibregl, SputnikPlaces: {mount(_root, options) { applyCatalogue = options.onApply; }}, dispatchEvent() {}},
    document: {getElementById(id) { return catalogueNodes[id] ||= new Element('div'); }, createElement: tag => new Element(tag), addEventListener() {}},
    fetch: async () => ({ok: true, json: async () => []}), Event: class {}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8'), catalogueContext);
  applyCatalogue(area);
  assert.equal(sources['search-area'], undefined, 'the selection happens before map sources exist');
  mapEvents.load();
  assert.deepEqual(json(sources['search-area'].data.geometry), json(area.geometry), 'deferred map load preserves the selected circle instead of substituting its bounding box');

  // Independent pyproj.Geod(ellps='WGS84').fwd goldens, rather than a second
  // implementation of the client formula. Parent separately checked all 73
  // polygon vertices with Geod.inv: maximum distance error < 1.1e-8 metres.
  const geod = [[0, 60.606, 56.643960847760646], [90, 60.63858363334277, 56.62599573507328],
    [180, 60.606, 56.60803910005066], [270, 60.573416366657234, 56.62599573507328]];
  for (const [bearing, lon, lat] of geod) {
    const actual = places.destination(local.point, bearing, 2000);
    assert.ok(Math.abs(actual[0] - lon) < 1e-9 && Math.abs(actual[1] - lat) < 1e-9,
      'WGS84 destination matches independent Geod at bearing ' + bearing);
  }

  for (const radiusKm of ['', 0, NaN, 1001]) assert.throws(() => places.selection(local, {radiusKm}), /радиус/);
  assert.throws(() => places.selection(local, {useExtent: true}), /границ/);
  assert.throws(() => places.selection({...local, point: [179.999, 43]}, {radiusKm: 2}), /180°/);
  assert.throws(() => places.selection({...local, point: [30, 89.99]}, {radiusKm: 2}), /полюса/);
  assert.throws(() => places.selection({...local, point: [null, 43]}, {radiusKm: 2}), /WGS 84/);

  query.value = 'Ошибка'; await query.fire('input', {});
  const failure = deferred(); pending.push(failure);
  const failed = find.click(); await tick(); failure.resolve({ok: false, json: async () => ({error: 'Источник временно недоступен'})}); await failed;
  assert.equal(find.disabled, false);
  assert.ok(nodes(root).some(n => n.textContent === 'Источник временно недоступен'));

  query.value = 'Медленный старт'; await query.fire('input', {});
  const slowSession = deferred(); pendingSessions.push(slowSession);
  const requestCount = requests.length, slowSearch = find.click(); await tick();
  query.value = 'Новое название'; await query.fire('input', {});
  slowSession.resolve({ok: true}); await slowSearch;
  assert.equal(requests.length, requestCount + 1, 'a stale session continuation never starts an external geocoder request');

  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  const manual = html.split('id="manual-workspace"')[1].split('</main>')[0];
  assert.match(manual, /id="catalog-place-search"/, 'the restored catalogue exposes its search outside the hidden legacy assistant');
  console.log('place search: visible catalogue, explicit choice/radius, geocoder provenance, Enter, no per-key calls, abort/late results, errors and geometry guards PASS');
})().catch(error => { console.error(error); process.exitCode = 1; });
