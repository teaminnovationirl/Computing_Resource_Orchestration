// login.js (D-293, D-294, D-297, D-310; D-226): a valid token goes to the landing page, a refused one is cleared; a
// login keeps the token in this tab, forgets the password and lands by role; 401 and 400 shown, the latter beside its
// field; a 429 retried after its Retry-After plus the jitter with the seconds left shown, cancelled by typing, before
// or after it came, or by Log in; the focus never moved while the user types; a page restored from the browser's
// memory loaded again; status 0 said; text never markup.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { token } from '../../../web/js/api.js';
import { start } from '../../../web/js/login.js';

const ME = { sitting: null, server_now: '2026-12-10T10:00:00+00:00' };

async function loginPage(options = {}) {
  const env = install({ path: '/', ...options });
  await start();
  await flush();
  return env;
}

function fill(user = 'ADM001', password = 'secret') {
  type(byId('user_id'), user);
  type(byId('password'), password);
}

test('a valid token goes straight to the landing page of its role', async () => {
  for (const [role, page] of [['student', '/playground.html'], ['faculty', '/jobs.html'],
    ['administrator', '/admin.html']]) {
    const env = install({ path: '/', token: 't' });
    env.server.on('GET /api/me', [200, { user_id: 'u', role, ...ME }]);
    await start();
    await flush();
    assert.deepEqual(env.location.visits, [page], role);
  }
});

test('a token the server refuses is cleared and the form stays', async () => {
  const env = install({ path: '/', token: 't' });
  env.server.on('GET /api/me', [401, { error: 'login required' }]);
  await start();
  await flush();
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, []);
  assert.ok(byId('user_id') && byId('password') && byId('login-form'));
});

test('a late answer about an old token never moves the focus while the user types', async () => {
  const env = install({ path: '/', token: 'old' });
  const started = start();
  await flush();
  assert.equal(env.document.activeElement.id, 'user_id');
  byId('password').focus();
  env.server.pending('GET /api/me')[0].answer(401, { error: 'login required' });
  await started;
  assert.equal(env.document.activeElement.id, 'password');
});

test('a good login keeps the token in this tab only, forgets the password and lands by role', async () => {
  const env = await loginPage();
  env.server.on('POST /api/auth/login', [200, { token: 'T', role: 'administrator', user_id: 'ADM001' }]);
  fill();
  assert.equal(submit(byId('login-form')), false);  // never the browser's own GET, the password in its URL
  await flush();
  const [sent] = env.server.sent('POST /api/auth/login');
  assert.deepEqual(sent.json, { user_id: 'ADM001', password: 'secret' });
  assert.equal(sent.headers.authorization, undefined);
  assert.equal(token(), 'T');
  assert.equal(env.local.length, 0);
  assert.equal(byId('password').value, '');  // Back would show the form as it was left
  assert.deepEqual(env.location.visits, ['/admin.html']);
});

test('a login page the browser restores from its memory is loaded again', async () => {
  const env = await loginPage();
  env.window.dispatchEvent(new FakeEvent('pageshow', { persisted: false }));
  assert.equal(env.location.reloads, 0);
  env.window.dispatchEvent(new FakeEvent('pageshow', { persisted: true }));
  assert.equal(env.location.reloads, 1);
});

test('a 401 says login failed, as the server words it', async () => {
  const env = await loginPage();
  env.server.on('POST /api/auth/login', [401, { error: 'login failed' }]);
  fill();
  submit(byId('login-form'));
  await flush();
  assert.match(byId('status').textContent, /login failed/);
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, []);
  assert.equal(byId('login-button').disabled, false);
});

test('a 400 is shown beside its field', async () => {
  const env = await loginPage();
  env.server.on('POST /api/auth/login', [400, { error: 'must be at most 72 bytes', field: 'password' }]);
  fill('ADM001', 'x'.repeat(80));
  submit(byId('login-form'));
  await flush();
  assert.equal(byId('password-error').textContent, 'must be at most 72 bytes');
  assert.equal(byId('password').getAttribute('aria-invalid'), 'true');
  assert.equal(byId('user_id-error').textContent, '');
  assert.equal(byId('user_id').getAttribute('aria-invalid'), null);
  env.server.on('POST /api/auth/login', [400, { error: 'must be 3 to 32 letters', field: 'user_id' }]);
  submit(byId('login-form'));
  await flush();
  assert.equal(byId('user_id-error').textContent, 'must be 3 to 32 letters');
  assert.equal(byId('password-error').textContent, '');
  assert.equal(byId('password').getAttribute('aria-invalid'), null);
});

test('a 429 is retried after its Retry-After, its text and the seconds left shown', async () => {
  const env = await loginPage({ random: 0 });
  let answers = 0;
  env.server.on('POST /api/auth/login', () => {
    answers += 1;
    return answers === 1 ? [429, { error: 'the server is busy: try again' }, { 'Retry-After': '3' }]
      : [200, { token: 'T', role: 'student', user_id: '01FE24BCS901' }];
  });
  fill('01FE24BCS901', 'demo-student');
  submit(byId('login-form'));
  await flush();
  assert.match(byId('status').textContent, /the server is busy: try again/);
  assert.match(byId('status').textContent, /\b3 s\b/);
  await env.clock.advance(1000);
  assert.match(byId('status').textContent, /\b2 s\b/);
  assert.equal(env.server.sent('POST /api/auth/login').length, 1);
  await env.clock.advance(2000);
  assert.equal(env.server.sent('POST /api/auth/login').length, 2);
  assert.deepEqual(env.server.requests.at(-1).json, { user_id: '01FE24BCS901', password: 'demo-student' });
  assert.equal(token(), 'T');
  assert.deepEqual(env.location.visits, ['/playground.html']);
  assert.equal(env.clock.pending, 0);
});

