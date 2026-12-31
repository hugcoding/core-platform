const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const summary = {};
const detail = {rows:[], append(n){this.rows.push(n.textContent);}, replaceChildren(){this.rows=[];}};
let refresh;
let data = {modified:13150, maintenance:11,
  candidates:[{rule:'scanner_delay',count:4734},{rule:'backfill',count:8010},
              {rule:'watcher_delay',count:1},{rule:'equal_sha256',count:2}],
  applied:[{kind:'duplicate_observation',count:10},{kind:'invalidated_as_non_material',count:5}],
  history:[{kind:'duplicate_observation',file_id:123,event_id:'abc'}]};
vm.runInNewContext(fs.readFileSync('dashboard/static/event-audit.js','utf8'), {
  document:{getElementById:id=>id==='auditSummary'?summary:detail,createElement:()=>({})},
  setInterval(fn){refresh=fn;}, fetch:async()=>({ok:!!data,json:async()=>data})
});
(async()=>{
  await refresh();
  assert.match(summary.textContent,/12\.745 te onderzoeken/);
  assert.match(summary.textContent,/2 met correctiebewijs/);
  assert.match(summary.textContent,/15 correcties toegepast/);
  assert.match(detail.rows.join(' '),/bestand 123 · event abc/);
  data=null;
  await refresh();
  assert.equal(detail.rows.length,0);
  assert.match(summary.textContent,/niet beschikbaar/);
})().catch(err=>{console.error(err);process.exitCode=1;});
