// system.js (D-299, design 8; D-304's poll; D-305's bars): one bar per resources row, its widths through the CSSOM;
// a capacity event applied only when newer, to the microsecond, and a resources answer dropped when one came while it
// was in flight; the queue in the server's order; staff and student reads; the policy switch for administrators
// only; the refresh throttle (REFRESH_S 1.1 s plus one trailing) and the 5 s poll only while the page is visible;
// every server text as text.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { byId, findAll, flush, install, tagged, unlabelled } from './fakes.mjs';
import { runtime } from '../../../web/js/api.js';
import { start } from '../../../web/js/system.js';

const T = (micros) => `2026-12-10T10:00:00.${String(micros).padStart(6, '0')}+00:00`;
const USERS = { student: '01FE24BCS901', faculty: 'FAC001', administrator: 'ADM001' };
const CPU = { resource_id: 1, kind: 'cpu', gpu_index: null, total: 8000, reserved: 800, allocated: 3000 };
const RAM = { resource_id: 2, kind: 'ram', gpu_index: null, total: 16384, reserved: 1639, allocated: 4096 };
const free = (row) => ({ ...row, free: row.total - row.reserved - row.allocated });
const ENTRY = (position, job_id, user_id, need_class) => ({ position, job_id, user_id, need_class, submitted_at: T(1),
  wait_s: 12.5, cpu_millicores: 1000, ram_mib: 512, vram_mib: 0 });
const QUEUE = [ENTRY(1, 9, '01FE24BCS903', 1), ENTRY(2, 3, null, 3), ENTRY(3, 7, '01FE24BCS905', 2)];
const SUMMARY = (job_id, state) => ({ job_id, user_id: '01FE24BCS904', type_code: 'code_run', problem_id: null, state,
  need_class: 3, submitted_at: T(0), verdict: null });
const JOBS = [SUMMARY(12, 'running'), SUMMARY(11, 'released'), SUMMARY(10, 'allocated'), SUMMARY(8, 'queued')];
const STATUS = { paused: false, reason: null, policy: 'fcfs', in_doubt: null, lock_held_s: null, last_cycle_s: 0.4,
  queued: 3, running: 2 };

async function monitor(role = 'administrator', { visible = true, routes = {} } = {}) {
  const env = install({ path: '/system.html', token: 't' });
  if (!visible) env.document.visibilityState = 'hidden';
  env.server.on('GET /api/me', [200, { user_id: USERS[role], role, sitting: null, server_now: T(0) }]);
  env.server.on('GET /api/resources', [200, [free(CPU), free(RAM)]]);
  env.server.on('GET /api/queue', [200, QUEUE]);
  env.server.on('GET /api/jobs', [200, JOBS]);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  for (const [route, reply] of Object.entries(routes)) env.server.on(route, reply);
  await start();
  await flush();
  env.socket.open();
  env.socket.hello([`user:${USERS[role]}`], role);
  await flush();
  let seq = 0;
  env.event = (message) => {
    seq += 1;
    env.socket.receive({ topic: 'system', seq, sent_at: message.at, ...message });
  };
  env.capacity = (at, rows = [CPU, RAM]) => env.event({ type: 'capacity', resources: rows, at });
  env.admission = (at, more = {}) => env.event({ type: 'admission', paused: false, reason: null, policy: 'fcfs', at,
    ...more });
  env.count = (route) => env.server.sent(route).length;
  env.reconnect = async () => {
    env.socket.serverClose(1006);
    await env.clock.advance(8000);
    env.socket.open();
    env.socket.hello([`user:${USERS[role]}`], role);
    seq = 0;  // the hub counts from 1 on every socket
    await flush();
  };
  return env;
}

const part = (root, name) => findAll(root, (node) => node.classList.contains(name))[0] ?? null;
const usedWidth = (id) => part(byId(`meter-${id}`), 'bar-used').style.width;
const jobsIn = (id, column = 0) => tagged(byId(id), 'tr').map((row) => row.children[column].textContent);
const says = () => byId('status').textContent;
const DOWN = [500, { error: 'internal error' }];
const choose = (policy) => {
  byId('policy-fcfs').checked = policy === 'fcfs';
  byId('policy-need').checked = policy === 'need';
};
// n jobs, newest first, the oldest `running` of them running and the rest queued; and the server's pages of them.
const burst = (n, running) => Array.from({ length: n },
  (_, k) => SUMMARY(n - k, n - k <= running ? 'running' : 'queued'));
