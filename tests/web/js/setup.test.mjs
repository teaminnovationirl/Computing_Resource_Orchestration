// setup.js (C-6; E4-10, D-377): the first administrator of a new server, with the code from its window; a server that has
// one says so and asks for nothing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { token } from '../../../web/js/api.js';
import { start } from '../../../web/js/setup.js';

const SETUP = 'POST /api/setup';

async function setup(needed = [200, { needed: true }]) {
  const env = install({ path: '/setup.html' });
  env.server.on('GET /api/setup', needed);
  await start();
  await flush();
  return env;
}

function fill(more = {}) {
  const values = { code: 'ABCD-EFGH-2345', user_id: 'ADM001', name: 'Asha Rao', password: 'a long password', again: 'a long password', ...more };
  for (const [name, value] of Object.entries(values)) type(byId(name), value);
}

async function press() {
  submit(byId('setup-form'));
  await flush();
}

test('the code from the window makes the first administrator, who lands on the console', async () => {
  const env = await setup();
  assert.deepEqual(unlabelled(env.document.body), []);
  env.server.on(SETUP, [201, { token: 'T', role: 'administrator', user_id: 'ADM001' }]);
  fill();
  await press();
  assert.deepEqual(env.server.sent(SETUP)[0].json,
    { code: 'ABCD-EFGH-2345', user_id: 'ADM001', name: 'Asha Rao', password: 'a long password' });
  assert.equal(token(), 'T');
  assert.deepEqual(env.location.visits, ['/admin.html']);
  assert.equal(['code', 'password', 'again'].map((name) => byId(name).value).join(''), '');
});

test('a server that is set up says so, asks for nothing and leads to the login', async () => {
  const env = await setup([200, { needed: false }]);
  assert.match(byId('main').textContent, /has an administrator already/);
  assert.equal(tagged(env.document.body, 'input').length, 0);
  assert.ok(tagged(byId('main'), 'a').some((link) => link.href === '/'));
});

test('two passwords that differ are refused before the code is sent', async () => {
  const env = await setup();
  fill({ again: 'something else' });
  await press();
  assert.match(byId('again-error').textContent, /not the same/);
  assert.equal(env.server.sent(SETUP).length, 0);
});

test('a refusal stands beside its field, any other in the status line', async () => {
  const env = await setup();
  env.server.on(SETUP, [400, { error: 'is missing', field: 'name' }]);
  fill({ name: '' });
  await press();
  assert.equal(byId('name-error').textContent, 'is missing');
  env.server.on(SETUP, [401, { error: 'the setup code is wrong' }]);
  fill();
  await press();
  assert.equal(byId('status').textContent, 'the setup code is wrong');
  assert.deepEqual(env.location.visits, []);
});

test('no answer to the first question says so, without a form that could not work', async () => {
  const env = await setup('fail');
  assert.match(byId('status').textContent, /did not answer/);
  assert.equal(tagged(env.document.body, 'input').length, 0);
});

test('a page that is left forgets the code and the passwords', async () => {
  const env = await setup();
  fill();
  env.window.dispatchEvent(new FakeEvent('pagehide', { persisted: true }));
  assert.equal(['code', 'password', 'again'].map((name) => byId(name).value).join(''), '');
});
