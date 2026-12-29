const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const cells = Array.from({length:5}, () => ({}));
cells[0].append = element => { cells[0].source = element.textContent; };
const table = {rows:[{cells}]};
const context = {document:{
  getElementById: () => table,
  createElement: () => ({})
}};
const js = fs.readFileSync('dashboard/static/app.js','utf8');
vm.runInNewContext(js.slice(0,js.indexOf('async function refresh')),context);
const scan = {type:'hash_backfill', status:'running', backfill_source:'/volume1/<voorbeeld>',
  files_discovered:2, jobs_enqueued:0, jobs_processed:0, backfill_failed:0};
context.renderRecentScans([scan]);
assert.equal(cells[0].source,scan.backfill_source);
assert.ok(!table.innerHTML.includes('<voorbeeld>'));
assert.equal(cells[1].textContent,'Selecteren en aanbieden');
Object.assign(scan,{backfill_enqueued_at:'2026-12-29',jobs_enqueued:2,jobs_processed:1});
context.renderRecentScans([scan]);
assert.equal(cells[1].textContent,'Verwerken');
assert.equal(cells[4].textContent,'1 verwerkt / 2 aangeboden / 0 fouten');
context.renderRecentScans([{...scan,status:'failed',backfill_error:'worker_failed',backfill_failed:1}]);
assert.equal(cells[1].textContent,'failed / worker_failed');
assert.match(cells[4].textContent,/1 fout$/);