const paged = (jobs) => (sent) => [200, jobs.filter((job) => sent.query.state !== 'running'
  || ['allocated', 'running'].includes(job.state)).slice(0, 50)];

test('one bar per resources row: allocated and the hatched reserve by width, ticks, the numbers as text', async () => {
  const env = await monitor('student');
  const cpu = byId('meter-1');
  assert.equal(part(cpu, 'bar-used').style.width, '37.5%');
  assert.equal(part(cpu, 'bar-reserve').style.width, '10%');
  assert.equal(part(cpu, 'bar').style.getPropertyValue('--tick'), '12.5%');  // every 1,000 millicores
  for (const shown of [/CPU/, /3,000/, /8,000 millicores/, /800 reserved/, /4,200 free/]) {
    assert.match(cpu.textContent, shown);
  }
  const ram = byId('meter-2');
  assert.equal(part(ram, 'bar-used').style.width, '25%');
  assert.equal(part(ram, 'bar').style.getPropertyValue('--tick'), '6.25%');  // every 1,024 MiB
  assert.match(ram.textContent, /16,384 MiB/);
  assert.equal(part(cpu, 'bar').getAttribute('role'), 'img');
  assert.match(part(cpu, 'bar').getAttribute('aria-label'), /3,000 of 8,000 millicores in use/);
  env.capacity(T(9), [CPU, RAM, { resource_id: 3, kind: 'gpu', gpu_index: 0, total: 0, reserved: 0, allocated: 0 }]);
  assert.match(byId('meter-3').textContent, /GPU 0/);
  assert.match(byId('meter-3').textContent, /none/);
  assert.equal(part(byId('meter-3'), 'bar') === null, true);
});

test('a capacity event redraws the bars at once when newer, to the microsecond; older or equal ones are ignored',
  async () => {
    const env = await monitor('student');
    env.capacity(T(5), [{ ...CPU, allocated: 4000 }, RAM]);
    assert.equal(usedWidth(1), '50%');
    env.capacity(T(4), [{ ...CPU, allocated: 1000 }, RAM]);
    assert.equal(usedWidth(1), '50%');
    env.capacity(T(5), [{ ...CPU, allocated: 2000 }, RAM]);
    assert.equal(usedWidth(1), '50%');
    env.capacity('2026-12-10T15:30:00.000006+05:30', [{ ...CPU, allocated: 6000 }, RAM]);
    assert.equal(usedWidth(1), '75%');
    assert.match(byId('meter-1').textContent, /6,000/);
  });

test('a capacity event that is dropped for its older time has the bars read again', async () => {
  const env = await monitor('administrator');
  env.capacity(T(5), [{ ...CPU, allocated: 1000 }, RAM]);
  await env.clock.advance(2200);
  env.server.on('GET /api/resources', [200, [free({ ...CPU, allocated: 4000 }), free(RAM)]]);
  env.capacity('2026-12-10T09:50:00.000001+00:00', [{ ...CPU, allocated: 4000 }, RAM]);  // the clock stepped back
  await env.clock.advance(1100);
  assert.equal(usedWidth(1), '50%');
  const reads = env.count('GET /api/resources');
  await env.clock.advance(10000);
  assert.equal(env.count('GET /api/resources'), reads);
});

test('a resources answer is dropped when a capacity event came while it was in flight', async () => {
  const env = await monitor('student');
  env.server.on('GET /api/resources', undefined);
  await env.reconnect();
  const [pending] = env.server.pending('GET /api/resources');
  env.capacity(T(5), [{ ...CPU, allocated: 6000 }, RAM]);
  pending.answer(200, [free(CPU), free(RAM)]);
  await flush();
  assert.equal(usedWidth(1), '75%');
  env.server.on('GET /api/resources', [200, [free({ ...CPU, allocated: 2000 }), free(RAM)]]);
  await env.reconnect();
  assert.equal(usedWidth(1), '25%');  // no event in flight: the answer is the newest
});

test(`the queue is shown in the server's order, never re-sorted; a hidden user is "another user"`, async () => {
  await monitor('student');
  assert.deepEqual(jobsIn('queue-rows', 1), ['9', '3', '7']);
  const rows = tagged(byId('queue-rows'), 'tr');
  assert.deepEqual(rows.map((row) => row.children[2].textContent), ['01FE24BCS903', 'another user', '01FE24BCS905']);
  assert.match(byId('queue-summary').textContent, /3 jobs waiting/);
  assert.deepEqual(rows[0].children.map((cell) => cell.textContent).slice(3), ['1', '13 s', '1,000', '512']);
});

