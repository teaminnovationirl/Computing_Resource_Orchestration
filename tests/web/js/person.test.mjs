// person.js (C-6; E4-10, D-374, D-380 to D-384): one account with its classes and its history; a teacher reads of it only
// what is theirs; a new name, a personal code, a block and its end each ask first and say what they end; a code is shown
// once and gone with Done and with the page; no name, class or address is ever "null".
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { start } from '../../../web/js/person.js';

const NOW = '2026-12-10T10:00:00+00:00';
const USN = '01FE24BCS034';
const event = (kind, more = {}) => ({ kind, actor_id: 'FAC001', actor_name: 'Dr. Rao', class_id: null, class_name: null, address: '10.0.0.2',
  at: '2026-12-10T09:30:00+00:00', ...more });
const PERSON = { user_id: USN, role: 'student', name: 'Asha Rao', status: 'active', code_expires_at: null,
  classes: [{ class_id: 7, name: '5A', faculty_id: 'FAC001', faculty_name: 'Dr. Rao' }], events: [] };
const READ = `GET /api/people/${USN}`;

async function personPage(data = {}, { role = 'administrator', me = 'admin', id = USN, reply = null } = {}) {
  const env = install({ path: `/person.html?id=${id}`, token: 't' });
  env.clock.t = Date.parse(NOW);
  env.data = { ...PERSON, ...data };
  env.server.on('GET /api/me', [200, { user_id: me, name: 'Lab Office', role, sitting: null, server_now: NOW }]);
  env.server.on(`GET /api/people/${id}`, reply ?? (() => [200, env.data]));
  await start();
  await flush();
  return env;
}

const history = () => tagged(byId('event-rows'), 'tr').map((row) => row.children.map((cell) => cell.textContent));
const offered = () => tagged(byId('person-actions'), 'button').filter((node) => !node.hidden).map((node) => node.textContent);
const says = () => byId('status').textContent;

async function press(id) {
  byId(id).click();
  await flush();
}

async function yes() {
  submit(byId('ask-form'));
  await flush();
}

test('the account stands with its state in words, its classes and its history, the latest first', async () => {
  const env = await personPage({ status: 'new', code_expires_at: '2026-12-17T10:00:00+00:00', events: [
    event('code_made'), event('signed_up', { actor_id: USN, actor_name: 'Asha Rao', class_id: 7, class_name: '5A', address: '10.0.0.9' }),
    event('joined', { class_id: 7, class_name: '5A' }), event('password_reset', { actor_id: null, actor_name: null, address: 'server' })] });
  assert.match(byId('facts').textContent, /no password yet/);
  assert.match(byId('facts').textContent, /17 Dec.* 15:30/);
  assert.deepEqual(tagged(byId('person-classes'), 'a').map((link) => [link.textContent, link.href]), [['5A', '/class.html?id=7']]);
  assert.deepEqual(history(), [
    ['10 Dec 15:00:00', 'Personal code made', 'Dr. Rao, FAC001', '10.0.0.2'],
    ['10 Dec 15:00:00', 'Signed up with the code of 5A', 'themselves', '10.0.0.9'],
    ['10 Dec 15:00:00', 'Joined 5A', 'Dr. Rao, FAC001', '10.0.0.2'],
    ['10 Dec 15:00:00', 'Password reset', 'a script on the server', 'the server']]);
  assert.equal(env.document.body.textContent.includes('null'), false);
  assert.deepEqual(unlabelled(env.document.body), []);
});

test("a teacher reads neither another teacher's class nor the address of staff, and is told so", async () => {
  const env = await personPage({ events: [event('code_made', { address: null }), event('signed_up', { actor_id: USN, address: '10.0.0.9' })] },
    { role: 'faculty', me: 'FAC001' });
  assert.deepEqual(history(), [['10 Dec 15:00:00', 'Personal code made', 'you', 'not shown'],
    ['10 Dec 15:00:00', 'Signed up with the code of another class', 'themselves', '10.0.0.9']]);
  assert.equal(env.document.body.textContent.includes('null'), false);
});

test('a history of 50 says that it is the last 50', async () => {
  await personPage({ events: Array.from({ length: 50 }, () => event('named')) });
  assert.match(byId('event-summary').textContent, /last 50/);
  await personPage({ events: [event('named')] });
  assert.equal(byId('event-summary').textContent.includes('50'), false);
});

test('each account offers what can be done to it, and to whom', async () => {
  await personPage();
  assert.deepEqual(offered(), ['Change name', 'Personal code', 'Block']);
  await personPage({ status: 'blocked' });
  assert.deepEqual(offered(), ['Change name', 'Unblock']);
  await personPage({ status: 'waiting' });  // accept or refuse it instead: the server blocks none that waits
  assert.deepEqual(offered(), ['Change name', 'Personal code']);
  await personPage({}, { role: 'faculty', me: 'FAC001' });
  assert.deepEqual(offered(), ['Change name', 'Personal code']);
  await personPage({ user_id: 'admin', role: 'administrator', classes: [] }, { id: 'admin' });
  assert.deepEqual(offered(), ['Change name']);  // one's own password is changed on the account's page
});

test('an account that waits points to the class whose code it used', async () => {
  await personPage({ status: 'waiting', classes: [], events: [
    event('signed_up', { actor_id: USN, class_id: 9, class_name: '5B' }), event('signed_up', { actor_id: USN, class_id: 7, class_name: '5A' })] });
  assert.deepEqual(tagged(byId('person-waits'), 'a').map((link) => [link.textContent, link.href]), [['5B', '/class.html?id=9']]);
  await personPage();
  assert.equal(byId('person-waits').hidden, true);
});

