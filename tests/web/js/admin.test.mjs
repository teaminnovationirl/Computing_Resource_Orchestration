// admin.js (C-3; D-327, D-328): the console, the monitor's parts for administrators, with what each running job booked
// and how long it has run, and the workers' heartbeats; each job a link to its page that keeps its focus through a
// refresh; 4 small reads every 5 s while visible; other roles are turned away. The Resume button (C-1c, D-360, D-364):
// shown while admission is paused, it says that it checks Docker, and a refusal shows the server's words beside it.
// The alerts and the events have a file of their own, alerts.test.mjs.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { byId, find, findAll, flush, install, tagged, unlabelled } from './fakes.mjs';
import { start } from '../../../web/js/admin.js';

const NOW = Date.parse('2026-12-23T06:00:00Z');
const AT = (s) => new Date(NOW - s * 1000).toISOString();  // s seconds ago by the server's clock
const RUNS = (job_id, more = {}) => ({ job_id, user_id: '01FE24BCS901', type_code: 'code_eval', language: 'cpp',
  problem_id: 12, problem_title: 'Two Sum', state: 'running', outcome: null, need_class: 3, submitted_at: AT(80),
  started_at: AT(75), ended_at: null, cpu_millicores: 1000, ram_mib: 512, vram_mib: 2048, peak_ram_mib: null,
  end_reason: null, verdict: null, ...more });
const WORKER = (attempt_id, job_id, more = {}) => ({ attempt_id, attempt_no: 1, job_id, status: 'alive',
  last_beat_at: AT(1), silent_s: 1.4, ...more });
const QUEUE = [{ position: 1, job_id: 20, user_id: '01FE24BCS902', need_class: 1, submitted_at: AT(9), wait_s: 9,
  cpu_millicores: 1000, ram_mib: 256, vram_mib: 0 }];
const STATUS = { paused: false, reason: null, policy: 'fcfs', in_doubt: null, lock_held_s: null, last_cycle_s: 0.4,
  queued: 1, running: 2, watchdog_s: 0.6,
  alerts: { type: 'alerts', at: AT(0), rev: 0, started_at: AT(3600), alerts: [], more: 0 } };
const DOWN = [500, { error: 'internal error' }];

async function page({ role = 'administrator', visible = true, ahead = 0, routes = {} } = {}) {
  const env = install({ path: '/admin.html', token: 't' });
  env.clock.t = NOW + ahead * 1000;  // this computer's clock, ahead seconds before the server's
  if (!visible) env.document.visibilityState = 'hidden';
  env.server.on('GET /api/me', [200, { user_id: 'ADM001', role, sitting: null, server_now: AT(0) }]);
  env.server.on('GET /api/resources', [200, [{ resource_id: 1, kind: 'cpu', gpu_index: null, total: 8000, reserved: 800,
    allocated: 3000, free: 4200 }]]);
  env.server.on('GET /api/queue', [200, QUEUE]);
  env.server.on('GET /api/jobs', [200, [RUNS(12), RUNS(10, { state: 'allocated', started_at: null, vram_mib: 0 })]]);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  env.server.on('GET /api/admin/workers', [200, { lost_after_s: 6, workers: [WORKER(31, 12)] }]);
  for (const [route, reply] of Object.entries(routes)) env.server.on(route, reply);
  await start();
  await flush();
  return env;
}

const rows = (id) => tagged(byId(id), 'tr').map((row) => row.children.map((cell) => cell.textContent));
const link = (id, words) => find(byId(id), (node) => node.tagName === 'A' && node.textContent === words);
const workers = (...list) => ({ 'GET /api/admin/workers': [200, { lost_after_s: 6, workers: list }] });

test('a running job with its student, kind, language, what it booked and how long it has run', async () => {
  const env = await page();
  assert.deepEqual(rows('running-rows'), [['12', '01FE24BCS901', 'Submit', 'C++', '1,000', '512', '2,048', '1 min 15 s'],
    ['10', '01FE24BCS901', 'Submit', 'C++', '1,000', '512', '0', 'starting']]);
  assert.equal(link('running-rows', '12').href, '/job.html?id=12');
  assert.equal(link('queue-rows', '20').href, '/job.html?id=20');
  assert.deepEqual(env.server.sent('GET /api/jobs')[0].query, { owner: 'all', state: 'running' });
  assert.equal(tagged(env.document.body, 'h1')[0].textContent, 'Console');
  assert.deepEqual(unlabelled(env.document.body), []);
});