test('names stand beside the USNs in the queue and the running jobs; a hidden user has none, a missing name is no "null"', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/jobs': [200, [{ ...SUMMARY(12, 'running'), name: 'Asha Rao' },
    { ...SUMMARY(11, 'running'), name: null }]], 'GET /api/queue': [200, [{ ...QUEUE[0], name: 'Ravi Nair' }, { ...QUEUE[1], name: null },
    { ...QUEUE[2], name: null }]] } });
  const column = (id, n) => tagged(byId(id), 'tr').map((row) => row.children[n].textContent);
  assert.deepEqual(column('queue-rows', 2), ['01FE24BCS903 Ravi Nair', 'another user', '01FE24BCS905']);
  assert.deepEqual(column('running-rows', 1), ['01FE24BCS904 Asha Rao', '01FE24BCS904']);
  assert.deepEqual(['queue-rows', 'running-rows'].map((id) => tagged(byId(id), 'span').filter((one) => one.className === 'whole').map((one) => one.textContent)), [['Ravi Nair'], ['Asha Rao']]);
  assert.equal(env.document.body.textContent.includes('null'), false);
});

test('staff read every job and the admission status; a student reads their own and no status', async () => {
  const student = await monitor('student');
  assert.deepEqual(student.server.sent('GET /api/jobs').map((sent) => sent.query.owner), ['me', 'me']);
  assert.equal(student.count('GET /api/admin/status'), 0);
  assert.equal(byId('admission').hidden, true);
  assert.deepEqual(jobsIn('running-rows'), ['12', '10']);  // allocated and running only
  for (const role of ['faculty', 'administrator']) {
    const staff = await monitor(role);
    assert.deepEqual(staff.server.sent('GET /api/jobs').map((sent) => sent.query.owner), ['all', 'all'], role);
    assert.equal(staff.count('GET /api/admin/status'), 2, role);
    assert.equal(byId('admission').hidden, false, role);
    assert.match(byId('admission-state').textContent, /Admitting/, role);
    assert.match(byId('admission-policy').textContent, /first come, first served/, role);
  }
});

test('the policy switch is for administrators only; Apply sends PUT /api/admin/policy', async () => {
  for (const role of ['student', 'faculty']) {
    await monitor(role);
    assert.equal(byId('policy-form') === null, true, role);
  }
  const env = await monitor('administrator');
  assert.equal(byId('policy-fcfs').checked, true);
  env.server.on('PUT /api/admin/policy', [200, { policy: 'need' }]);
  byId('policy-fcfs').checked = false;
  byId('policy-need').checked = true;
  byId('apply').click();
  await flush();
  const [sent] = env.server.sent('PUT /api/admin/policy');
  assert.deepEqual(sent.json, { policy: 'need' });
  assert.equal(sent.headers.authorization, 'Bearer t');
  assert.match(byId('admission-policy').textContent, /need class/);
  assert.match(byId('status').textContent, /need class/);
  env.server.on('PUT /api/admin/policy', [403, { error: 'is for administrators only' }]);
  byId('apply').click();
  await flush();
  assert.match(byId('status').textContent, /is for administrators only/);
});

test("a student's admission line stays hidden until an admission event; staff see the job in doubt", async () => {
  const student = await monitor('student');
  assert.equal(byId('admission').hidden, true);
  student.admission(T(3), { paused: true, reason: 'the database is not answering' });
  assert.equal(byId('admission').hidden, false);
  assert.match(byId('admission-state').textContent, /Paused: the database is not answering/);
  assert.equal(byId('admission-doubt') === null, true);
  const staff = await monitor('faculty');
  staff.admission(T(3), { policy: 'need', in_doubt: 17 });
  assert.match(byId('admission-doubt').textContent, /17/);
  assert.match(byId('admission-policy').textContent, /need class/);
  staff.admission(T(2), { paused: true, reason: 'older' });
  assert.match(byId('admission-state').textContent, /Admitting/);
});

