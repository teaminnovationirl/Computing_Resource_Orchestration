// job.js (C-3): one job's facts, its history and its attempts with their cases, read once; what is missing in words;
// links to the student's and the problem's jobs; every server text as text.
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { byId, find, findAll, flush, install, tagged } from './fakes.mjs';
import { start } from '../../../web/js/job.js';

const AT = (s) => `2026-12-11T05:12:${String(s).padStart(2, '0')}+00:00`;
const HISTORY = [[null, 'queued', 'E2', 'submitted', 7], ['queued', 'admitted', 'E2', 'admitted', 8],
  ['admitted', 'allocated', 'E3', 'allocated', 8], ['allocated', 'running', 'E1', 'started', 9],
  ['running', 'completed', 'E1', 'Wrong Answer 1/3', 11], ['completed', 'released', 'E3', 'release committed', 11]]
  .map(([from, to, actor, reason, s]) => ({ from, to, actor, reason, at: AT(s) }));
const DETAIL = { job_id: 1234, user_id: '01FE24BCS901', type_code: 'code_eval', language: 'cpp', problem_id: 12,
  problem_title: 'Two Sum', outcome: 'completed', lab_session_id: null, cpu_millicores: 1000, ram_mib: 256, vram_mib: 0,
  time_limit_s: 28, need_class: 2, state: 'released', retry_count: 0, submitted_at: AT(7), verdict: 'Wrong Answer 1/3',
  history: HISTORY, compile_log: 'warning', compile_log_truncated: false,
  attempts: [{ attempt_no: 1, started_at: AT(9), ended_at: AT(11), end_reason: 'completed', verdict: 'Wrong Answer 1/3',
    peak_ram_mib: 64, cases: [{ case_no: 1, verdict: 'AC', time_ms: 41 }, { case_no: 2, verdict: 'WA', time_ms: 1040 },
      { case_no: 3, verdict: 'TLE', time_ms: 2000 }] }] };

async function job(search = '?id=1234', { role = 'faculty', reply = [200, DETAIL] } = {}) {
  const env = install({ path: `/job.html${search}`, token: 't' });
  env.clock.t = Date.parse('2026-12-23T06:00:00Z');
  env.server.on('GET /api/me', [200, { user_id: 'FAC001', role, sitting: null, server_now: '2026-12-23T06:00:00+00:00' }]);
  env.server.on('GET /api/jobs/1234', reply);
  await start();
  await flush();
  return env;
}

const facts = (root) => {
  const list = root.tagName === 'DL' ? root : tagged(root, 'dl')[0];
  return Object.fromEntries(tagged(list, 'dt').map((dt, n) => [dt.textContent, tagged(list, 'dd')[n].textContent]));
};
const rows = (id) => tagged(byId(id), 'tr').map((row) => row.children.map((cell) => cell.textContent));
const title = () => tagged(document.body, 'h1')[0].textContent;

test("the student's name stands beside the USN, and a missing one is never \"null\"", async () => {
  await job('?id=1234', { reply: [200, { ...DETAIL, name: 'Asha Rao' }] });
  assert.equal(facts(byId('facts')).Student, '01FE24BCS901 Asha Rao');
  assert.deepEqual(tagged(byId('facts'), 'span').filter((one) => one.className === 'whole').map((one) => one.textContent), ['Asha Rao']);
  assert.equal(findAll(byId('facts'), (node) => node.tagName === 'A')[0].textContent, '01FE24BCS901');
  await job('?id=1234', { reply: [200, { ...DETAIL, name: null }] });
  assert.equal(facts(byId('facts')).Student, '01FE24BCS901');
});

