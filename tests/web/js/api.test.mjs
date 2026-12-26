// api.js (D-294, D-295, D-310): the Bearer header, the answer as {status, data, retryAfterS}, a 401 that clears the
// token and opens the login unless it answers an older token, the page emptied on the way there, Retry-After in whole
// seconds, status 0 when the server did not answer, the retry's jitter, the token kept in this tab's sessionStorage
// only, a file downloaded with the token in the header and saved only whole, and each role's landing page.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { flush, install, tagged } from './fakes.mjs';
import { api, download, dropToken, keepToken, landing, retryAfter, retryWaitMs, toLogin, token } from '../../../web/js/api.js';

test('a request carries the token as a Bearer header and comes back as status, data and retryAfterS', async () => {
  const env = install({ path: '/playground.html', token: 't-1' });
  env.server.on('GET /api/me', [200, { user_id: 'u1', role: 'student' }]);
  assert.deepEqual(await api('/api/me'), { status: 200, data: { user_id: 'u1', role: 'student' }, retryAfterS: null });
  const [sent] = env.server.requests;
  assert.equal(sent.headers.authorization, 'Bearer t-1');
  assert.equal(sent.headers.accept, 'application/json');
  assert.equal(sent.init.redirect, 'error');  // a redirect is never followed with the token
  assert.equal(sent.init.cache, 'no-store');
});

test("a JSON body goes with its type; a form goes as FormData with no type of the page's own", async () => {
  const env = install({ path: '/system.html', token: 't' });
  env.server.on('PUT /api/admin/policy', [200, { policy: 'need' }]);
  await api('/api/admin/policy', { method: 'PUT', json: { policy: 'need' } });
  const [put] = env.server.requests;
  assert.equal(put.method, 'PUT');
  assert.equal(put.headers['content-type'], 'application/json');
  assert.deepEqual(put.json, { policy: 'need' });
  const form = new FormData();
  form.append('workload_type', 'code_run');
  env.server.on('POST /api/jobs', [201, { job_id: 7, state: 'queued', need_class: 3 }]);
  assert.equal((await api('/api/jobs', { method: 'POST', form })).status, 201);
  const post = env.server.requests[1];
  assert.equal(post.body, form);
  assert.equal(post.headers['content-type'], undefined);  // the browser writes the multipart boundary
});

test('a 401 clears the token and opens the login', async () => {
  const env = install({ path: '/system.html', token: 't' });
  env.server.on('GET /api/queue', [401, { error: 'login required' }]);
  const got = await api('/api/queue');
  assert.equal(got.status, 401);
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, ['/']);
});

test('on the login page a 401 clears the token without opening the page again', async () => {
  const env = install({ path: '/', token: 't' });
  env.server.on('GET /api/me', [401, { error: 'login required' }]);
  assert.equal((await api('/api/me')).status, 401);
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, []);
});

test('a 401 on a page that holds no token opens the login too', async () => {
  const env = install({ path: '/playground.html' });
  env.server.on('POST /api/jobs', [401, { error: 'login required' }]);
  assert.equal((await api('/api/jobs', { method: 'POST' })).status, 401);
  assert.deepEqual(env.location.visits, ['/']);
});

test('a late 401 for an old token leaves the new one', async () => {
  const env = install({ path: '/', token: 'old' });
  const late = api('/api/me');
  keepToken('new');
  env.server.pending('GET /api/me')[0].answer(401, { error: 'login required' });
  assert.equal((await late).status, 401);
  assert.equal(token(), 'new');
});

test("opening the login empties the page first, so Back finds nothing of it in the browser's memory", () => {
  const env = install({ path: '/playground.html', token: 't' });
  env.document.body.append('private output');
  const left = [];
  env.location.assign = (url) => left.push([url, env.document.body.textContent]);
  toLogin();
  assert.deepEqual(left, [['/', '']]);
  const login = install({ path: '/', token: 't' });
  login.document.body.append('the form');
  toLogin();
  assert.equal(login.document.body.textContent, 'the form');  // the login page itself stays as it is
});

test('a request sent without the token neither carries it nor loses it at a 401', async () => {
  const env = install({ path: '/', token: 'kept' });
  env.server.on('POST /api/auth/login', [401, { error: 'login failed' }]);
  const got = await api('/api/auth/login', { method: 'POST', json: { user_id: 'a', password: 'b' }, auth: false });
  assert.deepEqual(got, { status: 401, data: { error: 'login failed' }, retryAfterS: null });
  assert.equal(env.server.requests[0].headers.authorization, undefined);
  assert.equal(token(), 'kept');
  assert.deepEqual(env.location.visits, []);
});

test('Retry-After is read as whole seconds, null when absent or unreadable', async () => {
  const cases = [['7', 7], ['0', 0], [' 12 ', 12], [null, null], ['', null], ['-1', null], ['3.5', null],
    ['Wed, 21 Oct 2015 07:28:00 GMT', null], ['99999999999999999999', null], ['1e3', null]];
  for (const [value, wanted] of cases) assert.equal(retryAfter(value), wanted, String(value));
  const env = install({ path: '/playground.html', token: 't' });
  env.server.on('POST /api/jobs', [503, { error: 'busy' }, { 'Retry-After': '2' }]);
  assert.equal((await api('/api/jobs', { method: 'POST' })).retryAfterS, 2);
});

test('status 0 when the server did not answer', async () => {
  const env = install({ path: '/playground.html', token: 't' });
  env.server.on('GET /api/me', 'fail');
  assert.deepEqual(await api('/api/me'), { status: 0, data: null, retryAfterS: null });
  assert.equal(token(), 't');
});