test('system events refresh the lists at most once per 1.1 s plus one trailing: 200 events in 3 s, at most 4',
  async () => {
    const env = await monitor('administrator', { visible: false });
    await env.clock.advance(2000);
    const [queue, jobs] = [env.count('GET /api/queue'), env.count('GET /api/jobs')];
    for (let k = 1; k <= 200; k += 1) {
      if (k % 2 === 0) env.capacity(T(k));
      else env.admission(T(k));
      await env.clock.advance(15);
    }
    const atLast = env.count('GET /api/queue');
    await env.clock.advance(1100);
    const refreshes = env.count('GET /api/queue') - queue;
    assert.equal(env.count('GET /api/queue'), atLast + 1, 'one trailing refresh after the last event');
    assert.ok(refreshes >= 3 && refreshes <= 4, String(refreshes));
    assert.equal(env.count('GET /api/jobs') - jobs, refreshes);
    assert.equal(env.count('GET /api/resources'), 2);  // load and hello only: capacity events carry the rows
    await env.clock.advance(60000);
    assert.equal(env.count('GET /api/queue') - queue, refreshes, 'no event, no request while hidden');
  });

test('the poll: a hidden page sends nothing for 60 s; a visible one 2 requests every 5 s', async () => {
  const env = await monitor('administrator', { visible: false });
  const before = env.server.requests.length;
  for (let k = 0; k < 3; k += 1) {
    await env.clock.advance(20000);
    env.socket.receive({ type: 'ping', sent_at: T(1) });  // as the hub does: the live line stays
  }
  assert.equal(env.server.requests.length, before);
  env.document.setVisibility('visible');
  await flush();
  assert.equal(env.server.requests.length, before + 2);  // back to visible: one refresh at once
  await env.clock.advance(5000);
  assert.equal(env.server.requests.length, before + 4);
  assert.deepEqual(env.server.requests.slice(before).map((sent) => sent.path),
    ['/api/queue', '/api/jobs', '/api/queue', '/api/jobs']);
  env.document.setVisibility('hidden');
  await env.clock.advance(60000);
  assert.equal(env.server.requests.length, before + 4);
});

test('an answer older than the last applied one is dropped', async () => {
  const env = await monitor('administrator', { visible: false });
  env.server.on('GET /api/queue', undefined);
  await env.clock.advance(1100);
  env.admission(T(3));
  await env.clock.advance(1100);
  env.socket.receive({ topic: 'system', seq: 9, sent_at: T(4), type: 'admission', paused: false, reason: null,
    policy: 'fcfs', at: T(4) });  // after a gap in seq: the one read still under way may be from before it
  await flush();
  const [older, newer] = env.server.pending('GET /api/queue');
  newer.answer(200, [ENTRY(1, 5, null, 2)]);
  await flush();
  older.answer(200, QUEUE);
  await flush();
  assert.deepEqual(jobsIn('queue-rows', 1), ['5']);
});

test('3 refreshes of 50 rows leave 50 rows', async () => {
  const many = Array.from({ length: 50 }, (_, k) => ENTRY(k + 1, 100 + k, null, 2));
  const env = await monitor('administrator', { visible: false });
  env.server.on('GET /api/queue', [200, many]);
  for (const at of [T(3), T(4), T(5)]) {
    env.admission(at);
    await env.clock.advance(1100);
  }
  assert.equal(env.count('GET /api/queue') >= 5, true);
  assert.equal(tagged(byId('queue-rows'), 'tr').length, 50);
});

test('server texts are text: a hostile user_id and reason make no element', async () => {
  const hostile = '<img src=x onerror=alert(1)></td><script>alert(2)</script>';
  const env = install({ path: '/system.html', token: 't' });
  env.server.on('GET /api/me', [200, { user_id: 'ADM001', role: 'administrator', sitting: null, server_now: T(0) }]);
  env.server.on('GET /api/resources', [200, [free(CPU), free(RAM)]]);
  env.server.on('GET /api/queue', [200, [ENTRY(1, 9, hostile, 1)]]);
  env.server.on('GET /api/jobs', [200, [{ ...SUMMARY(12, 'running'), user_id: hostile, type_code: hostile }]]);
  env.server.on('GET /api/admin/status', [200, { ...STATUS, paused: true, reason: hostile }]);
  await start();
  await flush();
  assert.match(byId('admission-state').textContent, /<img src=x/);
  assert.equal(tagged(env.document.body, 'img').length, 0);
  assert.equal(tagged(env.document.body, 'script').length, 0);
  assert.equal(tagged(byId('queue-rows'), 'tr')[0].children[2].textContent, hostile);
});

