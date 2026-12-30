const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname,'../../static/js/stadium_catalogue.js'),'utf8');
function setup({fail = false, kind = 'official'} = {}) {
  const calls = [], handlers = {}, reloads = [];
  const attrs = {'aria-label':"Add Lord's to My stadiums"};
  const button = {disabled:false,textContent:'＋ Add',getAttribute:k=>attrs[k],setAttribute:(k,v)=>attrs[k]=v};
  const status = {classList:{add(){},remove(){}},textContent:''};
  const globalStatus = {textContent:''}, count = {textContent:'2'};
  const form = {matches:s=>s==='.ground-add-form',dataset:{adoptUrl:'/api/stadiums/official-id/adopt'},
    querySelector:s=>s==='button'?button:status};
  const collection = {dataset:{kind},querySelectorAll:()=>[],addEventListener:(name,fn)=>handlers[name]=fn,
    querySelector:s=>({'.grounds-update-status':globalStatus,'[data-count="custom"]':count})[s] || null};
  const context = {document:{querySelector:()=>collection},location:{reload:()=>reloads.push(1)},
    FormData:class {get(key){return key==='revision'?'4':'qa-csrf'}},Intl,
    fetch:async(url,options)=>{calls.push({url,options});return {ok:!fail,
      json:async()=>fail?{error:'This stadium changed. Reload before adopting.'}:{id:'private-id'}}}};
  vm.createContext(context);vm.runInContext(source,context);
  return {calls,button,attrs,status,globalStatus,count,reloads,submit:()=>handlers.submit({target:form,preventDefault(){}})};
}
test('adding a ground updates its row in place without reloading the list',async()=>{
  const s=setup();await s.submit();
  assert.equal(s.calls.length,1);
  assert.equal(s.calls[0].url,'/api/stadiums/official-id/adopt');
  assert.equal(s.calls[0].options.method,'POST');
  assert.deepEqual(JSON.parse(s.calls[0].options.body),{revision:4});
  assert.equal(s.calls[0].options.headers['X-CSRFToken'],'qa-csrf');
  assert.equal(s.button.textContent,'✓ Added');
  assert.equal(s.attrs['aria-label'],"Lord's is in My stadiums");
  assert.equal(s.count.textContent,3);
  assert.match(s.globalStatus.textContent,/added/);
  assert.equal(s.reloads.length,0);
  await s.submit();assert.equal(s.calls.length,1);
});
test('failed add shows the error and allows retry',async()=>{
  const s=setup({fail:true});await s.submit();
  assert.equal(s.button.disabled,false);assert.equal(s.button.textContent,'＋ Add');
  assert.match(s.status.textContent,/changed/);assert.equal(s.count.textContent,'2');
  await s.submit();assert.equal(s.calls.length,2);
});
test('adopting an older private ground reloads, since its card changes',async()=>{
  const s=setup({kind:'custom'});await s.submit();
  assert.equal(s.reloads.length,1);
});
