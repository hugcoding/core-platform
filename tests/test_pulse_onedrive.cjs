const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = {};
let tick;
let result = {ready:true, due:'2027-01-03', measured:1, healthy:1,
  runs:[{day:'2027-01-01', status:'ok', counts:{expected:28, cloud:28, excluded:6}, issues:[]}]};
const document = {
  getElementById(id) { return elements[id] ||= {style:{}, replaceChildren(...rows){this.rows=rows;}}; },
  createElement() { return {}; }
};
vm.runInNewContext(fs.readFileSync('dashboard/static/onedrive.js','utf8'), {
  document, setInterval(fn){tick=fn;}, fetch:async()=>({ok:!!result,json:async()=>result})
});
(async()=>{
  await tick();
  assert.equal(elements.driveState.textContent,'Dagmeting ontbreekt');
  assert.match(elements.driveProgress.textContent,/2 gemist/);
  result.runs[0].day = result.due;
  await tick();
  assert.equal(elements.driveState.style.color,'var(--green)');
  result.runs[0].status = 'incomplete';
  result.runs[0].issues = ['Graph'];
  await tick();
  assert.match(elements.driveDetail.textContent,/Graph/);
  assert.equal(elements.driveState.style.color,'var(--amber)');
  result = null;
  await tick();
  assert.equal(elements.driveHistory.rows.length,0);
  assert.match(elements.driveState.textContent,/niet bereikbaar/);
})().catch(err=>{console.error(err);process.exitCode=1;});
