const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('dashboard/static/workset.js', 'utf8');
const context = { fetch: () => {}, state: {documents: []}, reviewId: () => 'id' };
const originalFetch = context.fetch;
vm.runInNewContext(source.slice(0, source.indexOf('function pathSuggestionBox')), context);
function panel(id, values) {
  return {
    dataset: {fileId: id, aiProposalId: values.ai},
    querySelector: key => ({value: values[key] || '', dataset: {}}),
  };
}
const path = '/volume1/data/Persoonlijk/Actief/Geldzaken';
const first = context.targetReviewPayload(panel('1', {
  '.proposed-category': 'Geldzaken', '.proposed-family': 'Jaaropgaven',
  '.proposed-filename': 'Nieuw.pdf', '.proposed-path': path, ai: 'first',
}), 'accepted');
assert.equal(first.proposed_category_label, 'Geldzaken');
assert.equal(first.proposed_family_label, 'Jaaropgaven');
assert.equal(first.proposed_filename, undefined);
assert.equal(first.proposed_target_path, path);
assert.equal(first.ai_proposal_id, 'first');
const second = context.targetReviewPayload(panel('2', {}), 'needs_review');
assert.equal(second.file_id, 2);
assert.equal(second.ai_proposal_id, undefined);
assert.equal(second.proposed_filename, undefined);
assert.equal(second.proposed_target_path, '');
assert.equal(context.fetch, originalFetch);
assert.doesNotMatch(source, /globalThis\.fetch\s*=/);
console.log('PASS: independent filename, isolated document reviews');