test('the page subscribes to the system topic at hello, says Live, and labels every input', async () => {
  const env = await monitor('administrator');
  assert.deepEqual(env.socket.sent.slice(1), [{ type: 'subscribe', topic: 'system' }]);
  assert.equal(byId('status').textContent, 'Live');
  assert.deepEqual(unlabelled(env.document.body), []);
});

test('a burst of 60: its running jobs are its oldest, and all of them are shown', async () => {
  const env = await monitor('administrator', { visible: false, routes: { 'GET /api/jobs': paged(burst(60, 5)) } });
  assert.deepEqual(jobsIn('running-rows'), ['5', '4', '3', '2', '1']);
  assert.equal(byId('running-summary').textContent, '5 running.');
  assert.deepEqual(env.server.sent('GET /api/jobs').slice(0, 2).map((sent) => sent.query),
    [{ owner: 'all', state: 'running' }, { owner: 'all', state: 'running' }]);  // the load and the hello
});

test('a full page of running jobs: the words say that there may be more', async () => {
  for (const [n, running, words] of [[99, 5, '5 running.'], [150, 5, '5 running.'], [150, 49, '49 running.'],
    [150, 52, '50 running, the newest: there may be more.']]) {
    await monitor('administrator', { routes: { 'GET /api/jobs': paged(burst(n, running)) } });
    assert.equal(byId('running-summary').textContent, words, String(n));
  }
});

test('a failed read of the running jobs: the list stays until the next refresh', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/jobs': paged(burst(60, 5)) } });
  env.server.on('GET /api/jobs', DOWN);
  await env.clock.advance(5000);
  assert.match(says(), /internal error/);
  assert.equal(jobsIn('running-rows').length, 5);
  env.server.on('GET /api/jobs', paged(burst(60, 4)));
  await env.clock.advance(5000);
  assert.equal(says(), 'Live');
  assert.equal(jobsIn('running-rows').length, 4);
});

test("a student's running list speaks of their own jobs only", async () => {
  for (const [jobs, words] of [[[SUMMARY(11, 'released')], 'None of your jobs is running.'],
    [[SUMMARY(12, 'running')], '1 of your jobs is running.'],
    [[SUMMARY(13, 'allocated'), SUMMARY(12, 'running')], '2 of your jobs are running.']]) {
    await monitor('student', { routes: { 'GET /api/jobs': [200, jobs] } });
    assert.equal(byId('running-summary').textContent, words);
  }
});

test('a failed read of the bars stays in the status line until the next refresh reads them again', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/resources': DOWN } });
  assert.match(says(), /internal error/);  // the good answers of the other three do not hide it
  env.server.on('GET /api/resources', [200, [free(CPU), free(RAM)]]);
  await env.clock.advance(5000);
  assert.equal(usedWidth(1), '37.5%');
  assert.equal(says(), 'Live');
  const reads = env.count('GET /api/resources');
  await env.clock.advance(10000);
  assert.equal(env.count('GET /api/resources'), reads);  // read again after a failure only
});

test('a failed read of the admission state is read again too, so the policy switch works', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/admin/status': DOWN } });
  assert.match(says(), /internal error/);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  await env.clock.advance(5000);
  assert.match(byId('admission-state').textContent, /Admitting/);
  assert.equal(byId('policy-fcfs').checked, true);
  assert.equal(says(), 'Live');
});

test('two kinds that fail: the status line is the connection\'s again only once both were read', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/resources': DOWN, 'GET /api/queue': DOWN } });
  env.server.on('GET /api/queue', [200, QUEUE]);
  await env.clock.advance(5000);
  assert.match(says(), /internal error/);
  env.server.on('GET /api/resources', [200, [free(CPU), free(RAM)]]);
  await env.clock.advance(5000);
  assert.equal(says(), 'Live');
});

test('a request that fails after a newer one was answered says nothing', async () => {
  const env = await monitor('administrator', { visible: false, routes: { 'GET /api/resources': undefined } });
  const [older, newer] = env.server.pending('GET /api/resources');
  newer.answer(200, [free(CPU), free(RAM)]);
  await flush();
  older.fail();
  await flush();
  assert.equal(says(), 'Live');
  assert.equal(usedWidth(1), '37.5%');
});

