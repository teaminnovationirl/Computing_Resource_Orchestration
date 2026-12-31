// classes.js (C-6; E4-10): a teacher's classes with their counts and how long a sign up is open, and a new class, which
// opens its page; an administrator reads every teacher's and makes none.
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { start } from '../../../web/js/classes.js';

const NOW = '2026-12-10T10:00:00+00:00';
const ROW = { class_id: 7, name: '5A', faculty_id: 'FAC001', faculty_name: 'Dr. Rao', students: 60, signed_up: 41, waiting: 2,
  signup_ends_at: '2026-12-10T11:12:00+00:00' };

async function classes(list = [ROW], role = 'faculty') {
  const env = install({ path: '/classes.html', token: 't' });
  env.clock.t = Date.parse(NOW);
  env.server.on('GET /api/me', [200, { user_id: 'FAC001', name: null, role, sitting: null, server_now: NOW }]);
  env.server.on('GET /api/classes', Array.isArray(list) ? [200, list] : list);
  await start();
  await flush();
  return env;
}

const rows = () => tagged(byId('class-rows'), 'tr').map((row) => row.children.map((cell) => cell.textContent));

test('the classes stand with their counts and the end of an open sign up', async () => {
  const env = await classes([ROW, { ...ROW, class_id: 8, name: '5B', students: 0, signed_up: 0, waiting: 0, signup_ends_at: null }]);
  assert.deepEqual(rows(), [['5A', '60', '41', '2', 'open until 16:42'], ['5B', '0', '0', '0', 'closed']]);
  assert.deepEqual(tagged(byId('class-rows'), 'a').map((link) => link.href), ['/class.html?id=7', '/class.html?id=8']);
  assert.deepEqual(unlabelled(env.document.body), []);
});

test('a teacher without a class is told what to do', async () => {
  await classes([]);
  assert.match(byId('class-summary').textContent, /No class yet/);
  assert.equal(byId('classes-table').hidden, true);
  assert.ok(byId('new-class'));
});

test('a new class opens its page, and a name that is taken is said in the question', async () => {
  const env = await classes([]);
  byId('new-class').click();
  type(byId('ask-name'), '5A');
  env.server.on('POST /api/classes', [409, { error: 'another class of this teacher has that name', field: 'name' }]);
  submit(byId('ask-form'));
  await flush();
  assert.match(byId('ask-name-error').textContent, /another class/);
  env.server.on('POST /api/classes', [201, { class_id: 9, name: '5A' }]);
  submit(byId('ask-form'));
  await flush();
  assert.deepEqual(env.server.sent('POST /api/classes')[1].json, { name: '5A' });
  assert.deepEqual(env.location.visits, ['/class.html?id=9']);
});

test("an administrator reads each class's teacher, and makes no class: a class is a teacher's", async () => {
  await classes([ROW, { ...ROW, class_id: 8, faculty_id: 'FAC002', faculty_name: null }], 'administrator');
  assert.deepEqual(rows().map((cells) => cells[1]), ['Dr. Rao', 'FAC002']);
  assert.equal(byId('new-class'), null);
});

test('no answer is said', async () => {
  await classes('fail');
  assert.match(byId('status').textContent, /did not answer/);
});
