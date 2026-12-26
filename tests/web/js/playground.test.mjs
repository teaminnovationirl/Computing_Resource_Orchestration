// playground.js (D-298, D-311): the Run's FormData in order with its language's file name; the size checks before
// sending; 201 and 409 followed; 429 and 503 retried at most 3 times, with the code Run was pressed with and only for
// the login that pressed it; 408, 413, 507 and status 0 said; the followed job's states applied only when newer, to
// the microsecond, and every one the page missed read from the history; the first read covering events before the
// 201; the one-time read at time_limit_s + 10 s, never again; an end read once, a 404 showing the verdict and the
// reason, a stopped Run saying why; a program's error or signal in amber, green for exit code 0 alone (D-313); two Runs
// on one page kept apart; onResync; the result as text, hostile output included; the starters; a label for every input.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, tagged, type, unlabelled } from './fakes.mjs';
import { keepToken } from '../../../web/js/api.js';
import { LANGUAGES, start } from '../../../web/js/playground.js';
import { atMicros } from '../../../web/js/live.js';

const ME = { user_id: 'u1', role: 'student', sitting: null, server_now: '2026-12-10T10:00:00+00:00' };
const T = (micros) => `2026-12-10T10:00:00.${String(micros).padStart(6, '0')}+00:00`;
const RESULT = {
  compiled: true,
  compile_output: '',
  runs: [{ k: 1, sample: null, verdict: null, exit_code: 0, time_ms: 12, peak_ram_mib: 3, timed_out: false,
    stdout: 'hello\n', stdout_truncated: false, stderr: '', stderr_truncated: false }],
};

function job(state, at, { limit = 20, verdict = null, reason = 'test', id = 42 } = {}) {
  return { job_id: id, user_id: 'u1', type_code: 'code_run', problem_id: null, lab_session_id: null,
    cpu_millicores: 1000, ram_mib: 256, vram_mib: 0, time_limit_s: limit, need_class: 3, state, retry_count: 0,
    submitted_at: T(0), verdict, history: [{ from: null, to: 'queued', actor: 'E2', reason: 'submitted', at: T(0) },
      ...(state === 'queued' ? [] : [{ from: 'queued', to: state, actor: 'E1', reason, at }])],
    attempts: [], compile_log: '', compile_log_truncated: false };
}

async function playground(options = {}) {
  const env = install({ path: '/playground.html', token: 't', ...options });
  env.server.on('GET /api/me', [200, ME]);
  const page = await start();
  env.socket.open();
  env.socket.hello(['user:u1']);
  await flush();
  let seq = 0;
  env.event = (state, at, more = {}) => {
    seq += 1;
    env.socket.receive({ topic: 'user:u1', seq, sent_at: at, type: 'job_state', job_id: 42, state, verdict: null,
      sitting_id: null, rejudge_of: null, at, ...more });
  };
  return { env, page };
}

function choose(select, value) {
  select.value = value;
  select.dispatchEvent(new FakeEvent('change'));
}

async function run(env, { code = 'int main(void) { return 0; }', input = 'hello\n' } = {}) {
  type(byId('code'), code);
  type(byId('input'), input);
  byId('run').click();
  await flush();
}

// The socket lost and back: hello, so onResync.
async function reconnected(env) {
  env.socket.serverClose(1006);
  await env.clock.advance(8000);
  env.socket.open();
  env.socket.hello(['user:u1']);
  await flush();
}

// The job as GET /api/jobs/42 gives it with these history rows, each [state, at, reason].
function history(rows, { state = rows.at(-1)[0], verdict = null, id = 42 } = {}) {
  return { ...job(state, T(0), { verdict, id }), history: rows.map(([to, at, reason = 'test'], k) => (
    { from: k === 0 ? null : rows[k - 1][0], to, actor: 'E1', reason, at })) };
}

// A Run answered 201 for job 42, its first read answered with state at at.
async function following(env, state = 'queued', at = T(1), more = {}) {
  env.server.on('POST /api/jobs', [201, { job_id: 42, state: 'queued', need_class: 3 }]);
  env.server.on('GET /api/jobs/42', [200, job(state, at, more)]);
  await run(env);
  await flush();
}

test("Run sends workload_type, then source under its language's file name, then input_1, even when empty", async () => {
  for (const language of LANGUAGES) {
    const { env } = await playground();
    env.server.on('POST /api/jobs', undefined);
    choose(byId('language'), language.id);
    await run(env, { code: `code for ${language.id}`, input: '' });
    const [sent] = env.server.sent('POST /api/jobs');
    assert.deepEqual(sent.fields.map(([name]) => name), ['workload_type', 'source', 'input_1'], language.id);
    assert.equal(sent.fields[0][1], 'code_run');
    assert.equal(sent.fields[1][1].name, language.file);
    assert.equal(await sent.fields[1][1].text(), `code for ${language.id}`);
    assert.equal(await sent.fields[2][1].text(), '');
    assert.equal(sent.headers.authorization, 'Bearer t');
  }
  assert.deepEqual(LANGUAGES.map((l) => l.file), ['prog.c', 'prog.cpp', 'Main.java', 'prog.py']);
});