test('an answer older than a failed read is shown, but the failure stands until a newer read is answered', async () => {
  const env = await monitor('administrator', { visible: false, routes: { 'GET /api/resources': undefined } });
  const [older, newer] = env.server.pending('GET /api/resources');
  newer.answer(...DOWN);
  await flush();
  older.answer(200, [free(CPU), free(RAM)]);
  await flush();
  assert.equal(usedWidth(1), '37.5%');
  assert.match(says(), /internal error/);
  env.server.on('GET /api/resources', [200, [free({ ...CPU, allocated: 4000 }), free(RAM)]]);
  env.admission(T(5));
  await env.clock.advance(1100);
  assert.equal(usedWidth(1), '50%');
  assert.equal(says(), 'Live');
});

test('a reconnect after a failed read reads each kind once', async () => {
  const env = await monitor('administrator', { visible: false, routes: { 'GET /api/resources': DOWN,
    'GET /api/admin/status': DOWN } });
  const before = [env.count('GET /api/resources'), env.count('GET /api/admin/status')];
  await env.reconnect();
  assert.deepEqual([env.count('GET /api/resources'), env.count('GET /api/admin/status')], before.map((n) => n + 1));
});

test('a job read as in doubt, as one is while it is being allocated, is read again until it is settled', async () => {
  const env = await monitor('faculty', { routes: { 'GET /api/admin/status': [200, { ...STATUS, in_doubt: 23 }] } });
  assert.match(byId('admission-doubt').textContent, /Job 23 is in doubt/);
  env.server.on('GET /api/admin/status', [200, STATUS]);
  await env.clock.advance(5000);
  assert.equal(byId('admission-doubt').hidden, true);
  const reads = env.count('GET /api/admin/status');
  await env.clock.advance(60000);
  assert.equal(env.count('GET /api/admin/status'), reads);  // and no longer after that
});

test("Apply's answer never replaces a newer admission event", async () => {
  const env = await monitor('administrator');
  env.server.on('PUT /api/admin/policy', undefined);
  choose('need');
  byId('apply').click();
  await flush();
  env.admission(T(10), { policy: 'need' });
  env.admission(T(20), { policy: 'fcfs' });  // another administrator's
  env.server.pending('PUT /api/admin/policy')[0].answer(200, { policy: 'need' });
  await flush();
  assert.match(byId('admission-policy').textContent, /first come, first served/);
  assert.equal(byId('policy-fcfs').checked, true);
  assert.equal(says(), 'Live');  // "Policy set: by need class." is no longer true
});

test('"Policy set" stays with its own event and leaves with the event of another policy', async () => {
  const env = await monitor('administrator');
  env.server.on('PUT /api/admin/policy', [200, { policy: 'need' }]);
  choose('need');
  byId('apply').click();
  await flush();
  env.admission(T(10), { policy: 'need' });
  assert.equal(says(), 'Policy set: by need class.');
  env.admission(T(20), { policy: 'fcfs' });
  assert.equal(says(), 'Live');
});

test('"Press Apply again" leaves once an event shows that the policy was applied all the same', async () => {
  const env = await monitor('administrator');
  env.server.on('PUT /api/admin/policy', 'fail');
  choose('need');
  byId('apply').click();
  await flush();
  env.admission(T(10), { policy: 'fcfs', paused: true, reason: 'sandbox failing' });
  assert.match(says(), /did not answer\. Press Apply again/);
  env.admission(T(20), { policy: 'need' });
  assert.equal(says(), 'Live');
});

test("a student's admission line is hidden again after a lost connection, until the next event", async () => {
  const env = await monitor('student');
  env.admission(T(3), { paused: true, reason: 'sandbox failing' });
  assert.equal(byId('admission').hidden, false);
  await env.reconnect();
  assert.equal(byId('admission').hidden, true);  // a server started again admits, and no route says so to a student
  env.admission(T(4));
  assert.equal(byId('admission').hidden, false);
  assert.match(byId('admission-state').textContent, /Admitting/);
});

test("the browser's clock set back an hour does not hold the lists", async () => {
  const env = await monitor('administrator', { visible: false });
  await env.clock.advance(10000);
  const before = env.count('GET /api/queue');
  const { now } = runtime;
  runtime.now = () => now() - 3600000;
  env.capacity(T(5));
  await env.clock.advance(1100);
  assert.equal(env.count('GET /api/queue'), before + 1);
});