test("how long a job has run is by the server's clock, whatever this computer's says", async () => {
  for (const ahead of [3600, -3600]) {
    const env = await page({ ahead });
    assert.equal(rows('running-rows')[0][7], '1 min 15 s', String(ahead));
    await env.clock.advance(5000);
    assert.equal(rows('running-rows')[0][7], '1 min 20 s', String(ahead));
  }
  await page({ routes: { 'GET /api/jobs': [200, [RUNS(12, { started_at: AT(-3) })]] } });
  assert.equal(rows('running-rows')[0][7], '0 s');  // never negative
});

test('the workers: job, attempt, status and the last heartbeat; a silent one is late, a lost one lost', async () => {
  await page({ routes: workers(WORKER(33, 12), WORKER(32, 10, { attempt_no: 2, silent_s: 6.1 }),
    WORKER(30, 9, { status: 'lost', silent_s: 750.2 })) });
  assert.deepEqual(rows('worker-rows').map((row) => row.slice(0, 3)), [['12', '1', 'alive'], ['10', '2', 'late'],
    ['9', '1', 'lost']]);
  assert.match(rows('worker-rows')[0][3], /^\d\d:\d\d:\d\d, 1 s ago$/);
  assert.match(rows('worker-rows')[2][3], /, 12 min 30 s ago$/);
  assert.equal(link('worker-rows', '9').href, '/job.html?id=9');
  assert.equal(byId('worker-summary').textContent,
    '2 alive, 1 lost in the last hour. A worker silent for 6 s is lost.');
  await page({ routes: workers() });
  assert.equal(byId('worker-summary').textContent, 'No worker is alive, and none was lost in the last hour.');
});

test('a full list of workers says that there may be more', async () => {
  const many = Array.from({ length: 200 }, (_, k) => WORKER(1000 - k, 1000 - k, { status: k === 0 ? 'alive' : 'lost' }));
  await page({ routes: workers(...many) });
  assert.match(byId('worker-summary').textContent, /^1 alive, 199 lost in the last hour, the newest: there may be more\./);
});

test('a job link keeps its focus through a refresh, in each of the three tables', async () => {
  for (const [id, words] of [['running-rows', '10'], ['worker-rows', '12'], ['queue-rows', '20']]) {
    const env = await page();
    const held = link(id, words);
    held.focus();
    env.server.on('GET /api/jobs', [200, [RUNS(13), RUNS(12), RUNS(10)]]);
    env.server.on('GET /api/admin/workers', [200, { lost_after_s: 6, workers: [WORKER(34, 13), WORKER(31, 12)] }]);
    env.server.on('GET /api/queue', [200, [{ ...QUEUE[0], job_id: 21 }, { ...QUEUE[0], position: 2 }]]);
    await env.clock.advance(5000);
    assert.equal(tagged(byId(id), 'tr').length >= 2, true, id);
    assert.equal(env.document.activeElement === held, true, id);
    assert.equal(byId(id).contains(held), true, id);
  }
});

test('a visible console sends 4 reads every 5 s, a hidden one none', async () => {
  const env = await page();
  env.socket.open();
  env.socket.hello(['user:ADM001'], 'administrator');
  await flush();
  const before = env.server.requests.length;
  await env.clock.advance(5000);
  assert.deepEqual(env.server.requests.slice(before).map((sent) => sent.path),
    ['/api/admin/status', '/api/queue', '/api/jobs', '/api/admin/workers']);
  env.document.setVisibility('hidden');
  await env.clock.advance(60000);
  assert.equal(env.server.requests.length, before + 4);
});