test('the code must be 1 to 65,536 bytes and the input at most 1,048,576 before anything is sent', async () => {
  const { env } = await playground();
  env.server.on('POST /api/jobs', undefined);
  await run(env, { code: '' });
  assert.match(byId('code-error').textContent, /1 to 65536 bytes/);
  await run(env, { code: 'é'.repeat(32768) + 'x' });  // 65,537 bytes in UTF-8
  assert.match(byId('code-error').textContent, /1 to 65536 bytes/);
  await run(env, { code: 'x', input: 'x'.repeat(1048577) });
  assert.match(byId('input-error').textContent, /at most 1048576 bytes/);
  assert.equal(byId('code-error').textContent, '');
  assert.equal(env.server.sent('POST /api/jobs').length, 0);
  await run(env, { code: 'é'.repeat(32768), input: 'x'.repeat(1048576) });
  assert.equal(env.server.sent('POST /api/jobs').length, 1);
  assert.equal(byId('input-error').textContent, '');
});

test('a 201 follows the new job: Run stays disabled until it ends, then the result is read once', async () => {
  const { env } = await playground();
  const idle = env.clock.pending;  // the live line's own
  await following(env, 'queued', T(1));
  assert.equal(env.server.sent('GET /api/jobs/42').length, 1);
  assert.equal(byId('run').disabled, true);
  assert.match(byId('job').textContent, /42/);
  assert.match(byId('job').textContent, /queued/);
  for (const [state, at] of [['admitted', T(2)], ['allocated', T(3)], ['running', T(4)]]) {
    env.event(state, at);
    assert.match(byId('job').textContent, new RegExp(state));
    assert.equal(byId('run').disabled, true);
  }
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  env.event('completed', T(5), { verdict: 'Ran 1' });
  await flush();
  env.event('released', T(6), { verdict: 'Ran 1' });
  await flush();
  assert.equal(env.server.sent('GET /api/jobs/42/run').length, 1);
  assert.equal(byId('stdout').textContent, 'hello\n');
  assert.equal(byId('run').disabled, false);
  assert.equal(env.clock.pending, idle);  // the followed job's timer is dropped at its end
});

test('two Runs on one page: the first result goes at once, and its job changes nothing any more', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  env.event('completed', T(3), { verdict: 'Ran 1' });
  await flush();
  assert.equal(byId('stdout').textContent, 'hello\n');
  env.server.on('POST /api/jobs', undefined);
  byId('run').click();
  await flush();
  assert.equal(byId('output').textContent, '');
  assert.equal(byId('outcome').textContent, '');
  env.event('released', T(4));
  assert.equal(byId('run').disabled, true);  // the first job's release gives nothing back to the second Run
  assert.match(byId('job').textContent, /Sending/);
});

test("a first job's answer that comes after the second Run is dropped", async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', undefined);
  env.event('completed', T(3), { verdict: 'Ran 1' });
  await flush();
  env.server.on('POST /api/jobs', [201, { job_id: 43, state: 'queued', need_class: 3 }]);
  env.server.on('GET /api/jobs/43', [200, job('running', T(6), { id: 43 })]);
  env.server.on('GET /api/jobs/43/run', undefined);
  byId('run').click();
  await flush();
  env.event('completed', T(7), { job_id: 43, verdict: 'Ran 1' });
  await flush();
  env.server.pending('GET /api/jobs/42/run')[0].answer(200, RESULT);
  await flush();
  assert.equal(byId('stdout') === null, true);
  env.server.pending('GET /api/jobs/43/run')[0].answer(200, { ...RESULT, runs: [{ ...RESULT.runs[0],
    stdout: 'output of 43' }] });
  await flush();
  assert.match(byId('job').textContent, /43/);
  assert.equal(byId('stdout').textContent, 'output of 43');
});

test("a job of the same user's other page changes nothing here", async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.event('failed', T(5), { job_id: 41 });
  await flush();
  assert.match(byId('job').textContent, /Job 42: running/);
  assert.equal(byId('run').disabled, true);
});

test('a failed or a cancelled job is red, also once released', async () => {
  for (const state of ['failed', 'cancelled']) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', [404, { error: 'no result yet' }]);
    env.server.on('GET /api/jobs/42', [200, job(state, T(3))]);
    env.event(state, T(3));
    await flush();
    assert.equal(byId('job').classList.contains('job-bad'), true, state);
    env.event('released', T(4));
    assert.equal(byId('job').classList.contains('job-bad'), true, `${state}, released`);
  }
});

test("a 409's words leave the status line when the job they speak of ends", async () => {
  const { env } = await playground();
  env.server.on('POST /api/jobs', [409, { error: 'job 42 is still running', job_id: 42 }]);
  env.server.on('GET /api/jobs/42', [200, job('running', T(2))]);
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  await run(env);
  assert.match(byId('status').textContent, /still running/);
  env.event('completed', T(3), { verdict: 'Ran 1' });
  await flush();
  assert.equal(byId('status').textContent, 'Live');
  assert.equal(byId('input-copy') === null, true);  // another page's Run: this one never had its input
});

