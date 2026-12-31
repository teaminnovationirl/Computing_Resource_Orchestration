// account.js (C-6; E4-10): who is logged in, and a new password of one's own: the old one asked for, the other logins ended
// and this one not, which the page says; the passwords gone once they are used or the page is left.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { token } from '../../../web/js/api.js';
import { start } from '../../../web/js/account.js';

const PUT = 'PUT /api/me/password';
const NAMES = ['old_password', 'password', 'again'];

async function account(me = {}) {
  const env = install({ path: '/account.html', token: 't' });
  env.server.on('GET /api/me', [200, { user_id: '01FE24BCS034', role: 'student', name: 'Asha Rao', sitting: null,
    server_now: '2026-12-10T10:00:00+00:00', ...me }]);
  await start();
  await flush();
  return env;
}

function fill(more = {}) {
  const values = { old_password: 'the old one', password: 'a new password', again: 'a new password', ...more };
  for (const [name, value] of Object.entries(values)) type(byId(name), value);
}

async function press() {
  submit(byId('password-form'));
  await flush();
}

const kept = () => NAMES.map((name) => byId(name).value).join('');

test('the page says who is logged in, and what a new password ends', async () => {
  const env = await account();
  const text = byId('main').textContent;
  for (const wanted of ['01FE24BCS034', 'Asha Rao', 'student']) assert.ok(text.includes(wanted), wanted);
  assert.match(text, /other logins/);
  assert.match(text, /log out/i);  // and what it does not end: this login
  assert.deepEqual(unlabelled(env.document.body), []);
});

test('an account without a name is not called null', async () => {
  await account({ name: null });
  assert.doesNotMatch(document.body.textContent, /null|undefined/);
  assert.match(byId('facts').textContent, /not given/);
});

test('a new password goes with the old one, and the fields are empty after it', async () => {
  const env = await account();
  env.server.on(PUT, [204, null]);
  fill();
  await press();
  assert.deepEqual(env.server.sent(PUT)[0].json, { old_password: 'the old one', password: 'a new password' });
  assert.match(byId('status').textContent, /Password changed/);
  assert.equal(kept(), '');
  assert.equal(token(), 't');
  assert.deepEqual(env.location.visits, []);
});

test('a wrong old password stands beside its field, and two that differ are not sent', async () => {
  const env = await account();
  fill({ again: 'another' });
  await press();
  assert.match(byId('again-error').textContent, /not the same/);
  assert.equal(env.server.sent(PUT).length, 0);
  env.server.on(PUT, [400, { error: 'is not your password', field: 'old_password' }]);
  fill();
  await press();
  assert.equal(byId('old_password-error').textContent, 'is not your password');
});

test('a busy server is asked again by itself', async () => {
  const env = await account();
  env.server.on(PUT, [429, { error: 'the server is busy: try again' }, { 'Retry-After': '1' }]);
  fill();
  await press();
  env.server.on(PUT, [204, null]);
  await env.clock.advance(1500);
  assert.equal(env.server.sent(PUT).length, 2);
  assert.match(byId('status').textContent, /Password changed/);
});

test('a page that is left, and one whose login has ended, hold no password', async () => {
  const env = await account();
  fill();
  env.window.dispatchEvent(new FakeEvent('pagehide', { persisted: true }));
  assert.equal(kept(), '');
  fill();
  env.server.on(PUT, [401, { error: 'login required' }]);
  await press();
  assert.equal(tagged(env.document.body, 'input').length, 0);
  assert.deepEqual(env.location.visits, ['/']);
});