test('a failed read of the workers is said, keeps the list and is repeated', async () => {
  const env = await page();
  env.server.on('GET /api/admin/workers', DOWN);
  await env.clock.advance(5000);
  assert.match(byId('status').textContent, /internal error/);
  assert.equal(rows('worker-rows').length, 1);
  env.server.on('GET /api/admin/workers', [200, { lost_after_s: 6, workers: [] }]);
  await env.clock.advance(5000);
  assert.equal(rows('worker-rows').length, 0);
  assert.doesNotMatch(byId('status').textContent, /internal error/);
});

test('the console has the policy switch and the bars, the alerts first and the events last', async () => {
  await page();
  assert.equal(byId('policy-fcfs').checked, true);
  assert.equal(byId('meter-1') === null, false);
  assert.deepEqual(tagged(document.body, 'h2').map((node) => node.textContent),
    ['Alerts', 'Capacity', 'Admission', 'Running jobs', 'Workers', 'Queue', 'Events']);
  assert.deepEqual(findAll(document.body, (node) => node.getAttribute('role') === 'region')
    .map((node) => node.getAttribute('aria-label')), ['Running jobs table', 'Workers table', 'Queue table',
      'Events table']);  // not their sections' names again
});

test('hostile texts are text, and a number that is none makes no link', async () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const env = await page({ routes: { 'GET /api/jobs': [200, [RUNS(hostile, { user_id: hostile, language: hostile })]],
    ...workers(WORKER(1, hostile, { status: hostile })) } });
  assert.equal(tagged(env.document.body, 'img').length, 0);
  assert.equal(rows('running-rows')[0][1], hostile);
  assert.equal(rows('worker-rows')[0][2], hostile);
  assert.equal(tagged(byId('running-rows'), 'a').length, 0);
});

test('faculty and students are turned away: nothing is read and no socket opened', async () => {
  for (const role of ['faculty', 'student']) {
    const env = await page({ role });
    assert.match(env.document.body.textContent, /This page is for administrators/, role);
    assert.equal(env.server.requests.length, 1, role);
    assert.equal(env.sockets.length, 0, role);
  }
});

// --- Resume (C-1c) ---------------------------------------------------------------------------------------------------

const PAUSED = { ...STATUS, paused: true, reason: 'sandbox failing' };
const RESUME = 'POST /api/admin/resume';

async function paused(options = {}) {
  return page({ ...options, routes: { 'GET /api/admin/status': [200, PAUSED], ...options.routes } });
}

async function press(env) {
  byId('resume').focus();
  byId('resume').click();
  await flush();
  return env.server.pending(RESUME);
}

test('Resume shows only while admission is paused, beside the reason', async () => {
  const env = await page();
  assert.equal(byId('resume-row').hidden, true);
  env.server.on('GET /api/admin/status', [200, PAUSED]);
  await env.clock.advance(5000);
  assert.equal(byId('resume-row').hidden, false);
  assert.equal(byId('resume').textContent, 'Resume');
  assert.equal(byId('admission-state').textContent, 'Paused: sandbox failing');
  assert.equal(byId('resume-row').parentNode === byId('admission-state').parentNode, true);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  await env.clock.advance(5000);
  assert.equal(byId('resume-row').hidden, true);
});

test('Resume says that it checks while Docker has not answered, asks once and keeps the focus', async () => {
  const env = await paused();
  const [asked] = await press(env);
  assert.equal(asked.headers.authorization, 'Bearer t');
  assert.match(byId('resume').textContent, /^Checking Docker/);
  assert.equal(byId('resume').getAttribute('aria-disabled'), 'true');
  byId('resume').click();
  await env.clock.advance(20000);  // the reads of the status meanwhile leave it alone
  assert.equal(env.server.sent(RESUME).length, 1);
  assert.match(byId('resume').textContent, /^Checking Docker/);
  assert.equal(env.document.activeElement === byId('resume'), true);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  asked.answer(200, { paused: false });
  await flush();
  assert.equal(byId('admission-state').textContent, 'Admitting jobs');  // at once, not with the next update
  assert.equal(byId('resume-row').hidden, true);
  assert.equal(env.document.activeElement === byId('admission-state'), true);  // the button is gone
  assert.equal(byId('resume').textContent, 'Resume');
  assert.equal(byId('resume').getAttribute('aria-disabled'), 'false');
});