test('the facts of a job, with links to the jobs of its student and of its problem', async () => {
  const env = await job();
  assert.equal(title(), 'Job 1234');
  assert.equal(env.document.title, 'Job 1234');
  assert.equal(byId('job-state').textContent, 'completed: Wrong Answer 1/3');
  assert.deepEqual(facts(byId('facts')), { Student: '01FE24BCS901', Kind: 'Submit', Language: 'C++', Problem: '12 Two Sum',
    State: 'released (its resources are returned)', Submitted: '11 Dec 10:42:07', Booked: '1,000 millicores, 256 MiB, no GPU memory',
    'Time limit': '28 s', 'Need class': '2', Retries: '0' });
  const links = findAll(byId('facts'), (node) => node.tagName === 'A').map((a) => [a.textContent, a.href]);
  assert.deepEqual(links, [['01FE24BCS901', '/jobs.html?user_id=01FE24BCS901'], ['12 Two Sum', '/jobs.html?problem_id=12']]);
  assert.equal(env.sockets.length, 0);
  await env.clock.advance(60000);
  assert.equal(env.server.requests.length, 2);  // read once (D-327)
  assert.match(byId('read-at').textContent, /Read at 11:30:00/);
});

test('the history names each state, its engine and its reason; every state is shown', async () => {
  await job();
  assert.deepEqual(rows('history-rows')[0], ['11 Dec 10:42:07', 'queued', 'E2 scheduling', 'submitted']);
  assert.deepEqual(rows('history-rows').map((row) => row[1]),
    ['queued', 'admitted', 'allocated', 'running', 'completed', 'released']);
});

test('an attempt has its times, ending, verdict, memory gauge and cases', async () => {
  await job();
  assert.deepEqual(facts(byId('attempt-1')), { Started: '11 Dec 10:42:09', Ended: '10:42:11', Ending: 'completed',
    Verdict: 'Wrong Answer 1/3', Memory: 'at least 64 of 256 MiB' });  // case 3 timed out: it has no peak
  assert.deepEqual(rows('attempt-1-cases'), [['1', 'accepted', '41'], ['2', 'wrong answer', '1,040'],
    ['3', 'time limit', '2,000']]);
});

test('a peak is exact when no case timed out, and nothing is claimed when none was measured', async () => {
  const [only] = DETAIL.attempts;
  await job('?id=1234', { reply: [200, { ...DETAIL, attempts: [{ ...only, cases: only.cases.slice(0, 2) }] }] });
  assert.equal(facts(byId('attempt-1')).Memory, '64 of 256 MiB');
  await job('?id=1234', { reply: [200, { ...DETAIL, attempts: [{ ...only, peak_ram_mib: null }] }] });
  assert.equal(facts(byId('attempt-1')).Memory, '256 MiB, not measured');
});

test('only the stored state released is explained', async () => {
  for (const state of ['queued', 'running', 'completed']) {
    await job('?id=1234', { reply: [200, { ...DETAIL, state }] });
    assert.equal(facts(byId('facts')).State, state);
  }
});

test('a job lost once: both attempts, the lost one without a verdict or a measured peak', async () => {
  const lost = { attempt_no: 1, started_at: AT(1), ended_at: AT(8), end_reason: 'worker_lost', verdict: null,
    peak_ram_mib: null, cases: [] };
  await job('?id=1234', { reply: [200, { ...DETAIL, retry_count: 1, attempts: [lost, { ...DETAIL.attempts[0], attempt_no: 2 }] }] });
  assert.deepEqual(facts(byId('attempt-1')), { Started: '11 Dec 10:42:01', Ended: '10:42:08', Ending: 'worker lost',
    Verdict: 'none', Memory: '256 MiB, not measured' });
  assert.equal(byId('attempt-1-cases') === null, true);
  assert.equal(facts(byId('attempt-2')).Verdict, 'Wrong Answer 1/3');
  assert.equal(facts(byId('facts')).Retries, '1');
});