test('a 409 with job_id follows that job and says so', async () => {
  const { env } = await playground();
  env.server.on('POST /api/jobs', [409, { error: 'you already have a code job', job_id: 42 }]);
  env.server.on('GET /api/jobs/42', [200, job('running', T(7))]);
  await run(env);
  await flush();
  assert.equal(env.server.sent('GET /api/jobs/42').length, 1);
  assert.match(byId('status').textContent, /42/);
  assert.match(byId('job').textContent, /running/);
  assert.equal(byId('run').disabled, true);
});

test('429 and 503 are retried after Retry-After at most 3 times, then shown', async () => {
  for (const status of [429, 503]) {
    const { env } = await playground({ random: 0 });
    env.server.on('POST /api/jobs', [status, { error: 'the server is busy: try again' }, { 'Retry-After': '2' }]);
    await run(env);
    assert.equal(byId('run').disabled, true);
    for (let k = 1; k <= 3; k += 1) {
      await env.clock.advance(1999);
      assert.equal(env.server.sent('POST /api/jobs').length, k, `${status}: retry ${k} came early`);
      await env.clock.advance(1);
      assert.equal(env.server.sent('POST /api/jobs').length, k + 1, `${status}: retry ${k}`);
    }
    for (let k = 0; k < 3; k += 1) {
      await env.clock.advance(20000);
      env.socket.receive({ type: 'ping', sent_at: T(1) });  // as the hub does: the live line stays
    }
    assert.equal(env.server.sent('POST /api/jobs').length, 4);
    assert.match(byId('status').textContent, /the server is busy: try again/);
    assert.equal(byId('run').disabled, false);
    const [first, last] = [env.server.sent('POST /api/jobs')[0], env.server.sent('POST /api/jobs')[3]];
    assert.deepEqual(last.fields.map(([name]) => name), first.fields.map(([name]) => name));
  }
});

test('a retry waits its Retry-After plus the jitter, says so, and the line is Live again after the 201', async () => {
  const { env } = await playground({ random: 0.5 });
  env.server.on('POST /api/jobs', [503, { error: 'the server is busy: try again' }, { 'Retry-After': '2' }]);
  await run(env);
  assert.match(byId('status').textContent, /the server is busy: try again\. Trying again in 3 s\./);
  await env.clock.advance(2249);
  assert.equal(env.server.sent('POST /api/jobs').length, 1);
  env.server.on('POST /api/jobs', [201, { job_id: 42, state: 'queued', need_class: 3 }]);
  env.server.on('GET /api/jobs/42', [200, job('queued', T(1))]);
  await env.clock.advance(1);
  assert.equal(env.server.sent('POST /api/jobs').length, 2);
  assert.equal(byId('status').textContent, 'Live');
});

test('a retry sends what Run was pressed with, not what is typed during the wait', async () => {
  const { env } = await playground({ random: 0 });
  env.server.on('POST /api/jobs', [503, { error: 'busy' }, { 'Retry-After': '2' }]);
  await run(env, { code: 'first', input: 'one' });
  type(byId('code'), 'edited');
  type(byId('input'), 'two');
  await env.clock.advance(2000);
  const [, again] = env.server.sent('POST /api/jobs');
  assert.deepEqual([await again.fields[1][1].text(), await again.fields[2][1].text()], ['first', 'one']);
});

test("a retry still waiting is never sent with the next login's token", async () => {
  const { env } = await playground({ random: 0 });
  env.server.on('POST /api/jobs', [503, { error: 'busy' }, { 'Retry-After': '2' }]);
  await run(env);
  keepToken('another login');  // logged out, another user in, and Back to this page before it is loaded again
  await env.clock.advance(60000);
  assert.deepEqual(env.server.sent('POST /api/jobs').map((sent) => sent.headers.authorization), ['Bearer t']);
});

test('after a refusal the job line is as it was at the start', async () => {
  for (const answer of ['fail', [413, { error: 'the request is too large' }], [400, { error: 'x', field: 'source' }]]) {
    const { env } = await playground();
    const [words, look] = [byId('job').textContent, byId('job').className];
    env.server.on('POST /api/jobs', answer);
    await run(env);
    assert.deepEqual([byId('job').textContent, byId('job').className], [words, look], String(answer));
  }
});

test('408, 413 and 507 are shown with Run enabled again; status 0 says the server did not answer', async () => {
  for (const [status, text] of [[408, 'the upload took too long'], [413, 'the request is too large'],
    [507, "the server's disk is full"]]) {
    const { env } = await playground();
    env.server.on('POST /api/jobs', [status, { error: text }]);
    await run(env);
    assert.match(byId('status').textContent, new RegExp(text));
    assert.equal(byId('run').disabled, false);
    assert.equal(env.server.sent('POST /api/jobs').length, 1);
  }
  const { env } = await playground();
  env.server.on('POST /api/jobs', 'fail');
  await run(env);
  assert.match(byId('status').textContent, /did not answer/);
  assert.equal(byId('run').disabled, false);
});