test('after a new connection an event counts whatever its time: the server may be back with its clock behind',
  async () => {
    const env = await monitor('administrator');
    env.capacity(T(500000));
    env.admission(T(500000));
    await env.reconnect();
    env.capacity(T(1000), [{ ...CPU, allocated: 6000 }, RAM]);
    env.admission(T(1000), { paused: true, reason: 'sandbox failing' });
    assert.equal(usedWidth(1), '75%');
    assert.match(byId('admission-state').textContent, /Paused: sandbox failing/);
    env.capacity(T(900));  // an older one of the same connection is still dropped
    assert.equal(usedWidth(1), '75%');
  });

test('a page opened visible reads its lists every 5 s with no event', async () => {
  const env = await monitor();
  const before = env.count('GET /api/queue');
  await env.clock.advance(15000);
  assert.equal(env.count('GET /api/queue') - before, 3);
  assert.equal(env.count('GET /api/jobs') - before, 3);
});

test('a capacity event alone reads the lists again', async () => {
  const env = await monitor('administrator', { visible: false });
  await env.clock.advance(2000);
  const before = env.count('GET /api/queue');
  env.capacity(T(5));
  await flush();
  assert.equal(env.count('GET /api/queue'), before + 1);
  assert.equal(env.count('GET /api/jobs'), before + 1);
});

test('a status answer is dropped when an admission event came while it was in flight', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/admin/status': undefined } });
  env.admission(T(5), { paused: true, reason: 'sandbox failing', policy: 'need' });
  for (const read of env.server.pending('GET /api/admin/status')) read.answer(200, STATUS);
  await flush();
  assert.match(byId('admission-state').textContent, /Paused: sandbox failing/);
  assert.match(byId('admission-policy').textContent, /need class/);
  assert.equal(byId('admission-state').classList.contains('paused'), true);
});

test('an event that keeps the policy leaves the radio just chosen', async () => {
  const env = await monitor();
  choose('need');
  env.admission(T(5), { paused: true, reason: 'sandbox failing' });
  assert.equal(byId('policy-need').checked, true);
  env.admission(T(6), { policy: 'need' });
  env.admission(T(7), { policy: 'fcfs' });  // a real change is shown
  assert.equal(byId('policy-fcfs').checked, true);
});

test('Apply waits for its answer: one PUT for two presses, and its words when none comes', async () => {
  const env = await monitor();
  env.server.on('PUT /api/admin/policy', undefined);
  byId('apply').click();
  byId('apply').click();
  await flush();
  const puts = env.server.pending('PUT /api/admin/policy');
  assert.equal(puts.length, 1);
  puts[0].fail();
  await flush();
  assert.match(says(), /did not answer\. Press Apply again/);
  assert.equal(byId('apply').getAttribute('aria-disabled'), 'false');
  byId('apply').click();
  await flush();
  assert.equal(env.server.sent('PUT /api/admin/policy').length, 2);  // and it works again
});

test('Apply gives up after 30 s, says so, and its words outlast a failed read', async () => {
  const env = await monitor();
  env.server.on('PUT /api/admin/policy', undefined);
  choose('need');
  byId('apply').click();
  await flush();
  await env.clock.advance(20000);
  env.socket.receive({ type: 'ping', sent_at: T(1) });
  await env.clock.advance(9000);
  assert.equal(byId('apply').getAttribute('aria-disabled'), 'true');
  await env.clock.advance(1000);
  assert.equal(byId('apply').getAttribute('aria-disabled'), 'false');
  assert.match(says(), /did not answer\. Press Apply again/);
  env.server.on('GET /api/queue', DOWN);
  await env.clock.advance(5000);
  assert.match(says(), /Press Apply again/);  // "the monitor tries again" would read as if Apply were repeated
  env.admission(T(20), { policy: 'need' });
  assert.match(says(), /internal error/);
  env.server.on('GET /api/queue', [200, QUEUE]);
  await env.clock.advance(5000);
  assert.equal(says(), 'Live');
});

test('a new connection does not say Live over a read that failed', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/queue': DOWN } });
  assert.match(says(), /internal error/);
  env.server.on('GET /api/queue', undefined);
  await env.reconnect();
  assert.match(says(), /internal error/);
  env.server.pending('GET /api/queue').at(-1).answer(200, QUEUE);
  await flush();
  assert.equal(says(), 'Live');
});