test('a memory kill reached its limit; a job that waits has no attempt, no problem and no end', async () => {
  await job('?id=1234', { reply: [200, { ...DETAIL, outcome: 'failed', verdict: null, attempts: [{ ...DETAIL.attempts[0],
    end_reason: 'memory_limit', verdict: null, peak_ram_mib: null, cases: [] }] }] });
  assert.equal(byId('job-state').textContent, 'failed: memory limit');
  assert.equal(facts(byId('attempt-1')).Memory, '256 MiB, reached its limit');
  await job('?id=1234', { reply: [200, { ...DETAIL, type_code: 'code_run', problem_id: null, problem_title: null,
    outcome: null, state: 'queued', verdict: null, vram_mib: 2048, history: HISTORY.slice(0, 1), attempts: [] }] });
  assert.equal(byId('job-state').textContent, 'queued');
  assert.equal(facts(byId('facts')).Problem, 'none');
  assert.equal(facts(byId('facts')).Booked, '1,000 millicores, 256 MiB, 2,048 MiB of GPU memory');
  assert.match(byId('attempts').textContent, /No attempt yet/);
  assert.match(byId('read-at').textContent, /Reload the page/);
  await job('?id=1234', { reply: [200, { ...DETAIL, outcome: null, state: 'running', verdict: null,
    attempts: [{ ...DETAIL.attempts[0], ended_at: null, end_reason: null, verdict: null, peak_ram_mib: null, cases: [] }] }] });
  assert.deepEqual(facts(byId('attempt-1')), { Started: '11 Dec 10:42:09', Ended: 'not ended', Ending: 'none yet',
    Verdict: 'none', Memory: '256 MiB booked' });
  assert.equal(/null|undefined|NaN/.test(document.body.textContent), false);
});

test('a job lost once, then cancelled while it waited: its state does not say what the lost attempt ended with', async () => {
  const lost = { attempt_no: 1, started_at: AT(1), ended_at: AT(8), end_reason: 'worker_lost', verdict: null,
    peak_ram_mib: null, cases: [] };
  const again = [['running', 'failed'], ['failed', 'released'], ['released', 'queued'], ['queued', 'cancelled']]
    .map(([from, to], n) => ({ from, to, actor: 'E2', reason: 'x', at: AT(10 + n) }));
  await job('?id=1234', { reply: [200, { ...DETAIL, outcome: 'cancelled', state: 'cancelled', verdict: null,
    history: [...HISTORY.slice(0, 4), ...again], attempts: [lost] }] });
  assert.equal(byId('job-state').textContent, 'cancelled');
  assert.equal(facts(byId('attempt-1')).Ending, 'worker lost');
});

test('an address without a job number asks nothing', async () => {
  for (const search of ['', '?id=', '?id=0', '?id=12a', '?id=-1', '?id=../me', '?id=99999999999999999999']) {
    const env = await job(search);
    assert.equal(env.server.requests.length, 1, search);
    assert.match(title(), /No job/, search);
    assert.equal(find(env.document.body, (n) => n.tagName === 'A' && n.textContent === 'Open the job log').href, '/jobs.html');
  }
});

test('an unknown job, a refusal and no answer are said', async () => {
  await job('?id=1234', { reply: [404, { error: 'not found' }] });
  assert.equal(title(), 'No job 1234');
  await job('?id=1234', { reply: 'fail' });
  assert.match(byId('status').textContent, /did not answer/);
  await job('?id=1234', { reply: [500, { error: 'internal error' }] });
  assert.match(byId('status').textContent, /internal error/);
});

test('hostile texts are text, and an ID or a number that is none makes no link', async () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const env = await job('?id=1234', { reply: [200, { ...DETAIL, user_id: hostile, problem_id: hostile, problem_title: hostile,
    verdict: hostile, type_code: hostile, language: hostile, history: [{ ...HISTORY[0], actor: hostile, reason: hostile }],
    attempts: [{ ...DETAIL.attempts[0], verdict: hostile, end_reason: hostile,
      cases: [{ case_no: 1, verdict: hostile, time_ms: 1 }] }] }] });
  assert.equal(tagged(env.document.body, 'img').length, 0);
  assert.equal(facts(byId('facts')).Student, hostile);
  assert.equal(tagged(byId('facts'), 'a').length, 0);
  assert.equal(rows('history-rows')[0][3], hostile);
  assert.equal(rows('attempt-1-cases')[0][1], hostile);
});

test('a student is told whom the page is for, and nothing is read', async () => {
  const env = await job('?id=1234', { role: 'student' });
  assert.equal(env.server.requests.length, 1);
  assert.match(env.document.body.textContent, /This page is for faculty and administrators/);
});
