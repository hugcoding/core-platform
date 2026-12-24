const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('dashboard/static/index.html', 'utf8');
const nodes = {};
const context = {nf: new Intl.NumberFormat('nl-NL'), dt: String, $: id => {
  assert.ok(html.includes('id="' + id + '"'));
  return nodes[id] ??= {dataset:{}};
}};
vm.runInNewContext(fs.readFileSync('dashboard/static/reconciliation.js', 'utf8'), context);
const scan = {status:'finished', jobs_enqueued:0, jobs_processed:0, files_discovered:15687,
  counts:{new:0, changed:0, cache_only:0, evicted:0, unverified:0, absent:0, deletes:0}};
const previous = {...scan, jobs_enqueued:2048, jobs_processed:2048};
function render(changes={}, queues={}) {
  context.renderReconciliation({full_scans:[{...scan,...changes}, previous],
    metrics:{polling_queue:0,realtime_queue:0,dlq:0,...queues}});
  return nodes.reconStatus.dataset.state;
}
assert.equal(render(),'ok');
assert.match(nodes.reconPrevious.textContent,/2\.048/);
assert.match(nodes.reconCounts.innerHTML,/15\.687/);
assert.equal(render(previous),'warn');
assert.equal(render({jobs_enqueued:3}),'busy');
assert.equal(render({status:'failed'}),'warn');
assert.equal(render({status:'running'}),'busy');
assert.equal(render({counts:null}),'unknown');
assert.equal(render({}, {dlq:1}),'warn');
assert.equal(render({}, {polling_queue:null}),'unknown');
assert.equal(render({}, {realtime_queue:2}),'busy');
assert.equal(render({counts:{...scan.counts,absent:1}}),'warn');
context.renderReconciliation({errors:['offline']});
assert.equal(nodes.reconStatus.dataset.state,'unknown');
assert.doesNotMatch(nodes.reconCounts.innerHTML,/15\.687/);