test('Apply keeps the focus while it waits, and says that it does', async () => {
  const env = await monitor();
  env.server.on('PUT /api/admin/policy', undefined);
  byId('apply').focus();
  byId('apply').click();
  await flush();
  assert.equal(byId('apply').getAttribute('aria-disabled'), 'true');
  assert.equal(env.document.activeElement === byId('apply'), true);
  env.server.pending('PUT /api/admin/policy')[0].answer(200, { policy: 'fcfs' });
  await flush();
  assert.equal(byId('apply').getAttribute('aria-disabled'), 'false');
  assert.equal(env.document.activeElement === byId('apply'), true);
});

test("the monitor's tables are regions of their own that take the focus", async () => {
  await monitor('student');
  assert.deepEqual(findAll(document.body, (node) => node.getAttribute('role') === 'region')
    .map((node) => [node.getAttribute('aria-label'), node.tabIndex]), [['Queue table', 0], ['Running jobs table', 0]]);
});

test('the running table: type, state, time submitted and count; the words when nothing waits or runs', async () => {
  const jobs = [{ ...SUMMARY(12, 'running'), type_code: 'code_eval' }, SUMMARY(11, 'allocated'),
    SUMMARY(10, 'completed'), SUMMARY(9, 'released')];
  await monitor('administrator', { routes: { 'GET /api/jobs': [200, jobs], 'GET /api/queue': [200, []] } });
  const cells = tagged(byId('running-rows'), 'tr').map((row) => row.children.map((cell) => cell.textContent));
  assert.deepEqual(cells.map((row) => row.slice(0, 4)), [['12', '01FE24BCS904', 'Submit', 'running'],
    ['11', '01FE24BCS904', 'Run', 'allocated']]);
  assert.match(cells[0][4], /^\d\d:\d\d:\d\d$/);
  assert.equal(byId('running-summary').textContent, '2 running.');
  assert.equal(byId('queue-summary').textContent, 'No job is waiting.');
  await monitor('administrator', { routes: { 'GET /api/jobs': [200, []] } });
  assert.equal(byId('running-summary').textContent, 'No job is running.');
});

test('a wait of a minute or more in minutes', async () => {
  const waits = [59.4, 59.6, 725.2].map((wait_s, k) => ({ ...ENTRY(k + 1, k + 1, null, 3), wait_s }));
  await monitor('administrator', { routes: { 'GET /api/queue': [200, waits] } });
  assert.deepEqual(jobsIn('queue-rows', 4), ['59 s', '1 min 0 s', '12 min 5 s']);
});

test('an event changes the bars in place, so the width change is seen; at most 50 ticks', async () => {
  const env = await monitor('administrator', { routes: { 'GET /api/resources': [200, [free(CPU),
    free({ ...RAM, total: 65536, reserved: 6554 })]] } });
  const before = part(byId('meter-1'), 'bar-used');
  env.capacity(T(5), [{ ...CPU, allocated: 4000 }, { ...RAM, total: 65536, reserved: 6554 }]);
  assert.equal(part(byId('meter-1'), 'bar-used') === before, true);
  assert.equal(before.style.width, '50%');
  assert.equal(part(byId('meter-2'), 'bar').style.getPropertyValue('--tick'), '2%');
});

test('the job in doubt leaves with the event that settles it; a reconnect reads the status again', async () => {
  const env = await monitor('administrator', { visible: false });
  env.admission(T(5), { in_doubt: 17 });
  assert.equal(byId('admission-doubt').hidden, false);
  env.admission(T(6));
  assert.equal(byId('admission-doubt').hidden, true);
  const before = env.count('GET /api/admin/status');
  env.server.on('GET /api/admin/status', [200, { ...STATUS, paused: true, reason: 'restarted' }]);
  await env.reconnect();
  assert.equal(env.count('GET /api/admin/status'), before + 1);
  assert.match(byId('admission-state').textContent, /Paused: restarted/);
});

test('Resume is for administrators only, on the monitor as on the console', async () => {
  for (const role of ['student', 'faculty', 'administrator']) {
    const env = await monitor(role);
    env.admission(T(3), { paused: true, reason: 'sandbox failing' });
    assert.match(byId('admission-state').textContent, /Paused: sandbox failing/, role);
    assert.equal(byId('resume') === null, role !== 'administrator', role);
  }
});