test('a 400 is shown beside its field', async () => {
  const { env } = await playground();
  env.server.on('POST /api/jobs', [400, { error: 'must be 1 to 65536 bytes', field: 'source' }]);
  await run(env);
  assert.equal(byId('code-error').textContent, 'must be 1 to 65536 bytes');
  env.server.on('POST /api/jobs', [400, { error: 'must be at most 1048576 bytes', field: 'input_1' }]);
  await run(env);
  assert.equal(byId('input-error').textContent, 'must be at most 1048576 bytes');
  assert.equal(byId('code-error').textContent, '');
});

test('a state is applied only when its at is newer than the last applied, to the microsecond', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.event('allocated', T(1));
  assert.match(byId('job').textContent, /running/);
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  env.event('completed', T(2));  // the same microsecond: not newer
  await flush();
  assert.match(byId('job').textContent, /running/);
  assert.equal(env.server.sent('GET /api/jobs/42/run').length, 0);
  env.event('completed', '2026-12-10T15:30:00.000003+05:30');  // T(3) in another offset
  await flush();
  assert.match(byId('job').textContent, /completed/);
  assert.equal(env.server.sent('GET /api/jobs/42/run').length, 1);
  assert.equal(atMicros('2026-12-10T10:00:00+00:00') + 3, atMicros('2026-12-10T15:30:00.000003+05:30'));
  assert.equal(atMicros('2026-12-10T10:00:00.5Z'), atMicros('2026-12-10T10:00:00.500000+00:00'));
  assert.equal(atMicros('yesterday'), null);
});

test('events that came before the 201 are covered by the first read', async () => {
  const { env } = await playground();
  env.server.on('POST /api/jobs', undefined);
  await run(env);
  env.event('queued', T(1));
  env.event('admitted', T(2));
  env.event('running', T(4));
  env.server.on('GET /api/jobs/42', [200, job('running', T(4))]);
  env.server.pending('POST /api/jobs')[0].answer(201, { job_id: 42, state: 'queued', need_class: 3 });
  await flush();
  assert.match(byId('job').textContent, /running/);
  assert.equal(byId('run').disabled, true);
});

test('the one-time read: no end by time_limit_s + 10 s after the last state applied reads the job once, never again',
  async () => {
    const { env } = await playground();
    await following(env, 'queued', T(1), { limit: 20 });
    await env.clock.advance(10000);
    env.event('running', T(2));  // restarts the wait: 30 s from here
    await env.clock.advance(29999);
    assert.equal(env.server.sent('GET /api/jobs/42').length, 1);
    await env.clock.advance(1);
    assert.equal(env.server.sent('GET /api/jobs/42').length, 2);
    env.event('running', T(2));  // not newer: no new wait
    await env.clock.advance(600000);
    assert.equal(env.server.sent('GET /api/jobs/42').length, 2);
    env.event('completed', T(3));
    await env.clock.advance(600000);
    assert.equal(env.server.sent('GET /api/jobs/42').length, 2);
  });

test('every state the page missed is read from the history: an end, a requeue and the next end at once', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  const lost = [['queued', T(0)], ['running', T(2)], ['failed', T(4), 'worker lost']];
  env.server.on('GET /api/jobs/42/run', [404, { error: 'no longer kept' }]);
  env.server.on('GET /api/jobs/42', [200, history(lost)]);
  env.event('failed', T(3));
  await flush();
  assert.match(byId('outcome').textContent, /worker lost/);
  env.server.on('GET /api/jobs/42', [200, history([...lost, ['released', T(5)], ['queued', T(6)], ['running', T(7)],
    ['completed', T(8), 'Ran 1'], ['released', T(9)]], { verdict: 'Ran 1' })]);
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  await reconnected(env);
  assert.match(byId('job').textContent, /completed/);
  assert.equal(byId('stdout')?.textContent ?? null, 'hello\n');
  assert.doesNotMatch(byId('outcome').textContent, /worker lost/);
});

test("a job read whose row is older than its newest history row shows the history's state", async () => {
  const { env } = await playground();  // the server reads the row and the history one after the other
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)], ['completed', T(5)]],
    { state: 'running', verdict: 'Ran 1' })]);
  await reconnected(env);
  env.event('completed', T(4), { verdict: 'Ran 1', seq: 1 });  // that end's own event: not newer
  await flush();
  assert.match(byId('job').textContent, /completed/);
  assert.equal(fact('Verdict')?.textContent ?? null, 'Ran 1 input');
  assert.equal(byId('run').disabled, false);
});

test('a release whose end was missed still says how the job ended', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', undefined);
  env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)], ['failed', T(4)],
    ['released', T(6)]])]);
  env.event('released', T(5), { seq: 9 });  // a gap: the page reads the job again
  await flush();
  assert.match(byId('job').textContent, /failed, CPU and memory released/);
  assert.equal(byId('job').classList.contains('job-bad'), true);
});

