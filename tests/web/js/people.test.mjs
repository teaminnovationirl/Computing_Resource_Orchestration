// people.js (C-6; E4-10): every account for administrators, 50 a page by its ID, with the filters in the address; a new
// teacher or administrator gets a personal code, shown once; no name is ever "null".
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { start } from '../../../web/js/people.js';

const NOW = '2026-12-10T10:00:00+00:00';
const PEOPLE = [{ user_id: '01FE24BCS034', name: 'Asha Rao', role: 'student', status: 'new' },
  { user_id: 'FAC001', name: null, role: 'faculty', status: 'active' }];

async function people({ search = '', answer = { people: PEOPLE, next: null }, role = 'administrator' } = {}) {
  const env = install({ path: `/people.html${search}`, token: 't' });
  env.clock.t = Date.parse(NOW);
  env.server.on('GET /api/me', [200, { user_id: 'admin', name: 'Lab Office', role, sitting: null, server_now: NOW }]);
  env.server.on('GET /api/people', Array.isArray(answer) ? answer : [200, answer]);
  await start();
  await flush();
  return env;
}

const rows = () => tagged(byId('people-rows'), 'tr').map((row) => row.children.map((cell) => cell.textContent));

test('every account stands with its name, its role and its state in words, and opens its own page', async () => {
  const env = await people();
  assert.deepEqual(rows(), [['01FE24BCS034', 'Asha Rao', 'student', 'no password yet'], ['FAC001', 'no name yet', 'faculty', 'active']]);
  assert.deepEqual(tagged(byId('people-rows'), 'a').map((link) => link.href), ['/person.html?id=01FE24BCS034', '/person.html?id=FAC001']);
  assert.equal(env.document.body.textContent.includes('null'), false);
  assert.deepEqual(unlabelled(env.document.body), []);
});

test('the address fills the form and becomes the request, and the form becomes the next address', async () => {
  const env = await people({ search: '?q=rao&role=student&status=new' });
  assert.deepEqual(['q', 'role', 'status'].map((name) => byId(`filter-${name}`).value), ['rao', 'student', 'new']);
  assert.deepEqual(env.server.sent('GET /api/people').map((sent) => sent.query), [{ q: 'rao', role: 'student', status: 'new' }]);
  type(byId('filter-q'), '  asha ');
  byId('filter-role').value = '';
  submit(byId('filters'));
  assert.deepEqual(env.location.visits, ['/people.html?q=asha&status=new']);
});

test('a page after this one keeps the filters, and there is a way back to the first', async () => {
  const env = await people({ search: '?q=1RV&after=1RV050', answer: { people: PEOPLE, next: '1RV100' } });
  assert.deepEqual(env.server.sent('GET /api/people')[0].query, { q: '1RV', after: '1RV050' });
  assert.deepEqual(tagged(byId('more'), 'a').map((link) => [link.textContent, link.href]),
    [['Next page', '/people.html?q=1RV&after=1RV100'], ['First page', '/people.html?q=1RV']]);
  assert.equal(tagged(byId('filters'), 'a')[0].href, '/people.html');
});

test('nobody who matches is said, with the way on', async () => {
  await people({ search: '?q=zz', answer: { people: [], next: null } });
  assert.match(byId('people-summary').textContent, /Nobody matches/);
  assert.equal(byId('people-table').hidden, true);
});

test('a filter the server refuses is said beside its field', async () => {
  await people({ search: '?status=lost', answer: [400, { error: 'must be new, waiting, active or blocked', field: 'status' }] });
  assert.match(byId('filter-status-error').textContent, /must be new/);
  assert.equal(byId('people-table').hidden, true);
});

test('no answer is said', async () => {
  await people({ answer: [500, null] });
  assert.match(byId('status').textContent, /answered 500/);
});

test('its words go once the list was read after all', async () => {
  const env = await people({ answer: [500, null] });
  env.server.on('GET /api/people', [200, { people: PEOPLE, next: null }]);
  env.server.on('POST /api/people', [201, { user_id: 'FAC.NEW', code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' }]);
  byId('new-staff').click();
  submit(byId('ask-form'));
  await flush();
  assert.equal(rows().length, PEOPLE.length);
  assert.equal(byId('status').textContent, '');
});

test('a new teacher gets a personal code, shown once, and the list is read again', async () => {
  const env = await people();
  byId('new-staff').click();
  type(byId('ask-user_id'), 'fac.new');
  type(byId('ask-name'), 'Dr. New');
  env.server.on('POST /api/people', [409, { error: 'a student uses this ID', field: 'user_id' }]);
  submit(byId('ask-form'));
  await flush();
  assert.match(byId('ask-user_id-error').textContent, /a student uses this ID/);
  assert.equal(byId('code-box').hidden, true);
  env.server.on('POST /api/people', [201, { user_id: 'FAC.NEW', code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' }]);
  submit(byId('ask-form'));
  await flush();
  assert.deepEqual(env.server.sent('POST /api/people')[1].json, { user_id: 'fac.new', name: 'Dr. New', role: 'faculty' });
  assert.equal(byId('ask'), null);
  assert.match(byId('code-box').textContent, /Dr\. New, FAC\.NEW/);
  assert.match(byId('code-box').textContent, /ABCD EFGH 2345/);
  assert.equal(env.server.sent('GET /api/people').length, 2);
  byId('code-done').click();
  assert.equal(env.document.body.textContent.includes('ABCD'), false);
});

test('the role of a new account can be administrator', async () => {
  const env = await people();
  env.server.on('POST /api/people', [201, { user_id: 'LAB2', code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' }]);
  byId('new-staff').click();
  type(byId('ask-user_id'), 'lab2');
  type(byId('ask-name'), 'Lab');
  byId('ask-role').value = 'administrator';
  submit(byId('ask-form'));
  await flush();
  assert.equal(env.server.sent('POST /api/people')[0].json.role, 'administrator');
  globalThis.window.dispatchEvent(new FakeEvent('pagehide'));  // Back would show the page as it was left (D-310)
  assert.equal(env.document.body.textContent.includes('ABCD'), false);
});

test('a teacher is told whom the page is for', async () => {
  const env = await people({ role: 'faculty' });
  assert.equal(env.server.sent('GET /api/people').length, 0);
  assert.match(env.document.body.textContent, /for administrators/);
});
