const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const summary = {};
const detail = {rows:[], groups:[], append(n){
  if(n.tag==='details') this.groups.push(n);
  else this.rows.push(n.textContent);
}, querySelectorAll(){return this.groups;}, replaceChildren(){this.rows=[];this.groups=[];}};
let refresh;
let data = {modified:13150, maintenance:11,
  candidates:[{rule:'scanner_delay',count:4734},{rule:'backfill',count:8010},
              {rule:'watcher_delay',count:1},{rule:'equal_sha256',count:2}],
  applied:[{kind:'duplicate_observation',count:10},{kind:'invalidated_as_non_material',count:5}],
  history:[{kind:'duplicate_observation',file_id:123,event_id:'abc'}]};
vm.runInNewContext(fs.readFileSync('dashboard/static/event-audit.js','utf8'), {
  document:{getElementById:id=>id==='auditSummary'?summary:detail,
    createElement:tag=>({tag, rows:[],append(n){this.rows.push(n.textContent);}})},
  setInterval(fn){refresh=fn;}, fetch:async()=>({ok:!!data,json:async()=>data})
});
(async()=>{
  await refresh();
  assert.match(summary.textContent,/12\.745 te onderzoeken/);
  assert.match(summary.textContent,/2 met correctiebewijs/);
  assert.match(summary.textContent,/15 correcties toegepast/);
  assert.match(detail.rows.join(' '),/bestand 123 · event abc/);
  assert.match(detail.rows.join(' '),/databasemigratie/);
  data.categories = [
    {category:'index_management',event:'MODIFIED',source:'hash_backfill',count:8,effective:8},
    {category:'document_activity',event:'MODIFIED',source:'filesystem_watcher',count:7,effective:2},
    {category:'other',event:'NEW_TYPE',source:null,count:1,effective:1}];
  await refresh();
  assert.match(detail.rows.join(' '),/16 geregistreerd · 11 effectief/);
  assert.match(detail.groups[2].rows.join(' '),/Indexbeheer.*MODIFIED · hash_backfill/);
  assert.match(detail.groups[4].rows.join(' '),/Overig.*NEW_TYPE/);
  detail.groups[2].open=true;
  data.candidates=[];
  data.assessments=[
    {outcome:'probable_administrative',reason:'hash_backfill_job',count:8010},
    {outcome:'probable_administrative',reason:'reconciliation_batch',count:2048},
    {outcome:'uncertain',reason:'scanner_delay_only',count:2686},
    {outcome:'confirmed_change',reason:'sha256_and_size_changed',count:1}];
  await refresh();
  assert.match(summary.textContent,/0 te onderzoeken.*12\.745 beoordeeld/);
  assert.match(detail.rows.join(' '),/Vermoedelijk administratief · 10\.058.*Onzeker · 2\.686/);
  assert.equal(detail.groups[2].open,true);
  data=null;
  await refresh();
  assert.equal(detail.rows.length,0);
  assert.match(summary.textContent,/niet beschikbaar/);
})().catch(err=>{console.error(err);process.exitCode=1;});