test("an end with no result shows the job's verdict and its last history reason", async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [404, { error: 'no result yet' }]);
  env.server.on('GET /api/jobs/42', [200, job('cancelled', T(3), { reason: 'sandbox failed to start' })]);
  env.event('cancelled', T(3));
  await flush();
  assert.match(byId('outcome').textContent, /sandbox failed to start/);
  assert.match(byId('outcome').textContent, /cancelled/);
  assert.equal(fact('Result').textContent, 'none: it never ran');  // never "yet": none will come
  assert.equal(byId('run').disabled, false);
});

test('a Run the server stopped says why, beside what it had printed', async () => {
  for (const reason of ['memory limit exceeded', 'time limit exceeded', 'sandbox error']) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs: [{ ...RESULT.runs[0], exit_code: null,
      time_ms: null, peak_ram_mib: null, stdout: 'before\n' }] }]);
    env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)], ['failed', T(4), reason]])]);
    env.event('failed', T(3));  // a student's event carries no reason
    await flush();
    assert.equal(byId('stdout').textContent, 'before\n');
    assert.equal(fact('Reason')?.textContent ?? null, reason);
    assert.equal(fact('Reason').classList.contains('warn'), true);
    assert.equal(byId('job').classList.contains('job-bad'), true);
  }
});

test('a compiler the server stopped says why and shows what it had printed, no program having run', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [200, { compiled: null, compile_output: 'prog.cpp:3: note: in expansion',
    runs: [{ ...RESULT.runs[0], exit_code: null, time_ms: null, peak_ram_mib: null, stdout: '' }] }]);
  env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)],
    ['failed', T(4), 'memory limit exceeded']])]);
  env.event('failed', T(3));
  await flush();
  assert.equal(byId('compile-output')?.textContent ?? null, 'prog.cpp:3: note: in expansion');
  assert.deepEqual(tagged(byId('outcome'), 'dt').map((dt) => dt.textContent), ['Reason']);
  assert.equal(byId('stdout') === null, true);
});

test('a stopped Run whose reason could not be read shows its output, then its reason at the next resync', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs: [{ ...RESULT.runs[0], exit_code: null,
    time_ms: null, peak_ram_mib: null, stdout: 'before\n' }] }]);
  env.server.on('GET /api/jobs/42', 'fail');
  env.event('failed', T(3));
  await flush();
  assert.equal(byId('stdout').textContent, 'before\n');
  assert.match(byId('status').textContent, /did not answer about job 42/);
  env.event('released', T(5));
  assert.match(byId('status').textContent, /did not answer about job 42/);  // still true: the reason is not shown
  env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)],
    ['failed', T(4), 'memory limit exceeded'], ['released', T(6)]])]);
  await reconnected(env);
  assert.equal(fact('Reason')?.textContent ?? null, 'memory limit exceeded');
  assert.equal(byId('stdout').textContent, 'before\n');
});

test('an end without a result claims nothing it could not read, and is read again at the next resync', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [404, { error: 'no result yet' }]);
  env.server.on('GET /api/jobs/42', [500, { error: 'internal error' }]);
  env.event('failed', T(3));
  await flush();
  assert.equal(byId('outcome').textContent, '');
  assert.match(byId('status').textContent, /Job 42: internal error/);
  env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)], ['failed', T(4), 'worker lost'],
    ['released', T(5)]])]);
  await reconnected(env);
  assert.equal(fact('Reason')?.textContent ?? null, 'worker lost');
  assert.equal(fact('Result').textContent, 'none');  // it ran and left none; the server still says "yet"
});

test('a completed Run whose result is no longer kept says so and is not green', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [404, { error: 'no longer kept' }]);
  env.server.on('GET /api/jobs/42', [200, history([['queued', T(0)], ['running', T(2)], ['completed', T(4), 'Ran 1']],
    { verdict: 'Ran 1' })]);
  env.event('completed', T(3), { verdict: 'Ran 1' });
  await flush();
  env.event('released', T(5), { verdict: 'Ran 1' });
  const names = tagged(byId('outcome'), 'dt').map((dt) => dt.textContent);
  assert.deepEqual(names.map((name) => `${name}: ${fact(name).textContent}`),
    ['State: completed', 'Verdict: Ran 1 input', 'Result: no longer kept']);
  assert.equal(byId('job').className, 'job');
});

test('what was said about a lost end leaves the status line when the job is queued again', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', 'fail');
  env.event('failed', T(3));
  await flush();
  assert.match(byId('status').textContent, /could not be read/);
  env.event('released', T(4));
  env.event('queued', T(5));
  assert.equal(byId('status').textContent, 'Live');
});

