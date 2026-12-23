// admin.js (C-3; D-327, D-328): the console, the monitor's parts for administrators, with what each running job booked
// and how long it has run, and the workers' heartbeats; each job a link to its page that keeps its focus through a
// refresh; 3 small reads every 5 s while visible; other roles are turned away.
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
  queued: 1, running: 2 };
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

test('a visible console sends 3 reads every 5 s, a hidden one none', async () => {
  const env = await page();
  const before = env.server.requests.length;
  await env.clock.advance(5000);
  assert.deepEqual(env.server.requests.slice(before).map((sent) => sent.path),
    ['/api/queue', '/api/jobs', '/api/admin/workers']);
  env.document.setVisibility('hidden');
  await env.clock.advance(60000);
  assert.equal(env.server.requests.length, before + 3);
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

test('the console has the policy switch, the bars, and its queue last', async () => {
  await page();
  assert.equal(byId('policy-fcfs').checked, true);
  assert.equal(byId('meter-1') === null, false);
  assert.deepEqual(tagged(document.body, 'h2').map((node) => node.textContent),
    ['Capacity', 'Admission', 'Running jobs', 'Workers', 'Queue']);
  assert.deepEqual(findAll(document.body, (node) => node.getAttribute('role') === 'region')
    .map((node) => node.getAttribute('aria-label')), ['Running jobs table', 'Workers table', 'Queue table']);  // not their sections' names again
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
