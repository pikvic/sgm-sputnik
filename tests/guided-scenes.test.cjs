"use strict";
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),path=require('node:path');
const window={Sputnik:{register(name,component){assert.equal(name,'scenes');window.component=component;}}};
const document={};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../static/guided-scenes.js'),'utf8'),{window,document,structuredClone,console,URLSearchParams,Set,Map,requestAnimationFrame:fn=>fn()});
const h=window.SputnikSceneHelpers,plain=x=>JSON.parse(JSON.stringify(x));
const area={id:'a',name:'Circle-like polygon',bbox:[1,2,4,6],geometry:{type:'Polygon',coordinates:[[[1,2],[4,2],[3,6],[1,2]]]},coordinate_source:{kind:'gazetteer',label:'Trusted original'}};
assert.deepEqual(plain(h.areaPayload(area,[1,2,4,6],'',false)),area,'Viewing or applying unchanged bounds preserves polygon and provenance');
const replacement=plain(h.areaPayload(area,[1,2,5,6],'',false));
assert.deepEqual(replacement.bbox,[1,2,5,6]);assert.equal(replacement.geometry,undefined,'Explicit changed bbox asks server for a rectangle');
assert.equal(h.validBox([170,-5,-170,5]),true,'Antimeridian bbox accepted');
assert.equal(h.rectangle([170,-5,-170,5]).coordinates[0][1][0],190,'Display rectangle stays continuous across antimeridian');
assert.equal(h.validBox([1,NaN,2,4]),false);assert.equal(h.validBox([1,5,2,4]),false);
assert.equal(h.validGeometry({type:'MultiPolygon',coordinates:[]}),false);
assert.equal(h.validGeometry({type:'Polygon',coordinates:[area.geometry.coordinates[0],area.geometry.coordinates[0]]}),false,'Holes are not promised');
assert.equal(h.validGeometry(area.geometry),true);
assert.match(h.temporal({query:{product:'modis-lst'}},{start_date:'2025-06-26T00:00:00Z',end_date:'2025-07-03T23:59:59Z'}),/2025-06-26 — 2025-07-03/);
assert.match(h.temporal({query:{product:'esa-worldcover'}},{start_date:'2021-01-01',end_date:'2021-12-31'}),/Годовая карта/);
assert.match(h.temporal({query:{product:'jrc-gsw'}},{date:'2020-01-01'}),/1984–2020/);
assert.match(h.temporal({query:{product:'alos-dem'}},{date:'2016-01-01'}),/2006–2011/);
assert.match(h.temporal({query:{product:'copernicus-dem'}}),/не является датой съёмки/);
assert.equal(h.percent(null),'неизвестен','Unknown coverage is not fabricated as zero');assert.equal(h.percent(0),'0.0%');
assert.throws(()=>h.areaPayload(area,[1,2,4,6],'{"type":"Point","coordinates":[1,2]}',true),/Polygon/);
// Exercise the real modal closure, including a state refresh while a draft is open.
class Element {
  constructor(){this.listeners={};this.dataset={};this.isConnected=true;}
  set value(value){this._value=String(value);}
  get value(){return this._value || '';}
  addEventListener(name,fn){this.listeners[name]=fn;}
  querySelectorAll(){return [];}
  replaceChildren(){}
  focus(){document.activeElement=this;}
}
const elements=new Map(),get=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
const dialog=new Element(),textarea=new Element(),message=new Element(),title=new Element();
const coords=[1,2,4,6].map(value=>Object.assign(new Element(),{value:String(value)}));
dialog.querySelector=selector=>selector==='textarea'?textarea:selector==='h2'?title:message;
dialog.querySelectorAll=selector=>selector==='[data-coordinate]'?coords:[];
dialog.showModal=()=>{dialog.open=true;};dialog.close=()=>{dialog.open=false;dialog.listeners.close();};
get('guided-map-root').querySelector=()=>dialog;
document.getElementById=get;document.querySelectorAll=()=>[];document.body=new Element();document.activeElement=new Element();
const calls=[],store={command:async(name,args,options)=>{calls.push({name,args,options});const error=new Error('revision conflict');error.status=409;throw error;}};
let mapAttempts=0;
window.maplibregl={Map:class {constructor(){mapAttempts++;throw new Error('WebGL unavailable');}}};
window.component.mount(get('root'),{store});
assert.equal(mapAttempts,2,'A MapLibre build without supported() reaches construction for both maps');
assert.match(get('gs-map-note').textContent,/координаты и GeoJSON/,'WebGL failure preserves a useful numeric alternative');
assert.match(get('guided-map-root').innerHTML,/data-modal="apply"/,'WebGL failure does not abort modal form mounting');
window.component.onState({revision:5,areas:[area],runs:[],selections:[]},{type:'area_shown',payload:{area_id:'a'}});
assert.equal(dialog.open,true);
window.component.onState({revision:7,areas:[{...area,name:'Newer server name'}],runs:[],selections:[]},{type:'state_updated'});
const apply=new Element();apply.closest=()=>({dataset:{modal:'apply'}});
(async()=>{
  await dialog.listeners.click({target:apply});
  assert.equal(calls.length,1,'Stale draft is not silently reapplied');
  assert.equal(calls[0].options.revision,5,'Apply retains opening revision after store refresh');
  assert.equal(calls[0].args.area.name,area.name,'Draft remains unchanged while newer server state arrives');
  assert.equal(dialog.open,true,'Conflict preserves the draft instead of closing or replacing it');
  assert.match(message.textContent,/Черновик не применён/);
  assert.equal(apply.disabled,false,'User can close the conflicted draft');
  assert.deepEqual(plain(calls[0].args.area.geometry),area.geometry,'Unchanged polygon remains intact');
  dialog.close();
  const scrolls=[],panel=new Element();panel.scrollIntoView=options=>scrolls.push(plain(options));
  get('root').querySelector=()=>panel;
  const focused=document.activeElement,sceneState={revision:7,areas:[area],runs:[{id:'r',plan_name:'Visible search',query:{product:'sentinel-2',bbox:area.bbox,geometry:area.geometry},area,items:[{id:'i',date:'2025-01-01'}]}],selections:[]};
  window.component.onState(sceneState,{type:'state_updated'});
  assert.equal(scrolls.length,0,'Background refresh does not scroll');
  window.component.onState(sceneState,{type:'scene_focused',payload:{run_id:'r',item_id:'i'}});
  assert.deepEqual(scrolls,[{block:'start',behavior:'auto'}],'Explicit UI/chat focus reveals the map without animated scrolling');
  assert.equal(document.activeElement,focused,'Showing the map does not steal keyboard focus');
  window.component.onState({...sceneState,selections:[{id:'s',run_id:'r',item_id:'i'}]},{type:'selection_changed'});
  window.component.onState(sceneState,{type:'state_updated'});
  assert.equal(scrolls.length,1,'Checkbox selection and later polling do not scroll');
  console.log('guided scenes: temporal semantics, polygon preservation, antimeridian, unknown metrics, stale modal revision, missing MapLibre supported/WebGL failure, explicit-focus scroll PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