test('an answer about an end before a requeue is dropped, even when the next end is being read', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', undefined);
  env.event('failed', T(3));
  for (const [state, at] of [['released', T(4)], ['queued', T(5)], ['running', T(6)]]) env.event(state, at);
  env.event('completed', T(7), { verdict: 'Ran 1' });
  await flush();
  const [first, second] = env.server.pending('GET /api/jobs/42/run');
  first.answer(200, { ...RESULT, runs: [{ ...RESULT.runs[0], stdout: 'of the first attempt' }] });
  await flush();
  assert.equal(byId('stdout') === null, true);
  second.answer(200, RESULT);
  await flush();
  assert.equal(byId('stdout').textContent, 'hello\n');
});

test('a completed Run whose result could not be read is never green', async () => {
  for (const answer of ['fail', [500, { error: 'internal error' }], [503, { error: 'busy' }]]) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', answer);
    env.event('completed', T(3), { verdict: 'Ran 1' });
    await flush();
    env.event('released', T(4), { verdict: 'Ran 1' });
    assert.equal(byId('job').classList.contains('job-ok'), false, String(answer));
    assert.match(byId('status').textContent, /could not be read/, String(answer));
  }
});

test('onResync reads the job, and its result if it ended', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42', [200, job('completed', T(5), { verdict: 'Ran 1' })]);
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  env.socket.serverClose(1006);
  await env.clock.advance(8000);
  env.socket.open();
  env.socket.hello(['user:u1']);
  await flush();
  assert.equal(env.server.sent('GET /api/jobs/42').length, 2);
  assert.equal(env.server.sent('GET /api/jobs/42/run').length, 1);
  assert.equal(byId('stdout').textContent, 'hello\n');
});

test('the result is shown as text: the compile output when not compiled, else the run with its notes', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', [200, { compiled: false, compile_output: 'prog.c:1: error: expected ;',
    runs: [] }]);
  env.event('completed', T(3), { verdict: 'Compilation Error' });
  await flush();
  assert.equal(byId('compile-output').textContent, 'prog.c:1: error: expected ;');
  assert.equal(byId('stdout') === null, true);
  assert.match(byId('outcome').textContent, /Compilation error/);
  const second = (await playground()).env;
  await following(second, 'running', T(2));
  second.server.on('GET /api/jobs/42/run', [200, { compiled: true, compile_output: '', runs: [{ k: 1, sample: null,
    verdict: null, exit_code: 137, time_ms: 5012, peak_ram_mib: 40, timed_out: true, stdout: 'partial',
    stdout_truncated: true, stderr: 'warn', stderr_truncated: true }] }]);
  second.event('completed', T(3), { verdict: 'Ran 1' });
  await flush();
  const outcome = byId('outcome').textContent;
  for (const shown of [/137/, /5012 ms/, /40 MiB/, /time limit exceeded/, /Time limit exceeded/]) {
    assert.match(outcome, shown);
  }
  assert.equal(byId('stdout').textContent, 'partial');
  assert.equal(byId('stderr').textContent, 'warn');
  assert.match(byId('stdout-note').textContent, /cut/);
  assert.match(byId('stderr-note').textContent, /cut/);
  assert.equal(byId('input-copy').textContent, 'hello\n');  // the page's own copy of what it sent
});

// The dd beside the dt called name in the result's facts.
function fact(name) {
  const names = tagged(byId('outcome'), 'dt').map((dt) => dt.textContent);
  return tagged(byId('outcome'), 'dd')[names.indexOf(name)];
}

test('the verdict says what happened: a time limit or a compilation error warns, else "Ran 1 input"', async () => {
  const stopped = { ...RESULT, runs: [{ ...RESULT.runs[0], exit_code: null, time_ms: null, timed_out: true }] };
  const broken = { compiled: false, compile_output: 'prog.c:1: error: expected ;', runs: [] };
  for (const [verdict, status, answer, words, warns] of [
    ['Ran 1', 200, RESULT, 'Ran 1 input', false],
    ['Ran 3', 200, RESULT, 'Ran 3 inputs', false],
    ['Ran 1', 200, stopped, 'Time limit exceeded', true],
    ['Compilation Error', 200, broken, 'Compilation error', true],
    ['Compilation Error', 404, { error: 'no result yet' }, 'Compilation error', true],
  ]) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42', [200, job('completed', T(3), { verdict })]);
    env.server.on('GET /api/jobs/42/run', undefined);
    env.event('completed', T(3), { verdict });
    assert.equal(byId('job').classList.contains('job-ok'), false, `${words}: green before the result is known`);
    env.server.pending('GET /api/jobs/42/run')[0].answer(status, answer);
    await flush();
    env.event('released', T(4), { verdict });
    assert.equal(fact('Verdict').textContent, words);
    assert.equal(fact('Verdict').classList.contains('warn'), warns, words);
    assert.equal(byId('job').classList.contains('job-warn'), warns, words);
    assert.equal(byId('job').classList.contains('job-ok'), !warns, words);
  }
});

const TONES = ['job-active', 'job-ok', 'job-warn', 'job-bad'];
const tones = () => TONES.filter((tone) => byId('job').classList.contains(tone));
const ending = (exitCode, more = {}) => ({ ...RESULT.runs[0], exit_code: exitCode, ...more });