test("a refusal shows the server's words beside the button, and Resume can be pressed again", async () => {
  const words = 'the image judge-c:1 is not there: build it with docker build <img src=x>';
  for (const [status, error, headers] of [[409, words], [503, 'the server is busy: try again', { 'Retry-After': '1' }]]) {
    const env = await paused();
    (await press(env))[0].answer(status, { error }, headers);
    await flush();
    assert.equal(byId('resume-said').textContent, error);
    assert.equal(byId('resume-said').parentNode === byId('resume').parentNode, true);
    assert.equal(tagged(env.document.body, 'img').length, 0);
    assert.equal(byId('resume').textContent, 'Resume');
    assert.equal(byId('resume-row').hidden, false);
    await env.clock.advance(5000);
    assert.equal(byId('resume-said').textContent, error);  // the next update does not take the words away
    const again = await press(env);
    assert.equal(again.length, 1);
    assert.equal(byId('resume-said').textContent, '');  // the old refusal is not the new one's answer
  }
});

test('no answer to Resume is said beside it too, and an answer without words by its number', async () => {
  const env = await paused();
  (await press(env))[0].fail();
  await flush();
  assert.match(byId('resume-said').textContent, /did not answer\. Press Resume again/);
  (await press(env))[0].answer(500, '<h1>no</h1>');
  await flush();
  assert.equal(byId('resume-said').textContent, 'The server answered 500.');
});

test('a refusal that comes once the pause is over says nothing, not at the next pause either', async () => {
  const env = await paused();
  const [asked] = await press(env);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  await env.clock.advance(5000);
  asked.answer(503, { error: 'the server is busy: try again' });
  await flush();
  env.server.on('GET /api/admin/status', [200, PAUSED]);
  await env.clock.advance(5000);
  assert.equal(byId('resume-row').hidden, false);
  assert.equal(byId('resume-said').textContent, '');
});

test('Resume gives up after 30 s without an answer, says so and can be pressed again', async () => {
  const env = await paused();
  await press(env);
  await env.clock.advance(29000);
  assert.match(byId('resume').textContent, /^Checking Docker/);
  await env.clock.advance(1000);
  assert.equal(byId('resume').textContent, 'Resume');
  assert.match(byId('resume-said').textContent, /did not answer\. Press Resume again/);
  assert.equal((await press(env)).length, 1);
});

test('a Resume that worked shows although the next status read fails, and an older status changes nothing', async () => {
  const env = await paused();
  env.server.on('GET /api/admin/status', undefined);
  await env.clock.advance(5000);
  const [old] = env.server.pending('GET /api/admin/status');
  const [asked] = await press(env);
  env.server.on('GET /api/admin/status', DOWN);
  asked.answer(200, { paused: false });
  await flush();
  assert.equal(byId('admission-state').textContent, 'Admitting jobs');
  assert.equal(byId('resume-row').hidden, true);
  assert.match(byId('admission-policy').textContent, /first come/);
  old.answer(200, PAUSED);
  await flush();
  assert.equal(byId('admission-state').textContent, 'Admitting jobs');
});

test('a 401 to Resume opens the login', async () => {
  const env = await paused();
  (await press(env))[0].answer(401, { error: 'log in again' });
  await flush();
  assert.deepEqual(env.location.visits, ['/']);
});

test('a screen reader hears that Docker is asked, and that admission goes on', async () => {
  const env = await paused();
  const heard = find(env.document.body, (node) => node.id === 'heard');
  assert.equal(heard.getAttribute('role'), 'status');
  const [asked] = await press(env);
  assert.equal(heard.textContent, 'Checking Docker.');
  asked.answer(200, { paused: false });
  await flush();
  assert.equal(heard.textContent, 'Admission goes on.');
});