test('a new name is saved, and a refused one said in the question', async () => {
  const env = await personPage();
  await press('change-name');
  assert.equal(byId('ask-name').value, 'Asha Rao');
  type(byId('ask-name'), '');
  env.server.on(`PUT /api/people/${USN}`, [400, { error: 'is empty', field: 'name' }]);
  await yes();
  assert.equal(byId('ask-name-error').textContent, 'is empty');
  env.server.on(`PUT /api/people/${USN}`, (sent) => {
    env.data = { ...env.data, name: sent.json.name };
    return [200, { user_id: USN, name: sent.json.name, status: 'active' }];
  });
  type(byId('ask-name'), 'Asha K Rao');
  await yes();
  assert.equal(byId('ask'), null);
  assert.equal(tagged(env.document.body, 'h1')[0].textContent, 'Asha K Rao');
});

test("a personal code asks first, saying that the student's password ends at once in every class, and is shown once", async () => {
  const env = await personPage();
  env.server.on(`POST /api/people/${USN}/code`, [201, { user_id: USN, code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' }]);
  await press('make-code');
  assert.match(byId('ask').textContent, /Asha Rao, 01FE24BCS034/);
  assert.match(byId('ask').textContent, /stops working at once, in every class/);
  assert.equal(env.server.sent(`POST /api/people/${USN}/code`).length, 0);
  await yes();
  assert.match(byId('code-box').textContent, /ABCD EFGH 2345/);
  assert.equal(env.server.sent(READ).length, 2);
  globalThis.window.dispatchEvent(new FakeEvent('pagehide'));
  assert.equal(env.document.body.textContent.includes('ABCD'), false);
});

test('a personal code for an account that waits says whether it is in a class', async () => {
  const signedUp = event('signed_up', { class_id: 9, class_name: '5B' });
  await personPage({ status: 'waiting', classes: [], events: [signedUp] });
  await press('make-code');
  assert.match(byId('ask').textContent, /waits for nobody and is in no class/);
  assert.doesNotMatch(byId('ask').textContent, /yours/);  // an administrator has no class
  await personPage({ status: 'waiting', events: [signedUp] });
  await press('make-code');
  assert.match(byId('ask').textContent, /waits for nobody and stays in the class/);
});

test('a failure leaves the status line once a personal code is made', async () => {
  const env = await personPage();
  env.server.on(`PUT /api/people/${USN}`, [200, { user_id: USN, name: 'Asha', status: 'active' }]);
  await press('change-name');
  env.server.on(READ, [500, null]);
  await yes();
  assert.match(says(), /500/);
  env.server.on(READ, () => [200, env.data]);
  env.server.on(`POST /api/people/${USN}/code`, [201, { user_id: USN, code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' }]);
  await press('make-code');
  await yes();
  assert.equal(says(), '');
});

test("a teacher's personal code speaks of no class", async () => {
  await personPage({ user_id: 'FAC002', role: 'faculty', name: 'S. Iyer', classes: [] }, { id: 'FAC002' });
  await press('make-code');
  assert.match(byId('ask').textContent, /stops working at once, and they are logged out/);
  assert.equal(byId('ask').textContent.includes('class'), false);
  assert.equal(byId('person-classes').hidden, true);
});

test('a block names what it ends, and a refusal stays in the question', async () => {
  const env = await personPage();
  await press('block');
  const words = byId('ask').textContent;
  for (const said of [/Block Asha Rao, 01FE24BCS034\?/, /logged out/, /personal code/, /jobs/]) assert.match(words, said);
  assert.equal(words.includes('sign up'), false);
  env.server.on(`POST /api/people/${USN}/block`, [409, { error: 'this is the only administrator who can log in: make another one first' }]);
  await yes();
  assert.match(byId('ask-said').textContent, /only administrator/);
  env.server.on(`POST /api/people/${USN}/block`, () => {
    env.data = { ...env.data, status: 'blocked' };
    return [200, { user_id: USN, name: 'Asha Rao', status: 'blocked' }];
  });
  await yes();
  assert.match(says(), /Asha Rao, 01FE24BCS034 is blocked/);
  assert.match(byId('facts').textContent, /blocked/);
  assert.deepEqual(offered(), ['Change name', 'Unblock']);
  env.server.on(`POST /api/people/${USN}/unblock`, [200, { user_id: USN, name: 'Asha Rao', status: 'active' }]);
  await press('unblock');
  await yes();
  assert.equal(env.server.sent(`POST /api/people/${USN}/unblock`).length, 1);
  assert.match(says(), /can log in again|is unblocked/);
});

test("blocking a teacher says that their open sign ups end, and that an unblock does not open them again", async () => {
  await personPage({ user_id: 'FAC002', role: 'faculty', name: 'S. Iyer', classes: [] }, { id: 'FAC002' });
  await press('block');
  assert.match(byId('ask').textContent, /sign ups .*end/);
  assert.match(byId('ask').textContent, /unblock does not open them again/);
});

test('no account, no answer and no ID are said', async () => {
  let env = await personPage({}, { reply: [404, { error: 'not found' }], role: 'faculty' });
  assert.match(env.document.body.textContent, /No account to show/);
  env = await personPage({}, { reply: [500, null] });
  assert.match(says(), /answered 500/);
  env = await personPage({}, { id: 'a%2Fb' });
  assert.match(env.document.body.textContent, /No account to show/);
  assert.equal(env.server.sent('GET /api/people/a%2Fb').length, 0);
});

test('every server text is text', async () => {
  const bad = '<img src=x onerror=alert(1)>';
  const env = await personPage({ name: bad, classes: [{ class_id: 7, name: bad, faculty_id: 'FAC001', faculty_name: bad }],
    events: [event('joined', { class_id: 7, class_name: bad, actor_name: bad, address: bad })] });
  assert.equal(tagged(env.document.body, 'img').length, 0);
});