test('a program that ends with an error or by a signal is a runtime error in amber; only exit code 0 is green',
  async () => {
    for (const [exitCode, words, tone] of [
      [0, 'Ran 1 input', 'job-ok'],
      [1, 'Runtime error (exit code 1)', 'job-warn'],
      [3, 'Runtime error (exit code 3)', 'job-warn'],
      [128, 'Runtime error (exit code 128)', 'job-warn'],
      [129, 'Runtime error (SIGHUP)', 'job-warn'],
      [134, 'Runtime error (SIGABRT)', 'job-warn'],
      [136, 'Runtime error (SIGFPE)', 'job-warn'],
      [137, 'Runtime error (SIGKILL)', 'job-warn'],
      [139, 'Runtime error (SIGSEGV)', 'job-warn'],
      [159, 'Runtime error (SIGSYS)', 'job-warn'],
      [160, 'Runtime error (exit code 160)', 'job-warn'],
      [255, 'Runtime error (exit code 255)', 'job-warn'],
      [null, 'Ran 1 input', undefined],  // no exit code: no error is claimed, and no success
    ]) {
      const { env } = await playground();
      await following(env, 'running', T(2));
      const runs = [ending(exitCode, { stderr: 'its last words' })];
      env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs }]);
      env.event('completed', T(3), { verdict: 'Ran 1' });
      await flush();
      env.event('released', T(4), { verdict: 'Ran 1' });
      assert.equal(fact('Verdict').textContent, words);
      assert.equal(fact('Verdict').classList.contains('warn'), tone === 'job-warn', words);
      assert.deepEqual(tones(), tone === undefined ? [] : [tone], words);
      assert.equal(fact('Exit code').textContent, String(exitCode ?? 'none'));
      assert.equal(byId('stdout').textContent + byId('stderr').textContent, 'hello\nits last words');
    }
  });

test('of a Run with several inputs the first that went wrong is the one shown', async () => {
  const good = ending(0, { stdout: 'good' });
  for (const [runs, words, shown] of [
    [[good, ending(0, { k: 2, stdout: 'too' })], 'Ran 2 inputs', 'good'],
    [[good, ending(3, { k: 2, stdout: 'bad' }), ending(4, { k: 3 })], 'Runtime error (exit code 3)', 'bad'],
    [[good, ending(null, { k: 2, stdout: 'slow', timed_out: true })], 'Time limit exceeded', 'slow'],
  ]) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs }]);
    env.event('completed', T(3), { verdict: `Ran ${runs.length}` });
    await flush();
    assert.equal(fact('Verdict').textContent, words);
    assert.deepEqual(tones(), [words.startsWith('Ran') ? 'job-ok' : 'job-warn'], words);
    assert.equal(byId('stdout').textContent, shown);
  }
});

test("a lost attempt's exit code says nothing about the next attempt", async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42', [200, job('failed', T(3), { reason: 'worker lost' })]);
  env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs: [ending(3)] }]);
  env.event('failed', T(3));
  await flush();
  assert.deepEqual([tones(), fact('Exit code').textContent], [['job-bad'], '3']);
  env.event('released', T(4));
  env.event('queued', T(5));
  env.event('running', T(6));
  env.server.on('GET /api/jobs/42/run', [500, { error: 'disk' }]);
  env.event('completed', T(7), { verdict: 'Ran 1' });
  await flush();
  assert.deepEqual(tones(), []);  // its own result is not known: no colour, and not the first attempt's error
});

test('a Run stopped with no time, exit code or memory says so in words, never null', async () => {
  for (const [timedOut, time] of [[true, 'time limit exceeded'], [false, 'not measured']]) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs: [{ ...RESULT.runs[0], exit_code: null,
      time_ms: null, peak_ram_mib: null, timed_out: timedOut }] }]);
    env.event('completed', T(3), { verdict: 'Ran 1' });
    await flush();
    const outcome = byId('outcome');
    const values = tagged(outcome, 'dd').map((dd) => dd.textContent);
    const facts = Object.fromEntries(tagged(outcome, 'dt').map((dt, i) => [dt.textContent, values[i]]));
    assert.deepEqual([facts['Exit code'], facts.Time, facts.Memory], ['none', time, 'not measured']);
    assert.doesNotMatch(outcome.textContent, /null|undefined/);
  }
});

test('hostile output makes text, never an element; 64 KiB of < is one text node', async () => {
  const counts = [];
  for (const stdout of ['plain', '<img src=x onerror=alert(1)></pre><script>alert(2)</script>', '<'.repeat(65536)]) {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', [200, { ...RESULT, runs: [{ ...RESULT.runs[0], stdout,
      stderr: stdout }] }]);
    const before = env.document.created;
    env.event('completed', T(3), { verdict: 'Ran 1' });
    await flush();
    counts.push(env.document.created - before);
    assert.equal(byId('stdout').textContent, stdout);
    assert.equal(byId('stdout').childNodes.length, 1);
    assert.equal(byId('stdout').children.length, 0);
    assert.equal(tagged(env.document.body, 'img').length, 0);
    assert.equal(tagged(env.document.body, 'script').length, 0);
  }
  assert.equal(new Set(counts).size, 1, String(counts));
});

