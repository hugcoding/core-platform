const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('dashboard/static/workset-ai.js','utf8');
const fields = {}, controls = {};
const dialog = {dataset:{}, querySelector:key => fields[key] ??= {}, showModal(){this.open=true}};
const job = {file_id:123,id:'job1',status:'ready',workset_available:true,
  filename:'duplicate.pdf',awaiting_human_review:true};
const ctx = vm.createContext({
  aiQueue:{jobs:new Map([[123,job]])}, ocrQueue:{jobs:new Map()},
  state:{loading:false, taxonomy:{categories:[],families:[]},documents:[]},
  ensureAiDialog:()=>dialog,wsEsc:String,ws:key=>controls[key]??={value:'active'},
  timer:null,clearTimeout,loadWorkset:async()=>{ctx.state.documents=[{file_id:123}]}
});
vm.runInContext(source.slice(source.indexOf('async function loadAiDocument'),source.indexOf('function renderAiBell')),ctx);
vm.runInContext(source.split('\n').slice(source.split('\n').findIndex(l=>l.startsWith('function reviewAi('))).join('\n').split('dialog.showModal()}')[0]+'dialog.showModal()}',ctx);
ctx.openAiNotification(123);
assert.equal(dialog.open,true);
assert.equal(dialog.dataset.jobId,'job1');
assert.equal(fields['.ai-open-original'].href,'/api/v1/workset/123/content');
assert.equal(Object.keys(controls).length,0);
dialog.open=false;
job.workset_available=false;
ctx.openAiNotification(123);
assert.equal(dialog.open,false);
ctx.loadAiDocument(123).then(found=>{
  assert.equal(found,true);
  assert.equal(controls.worksetSearch.value,'123');
  assert.equal(controls.worksetReview.value,'all');
  console.log('PASS: ID, original, hidden card, unavailable job, filters');
});