test('reads without an answer never pile up, and each is asked again', async () => {
  const env = await page();
  const kinds = ['/api/admin/status', '/api/queue', '/api/jobs', '/api/admin/workers'];
  for (const path of kinds) env.server.on(`GET ${path}`, undefined);
  let most = 0;
  for (let s = 0; s < 600; s += 1) {
    await env.clock.advance(1000);
    const open = env.server.pending().filter((sent) => !sent.init.signal?.aborted);
    most = Math.max(most, open.length);
  }
  assert.equal(most, 4);
  for (const path of kinds) assert.equal(env.server.sent(`GET ${path}`).length >= 600 / 35, true, path);
});

test('what changed while a read was under way is read again once it is answered', async () => {
  const env = await page();
  env.server.on('GET /api/queue', undefined);
  await env.clock.advance(5000);
  const [first] = env.server.pending('GET /api/queue');
  await env.clock.advance(5000);
  assert.equal(env.server.pending('GET /api/queue').length, 1);
  env.server.on('GET /api/queue', [200, []]);
  first.answer(200, QUEUE);
  await flush();
  assert.equal(rows('queue-rows').length, 0);
});

test('a read that hangs on the old connection does not hold up the ones after a reconnect', async () => {
  const env = await page();
  env.socket.open();
  env.socket.hello(['user:ADM001'], 'administrator');
  await flush();
  env.server.on('GET /api/queue', undefined);
  await env.clock.advance(5000);
  assert.equal(env.server.pending('GET /api/queue').length, 1);
  env.server.on('GET /api/queue', [200, []]);
  env.socket.serverClose(1006);
  await env.clock.advance(2000);
  env.socket.open();
  env.socket.hello(['user:ADM001'], 'administrator');
  await flush();
  assert.equal(rows('queue-rows').length, 0);
  env.server.on('GET /api/queue', [200, QUEUE]);
  await env.clock.advance(5000);
  assert.equal(rows('queue-rows').length, 1);
});

test('an answer that cannot be drawn is said, and the next one is read all the same', async () => {
  const env = await page();
  const errors = [];
  const { error } = globalThis.console;
  globalThis.console.error = (...args) => errors.push(args);
  const broken = byId('queue-summary');
  const appended = broken.appendChild;
  broken.appendChild = () => { throw new Error('test: the drawing broke'); };
  env.server.on('GET /api/queue', [200, []]);
  try {
    await env.clock.advance(5000);
  } finally {
    globalThis.console.error = error;
    broken.appendChild = appended;
  }
  assert.match(byId('status').textContent, /could not show/);
  assert.equal(errors.length, 1);
  await env.clock.advance(5000);
  assert.equal(byId('queue-summary').textContent, 'No job is waiting.');
  assert.doesNotMatch(byId('status').textContent, /could not show/);
});

test('without the live line the bars are read too', async () => {
  const env = await page();
  env.socket.open();
  env.socket.hello(['user:ADM001'], 'administrator');
  await flush();
  env.socket.serverClose(4409);
  const reads = env.server.sent('GET /api/resources').length;
  await env.clock.advance(10000);
  assert.equal(env.server.sent('GET /api/resources').length, reads + 2);
});

test('a text that stays is left alone: a selection in the reason, and the status line for a screen reader', async () => {
  const env = await paused();
  env.server.on('GET /api/queue', DOWN);
  await env.clock.advance(5000);
  const kept = ['admission-state', 'admission-policy', 'status'].map((id) => [id, byId(id).childNodes[0]]);
  await env.clock.advance(5000);
  for (const [id, node] of kept) assert.equal(byId(id).childNodes[0] === node, true, id);
});

test("a status asked for before Apply's answer never brings the old policy back", async () => {
  const env = await page();
  env.server.on('GET /api/admin/status', undefined);
  await env.clock.advance(5000);
  const [old] = env.server.pending('GET /api/admin/status');
  env.server.on('PUT /api/admin/policy', [200, { policy: 'need' }]);
  byId('policy-fcfs').checked = false;
  byId('policy-need').checked = true;
  byId('apply').click();
  await flush();
  old.answer(200, STATUS);
  await flush();
  assert.match(byId('admission-policy').textContent, /by need class/);
  assert.equal(byId('policy-need').checked, true);
});
