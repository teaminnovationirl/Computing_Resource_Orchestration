// signup.js (C-6; E4-10, D-377, D-382): one field for both codes, 8 characters to the sign up and 12 to the personal code,
// however they are typed; who is on the list lands by role, who is not reads that the teacher has to accept; the two
// passwords are compared before anything is sent; a refusal stands beside its field; a 429 is tried again; neither a
// password nor a code stays in the page once it is used or left; text never markup.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { token } from '../../../web/js/api.js';
import { start } from '../../../web/js/signup.js';

const SIGNUP = 'POST /api/auth/signup';
const CODE = 'POST /api/auth/code';

async function signup(options = {}) {
  const env = install({ path: '/signup.html', ...options });
  await start();
  await flush();
  return env;
}

function fill({ user = '01fe24bcs034', code = 'ABCD-2345', password = 'a long password', again = password } = {}) {
  type(byId('user_id'), user);
  type(byId('code'), code);
  type(byId('password'), password);
  type(byId('again'), again);
}

async function press() {
  submit(byId('signup-form'));
  await flush();
}

const secrets = () => ['code', 'password', 'again'].map((name) => byId(name)?.value ?? '').join('');

test('every field has its label, the passwords are hidden, and a way back to the login', async () => {
  const env = await signup();
  assert.deepEqual(unlabelled(env.document.body), []);
  assert.deepEqual(['password', 'again'].map((name) => byId(name).type), ['password', 'password']);
  assert.ok(tagged(env.document.body, 'a').some((link) => link.href === '/'));
  assert.equal(env.server.requests.length, 0);
});

test('8 characters go to the sign up, and who is on the list lands in the playground', async () => {
  const env = await signup();
  env.server.on(SIGNUP, [201, { status: 'active', token: 'T', role: 'student', user_id: '01FE24BCS034' }]);
  fill();
  await press();
  const [sent] = env.server.sent(SIGNUP);
  assert.deepEqual(sent.json, { user_id: '01fe24bcs034', class_code: 'ABCD-2345', password: 'a long password' });
  assert.equal(sent.headers.authorization, undefined);
  assert.equal(env.server.requests.length, 1);
  assert.equal(token(), 'T');
  assert.equal(secrets(), '');  // Back would show the form as it was left
  assert.deepEqual(env.location.visits, ['/playground.html']);
});

test('12 characters go to the personal code, dashes and spaces aside, and a teacher lands on the job log', async () => {
  for (const code of ['ABCDEFGH2345', 'abcd-efgh-2345', ' ABCD EFGH 2345 ']) {
    const env = await signup();
    env.server.on(CODE, [200, { token: 'T', role: 'faculty', user_id: 'FAC001' }]);
    fill({ user: 'FAC001', code });
    await press();
    assert.deepEqual(env.server.requests.map((sent) => `${sent.method} ${sent.path}`), [CODE], code);
    assert.deepEqual(env.server.sent(CODE)[0].json, { user_id: 'FAC001', code, password: 'a long password' });
    assert.deepEqual(env.location.visits, ['/jobs.html']);
  }
});

test('a code of another length is refused here, and says what the two codes look like', async () => {
  const env = await signup();
  for (const code of ['', 'ABCD234', 'ABCD23456', 'ABCDEFGH23456']) {
    fill({ code });
    await press();
    assert.match(byId('code-error').textContent, /8.*12/, code);
    assert.equal(byId('code').getAttribute('aria-invalid'), 'true');
    assert.equal(env.document.activeElement.id, 'code');
  }
  assert.equal(env.server.requests.length, 0);
});

test('two passwords that differ are refused here', async () => {
  const env = await signup();
  fill({ again: 'a long passwort' });
  await press();
  assert.match(byId('again-error').textContent, /not the same/);
  assert.equal(env.server.requests.length, 0);
  type(byId('again'), 'a long password');
  await press();
  assert.equal(byId('again-error').textContent, '');
  assert.equal(env.server.requests.length, 1);
});

test('who is not on the list reads that the teacher has to accept, and is not logged in', async () => {
  const env = await signup();
  env.server.on(SIGNUP, [201, { status: 'waiting', user_id: '01FE24BCS099' }]);
  fill({ user: '01fe24bcs099' });
  await press();
  const main = byId('main');
  assert.match(main.textContent, /teacher has to accept/i);
  assert.match(main.textContent, /01FE24BCS099/);
  assert.equal(tagged(main, 'input').length, 0);
  assert.ok(tagged(main, 'a').some((link) => link.href === '/'));
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, []);
  assert.equal(env.document.activeElement.tagName, 'H1');  // the form that had the focus is gone
});

test("a refusal stands beside its field, the class code's beside the one code field", async () => {
  const env = await signup();
  for (const [field, at] of [['class_code', 'code'], ['user_id', 'user_id'], ['password', 'password']]) {
    env.server.on(SIGNUP, [400, { error: `wrong ${field}`, field }]);
    fill();
    await press();
    assert.equal(byId(`${at}-error`).textContent, `wrong ${field}`);
    assert.equal(env.document.activeElement.id, at);
  }
});

test('a refusal without a field is said as the server words it, and the form can be sent again', async () => {
  const env = await signup();
  const said = "this USN is on another class's list: use your own class's code, or ask this teacher to add you to the list";
  env.server.on(SIGNUP, [409, { error: said }]);
  fill();
  await press();
  assert.equal(byId('status').textContent, said);
  await press();
  assert.equal(env.server.sent(SIGNUP).length, 2);
});

test('a busy server is asked again by itself, and typing stops that', async () => {
  const env = await signup({ random: 0 });
  env.server.on(SIGNUP, [429, { error: 'the server is busy: try again' }, { 'Retry-After': '1' }]);
  fill();
  await press();
  assert.match(byId('status').textContent, /busy.*1 s/);
  await env.clock.advance(1000);
  assert.equal(env.server.sent(SIGNUP).length, 2);
  type(byId('password'), 'another password');
  await env.clock.advance(60000);
  assert.equal(env.server.sent(SIGNUP).length, 2);
  assert.equal(env.clock.pending, 0);
});

test('no answer says what to do', async () => {
  const env = await signup();
  env.server.on(SIGNUP, 'fail');
  fill();
  await press();
  assert.match(byId('status').textContent, /did not answer.*Set password/);
});

test('a page that is left forgets the code and the passwords, and one shown again from memory is loaded again', async () => {
  const env = await signup();
  fill();
  env.window.dispatchEvent(new FakeEvent('pagehide', { persisted: true }));
  assert.equal(secrets(), '');
  env.window.dispatchEvent(new FakeEvent('pageshow', { persisted: true }));
  assert.equal(env.location.reloads, 1);
});

test("the server's text is shown as text", async () => {
  const env = await signup();
  const hostile = '<img src=x onerror=alert(1)>';
  env.server.on(SIGNUP, [201, { status: 'waiting', user_id: hostile }]);
  fill();
  await press();
  assert.ok(byId('main').textContent.includes(hostile));
  assert.equal(tagged(env.document.body, 'img').length, 0);
});