test("a 429's retry waits its Retry-After plus the jitter", async () => {
  const env = await loginPage({ random: 0.5 });
  env.server.on('POST /api/auth/login', [429, { error: 'the server is busy: try again' }, { 'Retry-After': '3' }]);
  fill();
  submit(byId('login-form'));
  await env.clock.advance(3249);
  assert.equal(env.server.sent('POST /api/auth/login').length, 1);
  await env.clock.advance(1);
  assert.equal(env.server.sent('POST /api/auth/login').length, 2);
});

test('typing while a login is in flight stops the retry of its 429', async () => {
  const env = await loginPage({ random: 0 });
  fill('ADM001', 'wrong');
  submit(byId('login-form'));
  await flush();
  type(byId('password'), 'cor');
  env.server.pending('POST /api/auth/login')[0].answer(429, { error: 'the server is busy: try again' },
    { 'Retry-After': '1' });
  await env.clock.advance(60000);
  assert.deepEqual(env.server.sent('POST /api/auth/login').map((sent) => sent.json.password), ['wrong']);
  assert.equal(byId('status').textContent, 'the server is busy: try again.');
  assert.equal(env.clock.pending, 0);
  env.server.on('POST /api/auth/login', [429, { error: 'the server is busy: try again' }, { 'Retry-After': '1' }]);
  submit(byId('login-form'));  // nothing typed since: its 429 is retried as ever
  await env.clock.advance(1000);
  assert.equal(env.server.sent('POST /api/auth/login').length, 3);
});

test('typing in a field cancels the pending retry', async () => {
  const env = await loginPage({ random: 0 });
  env.server.on('POST /api/auth/login', [429, { error: 'too many failed logins: try again later' },
    { 'Retry-After': '60' }]);
  fill();
  submit(byId('login-form'));
  await flush();
  assert.match(byId('status').textContent, /60 s/);
  type(byId('password'), 'other');
  await env.clock.advance(120000);
  assert.equal(env.server.sent('POST /api/auth/login').length, 1);
  assert.doesNotMatch(byId('status').textContent, /Trying again/);
  assert.equal(env.clock.pending, 0);
});

test('pressing Log in during the wait sends at once, and only once', async () => {
  const env = await loginPage({ random: 0 });
  env.server.on('POST /api/auth/login', [429, { error: 'the server is busy: try again' }, { 'Retry-After': '5' }]);
  fill();
  submit(byId('login-form'));
  await flush();
  env.server.on('POST /api/auth/login', undefined);
  submit(byId('login-form'));
  await flush();
  assert.equal(env.server.sent('POST /api/auth/login').length, 2);
  submit(byId('login-form'));  // in flight: the button is disabled, a second press sends nothing
  await env.clock.advance(30000);
  assert.equal(env.server.sent('POST /api/auth/login').length, 2);
});

const links = (env) => tagged(env.document.body, 'a').filter((link) => {
  for (let at = link; at !== null; at = at.parentNode) if (at.hidden) return false;
  return true;
}).map((link) => link.href);

test('who has no password yet finds the page to set one', async () => {
  const env = await loginPage();
  assert.deepEqual(links(env), ['/signup.html']);
  assert.match(byId('main').textContent, /First time here\?/);
});

test('a new server leads to its setup, and any other says nothing of it', async () => {
  for (const [reply, wanted] of [[[200, { needed: true }], ['/signup.html', '/setup.html']],
    [[200, { needed: false }], ['/signup.html']], ['fail', ['/signup.html']], [[500, null], ['/signup.html']]]) {
    const env = install({ path: '/' });
    env.server.on('GET /api/setup', reply);
    await start();
    await flush();
    assert.deepEqual(links(env), wanted);
    assert.equal(byId('status').textContent, '');
    assert.equal(env.document.activeElement.id, 'user_id');
  }
});

test('an account that waits or is blocked is told so', async () => {
  const env = await loginPage();
  env.server.on('POST /api/auth/login', [403, { error: 'your teacher has to accept this account first' }]);
  fill();
  submit(byId('login-form'));
  await flush();
  assert.equal(byId('status').textContent, 'your teacher has to accept this account first');
  assert.equal(token(), null);
});

test('status 0 says the server did not answer', async () => {
  const env = await loginPage();
  env.server.on('POST /api/auth/login', 'fail');
  fill();
  submit(byId('login-form'));
  await flush();
  assert.match(byId('status').textContent, /did not answer/);
  assert.equal(byId('login-button').disabled, false);
  assert.deepEqual(env.location.visits, []);
});

test('one line under the title says what the system is', async () => {
  await loginPage();
  const [title, line] = byId('main').children;
  assert.deepEqual([title.tagName, title.textContent], ['H1', 'Log in']);
  assert.deepEqual([line.tagName, line.textContent],
    ['P', 'Concurrent resource orchestration with an online judge']);
});

test('every input has a label tied to it', async () => {
  const env = await loginPage();
  assert.deepEqual(unlabelled(env.document.body), []);
  assert.equal(tagged(env.document.body, 'input').length, 2);
  assert.equal(byId('password').type, 'password');
});

test("the server's text is shown as text, never as markup", async () => {
  const env = await loginPage();
  const hostile = '<img src=x onerror=alert(1)></p><script>alert(2)</script>';
  env.server.on('POST /api/auth/login', [401, { error: hostile }]);
  fill();
  const before = env.document.created;
  submit(byId('login-form'));
  await flush();
  assert.match(byId('status').textContent, /<img src=x onerror=alert\(1\)><\/p><script>/);
  assert.equal(env.document.created, before);
  assert.equal(tagged(env.document.body, 'img').length, 0);
  assert.equal(tagged(env.document.body, 'script').length, 0);
});