test('a long input is shown back only to its first 65,536 characters, and that is said', async () => {
  for (const [length, shown] of [[65536, 65536], [65537, 65536], [1048576, 65536]]) {
    const { env } = await playground();
    env.server.on('POST /api/jobs', [201, { job_id: 42, state: 'queued', need_class: 3 }]);
    env.server.on('GET /api/jobs/42', [200, job('running', T(2))]);
    env.server.on('GET /api/jobs/42/run', [200, RESULT]);
    await run(env, { input: 'x'.repeat(length) });
    env.event('completed', T(3), { verdict: 'Ran 1' });
    await flush();
    assert.equal(byId('input-copy').textContent.length, shown);
    assert.equal(byId('input-copy-note')?.textContent ?? null, length === shown ? null
      : 'Only the first 65536 characters are shown; the program was given all of it.');
    const [sent] = env.server.sent('POST /api/jobs');
    assert.equal((await sent.fields[2][1].text()).length, length);
  }
});

test('a starter per language is put in when the box is empty or still holds a starter; typed code stays', async () => {
  await playground();
  const code = byId('code');
  assert.equal(code.value, LANGUAGES[0].starter);
  choose(byId('language'), 'java');
  assert.equal(code.value, LANGUAGES[2].starter);
  assert.match(code.value, /public class Main/);
  type(code, '');
  choose(byId('language'), 'python');
  assert.equal(code.value, LANGUAGES[3].starter);
  type(code, 'print(2)');
  choose(byId('language'), 'cpp');
  assert.equal(code.value, 'print(2)');
});

test('a requeue after the end (failed, released, queued) is followed like a new start; the next end is read again',
  async () => {
    const { env } = await playground();
    await following(env, 'running', T(2));
    env.server.on('GET /api/jobs/42/run', [404, { error: 'no result yet' }]);
    env.server.on('GET /api/jobs/42', [200, job('failed', T(3), { reason: 'worker lost' })]);
    env.event('failed', T(3));
    await flush();
    env.event('released', T(4));
    await flush();
    assert.match(byId('outcome').textContent, /worker lost/);
    assert.match(byId('job').textContent, /failed/);
    assert.equal(byId('run').disabled, false);
    env.event('queued', T(5));
    assert.equal(byId('run').disabled, true);
    assert.equal(byId('outcome').textContent, '');
    assert.match(byId('job').textContent, /queued/);
    env.server.on('GET /api/jobs/42/run', [200, RESULT]);
    env.event('running', T(6));
    env.event('completed', T(7), { verdict: 'Ran 1' });
    await flush();
    assert.equal(env.server.sent('GET /api/jobs/42/run').length, 2);
    assert.equal(byId('stdout').textContent, 'hello\n');
  });

test('a result the server did not answer is said, and read again at the next resync', async () => {
  const { env } = await playground();
  await following(env, 'running', T(2));
  env.server.on('GET /api/jobs/42/run', 'fail');
  env.event('completed', T(3), { verdict: 'Ran 1' });
  await flush();
  assert.match(byId('status').textContent, /could not be read/);
  assert.equal(byId('run').disabled, false);
  env.server.on('GET /api/jobs/42/run', [200, RESULT]);
  env.server.on('GET /api/jobs/42', [200, job('completed', T(3), { verdict: 'Ran 1' })]);
  env.socket.serverClose(1006);
  await env.clock.advance(8000);
  env.socket.open();
  env.socket.hello(['user:u1']);
  await flush();
  assert.equal(env.server.sent('GET /api/jobs/42/run').length, 2);
  assert.equal(byId('stdout').textContent, 'hello\n');
});

test('a job whose state cannot be read is said, and Run is enabled again', async () => {
  const { env } = await playground();
  env.server.on('POST /api/jobs', [201, { job_id: 42, state: 'queued', need_class: 3 }]);
  env.server.on('GET /api/jobs/42', [500, { error: 'internal error' }]);
  await run(env);
  await flush();
  assert.match(byId('status').textContent, /internal error/);
  assert.equal(byId('run').disabled, false);
});

test('the user topic comes with hello: the page subscribes to nothing (a "user:u1" subscribe is closed 1008)',
  async () => {
    const { env } = await playground();
    assert.deepEqual(env.socket.sent.map((message) => message.type), ['auth']);
    assert.equal(byId('status').textContent, 'Live');
  });

test('every input has a label tied to it', async () => {
  const { env } = await playground();
  assert.deepEqual(unlabelled(env.document.body), []);
  assert.deepEqual(['language', 'code', 'input'].map((id) => byId(id).tagName), ['SELECT', 'TEXTAREA', 'TEXTAREA']);
});
