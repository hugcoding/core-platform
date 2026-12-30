const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function run() {
  const calls = [];
  let render, confirmed = false;
  const input = {}, message = {}, history = {}, list = {};
  const buttons = ['save', 'rename'].map(nameAction => ({dataset:{nameAction}}));
  const box = {
    querySelector: key => ({input, p:message, ol:list, '[data-history]':history})[key],
    querySelectorAll: () => buttons,
  };
  const panel = {parentElement:{querySelector:() => null}, dataset:{fileId:'42'}, before:() => {}};
  const context = {
    document: {
      addEventListener: (key, fn) => { if (key === 'workset:rendered') render = fn; },
      createElement: () => box, querySelectorAll: () => [panel]
    },
    state: {reviewEnabled:true, documents:[{file_id:42, path:'/volume1/data/Persoonlijk/Actief/old.pdf',
      content_sha256:'fixture', open_filename:'Nieuw.pdf'}]},
    reviewId: () => 'key',
    window:{confirm: text => {assert.match(text,/old.pdf.*Nieuw.pdf/s); return confirmed;}},
    fetch: async (url, options) => {
      assert.equal(url, '/api/v1/workset/filename-requests');
      const body = JSON.parse(options.body);
      assert.equal(body.file_id, 42);
      assert.equal(body.proposed_target_path, undefined);
      calls.push(body);
      return {ok:true, json:async () => ({filename:'Nieuw.pdf',status:body.action==='rename'?'queued':'saved'})};
    },
  };
  vm.runInNewContext(fs.readFileSync('dashboard/static/workset-filenames.js','utf8'),context);
  const doc = context.state.documents[0];
  doc.open_filename = null;
  render();
  assert.equal(input.value, '');
  assert.ok(!input.placeholder);
  assert.equal(box.open, false);
  for (const value of ['', '  ', 'old.pdf', ' OLD.PDF ', 'old', 'old.docx']) {
    input.value = value;
    input.oninput();
    assert.ok(buttons.every(button => button.disabled));
    await buttons[0].onclick();
    await buttons[1].onclick();
  }
  assert.equal(calls.length, 0);
  input.value = 'Nieuwe naam';
  input.oninput();
  assert.ok(buttons.every(button => !button.disabled));
  doc.open_filename = 'Nieuw.pdf';
  render();
  assert.equal(box.open, true);
  assert.equal(input.value,'Nieuw.pdf');
  await buttons[0].onclick();
  await buttons[1].onclick();
  assert.deepEqual(calls.map(c=>c.action), ['save','preview']);
  assert.equal(input.disabled,false);
  confirmed=true;
  await buttons[1].onclick();
  assert.deepEqual(calls.map(c=>c.action), ['save','preview','preview','rename']);
  assert.equal(calls[3].confirmed_name, 'Nieuw.pdf');
  assert.equal(input.disabled,true);
  assert.match(message.textContent,/wachtrij/);
  console.log('PASS: existing name, separate save, cancel, confirm, queued');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