test('a request with a longest wait is status 0 after it, and is broken off', async () => {
  const env = install({ path: '/system.html', token: 't' });
  const answers = [];
  api('/api/queue', { waitS: 30 }).then((done) => answers.push(done));
  await env.clock.advance(29000);
  assert.deepEqual(answers, []);
  const [sent] = env.server.pending('GET /api/queue');
  assert.equal(sent.init.signal.aborted, false);
  await env.clock.advance(1000);
  assert.deepEqual(answers, [{ status: 0, data: null, retryAfterS: null }]);
  assert.equal(sent.init.signal.aborted, true);
  env.server.on('GET /api/queue', [200, []]);
  assert.equal((await api('/api/queue', { waitS: 30 })).status, 200);
  assert.equal(env.clock.pending, 0);  // no timer stays behind an answer
});

test('a body that is not JSON gives data null', async () => {
  const env = install({ path: '/playground.html', token: 't' });
  env.server.on('GET /api/me', [502, '<html><body><script>alert(1)</script></body></html>']);
  assert.deepEqual(await api('/api/me'), { status: 502, data: null, retryAfterS: null });
});

test('every automatic retry waits Retry-After plus uniform(0, 0.5) s', () => {
  const env = install();
  for (const [random, seconds, wanted] of [[0, 2, 2000], [0.5, 2, 2250], [0.999, 1, 1500], [0, 0, 0]]) {
    env.setRandom(random);
    assert.equal(retryWaitMs(seconds), wanted);
  }
});

test("the token is kept in this tab's sessionStorage only", () => {
  const env = install();
  keepToken('t-2');
  assert.equal(env.storage.getItem('token'), 't-2');
  assert.equal(token(), 't-2');
  assert.equal(env.local.length, 0);
  dropToken();
  assert.equal(token(), null);
  assert.equal(env.storage.length, 0);
});

test('students land on the playground, faculty on the job log, administrators on the console', () => {
  assert.equal(landing('student'), '/playground.html');
  assert.equal(landing('faculty'), '/jobs.html');
  assert.equal(landing('administrator'), '/admin.html');
  assert.equal(landing('a role to come'), '/playground.html');  // the page everyone has
});

test('a download sends the token in the header only and saves the answer whole, under its name', async () => {
  const env = install({ path: '/jobs.html', token: 'secret-token' });
  env.server.on('GET /api/jobs.csv', [200, 'job,student\r\n1,u1\r\n', { 'Content-Type': 'text/csv; charset=utf-8' }]);
  const got = await download('/api/jobs.csv?state=failed', 'jobs.csv');
  assert.deepEqual(got, { status: 200, data: null, retryAfterS: null });
  const [sent] = env.server.requests;
  assert.equal(sent.headers.authorization, 'Bearer secret-token');
  assert.equal(sent.url.includes('secret-token'), false);
  assert.equal(sent.init.redirect, 'error');
  assert.deepEqual(env.document.saved.map((file) => file.name), ['jobs.csv']);
  assert.equal(await env.document.saved[0].blob.text(), 'job,student\r\n1,u1\r\n');
  assert.equal(tagged(env.document.body, 'a').length, 0);  // the link is gone again
  assert.equal(env.document.files.size, 1);
  await env.clock.advance(60000);
  assert.equal(env.document.files.size, 0);  // and the file's memory is given back
});

test('a download the server refuses, does not answer or breaks off saves nothing', async () => {
  const cut = { status: 200, headers: { get: () => null }, blob: async () => { throw new TypeError('network error'); } };
  for (const [reply, wanted] of [
    [[400, { error: 'more than 10,000 jobs match: narrow the filters' }],
      { status: 400, data: { error: 'more than 10,000 jobs match: narrow the filters' }, retryAfterS: null }],
    [[503, { error: 'busy' }, { 'Retry-After': '2' }], { status: 503, data: { error: 'busy' }, retryAfterS: 2 }],
    ['fail', { status: 0, data: null, retryAfterS: null }], [cut, { status: 0, data: null, retryAfterS: null }]]) {
    const env = install({ path: '/jobs.html', token: 't' });
    if (reply === cut) globalThis.fetch = async () => cut;
    else env.server.on('GET /api/jobs.csv', reply);
    assert.deepEqual(await download('/api/jobs.csv', 'jobs.csv'), wanted);
    assert.equal(env.document.saved.length, 0);
    assert.deepEqual(env.location.visits, []);
  }
});

test('a file that arrives after its login has ended is not saved', async () => {
  for (const end of [dropToken, () => keepToken('of-the-next-user')]) {
    const env = install({ path: '/jobs.html', token: 't' });
    env.server.on('GET /api/jobs.csv', undefined);
    const asked = download('/api/jobs.csv', 'jobs.csv');
    await flush();
    end();  // Log out was pressed while the file was being built
    env.server.pending('GET /api/jobs.csv')[0].answer(200, 'job,student\r\n');
    assert.deepEqual(await asked, { status: 401, data: null, retryAfterS: null });
    assert.equal(env.document.saved.length, 0);
    assert.equal(env.document.files.size, 0);
  }
});

test('a login that ended while the page was open: a download opens the login and saves nothing', async () => {
  const env = install({ path: '/jobs.html', token: 't' });
  env.server.on('GET /api/jobs.csv', [401, { error: 'login required' }]);
  assert.equal((await download('/api/jobs.csv', 'jobs.csv')).status, 401);
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, ['/']);
  assert.equal(env.document.saved.length, 0);
});
