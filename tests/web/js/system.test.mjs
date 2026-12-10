// system.js (D-299, design 8; D-304's poll; D-305's bars): one bar per resources row, its widths through the CSSOM;
// a capacity event applied only when newer, to the microsecond, and a resources answer dropped when one came while it
// was in flight; the queue in the server's order; staff and student reads; the policy switch for administrators
// only; the refresh throttle (REFRESH_S 1.1 s plus one trailing) and the 5 s poll only while the page is visible;
// every server text as text.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { byId, findAll, flush, install, tagged, unlabelled } from './fakes.mjs';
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

async function monitor(role = 'administrator', { visible = true } = {}) {
  const env = install({ path: '/system.html', token: 't' });
  if (!visible) env.document.visibilityState = 'hidden';
  env.server.on('GET /api/me', [200, { user_id: USERS[role], role, sitting: null, server_now: T(0) }]);
  env.server.on('GET /api/resources', [200, [free(CPU), free(RAM)]]);
  env.server.on('GET /api/queue', [200, QUEUE]);
  env.server.on('GET /api/jobs', [200, JOBS]);
  env.server.on('GET /api/admin/status', [200, STATUS]);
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
    await flush();
  };
  return env;
}

const part = (root, name) => findAll(root, (node) => node.classList.contains(name))[0] ?? null;
const usedWidth = (id) => part(byId(`meter-${id}`), 'bar-used').style.width;
const jobsIn = (id, column = 0) => tagged(byId(id), 'tr').map((row) => row.children[column].textContent);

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
  await env.clock.advance(60000);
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
  env.admission(T(4));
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
